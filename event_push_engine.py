# -*- coding: utf-8 -*-
"""
event_push_engine.py — Система пуш-уведомлений об игровых событиях ТГАЧ.

Рассылает ЛС-уведомления активным пользователям доски при старте:
  - открытой дуэли (/duel)
  - открытой русской рулетки (/rr)
  - рейда на олигарха (/raid_oligarch)
  - события черного рынка (market_event_generator)

Каждый пуш содержит:
  - Форматированное сообщение HTML о событии
  - InlineKeyboardButton с deeplink → переход в чат бота

Анти-спам:
  - Кулдаун 5 минут per-user per-event-type (in-memory)
  - Не более 300 уведомлений за одно событие (защита от DM-флуда)
  - Задержка 50ms между отправками (Telegram rate limit)
"""

from __future__ import annotations

import asyncio
import html
import inspect
import logging
import time
from typing import Any, Optional
from urllib.parse import quote

logger = logging.getLogger("runtime")

# ──────────────────────────────────────────────────────────────────────────────
# Кулдауны: {(user_id, event_type): timestamp_last_push}
# Инстанс-дедуп: {(user_id, event_type, event_id): timestamp_last_push}
# Живут в памяти процесса — достаточно для защиты от спама в рамках сессии.
# ──────────────────────────────────────────────────────────────────────────────
_user_event_cooldowns: dict[tuple[int, str], float] = {}
_user_event_instance_ts: dict[tuple[int, str, str], float] = {}
_COOLDOWN_SEC = 300        # 5 минут между пушами одного типа на одного юзера
_EVENT_TYPE_COOLDOWNS: dict[str, float] = {
    "votemute_open": 300.0,  # 5 минут между пушами вотумов (защита от DM-флуда и шторма API)
}
_INSTANCE_DEDUP_SEC = 1800.0  # 30 минут дедуп по одному event_id
_MAX_RECIPIENTS = 300      # макс. ЛС за одно событие
_VOTEMUTE_MAX_RECIPIENTS = 60          # макс. ЛС за один вотум
_VOTEMUTE_ACTIVE_WINDOW_SEC = 24 * 3600.0  # только авторы за последние 24ч
_SEND_DELAY_SEC = 0.05     # 50 ms между отправками
_MAX_RETRY_AFTER_SEC = 5.0
_ACTIVE_WINDOW_SEC = 7 * 86400.0
_ELIGIBLE_MIN_POSTS = 5
_SMALL_BOARD_ELIGIBLE_THRESHOLD = 10
_COOLDOWN_CACHE_PRUNE_SIZE = 10_000


def _get_effective_cooldown(event_type: str, cooldown_sec: Optional[float] = None) -> float:
    if cooldown_sec is not None:
        return max(0.0, float(cooldown_sec))
    return float(_EVENT_TYPE_COOLDOWNS.get(event_type, _COOLDOWN_SEC))


def _prune_cooldown_caches(now: float) -> None:
    if len(_user_event_cooldowns) > _COOLDOWN_CACHE_PRUNE_SIZE:
        cutoff = now - max(_COOLDOWN_SEC, _INSTANCE_DEDUP_SEC)
        stale_keys = [k for k, ts in _user_event_cooldowns.items() if ts <= cutoff]
        for k in stale_keys:
            _user_event_cooldowns.pop(k, None)
    if len(_user_event_instance_ts) > _COOLDOWN_CACHE_PRUNE_SIZE:
        cutoff = now - _INSTANCE_DEDUP_SEC
        stale_inst = [k for k, ts in _user_event_instance_ts.items() if ts <= cutoff]
        for k in stale_inst:
            _user_event_instance_ts.pop(k, None)


def _record_push(user_id: int, event_type: str, event_id: Optional[str] = None) -> None:
    """Фиксирует факт попытки отправки пуша после прохождения среза _MAX_RECIPIENTS."""
    now = time.monotonic()
    _user_event_cooldowns[(user_id, event_type)] = now
    if event_id:
        _user_event_instance_ts[(user_id, event_type, str(event_id))] = now
    _prune_cooldown_caches(now)


