import asyncio
import html
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# ---------------------------------------------------------
# GLOBAL STATE
# ---------------------------------------------------------
witching_hour_start_ts = 0
witching_hour_end_ts = 0
GHOST_BOARD_COOLDOWN_SEC: float = 900.0   # >= 15 min between ghost posts on same board
GHOST_GLOBAL_COOLDOWN_SEC: float = 420.0  # >= 7 min between ghost posts across boards
GHOST_MIN_PREFERRED_BOARD_RECIPIENTS: int = 10
WITCHING_SCHEDULE_STAT_KEY = "witching_hour_schedule_json"
ZALGO_MAX_LEN = 3800
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_last_ghost_post_ts: dict[str, float] = {}
_last_any_ghost_ts: float = 0.0

# MSK is UTC+3
MSK_OFFSET = timezone(timedelta(hours=3))


def _is_within_witching_msk_window(now_ts: float | None = None) -> bool:
    """Defensive guard: ghost posts are strictly allowed only inside 02:00-04:00 MSK."""
    ts = time.time() if now_ts is None else float(now_ts)
    dt_msk = datetime.fromtimestamp(ts, tz=MSK_OFFSET)
    return 2 <= dt_msk.hour < 4


def is_witching_hour_active() -> bool:
    """Check if the current time is within the randomly scheduled witching hour."""
    now = time.time()
    return witching_hour_start_ts <= now <= witching_hour_end_ts


async def _load_persisted_schedule(target_date_str: str, *, db=None) -> tuple[float, float] | None:
    """Loads persisted (start_ts, end_ts) for target_date_str from GlobalStats if available."""
    try:
        if db is None:
            from common import db_pool as _db_pool
            if os.environ.get("PYTEST_CURRENT_TEST"):
                is_real_pool = getattr(_db_pool.get_pool, "__module__", "") == "common.db_pool"
                if is_real_pool:
                    return None
            db = await _db_pool.get_pool()
        async with db.execute(
            "SELECT value FROM GlobalStats WHERE key = ?",
            (WITCHING_SCHEDULE_STAT_KEY,),
        ) as cur:
            row = await cur.fetchone()
        if not row or not row[0]:
            return None
        payload = json.loads(row[0])
        if not isinstance(payload, dict) or payload.get("date_msk") != target_date_str:
            return None
        start_ts = float(payload["start_ts"])
        end_ts = float(payload["end_ts"])
        if start_ts <= 0 or end_ts <= start_ts:
            return None
        start_dt_msk = datetime.fromtimestamp(start_ts, tz=MSK_OFFSET)
        end_dt_msk = datetime.fromtimestamp(end_ts, tz=MSK_OFFSET)
        if (
            start_dt_msk.strftime("%Y-%m-%d") != target_date_str
            or start_dt_msk.hour != 2
            or end_dt_msk.hour > 4
            or (end_dt_msk.hour == 4 and (end_dt_msk.minute > 0 or end_dt_msk.second > 0))
        ):
            logger.warning(
                "[WITCHING HOUR] Ignoring out-of-window persisted schedule for %s: %s - %s MSK",
                target_date_str,
                start_dt_msk.strftime("%H:%M"),
                end_dt_msk.strftime("%H:%M"),
            )
            return None
        return start_ts, end_ts
    except Exception as exc:
        logger.debug("[WITCHING HOUR] Could not load persisted schedule: %s", exc)
    return None


async def _save_persisted_schedule(
    target_date_str: str,
    start_ts: float,
    end_ts: float,
    *,
    db=None,
) -> bool:
    """Persists (date_msk, start_ts, end_ts) into GlobalStats so restarts keep the same window."""
    try:
        from common.db_pool import db_transaction
        if db is None:
            from common import db_pool as _db_pool
            if os.environ.get("PYTEST_CURRENT_TEST"):
                is_real_pool = getattr(_db_pool.get_pool, "__module__", "") == "common.db_pool"
                if is_real_pool:
                    return False
            db = await _db_pool.get_pool()
        payload = json.dumps(
            {"date_msk": target_date_str, "start_ts": float(start_ts), "end_ts": float(end_ts)}
        )
        async with db_transaction(db, immediate=True):
            await db.execute(
                "INSERT INTO GlobalStats (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (WITCHING_SCHEDULE_STAT_KEY, payload),
            )
        return True
    except Exception as exc:
        logger.warning("[WITCHING HOUR] Could not persist schedule: %s", exc)
        return False


