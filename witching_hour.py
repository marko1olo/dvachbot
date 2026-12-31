import asyncio
import logging
import random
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

async def witching_hour_scheduler():
    """
    Background worker that runs daily and schedules the next Witching Hour.
    The Witching Hour occurs randomly between 02:00 and 04:00 MSK and lasts for 60 minutes.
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

            # Target time is between 02:00 and 03:00 MSK (so it ends by 04:00)
            random_minute = random.randint(0, 59)
            start_time_msk = target_date.replace(hour=2, minute=random_minute, second=0, microsecond=0)
            end_time_msk = start_time_msk + timedelta(hours=1)

            witching_hour_start_ts = start_time_msk.timestamp()
            witching_hour_end_ts = end_time_msk.timestamp()

            print(f"💀 [WITCHING HOUR] Scheduled for tonight: {start_time_msk.strftime('%H:%M')} - {end_time_msk.strftime('%H:%M')} MSK")

            # Sleep until 4:05 AM MSK to schedule the next one
            next_schedule_time = target_date.replace(hour=4, minute=5, second=0, microsecond=0)
            sleep_seconds = (next_schedule_time - now_msk).total_seconds()

            await asyncio.sleep(max(10, sleep_seconds))
        except asyncio.CancelledError:
            raise
        except Exception as sched_err:
            logger.exception("[WITCHING HOUR] Scheduler error: %s", sched_err)
            await asyncio.sleep(60)

def apply_zalgo(text: str) -> str:
    """Applies Zalgo corruption to the given text."""
    if not text:
        return text

    # Zalgo combining characters
    up = ['\u030d', '\u030e', '\u0304', '\u0305', '\u033f', '\u0311', '\u0306', '\u0310', '\u0352', '\u0357', '\u0351', '\u0301', '\u0340', '\u0300', '\u0341', '\u032a']
    down = ['\u0316', '\u0317', '\u0318', '\u0319', '\u031c', '\u031d', '\u0320', '\u0324', '\u0325', '\u0326', '\u0329', '\u032a', '\u032b', '\u032c', '\u032d', '\u032e']
    mid = ['\u0315', '\u031b', '\u0340', '\u0341', '\u0358', '\u033e', '\u033f', '\u0334', '\u0335', '\u0336', '\u0337', '\u0338', '\u033a', '\u033b', '\u033c']

    result = []
    for char in text:
        if char.isspace():
            result.append(char)
            continue

        zalgo_char = char
        # Add up
        for _ in range(random.randint(0, 2)):
            zalgo_char += random.choice(up)
        # Add mid
        for _ in range(random.randint(0, 1)):
            zalgo_char += random.choice(mid)
        # Add down
        for _ in range(random.randint(0, 2)):
            zalgo_char += random.choice(down)

        result.append(zalgo_char)

    return ''.join(result)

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


async def _run_ghost_tick(bot_instance, _main=None) -> bool:
    """Runs a single guarded witching-hour ghost post check. Returns True if a post was broadcast."""
    global _last_any_ghost_ts
    now_ts = time.time()
    if not is_witching_hour_active() or not _is_within_witching_msk_window(now_ts):
        return False
    if _last_any_ghost_ts > 0.0 and 0.0 <= (now_ts - _last_any_ghost_ts) < GHOST_GLOBAL_COOLDOWN_SEC:
        return False
    if random.random() >= 0.1:  # ~6 attempts per hour max, further capped by cooldowns
        return False

    if _main is None:
        import __main__ as _main

    board_data = getattr(_main, 'board_data', None)
    if not isinstance(board_data, dict) or not board_data:
        return False
    format_header_fn = getattr(_main, 'format_header', None)
    send_fn = getattr(_main, 'send_message_to_users', None)
    broadcast_cls = getattr(_main, 'BroadcastConfig', None)
    if not callable(format_header_fn) or not callable(send_fn) or broadcast_cls is None:
        logger.warning("[WITCHING HOUR] Missing required __main__ hooks; skipping ghost tick.")
        return False

    active_boards = [
        bid for bid, binfo in board_data.items()
        if isinstance(binfo, dict)
        and binfo.get('recipients')
        and (
            _last_ghost_post_ts.get(bid, 0.0) <= 0.0
            or (now_ts - _last_ghost_post_ts[bid]) >= GHOST_BOARD_COOLDOWN_SEC
        )
    ]
    if not active_boards:
        return False

    target_board = random.choice(active_boards)
    binfo = board_data.get(target_board)
    raw_recipients = binfo.get('recipients') if isinstance(binfo, dict) else None
    recipients = set(raw_recipients) if raw_recipients else set()
    if not recipients:
        return False

    prompt, fallback_pool, is_drunk_moroz = _build_ghost_prompt_and_fallback(now_ts)

    # Get recent context from the board to make the ghost sound relevant
    ghost_text = None
    try:
        from summarize import summarize_text_with_hf
        chunk_fn = getattr(_main, 'get_board_chunk', None)
        chunk = await chunk_fn(target_board, hours=1, lang='ru') if callable(chunk_fn) else ""
        ghost_text = await summarize_text_with_hf(prompt, chunk)
    except asyncio.CancelledError:
        raise
    except Exception as llm_err:
        logger.warning("[WITCHING HOUR] LLM generation failed on %s: %s", target_board, llm_err)
        ghost_text = None

    if not ghost_text or "Нейронка" in ghost_text:
        ghost_text = random.choice(fallback_pool)

    # Apply light zalgo to the ghost
    ghost_text = apply_zalgo(ghost_text)
    if is_drunk_moroz:
        ghost_text = f"🎅 <b>[ПЬЯНЫЙ ДЕД МОРОЗ ИЗ СЕРВЕРНОЙ]:</b>\n{ghost_text}"

    # Prepare fake post
    ghost_id = random.randint(666000, 666999)  # Spooky ID
    state = getattr(_main, 'state', None)
    base_floor = int(state.get('post_counter', 0)) if isinstance(state, dict) else 0
    ghost_post_num = base_floor + random.randint(1, 3)

    header_text = await format_header_fn(
        target_board, ghost_post_num, ghost_id, stream='ru', is_system=True
    )

    content = {
        'type': 'text',
        'text': ghost_text,
        'post_num': ghost_post_num,
        'header': header_text,
        'is_shadow': 0,
        'is_system_message': True,
        'is_ai': True,
    }

    await send_fn(broadcast_cls(
        bot_instance=bot_instance,
        board_id=target_board,
        recipients=recipients,
        content=content,
        reply_info=None
    ))
    _last_ghost_post_ts[target_board] = now_ts
    _last_any_ghost_ts = now_ts
    print(f"💀 [WITCHING HOUR] Призрак {ghost_id} высрал пасту на {target_board}")
    return True


async def witching_hour_ghost_worker(bot_instance):
    """
    Wakes up during the witching hour and occasionally posts terrifying AI-generated messages
    in active boards (switching to a drunk Moroz ghost variant on Dec 31 / Jan 1).
    """
    while True:
        try:
            await asyncio.sleep(60)  # Check every minute
            await _run_ghost_tick(bot_instance)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("[WITCHING HOUR] Ghost Error: %s", e)