def _can_push(
    user_id: int,
    event_type: str,
    *,
    record: bool = True,
    event_id: Optional[str] = None,
    cooldown_sec: Optional[float] = None,
) -> bool:
    """Проверяет, прошёл ли кулдаун/дедуп для юзера и ивента.

    При record=False не мутирует словари кулдаунов (безопасно вызывать ДО среза [:_MAX_RECIPIENTS]).
    """
    now = time.monotonic()
    if event_id:
        inst_key = (user_id, event_type, str(event_id))
        inst_last = _user_event_instance_ts.get(inst_key)
        if inst_last is not None and (now - inst_last) < _INSTANCE_DEDUP_SEC:
            return False

    key = (user_id, event_type)
    eff_cd = _get_effective_cooldown(event_type, cooldown_sec=cooldown_sec)
    last = _user_event_cooldowns.get(key)
    allowed = last is None or (now - last) >= eff_cd
    if allowed and record:
        _user_event_cooldowns[key] = now
        if event_id:
            _user_event_instance_ts[(user_id, event_type, str(event_id))] = now
        _prune_cooldown_caches(now)
    return allowed


def _plural_votes(n: int) -> str:
    """Возвращает правильное склонение слова 'голос' для числа n."""
    n_abs = abs(int(n))
    mod100 = n_abs % 100
    mod10 = n_abs % 10
    if 11 <= mod100 <= 14:
        return "голосов"
    if mod10 == 1:
        return "голос"
    if 2 <= mod10 <= 4:
        return "голоса"
    return "голосов"


def _build_deeplink(
    bot_username: str,
    event_type: str,
    start_payload: Optional[str] = None,
) -> str:
    """Строит deeplink для кнопки перехода в бот (поддерживает ?start=<payload>)."""
    clean = (bot_username or "dvach_chatbot").lstrip("@") or "dvach_chatbot"
    base = f"https://t.me/{clean}"
    if start_payload:
        safe_payload = quote(str(start_payload).strip(), safe="-_")
        if safe_payload:
            return f"{base}?start={safe_payload}"
    return base


async def _prioritize_active_recipients(
    candidates: list[int],
    board_id: str,
    db: Any = None,
    include_global_fallback: bool = True,
) -> list[int]:
    """Сортирует получателей: сначала активные/eligible (>=5 постов/7д) по доске,
    при малой доске (<10 eligible) — глобальные eligible (>=5 постов/7д), затем
    остальные недавние авторы (1..4 поста/7д) и только в конце — остальные юзеры.
    Пользователи со статусом blocked/banned на доске исключаются.
    При недоступности БД аккуратно возвращает дедуплицированный исходный порядок.
    """
    deduped: list[int] = []
    seen_input: set[int] = set()
    for uid in candidates:
        if uid and uid > 0 and uid not in seen_input:
            seen_input.add(uid)
            deduped.append(uid)

    if not deduped:
        return []

    if db is None:
        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception as e:
            logger.debug(f"[event_push] БД недоступна при сортировке получателей /{board_id}/: {e}")
            return deduped

    blocked_ids: set[int] = set()
    try:
        async with db.execute(
            "SELECT user_id FROM Users WHERE board_id = ? AND status IN ('blocked', 'banned')",
            (board_id,),
        ) as cur:
            for row in await cur.fetchall():
                if row and row[0] is not None:
                    blocked_ids.add(int(row[0]))
    except Exception as e:
        logger.debug(f"[event_push] Не удалось проверить blocked-юзеров /{board_id}/: {e}")

    filtered = [uid for uid in deduped if uid not in blocked_ids]
    if not filtered:
        return []
    try:
        from common.database import get_isolated_user_ids
        isolated_ids = await get_isolated_user_ids(filtered, db=db)
        if isolated_ids:
            filtered = [uid for uid in filtered if uid not in isolated_ids]
    except Exception as e:
        logger.debug(f"[event_push] Не удалось проверить isolated-юзеров /{board_id}/: {e}")
    if not filtered:
        return []
    allowed_set = set(filtered)

    cutoff_ts = time.time() - _ACTIVE_WINDOW_SEC
    local_eligible: list[int] = []
    local_recent: list[int] = []
    local_eligible_total = 0

    try:
        async with db.execute(
            """SELECT author_id, COUNT(*) AS cnt, MAX(timestamp) AS last_ts
               FROM Posts
               WHERE board_id = ?
                 AND timestamp >= ?
                 AND IFNULL(is_shadow, 0) = 0
                 AND author_id > 0
               GROUP BY author_id
               ORDER BY cnt DESC, last_ts DESC""",
            (board_id, cutoff_ts),
        ) as cur:
            for row in await cur.fetchall():
                if not row or row[0] is None:
                    continue
                aid = int(row[0])
                cnt = int(row[1] or 0)
                if cnt >= _ELIGIBLE_MIN_POSTS:
                    local_eligible_total += 1
                    if aid in allowed_set:
                        local_eligible.append(aid)
                elif aid in allowed_set:
                    local_recent.append(aid)
    except Exception as e:
        logger.debug(f"[event_push] Не удалось ранжировать авторов /{board_id}/: {e}")
        return filtered

    global_eligible: list[int] = []
    global_recent: list[int] = []
    if include_global_fallback and local_eligible_total < _SMALL_BOARD_ELIGIBLE_THRESHOLD:
        try:
            async with db.execute(
                """SELECT author_id, COUNT(*) AS cnt, MAX(timestamp) AS last_ts
                   FROM Posts
                   WHERE timestamp >= ?
                     AND IFNULL(is_shadow, 0) = 0
                     AND author_id > 0
                   GROUP BY author_id
                   ORDER BY cnt DESC, last_ts DESC""",
                (cutoff_ts,),
            ) as cur:
                for row in await cur.fetchall():
                    if not row or row[0] is None:
                        continue
                    aid = int(row[0])
                    if aid not in allowed_set:
                        continue
                    cnt = int(row[1] or 0)
                    if cnt >= _ELIGIBLE_MIN_POSTS:
                        global_eligible.append(aid)
                    else:
                        global_recent.append(aid)
        except Exception as e:
            logger.debug(f"[event_push] Не удалось выполнить глобальное ранжирование авторов: {e}")

    ordered: list[int] = []
    placed: set[int] = set()
    for bucket in (local_eligible, global_eligible, local_recent, global_recent, filtered):
        for uid in bucket:
            if uid not in placed:
                placed.add(uid)
                ordered.append(uid)
    return ordered