def _coerce_positive_uid(raw_uid: object) -> int | None:
    if isinstance(raw_uid, bool):
        return None
    if isinstance(raw_uid, int):
        return raw_uid if raw_uid > 0 else None
    if isinstance(raw_uid, str) and raw_uid.isdecimal():
        val = int(raw_uid)
        return val if val > 0 else None
    return None


def _extract_board_recipients(binfo: object) -> set[int]:
    """Resolves active non-banned recipients from prod board_data['users'] or legacy 'recipients'."""
    if not isinstance(binfo, dict):
        return set()
    if "recipients" in binfo and binfo.get("recipients") is not None:
        raw_legacy = binfo.get("recipients")
        if isinstance(raw_legacy, (set, list, tuple, frozenset)):
            return {uid for u in raw_legacy if (uid := _coerce_positive_uid(u)) is not None}
        return set()
    users = binfo.get("users")
    if isinstance(users, dict):
        active = users.get("active") or ()
        banned = users.get("banned") or ()
        active_ids = {uid for u in active if (uid := _coerce_positive_uid(u)) is not None}
        banned_ids = {uid for u in banned if (uid := _coerce_positive_uid(u)) is not None}
        return active_ids - banned_ids
    return set()


async def witching_hour_scheduler():
    """
    Background worker that runs daily and schedules the next Witching Hour.
    The Witching Hour occurs randomly between 02:00 and 04:00 MSK and lasts for 60 minutes.
    Persists daily schedule in GlobalStats so bot restarts do not endlessly re-roll it.
    """
    global witching_hour_start_ts, witching_hour_end_ts
    while True:
        try:
            now_utc = datetime.now(timezone.utc)
            now_msk = now_utc.astimezone(MSK_OFFSET)

            # If it's already past 4 AM MSK, schedule for tomorrow
            if now_msk.hour >= 4:
                target_date = now_msk + timedelta(days=1)
            else:
                target_date = now_msk

            target_date_str = target_date.strftime("%Y-%m-%d")
            persisted = await _load_persisted_schedule(target_date_str)
            if persisted is not None:
                witching_hour_start_ts, witching_hour_end_ts = persisted
                start_time_msk = datetime.fromtimestamp(witching_hour_start_ts, tz=MSK_OFFSET)
                end_time_msk = datetime.fromtimestamp(witching_hour_end_ts, tz=MSK_OFFSET)
                source = "restored"
            else:
                # Target time is between 02:00 and 03:00 MSK (so it ends by 04:00)
                random_minute = random.randint(0, 59)
                start_time_msk = target_date.replace(hour=2, minute=random_minute, second=0, microsecond=0)
                end_time_msk = start_time_msk + timedelta(hours=1)
                witching_hour_start_ts = start_time_msk.timestamp()
                witching_hour_end_ts = end_time_msk.timestamp()
                await _save_persisted_schedule(target_date_str, witching_hour_start_ts, witching_hour_end_ts)
                source = "new"

            logger.info(
                "💀 [WITCHING HOUR] Scheduled (%s) for %s: %s - %s MSK",
                source,
                target_date_str,
                start_time_msk.strftime('%H:%M'),
                end_time_msk.strftime('%H:%M'),
            )

            # Sleep until 4:05 AM MSK to schedule the next one
            next_schedule_time = target_date.replace(hour=4, minute=5, second=0, microsecond=0)
            sleep_seconds = (next_schedule_time - now_msk).total_seconds()

            await asyncio.sleep(max(10, sleep_seconds))
        except asyncio.CancelledError:
            raise
        except Exception as sched_err:
            logger.exception("[WITCHING HOUR] Scheduler error: %s", sched_err)
            await asyncio.sleep(60)

def _strip_think_tags(text: str) -> str:
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", str(text))
    cleaned = _THINK_UNCLOSED_RE.sub("", cleaned)
    return cleaned.strip()


def _format_escaped_zalgo(text: str, max_len: int) -> str:
    """Strips <think>, applies Zalgo, then html-escapes so entities are never broken by combining marks."""
    cap = max(1, int(max_len))
    plain = _strip_think_tags(text)
    if not plain:
        return ""
    zalgo_plain = apply_zalgo(plain, max_len=cap)
    escaped = html.escape(zalgo_plain, quote=False)
    while len(escaped) > cap and zalgo_plain:
        zalgo_plain = zalgo_plain[:-1]
        escaped = html.escape(zalgo_plain, quote=False)
    return escaped


def _resolve_matching_bot_for_board(bot_or_bots: object, board_id: str) -> object | None:
    """Returns a bot whose token strictly matches BOARD_CONFIG[board_id]['token'], or None."""
    try:
        from common.board_config import BOARD_CONFIG
    except Exception:
        return None
    raw_token = BOARD_CONFIG.get(board_id, {}).get("token")
    board_token = raw_token.strip() if isinstance(raw_token, str) else ""
    if not board_token:
        return None
    candidate = bot_or_bots.get(board_id) if isinstance(bot_or_bots, dict) else bot_or_bots
    if candidate is None:
        return None
    cand_token = getattr(candidate, "token", None)
    if isinstance(cand_token, str) and cand_token.strip() == board_token:
        return candidate
    return None


def _select_target_board(active_boards_map: dict[str, set[int]]) -> str:
    """Prefers boards with >= GHOST_MIN_PREFERRED_BOARD_RECIPIENTS weighted by active recipient count."""
    preferred = {
        bid: recs
        for bid, recs in active_boards_map.items()
        if len(recs) >= GHOST_MIN_PREFERRED_BOARD_RECIPIENTS
    }
    pool = preferred if preferred else active_boards_map
    boards = list(pool.keys())
    weights = [len(pool[bid]) for bid in boards]
    return random.choices(boards, weights=weights, k=1)[0]


def apply_zalgo(text: str, max_len: int = ZALGO_MAX_LEN) -> str:
    """Applies Zalgo corruption while keeping total length <= max_len (Telegram 4096 safe)."""
    if not text:
        return text

    # Zalgo combining characters
    up = ['\u030d', '\u030e', '\u0304', '\u0305', '\u033f', '\u0311', '\u0306', '\u0310', '\u0352', '\u0357', '\u0351', '\u0301', '\u0340', '\u0300', '\u0341', '\u032a']
    down = ['\u0316', '\u0317', '\u0318', '\u0319', '\u031c', '\u031d', '\u0320', '\u0324', '\u0325', '\u0326', '\u0329', '\u032a', '\u032b', '\u032c', '\u032d', '\u032e']
    mid = ['\u0315', '\u031b', '\u0340', '\u0341', '\u0358', '\u033e', '\u033f', '\u0334', '\u0335', '\u0336', '\u0337', '\u0338', '\u033a', '\u033b', '\u033c']

    effective_max = max(1, int(max_len))
    clipped = text[:effective_max]
    budget = max(0, effective_max - len(clipped))

    result = []
    for char in clipped:
        if char.isspace() or budget <= 0:
            result.append(char)
            continue

        zalgo_char = char
        for pool, hi in ((up, 2), (mid, 1), (down, 2)):
            count = random.randint(0, hi)
            if count > budget:
                count = budget
            for _ in range(count):
                zalgo_char += random.choice(pool)
            budget -= count

        result.append(zalgo_char)

    return ''.join(result)[:effective_max]