async def _filter_recent_board_posters(
    candidates: list[int],
    board_id: str,
    window_sec: float = _VOTEMUTE_ACTIVE_WINDOW_SEC,
    db: Any = None,
) -> list[int]:
    """Возвращает только незабаненных кандидатов, реально постивших на доске за window_sec."""
    deduped: list[int] = []
    seen_input: set[int] = set()
    for uid in candidates:
        if uid and uid > 0 and uid not in seen_input:
            seen_input.add(uid)
            deduped.append(uid)

    if not deduped:
        return []

    if db is None:
        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception as e:
            logger.warning(f"[event_push] БД недоступна при фильтрации активных авторов /{board_id}/: {e}")
            return []

    blocked_ids: set[int] = set()
    try:
        async with db.execute(
            "SELECT user_id FROM Users WHERE board_id = ? AND status IN ('blocked', 'banned')",
            (board_id,),
        ) as cur:
            for row in await cur.fetchall():
                if row and row[0] is not None:
                    blocked_ids.add(int(row[0]))
    except Exception as e:
        logger.debug(f"[event_push] Не удалось проверить blocked-юзеров /{board_id}/: {e}")

    allowed_set = {uid for uid in deduped if uid not in blocked_ids}
    if not allowed_set:
        return []
    try:
        from common.database import get_isolated_user_ids
        isolated_ids = await get_isolated_user_ids(list(allowed_set), db=db)
        if isolated_ids:
            allowed_set -= isolated_ids
    except Exception as e:
        logger.debug(f"[event_push] Не удалось проверить isolated-юзеров /{board_id}/: {e}")
    if not allowed_set:
        return []

    cutoff_ts = time.time() - window_sec
    ordered: list[int] = []
    try:
        async with db.execute(
            """SELECT author_id, COUNT(*) AS cnt, MAX(timestamp) AS last_ts
               FROM Posts
               WHERE board_id = ?
                 AND timestamp >= ?
                 AND IFNULL(is_shadow, 0) = 0
                 AND author_id > 0
               GROUP BY author_id
               ORDER BY last_ts DESC, cnt DESC""",
            (board_id, cutoff_ts),
        ) as cur:
            for row in await cur.fetchall():
                if not row or row[0] is None:
                    continue
                aid = int(row[0])
                if aid in allowed_set:
                    ordered.append(aid)
    except Exception as e:
        logger.warning(f"[event_push] Не удалось отфильтровать авторов за 24ч /{board_id}/: {e}")
        return []

    return ordered