WITCHING_HOUR_CREEPY_PASTAS = [
    "ты думаешь, что сидишь в комнате один? посмотри на отражение монитора в тёмном окне. оно моргнуло на секунду позже тебя.",
    "сервер 2007 года всё ещё помнит твои старые посты. мёртвые аноны не ушли, они просто застряли в кэше и дышат тебе в затылок.",
    "щелчок реле в щитке. белый шум на частоте 432 Гц. кто-то прямо сейчас листает твой тред с выключенного телефона в морге.",
    "не закрывай вкладку. когда гаснет экран, они выходят из темных углов сычевальной. запах горелого пластика и сырой земли.",
    "почему стрелки на часах остановились на 03:33? ты уже час читаешь одно и то же сообщение. открой глаза, ты не проснулся.",
    "звук скрежета кулера в темноте — это не пыль. это ногти, скребущие жесткий диск изнутри гермоблока.",
    "мы помним тред самоликвидации 2011 года. веревка скрипела под веб-камерой. теперь его IP-адрес выдан тебе.",
    "потрогай батарею отопления. она ледяная. воздух в комнате стал густым как кисель. кто-то стоит прямо за дверью туалета.",
    "в логах сервера обнаружена сессия с твоего аккаунта, открытая ровно через 40 лет после твоей смерти.",
    "они не удаляют посты. они скармливают их существу, спящему под стойкой Hetzner. и сейчас оно голодно.",
    "слышишь тихий писк в левом ухе? это битая контрольная сумма твоего сознания. скоро сектор заблокируется.",
    "в зеркале шкафа кто-то медленно поднял руку. но твои руки на клавиатуре.",
    "на старой дискете был записан крик. мы оцифровали его и пустили фоном под каждый твой ночной пост.",
    "анонимность — это не свобода. это пустота, в которой никто не услышит, как ты перестал дышать в 03:40 ночи.",
    "тот парень из соседнего треда не просто перестал отвечать. его страница удалилась вместе с квартирой в БТИ.",
    "в вентиляции шуршат не мыши. там тянутся витые пары, сплетенные из волос тех, кто сидел в этой комнате до тебя.",
    "загляни под диван. там лежит твой старый кнопочный телефон. на экране пропущенный вызов с твоего текущего номера.",
    "синий экран смерти — это не ошибка ядра. это момент, когда матрица смыкает веки над твоим деревянным макинтошем.",
    "текст, который ты сейчас читаешь, был набран твоими пальцами, пока ты спал под действием аминазина.",
    "кто-то стучит в окно на девятом этаже. равномерно. тук. тук. тук. не поворачивай головы.",
    "память переполнена. лица родственников заменены дефолтными аватарками Сосача. ты забыл свое настоящее имя.",
    "на дне кружки с остывшим чифиром отражается лицо, которого ты никогда не видел в паспорте.",
    "почему в комнате пахнет сырой землей и ладаном? ты же не выходил на улицу три недели.",
    "архиватор распаковал файл 'твоя_жизнь.tar.gz'. архив поврежден. восстановлению не подлежит.",
    "скоро рассвет, но солнце не взойдет. на небе просто загорятся битые субпиксели мертвого ЭЛТ-монитора."
]

NY_DRUNK_MOROZ_PASTAS = [
    "слышь, сыч... *ик!* дед мороз снёс твою дверь с петель, обоссал ёлку и застрял в дымоходе сервера. где рассол, блядь?",
    "новогоднее чудо хуёвое: вместо подарка в носке лежит дохлый кулер, пробка от советского шампанского и твой слитый IP за 2007 год.",
    "куранты пробили тринадцать раз. снегурочка сбежала с админкой, а дед мороз бухой в щи шепчет в твой микрофон: наливай, сука...",
    "запах мандаринов, сгоревшего блока питания и вчерашнего перегара. дед мороз забыл мешок в твоей кладовке — не открывай, он там дышит.",
    "в 03:33 утра на балконе стоит пьяный дед с красным носом и елозит бенгальским огнём по проводу твоего роутера. с новым, блядь, годом.",
    "оливье скис ещё до боя курантов, ёлка сгорела от дешёвой гирлянды, а твой санитайзер допивают олени за гаражами. счастья, нахуй.",
    "постучи под кровать: там валяется бухой дед без одного валенка, жрёт холодец руками и обещает всем разбанить ip за чекушку.",
    "новогодняя ёлочная игрушка на твоём мониторе мигает не просто так — это счётчик проёбанных обещаний, и он уже крутится в минус.",
]


def _is_ny_drunk_moroz_time(now_ts: float | None = None) -> bool:
    """Returns True on Dec 31 / Jan 1 MSK when NY event is active (or phase == 'nye')."""
    ts = time.time() if now_ts is None else float(now_ts)
    try:
        from common.season_config import get_ny_event_phase, is_ny_event_active
        if get_ny_event_phase(ts) == "nye":
            return True
        if not is_ny_event_active(ts):
            return False
    except ImportError:
        return False
    dt_msk = datetime.fromtimestamp(ts, tz=MSK_OFFSET)
    return (dt_msk.month == 12 and dt_msk.day == 31) or (dt_msk.month == 1 and dt_msk.day == 1)


def _build_ghost_prompt_and_fallback(now_ts: float | None = None) -> tuple[str, list[str], bool]:
    """Selects prompt and fallback pastas for regular Witching Hour vs drunk Moroz NYE variant."""
    if _is_ny_drunk_moroz_time(now_ts):
        prompt = (
            "Ты — нажравшийся в сопли призрачный Дед Мороз из серверной 2007 года, ввалившийся в /b/ в новогоднюю ночь. "
            "Опираясь на реальные посты из лога, выдай один едкий, пьяный, слегка криповый и смешной комментарий с душком /b/, "
            "про оливье, салюты, перегар, проёбанный год и пустые бутылки. Ноль сои и ноль добрых пожеланий. Максимум 3 предложения."
        )
        return prompt, NY_DRUNK_MOROZ_PASTAS, True
    prompt = (
        "Ты — древний проклятый цифровой дух, обитающий на серверах имиджборды с 2007 года. Сейчас Час Ведьм и время аналогового хоррора. "
        "Опираясь на недавние реальные посты пользователей из лога, выдай один абсолютно криповый, проклятый, пугающий "
        "и шизофренический комментарий. Используй мрачные метафоры про темноту, помехи ЭЛТ-мониторов, радиостанции-глушилки, гниение и пустоту. "
        "Привязывайся к конкретным реальным фразам и именам анонов из лога. Максимум 3 предложения."
    )
    return prompt, WITCHING_HOUR_CREEPY_PASTAS, False


async def _reserve_ghost_post_num(
    board_id: str,
    content: dict,
    ghost_ts: float,
    *,
    _main=None,
) -> tuple[int | None, str]:
    """
    Reserves a real non-colliding post_num via common.database.create_post (BEGIN IMMEDIATE).
    In unit tests where neither create_post nor get_pool is patched, bumps _main.state['post_counter']
    monotonically (+1, never random.randint) without touching the live database.
    """
    in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    try:
        from common import database as _db_mod
        from common import db_pool as _db_pool

        create_post_fn = getattr(_db_mod, "create_post", None)
        get_pool_fn = getattr(_db_pool, "get_pool", None)
        is_real_create = getattr(create_post_fn, "__module__", "") == "common.database"
        is_real_pool = getattr(get_pool_fn, "__module__", "") == "common.db_pool"

        if in_test_env and is_real_create and is_real_pool:
            state = getattr(_main, "state", None) if _main is not None else None
            if not isinstance(state, dict):
                return None, "missing_test_state"
            next_num = int(state.get("post_counter", 0)) + 1
            state["post_counter"] = next_num
            return next_num, "test_monotonic"

        if not callable(create_post_fn):
            return None, "missing_create_post"

        pnum = await create_post_fn(
            author_id=0,
            board_id=board_id,
            content=dict(content),
            timestamp=ghost_ts,
            stream="ru",
        )
        if not pnum or int(pnum) <= 0:
            return None, "create_post_returned_none"
        return int(pnum), "db"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


async def _sync_ghost_post_state(
    board_id: str,
    post_num: int,
    content: dict,
    ghost_ts: float,
    *,
    _main=None,
) -> None:
    """Syncs post_counter, post_to_messages, and messages_storage after reserving a real post_num."""
    try:
        from shared_state import (
            messages_storage,
            post_to_messages,
            state as shared_state_dict,
            storage_lock,
        )
        async with storage_lock:
            shared_state_dict["post_counter"] = max(int(shared_state_dict.get("post_counter", 0)), post_num)
            post_to_messages.setdefault(post_num, {})
            messages_storage.setdefault(
                post_num,
                {
                    "board_id": board_id,
                    "author_id": 0,
                    "content": content,
                    "timestamp": ghost_ts,
                },
            )
    except Exception as sync_err:
        logger.debug("[WITCHING HOUR] shared_state sync skipped for post #%s: %s", post_num, sync_err)

    main_state = getattr(_main, "state", None) if _main is not None else None
    if isinstance(main_state, dict):
        main_state["post_counter"] = max(int(main_state.get("post_counter", 0)), post_num)