def _build_push_message(event_type: str, headline: str, body_lines: list[str]) -> str:
    """Собирает HTML-текст пуш-уведомления."""
    lines = [f"<b>{headline}</b>", ""]
    lines.extend(body_lines)
    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────────────────────
# Главная точка входа
# ──────────────────────────────────────────────────────────────────────────────

async def push_event_to_board(
    bot: Any,
    board_id: str,
    event_type: str,
    headline: str,
    body_lines: list[str],
    exclude_uid: Optional[int] = None,
    user_ids: Optional[list[int]] = None,
    reply_markup: Any = None,
    on_sent: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
    cooldown_sec: Optional[float] = None,
    _prioritized: bool = False,
) -> int:
    """
    Рассылает пуш-уведомление активным юзерам доски в ЛС.

    Args:
        bot:           Telegram Bot-инстанс (aiogram Bot).
        board_id:      ID доски ('b', 'a', 'sex', ...).
        event_type:    Тип ивента — 'duel_open', 'rr_open', 'raid_oligarch', 'market_event', 'votemute_open'.
        headline:      Заголовок пуша (будет обёрнут в <b>).
        body_lines:    Строки тела сообщения (HTML-разметка допустима).
        exclude_uid:   user_id который инициировал ивент (не шлём ему пуш).
        user_ids:      Явный список user_id для рассылки (иначе берём из board_data).
        reply_markup:  Кастомная InlineKeyboardMarkup (иначе кнопка deeplink).
        on_sent:       Callback (uid, message_id) для трекинга отправленных копий.
        start_payload: Опциональный ?start=<payload> для deeplink.
        event_id:      Уникальный ID инстанса события для дедупа.
        cooldown_sec:  Переопределение кулдауна (по умолчанию _EVENT_TYPE_COOLDOWNS / _COOLDOWN_SEC).

    Returns:
        Количество успешно отправленных уведомлений.
    """
    from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from common.board_config import BOARD_CONFIG

    # Получаем username бота для этой доски
    board_cfg = BOARD_CONFIG.get(board_id, {})
    bot_username = board_cfg.get("username", "@dvach_chatbot")
    deeplink_url = _build_deeplink(bot_username, event_type, start_payload=start_payload)

    # Формируем кнопку перехода в бот
    button_labels = {
        "duel_open":     "⚔️ Принять дуэль!",
        "rr_open":       "🔫 Сыграть в рулетку!",
        "dice_open":     "🎲 Принять кости!",
        "ttt_open":      "⭕❌ Крестики-нолики!",
        "raid_oligarch": "🚩 Участвовать в рейде!",
        "market_event":  "🛒 В чёрный рынок (/shop)",
        "wealth_tax":    "🏛 Посмотреть итоги",
        "votemute_open": "⚖️ Участвовать в голосовании",
        "whale_drop":    "🐋 Сейфы Олигарха",
        "raid_success":  "☭ К рейдам ОБЭП",
    }
    btn_text = button_labels.get(event_type, "🎮 Перейти в бот")

    if reply_markup is not None:
        kb = reply_markup
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=btn_text, url=deeplink_url)]
        ])

    push_text = _build_push_message(event_type, headline, body_lines)

    # Получаем список получателей
    if user_ids is None:
        try:
            from shared_state import board_data
            b_data = board_data.get(board_id, {})
            active = set(b_data.get("users", {}).get("active", set()))
            banned = set(b_data.get("users", {}).get("banned", set()))
            candidates = list(active - banned)
        except Exception as e:
            logger.warning(f"[event_push] Не удалось получить юзеров доски {board_id}: {e}")
            candidates = []
    else:
        candidates = list(user_ids)

    if exclude_uid:
        candidates = [uid for uid in candidates if uid != exclude_uid]

    total_candidates = len(candidates)
    eff_max_recipients = _VOTEMUTE_MAX_RECIPIENTS if event_type == "votemute_open" else _MAX_RECIPIENTS
    if event_type == "votemute_open" and candidates:
        candidates = await _filter_recent_board_posters(
            candidates, board_id, window_sec=_VOTEMUTE_ACTIVE_WINDOW_SEC
        )
    elif not _prioritized and candidates:
        candidates = await _prioritize_active_recipients(candidates, board_id)

    # Фильтруем по кулдауну БЕЗ мутации до среза [:eff_max_recipients]
    after_cd = [
        uid for uid in candidates
        if _can_push(uid, event_type, record=False, event_id=event_id, cooldown_sec=cooldown_sec)
    ]
    skipped_cd = max(0, len(candidates) - len(after_cd))

    # Ограничиваем количество получателей ПОСЛЕ приоритезации и фильтрации
    eligible = after_cd[:eff_max_recipients]

    if not eligible:
        logger.warning(
            "[event_push] Ивент '%s' (id=%s) на доске '/%s/': 0 получателей "
            "(кандидатов=%d, после_prioritize=%d, пропущено_кд=%d).",
            event_type, event_id or "-", board_id, total_candidates, len(candidates), skipped_cd,
        )
        return 0

    sent_count = 0
    retry_after_hits = 0
    for uid in eligible:
        sent_msg = None
        should_record = False
        for attempt in (0, 1):
            try:
                sent_msg = await bot.send_message(
                    chat_id=uid,
                    text=push_text,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                sent_count += 1
                should_record = True
                break
            except TelegramRetryAfter as e:
                retry_after_hits += 1
                if attempt == 0:
                    wait_sec = min(max(float(getattr(e, "retry_after", 1.0)), 0.1) + 0.5, _MAX_RETRY_AFTER_SEC)
                    logger.warning(
                        "[event_push] TelegramRetryAfter %.1fs на user=%s (ивент '%s', id=%s), повтор через %.1fs.",
                        float(getattr(e, "retry_after", 0.0)), uid, event_type, event_id or "-", wait_sec,
                    )
                    await asyncio.sleep(wait_sec)
                    continue
                logger.warning(
                    "[event_push] Повторный TelegramRetryAfter на user=%s (ивент '%s', id=%s), пропуск.",
                    uid, event_type, event_id or "-",
                )
                break
            except (TelegramForbiddenError, TelegramBadRequest):
                # Юзер заблокировал бота или чат не найден — помечаем попытку и идём дальше
                should_record = True
                break
            except Exception as e:
                logger.debug(f"[event_push] Не удалось отправить пуш user {uid}: {e}")
                break

        if should_record:
            _record_push(uid, event_type, event_id=event_id)

        if sent_msg and on_sent and getattr(sent_msg, "message_id", None) is not None:
            try:
                if inspect.iscoroutinefunction(on_sent):
                    await on_sent(uid, sent_msg.message_id)
                else:
                    res_cb = on_sent(uid, sent_msg.message_id)
                    if inspect.isawaitable(res_cb):
                        await res_cb
            except Exception as cb_err:
                logger.debug(f"[event_push] on_sent callback error for {uid}: {cb_err}")
        await asyncio.sleep(_SEND_DELAY_SEC)

    if sent_count == 0:
        logger.warning(
            "[event_push] Ивент '%s' (id=%s) на доске '/%s/': отправлено 0/%d "
            "(кандидатов=%d, пропущено_кд=%d, retry_after=%d).",
            event_type, event_id or "-", board_id, len(eligible), total_candidates, skipped_cd, retry_after_hits,
        )
    else:
        logger.info(
            "[event_push] Ивент '%s' (id=%s) на доске '/%s/': отправлено %d/%d "
            "(кандидатов=%d, пропущено_кд=%d, retry_after=%d).",
            event_type, event_id or "-", board_id, sent_count, len(eligible), total_candidates, skipped_cd, retry_after_hits,
        )
    return sent_count


# ──────────────────────────────────────────────────────────────────────────────
# Готовые хелперы для каждого типа ивента
# ──────────────────────────────────────────────────────────────────────────────

async def push_duel_open(
    bot: Any,
    board_id: str,
    challenger_anon_id: str,
    amount: int,
    exclude_uid: Optional[int] = None,
    reply_markup: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
) -> int:
    """Пуш при открытом вызове на классическую дуэль."""
    safe_challenger = html.escape(str(challenger_anon_id or "Анон"))
    return await push_event_to_board(
        bot=bot,
        board_id=board_id,
        event_type="duel_open",
        headline="⚔️ ОТКРЫТЫЙ ВЫЗОВ НА ДУЭЛЬ!",
        body_lines=[
            f"👤 Аноним <b>[{safe_challenger}]</b> бросил открытый вызов!",
            f"💰 Ставка: <code>{amount:,} ₪</code>",
            "",
            "<i>Кто первый нажмёт — тот и соперник. Победитель забирает куш.</i>",
            "<i>Вызов активен 2 минуты.</i>",
        ],
        exclude_uid=exclude_uid,
        reply_markup=reply_markup,
        start_payload=start_payload,
        event_id=event_id,
    )


async def push_rr_open(
    bot: Any,
    board_id: str,
    challenger_anon_id: str,
    bet: int,
    exclude_uid: Optional[int] = None,
    reply_markup: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
) -> int:
    """Пуш при открытом вызове на русскую рулетку."""
    safe_challenger = html.escape(str(challenger_anon_id or "Анон"))
    return await push_event_to_board(
        bot=bot,
        board_id=board_id,
        event_type="rr_open",
        headline="🔫 РУССКАЯ РУЛЕТКА — ОТКРЫТЫЙ СТОЛ!",
        body_lines=[
            f"🎰 Аноним <b>[{safe_challenger}]</b> зарядил барабан!",
            f"💀 Ставка: <code>{bet:,} ₪</code>",
            "",
            "<i>6 камер, 1 пуля, 2 игрока. Кто рискнёт?</i>",
            "<i>Стол открыт 3 минуты.</i>",
        ],
        exclude_uid=exclude_uid,
        reply_markup=reply_markup,
        start_payload=start_payload,
        event_id=event_id,
    )


async def push_raid_oligarch(
    bot: Any,
    board_id: str,
    oligarch_anon_id: str,
    oligarch_balance: int,
    potential_loot: int,
    exclude_uid: Optional[int] = None,
    reply_markup: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
) -> int:
    """Пуш при запуске рейда на олигарха."""
    safe_oligarch = html.escape(str(oligarch_anon_id or "Анон"))
    return await push_event_to_board(
        bot=bot,
        board_id=board_id,
        event_type="raid_oligarch",
        headline="🚩 РЕЙД ПРОЛЕТАРИАТА! РАСКУЛАЧИВАЕМ ОЛИГАРХА!",
        body_lines=[
            f"🐳 Цель: Олигарх <b>[{safe_oligarch}]</b>",
            f"💎 Состояние жертвы: <code>{oligarch_balance:,} ₪</code>",
            f"🪙 Дележ рабочим: <code>~{potential_loot:,} ₪</code> на участника",
            "",
            "🛠 Нужно <b>3–5 пролетариев</b> (капитал &lt; 25,000 ₪, постов ≥ 25).",
            "<i>Напиши /raid_oligarch чтобы участвовать!</i>",
        ],
        exclude_uid=exclude_uid,
        reply_markup=reply_markup,
        start_payload=start_payload,
        event_id=event_id,
    )


async def push_market_event(
    bot: Any,
    board_id: str,
    event_text: str,
    reply_markup: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
) -> int:
    """Пуш при смене конъюнктуры чёрного рынка (00:00 MSK)."""
    # Обрезаем HTML-теги и экранируем остаток для безопасного HTML в Telegram
    import re
    stripped = re.sub(r"<[^>]+>", "", str(event_text or "")).strip()
    is_truncated = len(stripped) > 120
    clean_preview = html.escape(stripped[:120] + ("…" if is_truncated else ""))

    return await push_event_to_board(
        bot=bot,
        board_id=board_id,
        event_type="market_event",
        headline="📉 СВОДКА ЧЁРНОГО РЫНКА ОБНОВЛЕНА",
        body_lines=[
            f"<i>{clean_preview}</i>",
            "",
            "Цены на снаряжение в <b>/shop</b> изменились!",
        ],
        reply_markup=reply_markup,
        start_payload=start_payload,
        event_id=event_id,
    )


async def push_votemute_open(
    bot: Any,
    board_id: str,
    post_num: int,
    target_anon_id: Optional[str] = None,
    votes_count: int = 1,
    votes_req: int = 3,
    exclude_uid: Optional[int] = None,
    user_ids: Optional[list[int]] = None,
    reply_markup: Any = None,
    on_sent: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
    _prioritized: bool = False,
) -> int:
    """Пуш при старте народного вотума (народное голосование / суд Линча)."""
    return await push_event_to_board(
        bot=bot,
        board_id=board_id,
        event_type="votemute_open",
        headline="⚖️ ОТКРЫТО НАРОДНОЕ ГОЛОСОВАНИЕ!",
        body_lines=[
            f"🎯 Выдвинут пост: <code>#{post_num}</code>",
            f"🗳 Собрано голосов: {votes_count}/{votes_req}",
            "⏳ Голосование активно: ~10 мин.",
            "",
            f"<i>Для принятия решения требуется {votes_req} {_plural_votes(votes_req)}. Присоединяйся к голосованию!</i>",
        ],
        exclude_uid=exclude_uid,
        user_ids=user_ids,
        reply_markup=reply_markup,
        on_sent=on_sent,
        start_payload=start_payload,
        event_id=event_id or f"vm_{post_num}",
        _prioritized=_prioritized,
    )

async def push_whale_drop(
    bot: Any,
    board_id: str,
    winner_anon_id: str,
    tier_name: str,
    item_title: str,
    burned_to_abu: int | float,
    exclude_uid: Optional[int] = None,
    reply_markup: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
) -> int:
    """Пуш при выпадении редкого/элитного дропа из Сейфа Китов."""
    safe_winner = html.escape(str(winner_anon_id or "Анон"))
    safe_tier = html.escape(str(tier_name or ""))
    safe_item = html.escape(str(item_title or ""))
    return await push_event_to_board(
        bot=bot,
        board_id=board_id,
        event_type="whale_drop",
        headline="🐋💎 РЕДКИЙ ДРОП ИЗ СЕЙФА КИТОВ!",
        body_lines=[
            f"👤 Счастливчик: Анон <b>[{safe_winner}]</b>",
            f"🌟 Категория: <b>{safe_tier}</b>",
            f"🎁 Награда: <b>{safe_item}</b>",
            f"🔥 Сожжено в Фонд Яхты Абу: <code>{int(burned_to_abu):,} ₪</code>",
            "",
            "<i>Олигархи продолжают финансировать яхту Падишаха! (/whale_safe)</i>",
        ],
        exclude_uid=exclude_uid,
        reply_markup=reply_markup,
        start_payload=start_payload,
        event_id=event_id,
    )


async def push_raid_success(
    bot: Any,
    board_id: str,
    target_anon_id: str,
    confiscated: int | float,
    per_voter: int | float,
    exclude_uid: Optional[int] = None,
    reply_markup: Any = None,
    start_payload: Optional[str] = None,
    event_id: Optional[str] = None,
) -> int:
    """Пуш при успешном раскулачивании олигарха рабочим рейдом ОБЭП."""
    safe_target = html.escape(str(target_anon_id or "Анон"))
    return await push_event_to_board(
        bot=bot,
        board_id=board_id,
        event_type="raid_success",
        headline="☭ РАСКУЛАЧИВАНИЕ ОЛИГАРХА ЗАВЕРШЕНО!",
        body_lines=[
            f"🎯 Экспроприирован капитал: Анон <b>[{safe_target}]</b>",
            f"💰 Всего конфисковано: <code>{int(confiscated):,} ₪</code>",
            f"🛠 Доля каждому участнику: <code>+{int(per_voter):,} ₪</code>",
            f"🔥 70% ушло в Фонд Яхты Абу!",
            "",
            "<i>Рабочий класс одержал победу над капиталом! (/raid_oligarch)</i>",
        ],
        exclude_uid=exclude_uid,
        reply_markup=reply_markup,
        start_payload=start_payload,
        event_id=event_id,
    )