async def _run_ghost_tick(bot_instance, _main=None) -> bool:
    """Runs a single guarded witching-hour ghost post check. Returns True if a post was broadcast."""
    global _last_any_ghost_ts
    now_ts = time.time()
    active = is_witching_hour_active()
    in_window = _is_within_witching_msk_window(now_ts)
    cooldown_rem = (
        max(0.0, GHOST_GLOBAL_COOLDOWN_SEC - (now_ts - _last_any_ghost_ts))
        if (_last_any_ghost_ts > 0.0 and now_ts >= _last_any_ghost_ts)
        else 0.0
    )

    if not active or not in_window:
        if active or in_window:
            logger.info(
                "[WITCHING HOUR] tick skipped active=%s window=%s cooldown=%.0fs roll=n/a active_boards=0 recipients_count=0 post_num=none error=window_guard",
                active,
                in_window,
                cooldown_rem,
            )
        else:
            logger.debug(
                "[WITCHING HOUR] tick skipped active=%s window=%s",
                active,
                in_window,
            )
        return False

    if cooldown_rem > 0.0:
        logger.info(
            "[WITCHING HOUR] tick skipped active=%s window=%s cooldown=%.0fs roll=n/a active_boards=0 recipients_count=0 post_num=none error=global_cooldown",
            active,
            in_window,
            cooldown_rem,
        )
        return False

    roll = random.random()
    if roll >= 0.1:  # ~6 attempts per hour max, further capped by cooldowns
        logger.info(
            "[WITCHING HOUR] tick skipped active=%s window=%s cooldown=0s roll=%.3f active_boards=n/a recipients_count=0 post_num=none error=roll_miss",
            active,
            in_window,
            roll,
        )
        return False

    if _main is None:
        import __main__ as _main

    board_data = getattr(_main, 'board_data', None)
    if not isinstance(board_data, dict) or not board_data:
        logger.info(
            "[WITCHING HOUR] tick skipped active=%s window=%s cooldown=0s roll=%.3f active_boards=0 recipients_count=0 post_num=none error=empty_board_data",
            active,
            in_window,
            roll,
        )
        return False

    format_header_fn = getattr(_main, 'format_header', None)
    send_fn = getattr(_main, 'send_message_to_users', None)
    broadcast_cls = getattr(_main, 'BroadcastConfig', None)
    if not callable(format_header_fn) or not callable(send_fn) or broadcast_cls is None:
        logger.warning(
            "[WITCHING HOUR] tick skipped active=%s window=%s cooldown=0s roll=%.3f active_boards=0 recipients_count=0 post_num=none error=missing_main_hooks",
            active,
            in_window,
            roll,
        )
        return False

    active_boards_map: dict[str, set[int]] = {}
    board_bots_map: dict[str, object] = {}
    for bid, binfo in board_data.items():
        if _last_ghost_post_ts.get(bid, 0.0) > 0.0 and 0.0 <= (now_ts - _last_ghost_post_ts[bid]) < GHOST_BOARD_COOLDOWN_SEC:
            continue
        matched_bot = _resolve_matching_bot_for_board(bot_instance, bid)
        if matched_bot is None:
            continue
        board_recipients = _extract_board_recipients(binfo)
        if board_recipients:
            active_boards_map[bid] = board_recipients
            board_bots_map[bid] = matched_bot

    active_boards = list(active_boards_map.keys())
    if not active_boards:
        logger.info(
            "[WITCHING HOUR] tick skipped active=%s window=%s cooldown=0s roll=%.3f active_boards=0 recipients_count=0 post_num=none error=no_eligible_boards",
            active,
            in_window,
            roll,
        )
        return False

    target_board = _select_target_board(active_boards_map)
    recipients = active_boards_map[target_board]
    if not recipients:
        logger.info(
            "[WITCHING HOUR] tick skipped active=%s window=%s cooldown=0s roll=%.3f active_boards=%d recipients_count=0 post_num=none error=empty_recipients",
            active,
            in_window,
            roll,
            len(active_boards),
        )
        return False

    prompt, fallback_pool, is_drunk_moroz = _build_ghost_prompt_and_fallback(now_ts)

    # Get recent context from the board to make the ghost sound relevant
    ghost_text = None
    llm_error = "none"
    try:
        from summarize import summarize_text_with_hf
        chunk_fn = getattr(_main, 'get_board_chunk', None)
        chunk = await chunk_fn(target_board, hours=1, lang='ru') if callable(chunk_fn) else ""
        ghost_text = await summarize_text_with_hf(prompt, chunk)
    except asyncio.CancelledError:
        raise
    except Exception as llm_err:
        llm_error = f"{type(llm_err).__name__}: {llm_err}"
        logger.warning("[WITCHING HOUR] LLM generation failed on %s: %s", target_board, llm_error)
        ghost_text = None

    used_fallback = False
    if not ghost_text or "Нейронка" in ghost_text or not _strip_think_tags(ghost_text):
        ghost_text = random.choice(fallback_pool)
        used_fallback = True

    moroz_prefix = "🎅 <b>[ПЬЯНЫЙ ДЕД МОРОЗ ИЗ СЕРВЕРНОЙ]:</b>\n" if is_drunk_moroz else ""
    zalgo_cap = max(1, ZALGO_MAX_LEN - len(moroz_prefix))
    ghost_text = f"{moroz_prefix}{_format_escaped_zalgo(ghost_text, max_len=zalgo_cap)}"

    # Reserve a real non-colliding post_num (never base_floor + random.randint)
    ghost_id = random.randint(666000, 666999)  # Spooky anonymous ID (never exposes TG user)
    content = {
        'type': 'text',
        'text': ghost_text,
        'is_shadow': 0,
        'is_system_message': True,
        'is_ai': True,
        'ghost_id': ghost_id,
        'ghost_ts': int(now_ts),
    }

    ghost_post_num, reserve_src = await _reserve_ghost_post_num(
        target_board, content, now_ts, _main=_main
    )
    if ghost_post_num is None:
        logger.error(
            "[WITCHING HOUR] tick aborted active=%s window=%s cooldown=0s roll=%.3f active_boards=%d recipients_count=%d post_num=none board=%s error=reserve_post_num:%s",
            active,
            in_window,
            roll,
            len(active_boards),
            len(recipients),
            target_board,
            reserve_src,
        )
        return False

    header_text = await format_header_fn(
        target_board, ghost_post_num, ghost_id, stream='ru', is_system=True
    )
    content['post_num'] = ghost_post_num
    content['header'] = header_text

    if reserve_src == "db":
        await _sync_ghost_post_state(target_board, ghost_post_num, content, now_ts, _main=_main)

    chosen_bot = board_bots_map[target_board]
    try:
        await send_fn(broadcast_cls(
            bot_instance=chosen_bot,
            board_id=target_board,
            recipients=recipients,
            content=content,
            reply_info=None
        ))
    except asyncio.CancelledError:
        raise
    except Exception as send_err:
        logger.exception(
            "[WITCHING HOUR] tick failed active=%s window=%s cooldown=0s roll=%.3f active_boards=%d recipients_count=%d post_num=%s board=%s error=%s",
            active,
            in_window,
            roll,
            len(active_boards),
            len(recipients),
            ghost_post_num,
            target_board,
            send_err,
        )
        return False

    _last_ghost_post_ts[target_board] = now_ts
    _last_any_ghost_ts = now_ts
    logger.info(
        "💀 [WITCHING HOUR] Ghost broadcast sent active=%s window=%s cooldown=0s roll=%.3f active_boards=%d recipients_count=%d board=%s ghost_id=%s post_num=%s src=%s fallback=%s moroz=%s text_len=%d error=%s",
        active,
        in_window,
        roll,
        len(active_boards),
        len(recipients),
        target_board,
        ghost_id,
        ghost_post_num,
        reserve_src,
        used_fallback,
        is_drunk_moroz,
        len(ghost_text),
        llm_error,
    )
    return True


async def witching_hour_ghost_worker(bot_instance):
    """
    Wakes up during the witching hour and occasionally posts terrifying AI-generated messages
    in active boards (switching to a drunk Moroz ghost variant on Dec 31 / Jan 1).
    Accepts either a single Bot instance or a dict[str, Bot] keyed by board_id.
    """
    while True:
        try:
            await asyncio.sleep(60)  # Check every minute
            await _run_ghost_tick(bot_instance)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("[WITCHING HOUR] Ghost Error: %s", e)
