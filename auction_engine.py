# -*- coding: utf-8 -*-
"""
auction_engine.py
Atomic Auction System & Whale Commands for DvachBot (Milestone 3)
Provides auction schema initialization, creation, atomic bidding with escrow refund,
anti-sniping, auction finalization with 100% burn to Abu Yacht Fund,
as well as auction_router handling /auction, /bid, /whale_safe, and /raid_oligarch.
"""

import asyncio
import html
import logging
import math
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Tuple

from aiogram import Router, F, types
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from common.db_pool import get_pool
from common.database import get_user_global_balance
from common.anon_identity import get_anon_id, generate_anon_name
from common.task_manager import spawn_task
from whale_economy_engine import (
    ALLOWED_AUCTION_LOT_TYPES,
    ensure_auction_schema,
    create_auction,
    cancel_auction,
    place_auction_bid,
    finish_active_auctions,
    get_active_auctions,
    buy_whale_safe,
    execute_oligarch_raid,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ensure_auction_schema",
    "create_auction",
    "cancel_auction",
    "place_auction_bid",
    "finish_active_auctions",
    "get_active_auctions",
    "check_raid_proletarian",
    "auction_router",
    "format_shekels",
    "format_outbid_notification",
    "format_anti_sniping_notice",
    "format_auction_winner_dm",
    "format_auction_public_announcement",
    "format_auction_start_announcement",
    "format_auction_ending_soon_reminder",
    "dispatch_auction_completion_notifications",
    "build_auction_list_kb",
    "build_auction_quick_bid_kb",
    "auction_bid_in_flight_guard",
    "is_bid_in_flight",
    "check_bid_debounce",
]

LOT_TYPE_LABELS: Dict[str, str] = {
    "cyberchad_hit": "анонимный голосовой разъёб от Киберчеда",
    "diplomatic_passport": "дипломатический паспорт на 72ч",
    "extinguisher_pack": "ящик огнетушителей ОБЭП (3×)",
    "lootbox_bundle": "мешок кейсов (3× Сейф + 5× Пакет)",
    "custom_role": "архивный лот (конвертируется в /chad_hit)",
    "board_pin": "архивный лот (конвертируется в 2× огнетушителя ОБЭП)",
    "custom_badge": "архивный лот (конвертируется в /chad_hit)",
}
LOT_TYPE_SHORT_LABELS: Dict[str, str] = {
    "cyberchad_hit": "Киберчед Хит",
    "diplomatic_passport": "Диппаспорт 72ч",
    "extinguisher_pack": "ОБЭП ×3",
    "lootbox_bundle": "Лутбокс-пак",
    "custom_role": "Архив",
    "board_pin": "Архив",
    "custom_badge": "Архив",
}
LOT_TYPE_DEFAULT_DESCRIPTIONS: Dict[str, str] = {
    "cyberchad_hit": "Ваучер на /chad_hit (или /разъеби) реплаем на любой пост: Киберчед врывается с голосовым разъёбом, а заказчика хуй кто спалит",
    "diplomatic_passport": "72 часа полного иммунитета от /shoot, /partyvan и /raid_oligarch — чистая анонимность и броня от ОБЭП",
    "extinguisher_pack": "Три заряда «Огнетушителя ОБЭП» против раскулачивания — туши жопу и налоговый рейд, когда пролетарии полезут в карман",
    "lootbox_bundle": "Три Золотых Сейфа и пять Мусорных Пакетов прямо в инвентарь — чистый рандом без клоунских цацек",
    "custom_role": "Архивный лот (снят с автоторгов и конвертируется в ваучер /chad_hit)",
    "board_pin": "Архивный лот (снят с автоторгов и конвертируется в 2× огнетушитель ОБЭП)",
    "custom_badge": "Архивный лот (снят с автоторгов и конвертируется в ваучер /chad_hit)",
}


def _is_auc_winner_isolated(auc: Dict[str, Any]) -> bool:
    return bool(auc.get("current_winner_is_isolated") or auc.get("winner_is_isolated"))


async def _is_user_isolated_db(db: Any, user_id: int) -> bool:
    if not db or not user_id or user_id <= 0:
        return False
    try:
        async with db.execute(
            "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
            (int(user_id),),
        ) as iso_c:
            row = await iso_c.fetchone()
            return bool(row and row[0])
    except Exception:
        return False


def format_shekels(amount: int | float, show_sign: bool = False) -> str:
    """
    Красивое форматирование шекелей с разделителями тысяч (пробел) и защитой от float-артефактов:
    например, '1 500 ₪' вместо '1500.0000000001 ₪'.
    """
    if amount is None or (isinstance(amount, float) and (math.isnan(amount) or math.isinf(amount))):
        return "0 ₪"
    try:
        rounded = round(float(amount), 2)
        if abs(rounded - round(rounded)) < 1e-5:
            val_int = int(round(rounded))
            sign_prefix = "+" if (show_sign and val_int > 0) else ""
            formatted = f"{val_int:,}".replace(",", " ")
            return f"{sign_prefix}{formatted} ₪"
        else:
            sign_prefix = "+" if (show_sign and rounded > 0) else ""
            formatted = f"{rounded:,.2f}".replace(",", " ")
            return f"{sign_prefix}{formatted} ₪"
    except (ValueError, TypeError, OverflowError):
        return "0 ₪"


# In-flight lock & debouncing for auction bids
_user_bid_locks: Dict[int, asyncio.Lock] = {}
_bidding_inflight: Dict[int, float] = {}
_bid_meta_lock = asyncio.Lock()
user_bid_last_action: Dict[int, float] = {}


class AuctionBidInFlightError(Exception):
    """Выбрасывается при попытке сделать параллельную ставку до завершения предыдущей транзакции."""
    pass


async def get_user_bid_lock(user_id: int) -> asyncio.Lock:
    """Возвращает или создает per-user asyncio.Lock для сериализации ставок."""
    async with _bid_meta_lock:
        if len(_user_bid_locks) > 5000:
            stale_locks = [
                k for k, lk in list(_user_bid_locks.items())
                if k != user_id and not lk.locked() and k not in _bidding_inflight
            ]
            for k in stale_locks[:2500]:
                _user_bid_locks.pop(k, None)
        if user_id not in _user_bid_locks:
            _user_bid_locks[user_id] = asyncio.Lock()
        return _user_bid_locks[user_id]


def is_bid_in_flight(user_id: int) -> bool:
    """Проверяет, обрабатывается ли ставка прямо сейчас для данного пользователя."""
    lock = _user_bid_locks.get(user_id)
    if lock is not None and lock.locked():
        return True
    return user_id in _bidding_inflight


@asynccontextmanager
async def auction_bid_in_flight_guard(user_id: int, timeout: float = 0.0):
    """
    Контекстный менеджер защиты от спама кнопками ставки (/bid).
    Блокирует параллельные запросы до завершения списания депозита и обновления лота.
    """
    user_lock = await get_user_bid_lock(user_id)
    if user_lock.locked() and timeout <= 0.0:
        raise AuctionBidInFlightError("⏳ Ваша предыдущая ставка ещё обрабатывается! Подождите завершения транзакции.")

    acquired = False
    try:
        if timeout > 0.0:
            try:
                await asyncio.wait_for(user_lock.acquire(), timeout=timeout)
                acquired = True
            except asyncio.TimeoutError:
                raise AuctionBidInFlightError("⏳ Ваша предыдущая ставка ещё обрабатывается! Подождите завершения транзакции.")
        else:
            await user_lock.acquire()
            acquired = True

        _bidding_inflight[user_id] = time.time()
        yield
    finally:
        _bidding_inflight.pop(user_id, None)
        if acquired and user_lock.locked():
            user_lock.release()


def check_bid_debounce(user_id: int, min_interval: float = 1.0) -> Tuple[bool, str]:
    """
    Защита от быстрого спама ставками (debouncing).
    Возвращает (is_allowed, error_message).
    """
    now = time.time()
    if len(user_bid_last_action) > 5000:
        cutoff = now - 60.0
        for k, ts in list(user_bid_last_action.items()):
            if ts < cutoff:
                user_bid_last_action.pop(k, None)
    last = user_bid_last_action.get(user_id, 0.0)
    if now - last < min_interval:
        rem = round(min_interval - (now - last), 1)
        return False, f"⏳ Не части! Подожди {rem} сек. — не дрочи кнопку, блядь."
    user_bid_last_action[user_id] = now
    return True, ""


def format_outbid_notification(
    auction_id: int,
    lot_title: str,
    refunded_amount: int | float,
    new_bid: int | float,
    new_leader_name: str = "Другой участник",
    min_bid_step: int | float = 1000,
) -> str:
    """
    Формирует подробное и понятное уведомление при перебитии ставки игрока:
    - Четко сообщает о перебитии ставки.
    - Подтверждает 100% возврат заблокированного депозита из эскроу на баланс.
    - Указывает актуальную лидирующую ставку лота.
    - Соблюдает полную анонимность лидера (не выводит сырой user_id).
    """
    if isinstance(new_leader_name, int) or (isinstance(new_leader_name, str) and (s_ldr := new_leader_name.strip()).isascii() and s_ldr.isdecimal()):
        clean_leader = generate_anon_name(int(new_leader_name))
    else:
        clean_leader = html.escape(str(new_leader_name or "Другой участник"))

    try:
        step_val = float(min_bid_step)
        if math.isnan(step_val) or math.isinf(step_val) or step_val < 1:
            step_val = 1000.0
    except (TypeError, ValueError):
        step_val = 1000.0
    try:
        bid_val = float(new_bid)
        if math.isnan(bid_val) or math.isinf(bid_val) or bid_val < 0:
            bid_val = 0.0
    except (TypeError, ValueError):
        bid_val = 0.0
    next_bid_int = int(math.ceil(bid_val + step_val))

    return (
        f"🔔 <b>ВНИМАНИЕ! ТВОЮ СТАВКУ ПЕРЕБИЛИ!</b>\n\n"
        f"🏛️ <b>Аукцион:</b> #{auction_id} ({html.escape(str(lot_title))})\n"
        f"👤 <b>Новый лидер:</b> {clean_leader}\n"
        f"⚡ <b>Новая ставка:</b> {format_shekels(new_bid)}\n\n"
        f"💰 <b>Возврат депозита:</b> Твои {format_shekels(refunded_amount)} без наёбки прилетели обратно на баланс "
        f"(100% эскроу-возврат, Абу не скоммуниздил ни гроша).\n\n"
        f"👉 Показать этому мажору, кто тут батя (тап для копирования): <code>/bid {auction_id} {next_bid_int}</code>\n"
        f"📋 Все активные лоты: <code>/auction</code>"
    )


def format_auction_start_announcement(
    auc_id: int,
    lot_type: str,
    title: str,
    description: str,
    start_price: int | float,
    min_bid_step: int | float,
    duration_sec: int | float,
    include_header: bool = True,
) -> str:
    """Формирует понятный анонс старта аукциона с копируемой командой ставки."""
    norm_type = str(lot_type or "").strip().lower()
    type_label = LOT_TYPE_LABELS.get(norm_type, "лот борды")
    safe_title = html.escape(str(title or f"Лот #{auc_id}"))
    raw_desc = str(description or "").strip() or LOT_TYPE_DEFAULT_DESCRIPTIONS.get(norm_type, "Распил шекелей на борде без лишних понтов")
    safe_desc = html.escape(raw_desc)
    hours_val = max(0.02, float(duration_sec) / 3600.0)
    dur_str = f"{int(hours_val)} ч." if abs(hours_val - round(hours_val)) < 1e-3 else f"{hours_val:.1f} ч."
    start_cmd_amt = int(math.ceil(float(start_price)))

    header = f"🏛️ <b>НОВЫЙ АУКЦИОН #{auc_id} ОТКРЫТ!</b>\n\n" if include_header else ""
    return (
        f"{header}"
        f"📦 <b>Лот:</b> {safe_title} (<i>{type_label}</i>)\n"
        f"📝 <i>{safe_desc}</i>\n"
        f"💰 <b>Старт:</b> <code>{format_shekels(start_price)}</code> | ⚡ <b>Мин. шаг:</b> <code>+{format_shekels(min_bid_step)}</code>\n"
        f"⏳ <b>Длительность:</b> {dur_str}\n\n"
        f"👉 <b>Сделать ставку (тап для копирования):</b> <code>/bid {auc_id} {start_cmd_amt}</code>\n"
        f"📋 Все лоты и таймер: <code>/auction</code>\n"
        f"<i>🔥 100% победной ставки сгорит в Фонд Яхты Абу • перебили — возврат 100% • анти-снайп +5 мин., хитрожопым облом.</i>"
    )


def format_auction_ending_soon_reminder(auc: Dict[str, Any]) -> str:
    """Формирует напоминание о скором завершении аукциона с точной командой ставки."""
    auc_id = int(auc.get("id") or auc.get("auction_id") or 0)
    norm_type = str(auc.get("lot_type") or "").strip().lower()
    type_short = LOT_TYPE_SHORT_LABELS.get(norm_type, "Лот")
    safe_title = html.escape(str(auc.get("title") or f"Лот #{auc_id}"))
    time_left = int(max(60, auc.get("time_left") or 60))
    mins_left = max(1, time_left // 60)
    hours_left = mins_left // 60
    rem_str = f"{hours_left} ч. {mins_left % 60} мин." if hours_left > 0 else f"{mins_left} мин."

    has_winner = bool(auc.get("current_winner_id"))
    start_price = float(auc.get("start_price") or auc.get("current_bid") or 0.0)
    cur_bid = float(auc.get("current_bid") or start_price)
    min_step = float(auc.get("min_bid_step") or 1000.0)
    next_min = int(math.ceil((cur_bid + min_step) if has_winner else start_price))

    if has_winner:
        if _is_auc_winner_isolated(auc):
            leader_display = "Анон"
        else:
            raw_leader = auc.get("current_winner_name")
            if raw_leader and not (isinstance(raw_leader, str) and (s_ldr := raw_leader.strip()).isascii() and s_ldr.isdecimal()):
                leader_display = str(raw_leader).strip()
            else:
                leader_display = generate_anon_name(auc["current_winner_id"])
        status_line = f"💰 Текущая ставка: <code>{format_shekels(cur_bid)}</code> (лидер: <b>{html.escape(leader_display)}</b>)"
    else:
        status_line = f"💰 Ставок хуй да нихуя — забирай по старту <code>{format_shekels(start_price)}</code>, пока жирные спят!"

    return (
        f"⏰ <b>АУКЦИОН #{auc_id} СКОРО СДОХНЕТ!</b> (осталось <b>{rem_str}</b>)\n\n"
        f"📦 <b>Лот:</b> {safe_title} ({type_short})\n"
        f"{status_line}\n\n"
        f"👉 <b>Перебить / урвать:</b> <code>/bid {auc_id} {next_min}</code>\n"
        f"📋 Что там ещё есть: <code>/auction</code>"
    )


def _format_auction_listing_text(
    page_auctions: List[Dict[str, Any]],
    page: int,
    total_pages: int,
    total_count: int,
) -> str:
    """Форматирует страницу списка активных аукционов (единый вид для /auction и пагинации)."""
    lines = [f"🏛️ <b>АКТИВНЫЕ АУКЦИОНЫ ДВАЧА</b> (Стр. {page}/{total_pages}, лотов: {total_count})\n"]
    for auc in page_auctions:
        mins_left = max(1, int(auc["time_left"]) // 60)
        hours_left = mins_left // 60
        rem_str = f"{hours_left} ч. {mins_left % 60} мин." if hours_left > 0 else f"{mins_left} мин."
        has_winner = bool(auc.get("current_winner_id"))
        start_price = auc.get("start_price", auc["current_bid"])
        next_min = (auc["current_bid"] + auc["min_bid_step"]) if has_winner else start_price
        safe_title = html.escape(str(auc["title"]))
        safe_desc = html.escape(str(auc["description"]))
        type_short = LOT_TYPE_SHORT_LABELS.get(str(auc.get("lot_type") or "").strip().lower(), "Лот")

        if has_winner:
            if _is_auc_winner_isolated(auc):
                leader_display = "Анон"
            else:
                raw_leader = auc.get("current_winner_name")
                if raw_leader and not (isinstance(raw_leader, str) and (s_ldr := raw_leader.strip()).isascii() and s_ldr.isdecimal()):
                    leader_display = str(raw_leader).strip()
                else:
                    leader_display = generate_anon_name(auc["current_winner_id"])
            bid_line = f"💰 Ставка: <code>{format_shekels(auc['current_bid'])}</code> (<b>{html.escape(leader_display)}</b>)"
        else:
            bid_line = f"💰 Старт: <code>{format_shekels(start_price)}</code> (нет ставок)"

        lines.append(
            f"🔹 <b>Лот #{auc['id']}: {safe_title}</b> ({type_short})\n"
            f"📝 <i>{safe_desc}</i>\n"
            f"{bid_line} • шаг <code>+{format_shekels(auc['min_bid_step'])}</code>\n"
            f"⏳ <b>{rem_str}</b> • 👉 <code>/bid {auc['id']} {int(math.ceil(float(next_min)))}</code>\n"
        )

    lines.append("<i>🔥 100% победной ставки сгорает в Фонд Абу • перебили — 100% назад • анти-снайп +5 мин.</i>")
    out_text = "\n".join(lines)
    if len(out_text) > 3900:
        out_text = out_text[:3850] + "\n\n⚠️ <i>[Список сокращен]</i>"
    return out_text


def format_anti_sniping_notice(extension_sec: int = 300) -> str:
    """
    Формирует уведомление о срабатывании анти-снайпинг таймера (продление торгов при ставке на последних секундах).
    """
    mins = extension_sec // 60
    return (
        f"🚨 <b>АНТИ-СНАЙПИНГ:</b> Куда полез на последних {mins} мин., хитрожопый?\n"
        f"Таймер автоматом накинут на +{mins} мин. (+{extension_sec} сек.), "
        f"чтобы исключить снайпинг в последнюю секунду — разминай кошелёк, хуй тебе, а не халява на флажке."
    )


def format_auction_winner_dm(auc: Dict[str, Any]) -> str:
    """
    Формирует красивое и подробное личное уведомление (DM) победителю аукциона.
    Включает информацию о выигранном лоте, финальной ставке, начисленной награде
    и 100% сжигании средств в Фонд Яхты Абу.
    """
    auc_id = auc.get("auction_id", 0)
    title = html.escape(str(auc.get("title", f"Лот #{auc_id}")))
    lot_type = str(auc.get("lot_type", "")).strip().lower()
    eff_type = str(auc.get("effective_lot_type") or lot_type).strip().lower()
    converted_from = auc.get("reward_converted_from")
    winning_bid = auc.get("winning_bid", 0.0)

    if eff_type == "cyberchad_hit":
        conv_note = " (архивный лот заменён на рабочий хаос-лот)" if converted_from else ""
        reward_details = (
            f"🎙️ <b>Награда:</b> Ваучер «Разъёб от Киберчеда» (+1 шт.){conv_note}!\n"
            f"Используй реплаем на любой пост: <code>/chad_hit</code> или <code>/разъеби</code> — кто заказал, никто хуй узнает!\n"
        )
    elif eff_type == "diplomatic_passport":
        reward_details = (
            "🛡️ <b>Награда:</b> Дипломатический паспорт (+72 ч.) — иммунитет от /shoot, /partyvan и /raid_oligarch!\n"
        )
    elif eff_type == "extinguisher_pack":
        cnt = 2 if converted_from == "board_pin" else 3
        conv_note = " (архивный закреп заменён на рабочую защиту)" if converted_from == "board_pin" else ""
        reward_details = (
            f"🧯 <b>Награда:</b> Огнетушитель ОБЭП (+{cnt} зар.){conv_note} — отбивай раскулачивание!\n"
        )
    elif eff_type == "lootbox_bundle":
        reward_details = (
            "🎁 <b>Награда:</b> 3× Золотой Сейф + 5× Мусорный Пакет закинуты в твой инвентарь!\n"
        )
    elif lot_type == "board_pin":
        reward_details = (
            "🧯 <b>Награда:</b> Архивный закреп треда снят и заменён на 2× Огнетушитель ОБЭП!\n"
        )
    elif lot_type in ("custom_role", "custom_badge"):
        reward_details = (
            "🎙️ <b>Награда:</b> Архивный ванити-лот снят и заменён на ваучер /chad_hit (анонимный разъёб от Киберчеда)!\n"
        )
    else:
        reward_details = f"🎁 <b>Награда:</b> Лот «{title}» упал в твой инвентарь!\n"

    return (
        f"🎉 <b>ТЫ ВЫИГРАЛ АУКЦИОН #{auc_id}!</b>\n\n"
        f"📦 <b>Выигранный лот:</b> {title}\n"
        f"💰 <b>Финальная ставка:</b> <code>{format_shekels(winning_bid)}</code>\n"
        f"{reward_details}\n"
        f"🔥 100% шекелей твоей ставки сожжены в <b>Фонд Яхты Абу</b> — спасибо, что оплатил мужику солярку!\n\n"
        f"Ещё посливать бабки: <code>/auction</code>"
    )


def format_auction_public_announcement(auc: Dict[str, Any]) -> str:
    """
    Формирует публичное объявление о завершении аукциона для публикации на доске / в треде.
    СТРОГАЯ АНОНИМНОСТЬ: отображает ТОЛЬКО анонимный хэш/псевдоним победителя (anon_name),
    сырой user_id НИКОГДА не выводится в публичный текст.
    """
    auc_id = auc.get("auction_id", 0)
    title = html.escape(str(auc.get("title", f"Лот #{auc_id}")))
    lot_type = str(auc.get("lot_type", "")).strip().lower()
    winning_bid = auc.get("winning_bid", 0.0)
    raw_winner_name = auc.get("winner_name")
    winner_id = auc.get("winner_id")

    # Строгая защита анонимности: изолированные всегда "Анон", сырой user_id никогда не выводится
    if _is_auc_winner_isolated(auc):
        anon_name = "Анон"
    elif not raw_winner_name or (isinstance(raw_winner_name, str) and (s_win := raw_winner_name.strip()).isascii() and s_win.isdecimal()):
        anon_name = generate_anon_name(winner_id or 0)
    else:
        anon_name = str(raw_winner_name).strip()

    safe_anon_name = html.escape(anon_name)

    type_label = LOT_TYPE_LABELS.get(lot_type, "лот борды")

    if not winner_id or float(winning_bid or 0.0) <= 0:
        return (
            f"🏛️ <b>АУКЦИОН #{auc_id} ЗАВЕРШЕН!</b>\n\n"
            f"📦 <b>Лот:</b> {title} (<i>{type_label}</i>)\n"
            f"💨 <b>Итог:</b> Торги сдохли без единой ставки — все зажали шекели.\n\n"
            f"Следующий флеш-лот (3 ч.) откроется сам — чекай: <code>/auction</code>\n"
            f"Ставить сюда: <code>/bid &lt;ID&gt; &lt;сумма&gt;</code>"
        )

    return (
        f"🏛️ <b>АУКЦИОН #{auc_id} ЗАВЕРШЕН!</b>\n\n"
        f"📦 <b>Лот:</b> {title} (<i>{type_label}</i>)\n"
        f"🏆 <b>Победитель:</b> <b>{safe_anon_name}</b>\n"
        f"💰 <b>Финальная ставка:</b> <code>{format_shekels(winning_bid)}</code>\n\n"
        f"🔥 100% суммы ({format_shekels(winning_bid)}) безвозвратно сгорели в Фонд Яхты Абу!\n"
        f"Следующий распил шекелей: <code>/auction</code>"
    )


async def dispatch_auction_completion_notifications(
    bots: Any,
    finished_auctions: List[Dict[str, Any]],
    board_data: Any = None,
    db: Any = None
) -> Dict[str, Any]:
    """
    Рассылает уведомления о завершении аукционов:
    1. Персональное ЛС победителю в Telegram через бота.
    2. Публичный анонс на доске Двачеводства (через create_post и enqueue_board_message).
    Гарантирует идемпотентность (через флаг _notified) и отсутствие сбоев рабочего цикла.
    """
    stats = {
        "dm_sent": 0,
        "dm_failed": 0,
        "board_posts": 0,
        "board_posts_failed": 0,
    }
    if not finished_auctions:
        return stats

    b_bot = None
    if isinstance(bots, dict):
        b_bot = bots.get('b') or bots.get('ru') or (next(iter(bots.values())) if bots else None)
    elif hasattr(bots, "send_message"):
        b_bot = bots
    if not b_bot:
        try:
            from common.bot_pool import global_bot_pool
            b_bot = global_bot_pool.get_default_bot()
        except Exception:
            pass

    if board_data is None:
        try:
            import shared_state
            board_data = getattr(shared_state, "board_data", None)
        except Exception:
            pass

    for auc in finished_auctions:
        if auc.get("_notified"):
            continue

        winner_id = auc.get("winner_id")
        winning_bid = auc.get("winning_bid", 0.0)

        # 1. Личное сообщение победителю в Telegram (не шлём забаненным / удалённым)
        if winner_id and winning_bid > 0 and b_bot and not auc.get("reward_skipped_reason"):
            dm_text = format_auction_winner_dm(auc)
            try:
                await b_bot.send_message(
                    chat_id=winner_id,
                    text=dm_text,
                    parse_mode="HTML"
                )
                stats["dm_sent"] += 1
                await asyncio.sleep(0.05)
            except Exception as e_dm:
                stats["dm_failed"] += 1
                logger.warning(f"Failed to dispatch auction winner DM to user {winner_id}: {e_dm}")

        # 2. Публичный анонс на доске Двачеводства
        target_board = str(auc.get("board_id") or "b")
        if winner_id and winning_bid > 0 and "winner_is_isolated" not in auc and db is not None:
            auc["winner_is_isolated"] = await _is_user_isolated_db(db, int(winner_id))
        if winner_id and winning_bid > 0:
            try:
                from common.board_lore import record_lore_event
                from common.anon_identity import get_anon_id
                _auc_title = str(auc.get("title") or "лот")[:60]
                _anon_lbl = "Анон" if _is_auc_winner_isolated(auc) else f"Анон [{get_anon_id(winner_id)}]"
                record_lore_event(
                    target_board,
                    "auction_win",
                    f"забрал на аукционе «{_auc_title}» за {int(winning_bid):,} ₪ (100% сожжено)",
                    anon_label=_anon_lbl,
                    user_id=winner_id if winner_id > 0 else None,
                )
            except Exception:
                pass
        announcement_text = format_auction_public_announcement(auc)

        try:
            from common.database import create_post, update_post_content
            from post_helpers import format_header
            import shared_state

            content_obj = {
                'type': 'text',
                'text': announcement_text,
                'is_system_message': True,
                'archive_allowed': True
            }

            pnum = await create_post(
                board_id=target_board,
                author_id=0,
                content=content_obj,
                timestamp=time.time()
            )

            if pnum:
                header_base = await format_header(target_board, pnum, author_id=0, is_system=True)
                content_obj['header'] = f"### ABU YACHT AUCTION ###\n{header_base}"
                await update_post_content(pnum, content_obj)

                recipients = set()
                if board_data and target_board in board_data:
                    u_dict = board_data[target_board].get('users', {})
                    active_u = u_dict.get('active', set())
                    banned_u = u_dict.get('banned', set())
                    recipients = active_u - banned_u

                await shared_state.enqueue_board_message(target_board, {
                    "recipients": recipients,
                    "content": content_obj,
                    "post_num": pnum,
                    "board_id": target_board
                })
                stats["board_posts"] += 1
        except Exception as e_board:
            stats["board_posts_failed"] += 1
            logger.warning(f"Failed to publish auction announcement to board {target_board}: {e_board}")

        auc["_notified"] = True

    return stats

auction_router = Router(name="auction_router")

# Active raid lobbies in memory: raid_id -> dict
_ACTIVE_RAIDS: Dict[str, Dict[str, Any]] = {}
_raid_lock = asyncio.Lock()

RAID_PROLETARIAN_MAX_WEALTH = 25_000.0
RAID_MIN_POSTS = 25
RAID_DEFAULT_CREW = 5
RAID_SMALL_BOARD_CREW = 3
RAID_SMALL_BOARD_ELIGIBLE_THRESHOLD = 15


async def get_required_raid_crew(db, board_id: Optional[str] = None) -> int:
    """
    Returns required crew size for /raid_oligarch lobbies:
    3 when fewer than 15 eligible 7d-active proletarians exist, else 5.
    Falls back to Users-only activity when a minimal mock DB lacks the Posts table.
    """
    try:
        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='BankDeposits'"
        ) as tc:
            has_bank = bool(await tc.fetchone())
        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='Posts'"
        ) as ptc:
            has_posts = bool(await ptc.fetchone())

        params: List[Any] = []
        active_cte = ""
        active_join = ""
        if has_posts:
            async with db.execute("PRAGMA table_info(Posts)") as pinfo:
                post_cols = {str(r[1]) for r in await pinfo.fetchall()}
            shadow_conds = []
            if "is_shadow" in post_cols:
                shadow_conds.append("COALESCE(is_shadow, 0) = 0")
            if "is_shadow_reject" in post_cols:
                shadow_conds.append("COALESCE(is_shadow_reject, 0) = 0")
            shadow_sql = (" AND " + " AND ".join(shadow_conds)) if shadow_conds else ""
            cutoff_7d = time.time() - 7 * 86400.0
            active_cte = f"""
                active_7d AS (
                    SELECT DISTINCT author_id AS user_id
                    FROM Posts
                    WHERE author_id > 0
                      AND timestamp >= ?{shadow_sql}
                ),
            """
            params.append(cutoff_7d)
            active_join = "INNER JOIN active_7d a ON u.user_id = a.user_id"

        bank_cte = ""
        bank_join = ""
        wealth_expr = "u.wallet_bal"
        if has_bank:
            bank_cte = """,
                b_agg AS (
                    SELECT user_id, COALESCE(SUM(principal + accrued_interest), 0.0) AS bank_bal
                    FROM BankDeposits
                    WHERE status = 'active'
                    GROUP BY user_id
                )
            """
            bank_join = "LEFT JOIN b_agg b ON u.user_id = b.user_id"
            wealth_expr = "(u.wallet_bal + COALESCE(b.bank_bal, 0.0))"

        query = f"""
            WITH {active_cte}
                u_agg AS (
                    SELECT
                        user_id,
                        COALESCE(SUM(balance), 0.0) AS wallet_bal,
                        COALESCE(SUM(posts_count), 0) AS total_posts,
                        MAX(COALESCE(is_isolated, 0)) AS is_iso,
                        MAX(CASE WHEN LOWER(COALESCE(status, 'active')) = 'banned' THEN 1 ELSE 0 END) AS is_banned,
                        MAX(CASE WHEN LOWER(COALESCE(status, 'active')) = 'active' THEN 1 ELSE 0 END) AS has_active
                    FROM Users
                    WHERE user_id > 0
                    GROUP BY user_id
                ){bank_cte}
            SELECT COUNT(*)
            FROM u_agg u
            {active_join}
            {bank_join}
            WHERE u.is_iso = 0
              AND u.is_banned = 0
              AND u.has_active = 1
              AND u.total_posts >= ?
              AND {wealth_expr} < ?
        """
        params.extend([RAID_MIN_POSTS, RAID_PROLETARIAN_MAX_WEALTH])
        async with db.execute(query, tuple(params)) as cur:
            row = await cur.fetchone()
            eligible_cnt = int(row[0] or 0) if row else RAID_SMALL_BOARD_ELIGIBLE_THRESHOLD
        return RAID_SMALL_BOARD_CREW if eligible_cnt < RAID_SMALL_BOARD_ELIGIBLE_THRESHOLD else RAID_DEFAULT_CREW
    except Exception:
        return RAID_DEFAULT_CREW


async def check_raid_proletarian(db, user_id: int) -> Tuple[bool, str]:
    """
    Checks whether a user qualifies as a proletarian raider:
    1. Not isolated (is_isolated == 0)
    2. Total wealth (wallet + active bank deposits) < 25,000 ₪
    3. Posts >= 25 (Users.posts_count or Posts author count)
    """
    try:
        async with db.execute("SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?", (user_id,)) as iso_c:
            iso_row = await iso_c.fetchone()
            if iso_row and iso_row[0]:
                return False, "🧘 Ты находишься в режиме самоизоляции и не можешь участвовать в рейдах ОБЭП."
    except Exception:
        pass

    bal = await get_user_global_balance(db, user_id)
    bank_tot = 0.0
    try:
        async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='BankDeposits'") as tc:
            if await tc.fetchone():
                async with db.execute(
                    "SELECT COALESCE(SUM(principal + accrued_interest), 0.0) FROM BankDeposits WHERE user_id = ? AND status = 'active'",
                    (user_id,)
                ) as bc:
                    brow = await bc.fetchone()
                    if brow and brow[0]:
                        bank_tot = float(brow[0])
    except Exception:
        bank_tot = 0.0

    total_wealth = bal + bank_tot
    posts = 0
    try:
        async with db.execute("SELECT COALESCE(SUM(posts_count), 0) FROM Users WHERE user_id = ?", (user_id,)) as c:
            p_row = await c.fetchone()
            posts = p_row[0] if p_row else 0
    except Exception:
        posts = 0

    if posts < 25:
        try:
            async with db.execute("SELECT COUNT(*) FROM Posts WHERE author_id = ?", (user_id,)) as pc:
                pc_row = await pc.fetchone()
                posts = max(posts, pc_row[0] if pc_row else 0)
        except Exception:
            pass

    if total_wealth >= RAID_PROLETARIAN_MAX_WEALTH or posts < RAID_MIN_POSTS:
        reasons = []
        if total_wealth >= RAID_PROLETARIAN_MAX_WEALTH:
            reasons.append(f"баланс {total_wealth:,.0f} ₪ ≥ {RAID_PROLETARIAN_MAX_WEALTH:,.0f} ₪")
        if posts < RAID_MIN_POSTS:
            reasons.append(f"постов {posts} < {RAID_MIN_POSTS}")
        return False, f"Требуется: баланс < {RAID_PROLETARIAN_MAX_WEALTH:,.0f} ₪ и ≥ {RAID_MIN_POSTS} постов ({', '.join(reasons)})."

    return True, ""


def _compute_auction_next_min(auc: Dict[str, Any]) -> int:
    """Computes the integer minimum valid next bid for an auction dict."""
    has_winner = bool(auc.get("current_winner_id"))
    start_price = float(auc.get("start_price") or auc.get("current_bid") or 0.0)
    cur_bid = float(auc.get("current_bid") or start_price)
    min_step = float(auc.get("min_bid_step") or 1000.0)
    return int(math.ceil((cur_bid + min_step) if has_winner else start_price))


async def _get_user_total_wealth_db(db: Any, user_id: int) -> float:
    """Wallet + active BankDeposits total wealth for raid push display."""
    wallet = float(await get_user_global_balance(db, user_id) or 0.0)
    bank_tot = 0.0
    try:
        async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='BankDeposits'") as tc:
            if await tc.fetchone():
                async with db.execute(
                    "SELECT COALESCE(SUM(principal + accrued_interest), 0.0) FROM BankDeposits WHERE user_id = ? AND status = 'active'",
                    (user_id,),
                ) as bc:
                    brow = await bc.fetchone()
                    if brow and brow[0]:
                        bank_tot = float(brow[0])
    except Exception:
        bank_tot = 0.0
    return max(0.0, wallet + bank_tot)


async def _find_top_oligarch_wealth_db(db: Any, exclude_user_id: Optional[int] = None) -> Tuple[Optional[int], float]:
    """Finds top non-isolated oligarch (wallet + active BankDeposits) for raid push."""
    try:
        has_bank = False
        async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='BankDeposits'") as tc:
            has_bank = bool(await tc.fetchone())
        excl_sql = " AND u.user_id != ?" if exclude_user_id else ""
        params: Tuple[Any, ...] = (int(exclude_user_id),) if exclude_user_id else ()
        if has_bank:
            query = f"""
                WITH w AS (
                    SELECT user_id, SUM(balance) AS wallet_bal FROM Users GROUP BY user_id
                ),
                b AS (
                    SELECT user_id, SUM(principal + accrued_interest) AS bank_total
                    FROM BankDeposits
                    WHERE status = 'active' AND (principal > 0 OR accrued_interest > 0)
                    GROUP BY user_id
                )
                SELECT u.user_id, (COALESCE(w.wallet_bal, 0.0) + COALESCE(b.bank_total, 0.0)) AS total_wealth
                FROM (
                    SELECT user_id FROM Users
                    UNION
                    SELECT user_id FROM BankDeposits WHERE status = 'active' AND (principal > 0 OR accrued_interest > 0)
                ) u
                LEFT JOIN w ON u.user_id = w.user_id
                LEFT JOIN b ON u.user_id = b.user_id
                WHERE u.user_id > 0
                  AND u.user_id NOT IN (SELECT user_id FROM Users WHERE COALESCE(is_isolated, 0) = 1){excl_sql}
                ORDER BY total_wealth DESC
                LIMIT 1
            """
        else:
            excl_simple = " AND user_id != ?" if exclude_user_id else ""
            query = f"""
                SELECT user_id, SUM(balance) AS total_wealth
                FROM Users
                WHERE user_id > 0
                  AND user_id NOT IN (SELECT user_id FROM Users WHERE COALESCE(is_isolated, 0) = 1){excl_simple}
                GROUP BY user_id
                ORDER BY total_wealth DESC
                LIMIT 1
            """
        async with db.execute(query, params) as cur:
            row = await cur.fetchone()
            if row and row[0] and float(row[1] or 0.0) > 5000.0:
                return int(row[0]), float(row[1])
    except Exception:
        pass
    return None, 0.0


def _build_auction_error_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🏛 Все лоты", callback_data="auc_page:1"),
            InlineKeyboardButton(text="🏦 Банк Абу (/bank)", callback_data="bank_main_hub"),
        ],
        [
            InlineKeyboardButton(text="💼 Биржа (/work)", callback_data="work_main_hub"),
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ],
    ])


def _build_whale_safe_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🏛 Аукцион", callback_data="auc_page:1"),
            InlineKeyboardButton(text="🏦 Банк Абу (/bank)", callback_data="bank_main_hub"),
        ],
        [
            InlineKeyboardButton(text="🛒 Барахолка (/market)", callback_data="market_main_hub"),
            InlineKeyboardButton(text="💼 Биржа (/work)", callback_data="work_main_hub"),
        ],
        [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
    ])


async def _refresh_auction_message_ui(
    message: Any,
    db: Any,
    eff_board: str,
    auction_id: int,
    next_min: Optional[int] = None,
) -> None:
    """Refreshes an auction listing or single-lot quick-bid keyboard in place."""
    if message is None:
        return
    try:
        existing_kb = getattr(message, "reply_markup", None)
        existing_rows = getattr(existing_kb, "inline_keyboard", None) if existing_kb is not None else None
        is_listing_kb = bool(
            existing_rows
            and any(
                getattr(btn, "callback_data", None) in ("market_main_hub", "bank_main_hub")
                for row in existing_rows
                for btn in row
            )
        )
        if is_listing_kb and existing_rows:
            current_page = 1
            for row in existing_rows:
                for btn in row:
                    btn_txt = str(getattr(btn, "text", "") or "")
                    m_page = re.match(r"Стр\.\s*(\d+)/\d+", btn_txt)
                    if m_page:
                        current_page = int(m_page.group(1))
                        break
            refreshed_auctions = await get_active_auctions(db, eff_board)
            if refreshed_auctions:
                per_page = 4
                total_count = len(refreshed_auctions)
                total_pages = max(1, math.ceil(total_count / per_page))
                current_page = max(1, min(current_page, total_pages))
                start_idx = (current_page - 1) * per_page
                page_auctions = refreshed_auctions[start_idx:start_idx + per_page]
                refreshed_text = _format_auction_listing_text(page_auctions, current_page, total_pages, total_count)
                refreshed_kb = build_auction_list_kb(current_page, total_pages, page_auctions=page_auctions)
                if getattr(message, "photo", None) or getattr(message, "caption", None) is not None:
                    await message.edit_caption(caption=refreshed_text, reply_markup=refreshed_kb, parse_mode="HTML")
                else:
                    await message.edit_text(text=refreshed_text, reply_markup=refreshed_kb, parse_mode="HTML")
            elif next_min is not None:
                prefix = f"auc:quick_bid:{auction_id}:"
                updated_rows: List[List[InlineKeyboardButton]] = []
                for row in existing_rows:
                    new_row: List[InlineKeyboardButton] = []
                    for btn in row:
                        cb_data = getattr(btn, "callback_data", "") or ""
                        if cb_data.startswith(prefix):
                            new_row.append(
                                InlineKeyboardButton(
                                    text=f"💸 #{auction_id}: {format_shekels(next_min)}",
                                    callback_data=f"auc:quick_bid:{auction_id}:{next_min}",
                                )
                            )
                        else:
                            new_row.append(btn)
                    updated_rows.append(new_row)
                await message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=updated_rows)
                )
        elif next_min is not None:
            await message.edit_reply_markup(
                reply_markup=build_auction_quick_bid_kb(auction_id, next_min)
            )
    except Exception as e_ui:
        if "message is not modified" not in str(e_ui).lower():
            logger.debug(f"quick_bid UI refresh skipped for #{auction_id}: {e_ui}")


def build_auction_quick_bid_kb(auc_id: int, next_min: int | float) -> InlineKeyboardMarkup:
    """Builds a 1-tap inline quick-bid keyboard for auction announcements & reminders."""
    amt = max(1, int(math.ceil(float(next_min))))
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"💸 Ставка {format_shekels(amt)}",
            callback_data=f"auc:quick_bid:{int(auc_id)}:{amt}",
        ),
        InlineKeyboardButton(text="🏛 Все лоты", callback_data="auc_page:1"),
    ]])


def build_auction_list_kb(
    page: int,
    total_pages: int,
    page_auctions: Optional[List[Dict[str, Any]]] = None,
) -> InlineKeyboardMarkup:
    """Генерирует клавиатуру быстрых ставок, пагинации и хаб-навигации для активных аукционов."""
    rows: List[List[InlineKeyboardButton]] = []
    if page_auctions:
        quick_btns: List[InlineKeyboardButton] = []
        for auc in page_auctions[:4]:
            aid = int(auc.get("id") or auc.get("auction_id") or 0)
            if aid <= 0:
                continue
            n_min = _compute_auction_next_min(auc)
            quick_btns.append(
                InlineKeyboardButton(
                    text=f"💸 #{aid}: {format_shekels(n_min)}",
                    callback_data=f"auc:quick_bid:{aid}:{n_min}",
                )
            )
        for i in range(0, len(quick_btns), 2):
            rows.append(quick_btns[i:i + 2])

    if total_pages > 1:
        nav_row: List[InlineKeyboardButton] = []
        if page > 1:
            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"auc_page:{page-1}"))
        else:
            nav_row.append(InlineKeyboardButton(text="◀️", callback_data="auc_noop"))

        nav_row.append(InlineKeyboardButton(text=f"Стр. {page}/{total_pages}", callback_data=f"auc_page:{page}"))

        if page < total_pages:
            nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"auc_page:{page+1}"))
        else:
            nav_row.append(InlineKeyboardButton(text="▶️", callback_data="auc_noop"))
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="🛒 В Барахолку (/market)", callback_data="market_main_hub"),
        InlineKeyboardButton(text="🏦 Банк Абу (/bank)", callback_data="bank_main_hub"),
    ])
    rows.append([
        InlineKeyboardButton(text="💼 Биржа (/work)", callback_data="work_main_hub"),
        InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# =============================================================================
# 1. /auction HANDLER
# =============================================================================

@auction_router.message(F.text.regexp(r"^/(auction|auctions|аукцион)(?:@\w+)?(?:\s|$)", flags=re.IGNORECASE))
async def cmd_auction(message: types.Message, board_id: str | None = None, **kwargs):
    """
    Displays active auctions or allows creating lots via /auction create.
    """
    board_id = board_id or (message.board_id if isinstance(getattr(message, "board_id", None), str) else "b")
    user_id = message.from_user.id if message.from_user else 0
    text_val = (message.text or "").strip()
    parts = text_val.split(maxsplit=5)
    db = await get_pool()

    # /auction cancel <auction_id>
    if len(parts) >= 3 and parts[1].lower() in ("cancel", "отмена", "отменить"):
        from common.config import ADMIN_IDS
        if user_id not in ADMIN_IDS:
            await message.reply("❌ Отменять аукционы могут только администраторы.")
            return
        try:
            auc_id = int(parts[2])
        except ValueError:
            await message.reply("❌ Неверный ID аукциона.")
            return
        res = await cancel_auction(db, auc_id)
        if not res.get("ok"):
            await message.reply(f"❌ Ошибка отмены аукциона: {html.escape(str(res.get('error')))}")
            return
        ref_txt = f"\nЛидеру <b>{generate_anon_name(res.get('refunded_to'))}</b> возвращено {format_shekels(res.get('refunded_amount') or 0)} из эскроу." if res.get("refunded_to") else ""
        await message.reply(f"🛑 <b>Аукцион #{auc_id} успешно отменен!</b>{ref_txt}", parse_mode="HTML")
        return

    # /auction create <lot_type> <start_price> <min_step> <duration_hours> <title>
    if len(parts) >= 6 and parts[1].lower() == "create":
        from common.config import ADMIN_IDS
        if user_id not in ADMIN_IDS:
            await message.reply("❌ Создавать аукционы могут только администраторы.")
            return
        lot_type = parts[2].lower().strip()
        if lot_type not in ALLOWED_AUCTION_LOT_TYPES:
            allowed_str = ", ".join(f"<code>{lt}</code>" for lt in sorted(ALLOWED_AUCTION_LOT_TYPES))
            await message.reply(
                "❌ Нет такого рабочего типа лота (пины и прозвища выпилены нахуй).\n"
                f"Доступные хаос-лоты: {allowed_str}",
                parse_mode="HTML",
            )
            return
        try:
            start_price = float(parts[3])
            min_step = float(parts[4])
            raw_hours = parts[5].split()[0]
            duration_hours = float(raw_hours)
            title = " ".join(parts[5].split()[1:]) if len(parts[5].split()) > 1 else f"Лот {lot_type}"
            duration_sec = duration_hours * 3600.0
            if start_price < 1.0 or min_step < 1.0 or duration_sec < 60.0 or duration_sec > 30 * 86400:
                raise ValueError("Параметры вне допустимого диапазона (мин. цена 1 ₪, мин. шаг 1 ₪, длительность от 0.02 до 720 ч).")
        except ValueError as err_val:
            await message.reply(
                f"❌ Неверные параметры: {html.escape(str(err_val))}\n"
                "Формат: <code>/auction create &lt;lot_type&gt; &lt;start_price&gt; &lt;min_step&gt; &lt;duration_hours&gt; &lt;title&gt;</code>"
            )
            return

        lot_desc = LOT_TYPE_DEFAULT_DESCRIPTIONS.get(lot_type, f"Лот борды: {title}")
        try:
            auc_id = await create_auction(
                db, lot_type, title, lot_desc, start_price, min_step, duration_sec, board_id
            )
        except ValueError as err_create:
            await message.reply(f"❌ Ошибка создания аукциона: {html.escape(str(err_create))}", parse_mode="HTML")
            return

        ann_body = format_auction_start_announcement(
            auc_id=auc_id,
            lot_type=lot_type,
            title=title,
            description=lot_desc,
            start_price=start_price,
            min_bid_step=min_step,
            duration_sec=duration_sec,
            include_header=False,
        )
        await message.reply(
            f"🏛️ <b>Аукцион #{auc_id} успешно создан!</b>\n\n{ann_body}",
            reply_markup=build_auction_quick_bid_kb(auc_id, start_price),
            parse_mode="HTML",
        )
        return

    # Normal listing of active auctions with safe pagination (max 4 per page, under 4096 chars)
    raw_page = 1
    if len(parts) >= 2 and parts[1].isascii() and parts[1].isdecimal():
        raw_page = int(parts[1])
    elif len(parts) >= 3 and parts[1].lower() in ("page", "стр", "страница") and parts[2].isascii() and parts[2].isdecimal():
        raw_page = int(parts[2])

    auctions = await get_active_auctions(db, board_id)
    if not auctions:
        kb = build_auction_list_kb(1, 1)
        from common.config import ADMIN_IDS
        if user_id in ADMIN_IDS:
            allowed_str = ", ".join(f"<code>{lt}</code>" for lt in sorted(ALLOWED_AUCTION_LOT_TYPES))
            empty_hint = (
                "Жди суточный автозапуск или создай лот вручную (админ):\n"
                "<code>/auction create &lt;lot_type&gt; &lt;start_price&gt; &lt;step&gt; &lt;hours&gt; &lt;title&gt;</code>\n\n"
                f"Рабочие хаос-лоты: {allowed_str}"
            )
        else:
            empty_hint = (
                "На анонимной борде мы, блядь, не торгуем пинами, прозвищами и цацками — только рабочий хаос:\n"
                "• <b>Анонимный разъёб от Киберчеда</b> (<code>/chad_hit</code>)\n"
                "• <b>Дипломатический паспорт</b> (72ч иммунитета)\n"
                "• <b>Ящик огнетушителей ОБЭП</b> (×3)\n"
                "• <b>Контрабандный мешок кейсов</b> (3× Сейф + 5× Пакет)\n\n"
                "Новые флеш-торги (на 3 ч., старт 1 800–5 000 ₪) запускаются сами раз в сутки — заглядывай позже.\n"
                "Пока ждёшь лот: <code>/whale_safe</code> (Сейф Олигарха, 70% сжигания) • "
                "<code>/raid_oligarch</code> (рейд ОБЭП) • <code>/market</code> (P2P сделки)\n"
                "Как стартует, тапай и копируй: <code>/bid &lt;ID&gt; &lt;сумма&gt;</code>\n"
                "<i>Перебили ставку — 100% депозита прилетает обратно сразу, без наёбки.</i>"
            )
        await message.reply(
            f"🏛️ <b>АУКЦИОННЫЙ ДОМ ДВАЧА</b>\n\n"
            f"Сейчас нет активных торгов.\n"
            f"{empty_hint}",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return

    per_page = 4
    total_count = len(auctions)
    total_pages = max(1, math.ceil(total_count / per_page))
    page = max(1, min(raw_page, total_pages))
    start_idx = (page - 1) * per_page
    page_auctions = auctions[start_idx:start_idx + per_page]

    out_text = _format_auction_listing_text(page_auctions, page, total_pages, total_count)

    kb = build_auction_list_kb(page, total_pages, page_auctions=page_auctions)
    await message.reply(out_text, reply_markup=kb, parse_mode="HTML")


# =============================================================================
# 2. /bid HANDLER
# =============================================================================

@auction_router.callback_query(F.data.startswith("auc_page:"))
async def cb_auction_page(callback: types.CallbackQuery):
    """Пагинация активных аукционов через инлайн-кнопки."""
    from common.bot_helpers import safe_callback_answer, render_menu_transition
    answered = False
    try:
        raw_page = callback.data.split(":", 1)[1]
        page = int(raw_page) if (raw_page.isascii() and raw_page.isdecimal()) else 1
        board_id = "b"
        if callback.message and isinstance(getattr(callback.message, "board_id", None), str):
            board_id = callback.message.board_id or "b"
        db = await get_pool()
        auctions = await get_active_auctions(db, board_id)
        if not auctions:
            await safe_callback_answer(
                callback,
                "⏳ Активных торгов сейчас нет. Новый флеш-лот (3 ч., от 1 800 ₪) откроется сам — пока загляни в /market, /whale_safe или /raid_oligarch!",
                show_alert=True,
            )
            answered = True
            return

        per_page = 4
        total_count = len(auctions)
        total_pages = max(1, math.ceil(total_count / per_page))
        page = max(1, min(page, total_pages))
        start_idx = (page - 1) * per_page
        page_auctions = auctions[start_idx:start_idx + per_page]

        out_text = _format_auction_listing_text(page_auctions, page, total_pages, total_count)

        kb = build_auction_list_kb(page, total_pages, page_auctions=page_auctions)
        await render_menu_transition(callback, out_text, kb, category="shop", prefer_banner=False)
    finally:
        if not answered:
            await safe_callback_answer(callback)


@auction_router.callback_query(F.data == "auc_noop")
async def cb_auc_noop(callback: types.CallbackQuery):
    from common.bot_helpers import safe_callback_answer
    await safe_callback_answer(callback)


@auction_router.callback_query(F.data.startswith("auc:quick_bid:"))
async def cb_auction_quick_bid(callback: types.CallbackQuery, board_id: str | None = None):
    """1-tap atomic bid handler for inline button auc:quick_bid:<lot_id>:<amount>."""
    from common.bot_helpers import safe_callback_answer, check_user_is_muted, _get_user_active_items
    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.spam_filter import is_user_in_memory_shadow_muted

    user_id = callback.from_user.id if callback.from_user else 0
    if not user_id:
        await safe_callback_answer(callback, "⚠️ Не удалось определить пользователя.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await safe_callback_answer(callback, "⚠️ Некорректная кнопка ставки.", show_alert=True)
        return
    try:
        auction_id = int(parts[2])
        bid_amount = float(parts[3])
        if auction_id <= 0 or math.isnan(bid_amount) or math.isinf(bid_amount) or bid_amount <= 0:
            raise ValueError("invalid")
    except (ValueError, OverflowError):
        await safe_callback_answer(callback, "⚠️ Некорректные параметры ставки.", show_alert=True)
        return

    eff_board = board_id or (
        callback.message.board_id
        if callback.message and isinstance(getattr(callback.message, "board_id", None), str)
        else "b"
    )
    db = await get_pool()

    if (
        is_user_in_memory_shadow_muted(user_id, eff_board)
        or await check_db_shadow_muted(user_id, eff_board, db=db)
        or await check_user_is_muted(db, user_id, eff_board)
    ):
        await safe_callback_answer(callback, "🔇 Замученным нельзя делать ставки на аукционе.", show_alert=True)
        return

    try:
        async with db.execute("SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?", (user_id,)) as iso_c:
            iso_row = await iso_c.fetchone()
            if iso_row and iso_row[0]:
                await safe_callback_answer(
                    callback,
                    "🧘 В режиме самоизоляции ставки на аукционе заблокированы.",
                    show_alert=True,
                )
                return
    except Exception:
        pass

    try:
        s_items = await _get_user_active_items(db, user_id, eff_board)
        if int(s_items.get("wanted_stars", 0) or 0) >= 5:
            await safe_callback_answer(
                callback,
                "🚨 Розыск 5★! Операции на аукционе заблокированы.",
                show_alert=True,
            )
            return
    except Exception:
        pass

    deb_ok, deb_err = check_bid_debounce(user_id)
    if not deb_ok:
        await safe_callback_answer(callback, deb_err, show_alert=True)
        return

    user_name = generate_anon_name(user_id)
    try:
        async with auction_bid_in_flight_guard(user_id):
            res = await place_auction_bid(db, auction_id, user_id, user_name, bid_amount, eff_board)
    except AuctionBidInFlightError as err_inflight:
        await safe_callback_answer(callback, str(err_inflight), show_alert=True)
        return

    if not res.get("ok"):
        err_msg = str(res.get("error") or "Ставка не прошла.")
        if res.get("code") == "bid_too_low":
            raw_min = res.get("min_required")
            stale_next = int(math.ceil(float(raw_min))) if isinstance(raw_min, (int, float)) and raw_min >= 1 else None
            await _refresh_auction_message_ui(callback.message, db, eff_board, auction_id, next_min=stale_next)
        await safe_callback_answer(callback, f"❌ {err_msg}"[:190], show_alert=True)
        return

    raw_step = res.get("min_bid_step")
    if not isinstance(raw_step, (int, float)) or isinstance(raw_step, bool) or raw_step < 1:
        raw_step = 1000.0
        try:
            async with db.execute("SELECT min_bid_step FROM Auctions WHERE id = ?", (auction_id,)) as sc:
                s_row = await sc.fetchone()
                if s_row and isinstance(s_row[0], (int, float)) and s_row[0] >= 1:
                    raw_step = float(s_row[0])
        except Exception:
            pass
    next_min = int(math.ceil(bid_amount + float(raw_step)))

    # Notify outbid leader outside db_transaction (strictly mask isolated leader tag)
    prev_winner_id = res.get("previous_winner")
    if prev_winner_id and callback.bot is not None:
        leader_is_iso = await _is_user_isolated_db(db, int(user_id))
        public_leader_name = "Анон" if leader_is_iso else user_name
        outbid_text = format_outbid_notification(
            auction_id=auction_id,
            lot_title=res.get("title", f"Лот #{auction_id}"),
            refunded_amount=res.get("previous_bid", 0.0),
            new_bid=bid_amount,
            new_leader_name=public_leader_name,
            min_bid_step=raw_step,
        )
        try:
            await callback.bot.send_message(
                chat_id=prev_winner_id,
                text=outbid_text,
                reply_markup=build_auction_quick_bid_kb(auction_id, next_min),
                parse_mode="HTML",
            )
        except Exception as e_outbid:
            logger.debug(f"Failed to dispatch quick_bid outbid notification to {prev_winner_id}: {e_outbid}")

    snipe_note = " • Анти-снайп +5м!" if res.get("extended") else ""
    await safe_callback_answer(
        callback,
        f"🔨 Ставка {format_shekels(bid_amount)} принята! Ты лидер #{auction_id}.{snipe_note}"[:190],
        show_alert=True,
    )

    await _refresh_auction_message_ui(callback.message, db, eff_board, auction_id, next_min=next_min)


@auction_router.message(F.text.regexp(r"^/(bid|auction_bid|ставка)(?:@\w+)?(?:\s|$)", flags=re.IGNORECASE))
async def cmd_bid(message: types.Message, board_id: str | None = None, **kwargs):
    """
    Places an atomic bid on an active auction.
    """
    board_id = board_id or (message.board_id if isinstance(getattr(message, "board_id", None), str) else "b")
    user_id = message.from_user.id
    from common.anon_identity import generate_anon_name
    user_name = generate_anon_name(user_id)
    parts = (message.text or "").split()

    db = await get_pool()

    # Мут-гард
    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted
    if await check_db_shadow_muted(user_id, board_id, db=db) or await check_user_is_muted(db, user_id, board_id):
        await message.reply("🔇 Замученным нельзя делать ставки на аукционе.")
        return

    # Самоизоляция (по всем доскам)
    try:
        async with db.execute("SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?", (user_id,)) as iso_c:
            iso_row = await iso_c.fetchone()
            if iso_row and iso_row[0]:
                await message.reply("🧘 Вы находитесь в режиме самоизоляции. Ставки на аукционе заблокированы (капитал заморожен).", parse_mode="HTML")
                return
    except Exception:
        pass

    # Розыск 5★
    try:
        from common.bot_helpers import _get_user_active_items
        s_items = await _get_user_active_items(db, user_id, board_id)
        if int(s_items.get("wanted_stars", 0) or 0) >= 5:
            await message.reply(
                "🚨 <b>СЛУЖБА ФИНАНСОВОГО МОНИТОРИНГА АБУ:</b>\n"
                "Вы находитесь в федеральном розыске (5★)! Все аукционные операции заблокированы полицией.\n"
                "Сбросьте розыск через взятку (<code>/bribe_cop</code>) или отсидите срок!",
                parse_mode="HTML"
            )
            return
    except Exception as e:
        logger.warning(f"Error checking wanted status in cmd_bid: {e}")

    if len(parts) < 3:
        live_hints = ""
        try:
            active_now = await get_active_auctions(db, board_id)
            if isinstance(active_now, list) and active_now:
                hint_lines = []
                for auc in active_now[:3]:
                    has_w = bool(auc.get("current_winner_id"))
                    base_p = auc.get("start_price", auc.get("current_bid", 0))
                    n_min = int(math.ceil(float((auc["current_bid"] + auc["min_bid_step"]) if has_w else base_p)))
                    hint_lines.append(f"• {html.escape(str(auc['title']))}: <code>/bid {auc['id']} {n_min}</code>")
                live_hints = "\n\n🔥 <b>Сейчас в торгах (тап для копирования):</b>\n" + "\n".join(hint_lines)
        except Exception:
            pass
        if not live_hints:
            live_hints = "\n\nПример: <code>/bid 1 60000</code>"
        await message.reply(
            "⚠️ <b>Как делать ставку:</b>\n"
            f"<code>/bid &lt;ID аукциона&gt; &lt;сумма шекелей&gt;</code>{live_hints}\n\n"
            "Все активные лоты: <code>/auction</code>",
            parse_mode="HTML",
        )
        return

    try:
        auction_id = int(parts[1])
        bid_amount = float(parts[2])
        if math.isnan(bid_amount) or math.isinf(bid_amount) or bid_amount <= 0:
            await message.reply("❌ Ставка должна быть положительным числом!")
            return
    except (ValueError, OverflowError):
        await message.reply("❌ ID аукциона и сумма ставки должны быть числами!")
        return

    db = await get_pool()
    deb_ok, deb_err = check_bid_debounce(user_id)
    if not deb_ok:
        await message.reply(deb_err)
        return
    try:
        async with auction_bid_in_flight_guard(user_id):
            res = await place_auction_bid(db, auction_id, user_id, user_name, bid_amount, board_id)
    except AuctionBidInFlightError as err_inflight:
        await message.reply(str(err_inflight))
        return

    if not res.get("ok"):
        err_msg = html.escape(str(res.get('error', 'Неизвестная ошибка')))
        await message.reply(
            f"❌ <b>Ставка отклонена:</b> {err_msg}\n"
            "👉 Актуальные лоты и мин. ставки: <code>/auction</code>\n"
            "💡 Деньги в банке? Сними через <code>/bank</code> или заработай на <code>/work</code>.",
            reply_markup=_build_auction_error_kb(),
            parse_mode="HTML",
        )
        return

    snipe_txt = (
        f"\n\n{format_anti_sniping_notice(300)}"
        if res.get("extended") else ""
    )
    prev_winner_id_msg = res.get("previous_winner")
    if prev_winner_id_msg:
        prev_is_iso = await _is_user_isolated_db(db, int(prev_winner_id_msg))
        prev_label = "Анон" if prev_is_iso else generate_anon_name(prev_winner_id_msg)
        prev_txt = (
            f"\n\n🔄 <b>Авто-возврат депозита:</b> Бывшему лидеру <b>{prev_label}</b> "
            f"все 100% депозита улетели обратно на баланс — Абу не зажал ни гроша."
        )
    else:
        prev_txt = ""

    # Уведомление предыдущему лидеру о перебитии ставки и 100% эскроу-возврате
    if res.get("previous_winner"):
        prev_winner_id = res["previous_winner"]
        refunded_amt = res.get("previous_bid", 0.0)
        lot_title = res.get("title", f"Лот #{auction_id}")
        raw_step = res.get("min_bid_step")
        if not isinstance(raw_step, (int, float)):
            raw_step = 1000
            try:
                async with db.execute("SELECT min_bid_step FROM Auctions WHERE id = ?", (auction_id,)) as sc:
                    s_row = await sc.fetchone()
                    if s_row and isinstance(s_row[0], (int, float)) and s_row[0] >= 1:
                        raw_step = s_row[0]
            except Exception:
                pass
        leader_is_iso = await _is_user_isolated_db(db, int(user_id))
        next_min_bid = int(math.ceil(bid_amount + float(raw_step)))
        outbid_text = format_outbid_notification(
            auction_id=auction_id,
            lot_title=lot_title,
            refunded_amount=refunded_amt,
            new_bid=bid_amount,
            new_leader_name="Анон" if leader_is_iso else user_name,
            min_bid_step=raw_step,
        )
        try:
            await message.bot.send_message(
                chat_id=prev_winner_id,
                text=outbid_text,
                reply_markup=build_auction_quick_bid_kb(auction_id, next_min_bid),
                parse_mode="HTML",
            )
        except Exception as e_outbid:
            logger.debug(f"Failed to dispatch outbid notification to {prev_winner_id}: {e_outbid}")

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🏛 Все лоты", callback_data="auc_page:1"),
            InlineKeyboardButton(text="🛒 Барахолка", callback_data="market_main_hub"),
        ],
        [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
    ])
    await message.reply(
        f"🔨 <b>СТАВКА ПРИНЯТА!</b>\n\n"
        f"Аукцион: <b>#{auction_id}</b>\n"
        f"Твоя ставка: <code>{format_shekels(bid_amount)}</code>\n"
        f"Статус: <b>Лидер аукциона 👑</b>\n"
        f"Лоты и таймер: <code>/auction</code>"
        f"{prev_txt}{snipe_txt}",
        reply_markup=kb,
        parse_mode="HTML"
    )


# =============================================================================
# 3. /whale_safe HANDLER
# =============================================================================

@auction_router.message(F.text.regexp(r"^/(whale_safe|whale|сейф_олигарха)(?:@\w+)?(?:\s|$)", flags=re.IGNORECASE))
async def cmd_whale_safe(message: types.Message, board_id: str | None = None, **kwargs):
    """
    Purchases and opens a Whale Safe (Сейф Олигарха).
    """
    board_id = board_id or (message.board_id if isinstance(getattr(message, "board_id", None), str) else "b")
    user_id = message.from_user.id
    db = await get_pool()

    # Enforce shadow-mute & self-isolation parity with /deposit, /bid, /raid_oligarch
    from common.database import is_shadow_muted as check_db_shadow_muted
    if await check_db_shadow_muted(user_id, board_id, db=db):
        return
    if await _is_user_isolated_db(db, user_id):
        await message.reply("🧘 В режиме самоизоляции покупка Сейфа Олигарха заблокирована.", parse_mode="HTML")
        return

    res = await buy_whale_safe(db, user_id, board_id)

    if not res.get("ok"):
        err_msg = html.escape(str(res.get('error', 'Ошибка покупки')))
        await message.reply(
            f"❌ <b>Покупка отклонена:</b> {err_msg}",
            reply_markup=_build_whale_safe_kb(),
            parse_mode="HTML",
        )
        return

    rec_str = f"\n\n{res['recycle_note']}" if res.get("recycle_note") else ""
    safe_tier = html.escape(str(res.get('tier', '')))
    safe_title = html.escape(str(res.get('title', '')))
    safe_desc = html.escape(str(res.get('desc', '')))
    text = (
        f"🐋 <b>СЕЙФ ОЛИГАРХА ВЗЛОМАН!</b>\n\n"
        f"🌟 <b>Тир:</b> {safe_tier}\n"
        f"🎁 <b>Награда:</b> <b>{safe_title}</b>\n"
        f"📝 <i>{safe_desc}</i>{rec_str}\n\n"
        f"🔥 <i>70% стоимости ({format_shekels(res['burned_to_abu'])}) навсегда сожжено в Фонд Яхты Абу!</i>\n"
        f"Твой новый баланс: <code>{format_shekels(res['new_balance'])}</code>"
    )
    await message.reply(text, reply_markup=_build_whale_safe_kb(), parse_mode="HTML")

    # Рассылка редких дропов на доску и в новостной канал «Тгач Новости»
    tier_upper = str(res.get('tier', '')).upper()
    if "ЛОХ" not in tier_upper and "ТРОЛЛИНГ" not in tier_upper:
        winner_is_iso = await _is_user_isolated_db(db, user_id)
        winner_anon_lbl = "Анон" if winner_is_iso else f"Анон [{get_anon_id(user_id)}]"
        winner_anon_short = "Анон" if winner_is_iso else get_anon_id(user_id)
        try:
            from common.board_lore import record_lore_event
            _ws_title = str(res.get("title") or "редкий дроп")[:60]
            record_lore_event(
                board_id,
                "whale_safe",
                f"вскрыл сейф олигарха ({res.get('tier', '')}): {_ws_title}",
                anon_label=winner_anon_lbl,
                user_id=user_id if user_id > 0 else None,
            )
        except Exception:
            pass
        try:
            from event_push_engine import push_whale_drop
            spawn_task(push_whale_drop(
                bot=message.bot,
                board_id=board_id,
                winner_anon_id=winner_anon_short,
                tier_name=res['tier'],
                item_title=res.get('title', 'Сейф Китов'),
                burned_to_abu=res.get('burned_to_abu', 0),
                exclude_uid=user_id,
            ))
        except Exception as e_push:
            logger.debug(f"Whale drop push failed: {e_push}")

        try:
            from news_channel_publisher import publish_whale_safe_rare_drop
            spawn_task(publish_whale_safe_rare_drop(
                bot=message.bot,
                user_id=user_id,
                tier_name=res['tier'],
                item_title=res.get('title', 'Сейф Китов'),
                burned_to_abu=res.get('burned_to_abu', 0),
                desc=res.get('desc', ''),
            ))
        except Exception as e_news:
            logger.debug(f"Whale drop news publish failed: {e_news}")


# =============================================================================
# 4. /raid_oligarch & LOBBY HANDLERS
# =============================================================================

@auction_router.message(F.text.regexp(r"^/(raid_oligarch|раскулачить|raid|рейд)(?:@\w+)?(?:\s|$)", flags=re.IGNORECASE))
async def cmd_raid_oligarch(message: types.Message, board_id: str | None = None, **kwargs):
    """
    Initiates or executes a collaborative proletarian raid against an oligarch.
    """
    board_id = board_id or (message.board_id if isinstance(getattr(message, "board_id", None), str) else "b")
    user_id = message.from_user.id
    text_val = (message.text or "").strip()
    parts = text_val.split()
    db = await get_pool()

    # Check target from reply (resolve anon PostCopies -> Posts author_id first!)
    target_id = None
    if message.reply_to_message:
        try:
            async with db.execute(
                "SELECT Posts.author_id FROM PostCopies JOIN Posts ON PostCopies.post_num = Posts.post_num "
                "WHERE PostCopies.recipient_id = ? AND PostCopies.message_id = ? LIMIT 1",
                (user_id, message.reply_to_message.message_id),
            ) as pc_cur:
                pc_row = await pc_cur.fetchone()
                if pc_row and pc_row[0] and int(pc_row[0]) > 0:
                    target_id = int(pc_row[0])
        except Exception:
            pass
        if target_id is None and message.reply_to_message.from_user and not message.reply_to_message.from_user.is_bot:
            target_id = message.reply_to_message.from_user.id

    # Check if voter IDs supplied directly in arguments
    provided_voters: List[int] = []
    if len(parts) > 1:
        # Check comma-separated: /raid_oligarch 1,2,3,4,5 [target_id]
        raw_voters = parts[1].split(",")
        if len(raw_voters) >= 5:
            try:
                provided_voters = [int(v.strip()) for v in raw_voters if v.strip()]
                if len(parts) > 2 and parts[2].isascii() and parts[2].isdecimal():
                    target_id = int(parts[2])
            except ValueError:
                provided_voters = []
        elif len(parts) >= 6:
            # /raid_oligarch 101 102 103 104 105 [target_id]
            try:
                provided_voters = [int(x) for x in parts[1:6]]
                if len(parts) >= 7 and parts[6].isascii() and parts[6].isdecimal():
                    target_id = int(parts[6])
            except ValueError:
                provided_voters = []

    # Enforce caller mute and self-isolation guards for both direct and lobby raids
    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted
    if await check_db_shadow_muted(user_id, board_id, db=db) or await check_user_is_muted(db, user_id, board_id):
        await message.reply("🔇 Замученным нельзя участвовать в рейдах ОБЭП.")
        return

    try:
        async with db.execute("SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?", (user_id,)) as iso_c:
            iso_row = await iso_c.fetchone()
            if iso_row and iso_row[0]:
                await message.reply("🧘 Вы находитесь в режиме самоизоляции. Участие в рейдах ОБЭП заблокировано.", parse_mode="HTML")
                return
    except Exception:
        pass

    if len(provided_voters) >= 5:
        from common.config import ADMIN_IDS
        if user_id not in ADMIN_IDS:
            await message.reply(
                "❌ Прямой запуск рейда по списку ID доступен только администраторам. "
                "Используй интерактивное лобби: <code>/raid_oligarch</code>",
                parse_mode="HTML",
            )
            return
        res = await execute_oligarch_raid(
            db, provided_voters, target_id, board_id,
            max_voter_wealth=RAID_PROLETARIAN_MAX_WEALTH,
        )
        if not res.get("ok"):
            await message.reply(f"❌ <b>Рейд не удался:</b> {html.escape(str(res.get('error')))}")
            return

        from common.anon_identity import generate_anon_name
        tgt_is_iso = await _is_user_isolated_db(db, int(res['target_id']))
        oligarch_name = "Анон" if tgt_is_iso else generate_anon_name(res['target_id'])
        await message.reply(
            f"☭ <b>РАСКУЛАЧИВАНИЕ ОЛИГАРХА {oligarch_name} ЗАВЕРШЕНО!</b>\n\n"
            f"💰 Конфисковано: <b>{res['confiscated']:,.0f} ₪</b> (10% капитала)\n"
            f"🔥 Сожжено в Фонд Яхты Абу (70%): <b>{res['burned_to_abu']:,.0f} ₪</b>\n"
            f"🛠️ Распределено 5 работягам (30%): <b>{res['distributed_total']:,.0f} ₪</b>\n"
            f"💵 Доля каждого участника: <b>+{res['per_voter']:,.0f} ₪</b>\n\n"
            f"<i>«Экспроприация экспроприаторов прошла успешно!»</i>"
        )
        return

    # Check target not self
    if target_id is not None and target_id == user_id:
        await message.reply("❌ Олигарх не может организовать рейд против самого себя!")
        return

    # Proletarian qualification check for initiator
    is_ok, reason = await check_raid_proletarian(db, user_id)
    if not is_ok:
        rej_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🏦 Банк Абу", callback_data="bank_main_hub"),
                InlineKeyboardButton(text="💼 Биржа (/work)", callback_data="work_main_hub"),
            ],
            [
                InlineKeyboardButton(text="🏛 Аукцион", callback_data="auc_page:1"),
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ],
        ])
        await message.reply(
            f"❌ <b>Ты не можешь объявить рейд ОБЭП!</b>\n{html.escape(str(reason))}",
            reply_markup=rej_kb,
            parse_mode="HTML",
        )
        return

    required_crew = await get_required_raid_crew(db, board_id)

    # Check active raid in this chat and create lobby atomically under _raid_lock
    now_ts = time.time()
    raid_id = uuid.uuid4().hex[:8]
    async with _raid_lock:
        for r_id, r_info in list(_ACTIVE_RAIDS.items()):
            if r_info.get("chat_id") == message.chat.id and (now_ts - r_info.get("created_at", 0) < 600):
                cnt = len(r_info.get("voters", []))
                req_c = int(r_info.get("required_crew", RAID_DEFAULT_CREW))
                await message.reply(f"⚠️ В этом чате уже идет сбор рабочего рейда ОБЭП ({cnt}/{req_c})! Присоединяйся к нему по кнопке выше.")
                return

        # Interactive Raid Lobby
        _ACTIVE_RAIDS[raid_id] = {
            "voters": [user_id],
            "target_id": target_id,
            "board_id": board_id,
            "created_at": now_ts,
            "chat_id": message.chat.id,
            "required_crew": required_crew,
        }

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🚩 Вступить в рейд ОБЭП (1/{required_crew})", callback_data=f"raid_join_{raid_id}")],
        [
            InlineKeyboardButton(text="🏦 Банк Абу", callback_data="bank_main_hub"),
            InlineKeyboardButton(text="🏛 Аукцион", callback_data="auc_page:1"),
        ],
        [InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main")],
    ])

    from common.anon_identity import generate_anon_name
    target_is_iso = bool(target_id and await _is_user_isolated_db(db, int(target_id)))
    tgt_str = (
        "Олигарх: <b>Анон</b>"
        if target_is_iso
        else (f"Олигарх: <b>{generate_anon_name(target_id)}</b>" if target_id else "Самый богатый олигарх борды")
    )
    await message.reply(
        f"☭ <b>ОБЪЯВЛЕН НАРОДНЫЙ РЕЙД ОБЭП (/raid_oligarch)!</b>\n\n"
        f"🎯 <b>Цель:</b> {tgt_str}\n"
        f"Требования к работягам: баланс &lt; {RAID_PROLETARIAN_MAX_WEALTH:,.0f} ₪ и &gt;= {RAID_MIN_POSTS} постов.\n"
        f"Добыча: 10% капитала цели (макс 1,000,000 ₪).\n"
        f"70% сжигается в Фонд Яхты Абу, 30% делится поровну между {required_crew} участниками!\n\n"
        f"Собрано пролетариев: <b>1/{required_crew}</b>",
        reply_markup=kb
    )

    # Пуш-уведомление о начале рейда активным юзерам доски
    try:
        import inspect as _inspect
        from event_push_engine import push_raid_oligarch
        from common.anon_identity import get_anon_id
        db_push = await get_pool()
        oligarch_bal = 0.0
        push_target_id = target_id
        if push_target_id:
            oligarch_bal = await _get_user_total_wealth_db(db_push, int(push_target_id))
        else:
            push_target_id, oligarch_bal = await _find_top_oligarch_wealth_db(db_push, exclude_user_id=user_id)
        push_target_is_iso = bool(push_target_id and await _is_user_isolated_db(db_push, int(push_target_id)))
        oligarch_anon = "Анон" if push_target_is_iso else (get_anon_id(push_target_id) if push_target_id else "???")
        crew_div = max(1, int(required_crew))
        potential_loot = min(int(oligarch_bal * 0.10 * 0.30 / crew_div), int(300_000 / crew_div))
        _push_kwargs = {
            "bot": message.bot,
            "board_id": board_id,
            "oligarch_anon_id": oligarch_anon,
            "oligarch_balance": int(round(oligarch_bal)),
            "potential_loot": potential_loot,
            "exclude_uid": user_id,
        }
        _sig_params = _inspect.signature(push_raid_oligarch).parameters
        _accepts_var_kw = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig_params.values())
        if _accepts_var_kw or "reply_markup" in _sig_params:
            _push_kwargs["reply_markup"] = kb
        if _accepts_var_kw or "start_payload" in _sig_params:
            _push_kwargs["start_payload"] = f"raid_{raid_id}"
        spawn_task(push_raid_oligarch(**_push_kwargs), name=f"raid_push_{raid_id}")
    except Exception:
        pass


@auction_router.callback_query(F.data.startswith("raid_join_"))
async def cb_raid_join(callback: types.CallbackQuery):
    """
    Handles joining an active raid lobby.
    Thread-safe, resilient against caption/photo cards and detailed feedback.
    Prunes stale lobbies and guards against oligarch self-sabotage and bank deposit evasion.
    """
    from common.bot_helpers import safe_callback_answer
    answered = False
    try:
        raid_id = callback.data.replace("raid_join_", "")
        now_ts = time.time()
        async with _raid_lock:
            # Prune stale raids older than 3600 seconds to prevent unbounded memory growth
            stale_keys = [k for k, v in _ACTIVE_RAIDS.items() if now_ts - v.get("created_at", now_ts) > 3600]
            for k in stale_keys:
                _ACTIVE_RAIDS.pop(k, None)

            raid = _ACTIVE_RAIDS.get(raid_id)
            if not raid:
                await safe_callback_answer(callback, "⏳ Рейд уже завершен или истек!", show_alert=True)
                answered = True
                return

            user_id = callback.from_user.id if callback.from_user else 0
            if not user_id:
                await safe_callback_answer(callback, "⚠️ Не удалось определить пользователя.", show_alert=True)
                answered = True
                return
            if raid.get("target_id") and user_id == raid["target_id"]:
                await safe_callback_answer(callback, "❌ Олигарх не может участвовать в рейде против самого себя!", show_alert=True)
                answered = True
                return

            required_crew = int(raid.get("required_crew", RAID_DEFAULT_CREW))
            if user_id in raid["voters"]:
                await safe_callback_answer(callback, f"⚠️ Ты уже в строю! Собрано: {len(raid['voters'])}/{required_crew}", show_alert=True)
                answered = True
                return

        db = await get_pool()
        raid_board = str(raid.get("board_id") or "b")
        from common.bot_helpers import check_user_is_muted
        from common.database import is_shadow_muted as check_db_shadow_muted
        from common.spam_filter import is_user_in_memory_shadow_muted
        if is_user_in_memory_shadow_muted(user_id, raid_board) or await check_db_shadow_muted(user_id, raid_board, db=db):
            await safe_callback_answer(callback)
            answered = True
            return
        if await check_user_is_muted(db, user_id, raid_board):
            await safe_callback_answer(callback, "🔇 Замученным нельзя участвовать в рейдах ОБЭП.", show_alert=True)
            answered = True
            return
        is_ok, reason = await check_raid_proletarian(db, user_id)
        if not is_ok:
            await safe_callback_answer(callback, f"❌ Ты не подходишь для рейда! {reason}", show_alert=True)
            answered = True
            return

        async with _raid_lock:
            if raid_id not in _ACTIVE_RAIDS:
                await safe_callback_answer(callback, "⏳ Рейд уже завершен или истек!", show_alert=True)
                answered = True
                return
            raid = _ACTIVE_RAIDS[raid_id]
            required_crew = int(raid.get("required_crew", RAID_DEFAULT_CREW))
            if raid.get("target_id") and user_id == raid["target_id"]:
                await safe_callback_answer(callback, "❌ Олигарх не может участвовать в рейде против самого себя!", show_alert=True)
                answered = True
                return
            if raid.get("executing"):
                await safe_callback_answer(callback, "⏳ Рейд уже выполняется!", show_alert=True)
                answered = True
                return
            if user_id in raid["voters"]:
                await safe_callback_answer(callback, f"⚠️ Ты уже в строю! Собрано: {len(raid['voters'])}/{required_crew}", show_alert=True)
                answered = True
                return
            raid["voters"].append(user_id)
            cnt = len(raid["voters"])
            should_execute = False
            if cnt >= required_crew:
                raid["executing"] = True
                should_execute = True

        if not should_execute:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"🚩 Вступить в рейд ОБЭП ({cnt}/{required_crew})", callback_data=f"raid_join_{raid_id}")],
                [
                    InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
                    InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
                ],
            ])
            from common.anon_identity import generate_anon_name
            raid_tgt_id = raid.get('target_id')
            raid_tgt_iso = bool(raid_tgt_id and await _is_user_isolated_db(db, int(raid_tgt_id)))
            tgt_str = (
                "Олигарх: <b>Анон</b>"
                if raid_tgt_iso
                else (f"Олигарх: <b>{generate_anon_name(raid_tgt_id)}</b>" if raid_tgt_id else "Самый богатый олигарх борды")
            )
            new_text = (
                f"☭ <b>ОБЪЯВЛЕН НАРОДНЫЙ РЕЙД ОБЭП (/raid_oligarch)!</b>\n\n"
                f"🎯 <b>Цель:</b> {tgt_str}\n"
                f"Требования к работягам: баланс &lt; {RAID_PROLETARIAN_MAX_WEALTH:,.0f} ₪ и &gt;= {RAID_MIN_POSTS} постов.\n"
                f"Добыча: 10% капитала цели (макс 1,000,000 ₪).\n"
                f"70% сжигается в Фонд Яхты Абу, 30% делится поровну между {required_crew} участниками!\n\n"
                f"Собрано пролетариев: <b>{cnt}/{required_crew}</b>"
            )
            try:
                if callback.message:
                    if callback.message.caption is not None or callback.message.photo:
                        await callback.message.edit_caption(caption=new_text, reply_markup=kb, parse_mode="HTML")
                    else:
                        await callback.message.edit_text(text=new_text, reply_markup=kb, parse_mode="HTML")
            except Exception:
                try:
                    if callback.message:
                        await callback.message.edit_reply_markup(reply_markup=kb)
                except Exception:
                    pass

            await safe_callback_answer(callback, f"🚩 Ты вступил в рейд ОБЭП! ({cnt}/{required_crew})")
            answered = True
            return

        # Required crew gathered! Execute raid matching lobby threshold/crew!
        res = await execute_oligarch_raid(
            db,
            raid["voters"],
            raid["target_id"],
            raid["board_id"],
            max_voter_wealth=RAID_PROLETARIAN_MAX_WEALTH,
            min_crew=required_crew,
        )

        if not res.get("ok"):
            if res.get("blocked"):
                # Close lobby explicitly after defense block rather than hanging or silently wasting state.
                async with _raid_lock:
                    _ACTIVE_RAIDS.pop(raid_id, None)
                err_msg = html.escape(str(res.get('error', 'Защита цели сработала')))
                fail_text = f"🛡️ <b>Рейд ОБЭП отбит защитой цели!</b>\n{err_msg}\n<i>Лобби закрыто — собери новый рейд позже.</i>"
            else:
                async with _raid_lock:
                    _ACTIVE_RAIDS.pop(raid_id, None)
                err_msg = html.escape(str(res.get('error', 'Ошибка')))
                fail_text = f"❌ <b>Рейд ОБЭП провален:</b> {err_msg}"
            fail_kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
                    InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
                ],
            ])
            try:
                if callback.message:
                    if callback.message.caption is not None or callback.message.photo:
                        await callback.message.edit_caption(caption=fail_text, reply_markup=fail_kb, parse_mode="HTML")
                    else:
                        await callback.message.edit_text(text=fail_text, reply_markup=fail_kb, parse_mode="HTML")
            except Exception:
                pass
            if callback.bot is not None:
                # Notify oligarch when their defensive item stopped a raid
                def_used = res.get("defense_used")
                def_tgt = res.get("target_id") or raid.get("target_id")
                if res.get("blocked") and def_used and def_tgt:
                    try:
                        if def_used == "extinguisher_obep":
                            left_ch = int(res.get("charges_left", 0) or 0)
                            def_msg = (
                                f"🧯 <b>Огнетушитель ОБЭП спас твою заначку!</b>\n"
                                f"Рейд пролетариев в /{raid['board_id']}/ потушен.\n"
                                f"Осталось зарядов: <b>{left_ch}</b>."
                            )
                        else:
                            def_msg = (
                                f"🛡️ <b>Дипломатический Паспорт сработал!</b>\n"
                                f"Рейд пролетариев в /{raid['board_id']}/ заблокирован иммунитетом."
                            )
                        await callback.bot.send_message(int(def_tgt), def_msg, parse_mode="HTML")
                    except Exception:
                        pass
                # Notify other lobby participants so cross-DM raids do not silently vanish
                for vid in raid.get("voters", []):
                    if vid != user_id:
                        try:
                            await callback.bot.send_message(vid, fail_text, parse_mode="HTML")
                        except Exception:
                            pass
            await safe_callback_answer(callback, "Рейд провален!", show_alert=True)
            answered = True
            return

        async with _raid_lock:
            _ACTIVE_RAIDS.pop(raid_id, None)
        from common.anon_identity import generate_anon_name, get_anon_id
        target_is_iso = await _is_user_isolated_db(db, int(res['target_id']))
        oligarch_name = "Анон" if target_is_iso else generate_anon_name(res['target_id'])
        target_anon_label = "Анон" if target_is_iso else f"Анон [{get_anon_id(res['target_id'])}]"
        crew_cnt = len(res.get("voters") or raid.get("voters") or []) or int(raid.get("required_crew", RAID_DEFAULT_CREW))
        try:
            from common.board_lore import record_lore_event
            record_lore_event(
                str(raid.get("board_id") or "b"),
                "oligarch_raid",
                f"раскулачили на {res['confiscated']:,.0f} ₪ ({crew_cnt} пролетариев, 70% сожжено)",
                anon_label=target_anon_label,
                user_id=res["target_id"] if res["target_id"] > 0 else None,
            )
        except Exception:
            pass
        win_text = (
            f"☭ <b>РАСКУЛАЧИВАНИЕ ОЛИГАРХА {oligarch_name} ЗАВЕРШЕНО!</b>\n\n"
            f"💰 Конфисковано: <b>{res['confiscated']:,.0f} ₪</b> (10% капитала)\n"
            f"🔥 Сожжено в Фонд Яхты Абу (70%): <b>{res['burned_to_abu']:,.0f} ₪</b>\n"
            f"🛠️ Распределено {crew_cnt} работягам (30%): <b>{res['distributed_total']:,.0f} ₪</b>\n"
            f"💵 Доля каждого участника: <b>+{res['per_voter']:,.0f} ₪</b>\n\n"
            f"<i>«Экспроприация экспроприаторов прошла успешно!»</i>"
        )
        win_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ],
        ])
        try:
            if callback.message:
                if callback.message.caption is not None or callback.message.photo:
                    await callback.message.edit_caption(caption=win_text, reply_markup=win_kb, parse_mode="HTML")
                else:
                    await callback.message.edit_text(text=win_text, reply_markup=win_kb, parse_mode="HTML")
        except Exception:
            pass

        # Уведомление олигарху в ЛС о раскулачивании
        try:
            await callback.bot.send_message(
                res["target_id"],
                f"☭ <b>ТЕБЯ РАСКУЛАЧИЛ РАБОЧИЙ РЕЙД ОБЭП В /{raid['board_id']}/!</b>\n\n"
                f"{crew_cnt} бдительных пролетариев объединились и экспроприировали твой капитал:\n"
                f"💸 Конфисковано: <b>{res['confiscated']:,.0f} ₪</b>\n"
                f"🔥 70% ушло в Фонд Яхты Абу, 30% роздано работягам.\n\n"
                f"<i>Защищайся дипломатическим паспортом или огнетушителем ОБЭП (/shop)!</i>",
                parse_mode="HTML"
            )
        except Exception:
            pass

        # Уведомление всем участникам рейда в ЛС
        voter_pm_text = (
            f"☭ <b>РАСКУЛАЧИВАНИЕ ОЛИГАРХА {oligarch_name} ЗАВЕРШЕНО!</b>\n\n"
            f"Ты принял участие в победоносном рейде ОБЭП в /{raid['board_id']}!\n"
            f"💰 Всего конфисковано: <b>{res['confiscated']:,.0f} ₪</b>\n"
            f"💵 Твоя доля перечислена на баланс: <b>+{res['per_voter']:,.0f} ₪</b>\n"
            f"🔥 70% сожжено в Фонд Яхты Абу.\n\n"
            f"<i>«Слава трудовому народу Тгача!»</i>"
        )
        for vid in raid["voters"]:
            if vid != user_id:
                try:
                    await callback.bot.send_message(vid, voter_pm_text, parse_mode="HTML")
                except Exception as e_pm:
                    logger.debug(f"Failed to send raid completion PM to voter {vid}: {e_pm}")

        # Рассылка пуша активным пользователям борды
        try:
            from event_push_engine import push_raid_success
            from common.anon_identity import get_anon_id
            target_anon = "Анон" if target_is_iso else get_anon_id(res["target_id"])
            spawn_task(push_raid_success(
                bot=callback.bot,
                board_id=raid["board_id"],
                target_anon_id=target_anon,
                confiscated=res["confiscated"],
                per_voter=res["per_voter"],
            ))
        except Exception as e_push:
            logger.debug(f"Raid success board push failed: {e_push}")

        # Публикация новости о раскулачивании в «Тгач Новости»
        try:
            from news_channel_publisher import publish_oligarch_raid_news
            spawn_task(publish_oligarch_raid_news(
                bot=callback.bot,
                user_id=res["target_id"],
                tax_amount=int(res["confiscated"]),
                old_balance=int(res.get("old_balance", 0)),
                new_balance=int(res.get("new_balance", 0)),
                category="raid_oligarch",
                reason=f"Коллективный рейд {crew_cnt} пролетариев ОБЭП в /{raid['board_id']}/"
            ))
        except Exception as e_news:
            logger.debug(f"Raid success news publish failed: {e_news}")
        await safe_callback_answer(callback, "☭ Рейд успешно завершен!")
        answered = True
    finally:
        if not answered:
            await safe_callback_answer(callback)


# =============================================================================
# 5. /chad_hit (/разъеби) — ANONYMOUS CYBERCHAD VOICE ROAST HIT
# =============================================================================

_CHAD_HIT_FALLBACK_ROASTS = (
    "Слышь, комнатный мыслитель, я прочитал твой высер и чуть не помер от испанского стыда. Иди проветри сычевальню и завязывай нести эту хуйню.",
    "Охуеть, вот это интеллект проснулся! С таким потоком сознания тебя даже с завода по сборке пробок выгонят за профнепригодность.",
    "Ебать ты выдал базу, конечно — базу полного дегенерата. Закрой вкладку, умойся холодной водой и подумай над своей жизнью.",
    "Честно? Твой пост звучит так, будто клавиатурой по столу билась пьяная табуретка. Перепиши нормально или молчи в тряпочку.",
)


async def _atomic_adjust_chad_hit_voucher(db: Any, user_id: int, board_id: str, delta: int) -> Tuple[bool, int]:
    """Atomically adjusts cyberchad_hit_vouchers under db_lock + db_transaction."""
    import json as _json
    from common.db_pool import db_lock as _db_lock, db_transaction as _db_tx
    from common.bot_helpers import _get_user_active_items, sync_cross_board_combat_state

    async with _db_lock:
        async with _db_tx(db):
            ai = await _get_user_active_items(db, user_id, board_id)
            cur = int(ai.get("cyberchad_hit_vouchers", 0) or 0)
            nxt = cur + int(delta)
            if delta < 0 and cur < abs(delta):
                return False, cur
            nxt = max(0, nxt)
            if nxt > 0:
                ai["cyberchad_hit_vouchers"] = nxt
            else:
                ai.pop("cyberchad_hit_vouchers", None)
            await db.execute(
                """
                INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?)
                ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items
                """,
                (user_id, board_id, _json.dumps(ai, ensure_ascii=False)),
            )
            await sync_cross_board_combat_state(
                db, user_id, board_id, ai,
                keys=("cyberchad_hit_vouchers",),
            )
            return True, nxt


@auction_router.message(F.text.regexp(r"^/(chad_hit|разъеби)(?:@\w+)?(?:\s|$)", flags=re.IGNORECASE))
async def cmd_chad_hit(message: types.Message, board_id: str | None = None, **kwargs):
    """
    Anonymous Cyberchad voice roast hit (/chad_hit, /разъеби):
    - Reply to any post on the board.
    - Checks caller mute/isolation, resolves post author via PostCopies->Posts.
    - Checks target cyberchad_amulet (no friendly fire on amulet owners; voucher preserved).
    - Atomically decrements cyberchad_hit_vouchers in db_transaction BEFORE LLM/TTS.
    - Fires anonymous Cyberchad voice roast WITHOUT exposing caller ID anywhere publicly.
    """
    import json as _json
    import random as _random

    board_id = board_id or (message.board_id if isinstance(getattr(message, "board_id", None), str) else "b")
    user_id = message.from_user.id if message.from_user else 0
    if not user_id:
        return

    db = await get_pool()

    from common.database import is_shadow_muted as check_db_shadow_muted
    from common.bot_helpers import check_user_is_muted, _get_user_active_items
    if await check_db_shadow_muted(user_id, board_id, db=db) or await check_user_is_muted(db, user_id, board_id):
        await message.reply("🔇 Замученным заказывать Киберчеда нельзя.")
        return

    if await _is_user_isolated_db(db, user_id):
        await message.reply("🧘 В режиме самоизоляции заказы /chad_hit недоступны.")
        return

    if not message.reply_to_message:
        ai_check = await _get_user_active_items(db, user_id, board_id)
        v_left = int(ai_check.get("cyberchad_hit_vouchers", 0) or 0)
        await message.reply(
            "🎙️ <b>Анонимный разъёб от Киберчеда</b>\n\n"
            "Сделай реплай на любой пост и напиши <code>/chad_hit</code> (или <code>/разъеби</code>) — "
            "Киберчед ворвётся с голосовым разносом, а кто заказал, никто хуй узнает.\n"
            f"Ваучеров в наличии: <b>{v_left}</b> (выпадают в Сейфе Китов и на /auction).",
            parse_mode="HTML",
        )
        return

    # Resolve target post anonymously via PostCopies -> Posts
    target_post_num: Optional[int] = None
    target_author_id: Optional[int] = None
    target_text = ""
    try:
        async with db.execute(
            "SELECT Posts.post_num, Posts.author_id, Posts.content "
            "FROM PostCopies JOIN Posts ON PostCopies.post_num = Posts.post_num "
            "WHERE PostCopies.recipient_id = ? AND PostCopies.message_id = ? LIMIT 1",
            (user_id, message.reply_to_message.message_id),
        ) as cur:
            row = await cur.fetchone()
            if row:
                target_post_num = int(row[0]) if row[0] else None
                target_author_id = int(row[1]) if row[1] is not None else None
                raw_content = row[2]
                if isinstance(raw_content, str) and raw_content.strip():
                    try:
                        parsed_c = _json.loads(raw_content)
                        if isinstance(parsed_c, dict):
                            target_text = str(parsed_c.get("text") or parsed_c.get("caption") or "")
                    except Exception:
                        target_text = raw_content
    except Exception:
        pass

    if not target_text:
        target_text = str(getattr(message.reply_to_message, "text", None) or getattr(message.reply_to_message, "caption", None) or "")

    if target_author_id is None and message.reply_to_message.from_user and not message.reply_to_message.from_user.is_bot:
        target_author_id = int(message.reply_to_message.from_user.id)

    if target_author_id is not None and target_author_id <= 0:
        await message.reply("❌ Системные и ИИ-посты не заказывают — выбери живого анона.")
        return

    if target_author_id is not None and target_author_id == user_id:
        await message.reply("❌ Самозаказ? Не еби мозг, Киберчед не бьёт заказчика по его же просьбе.")
        return

    # Respect cyberchad_amulet on target before burning voucher (fail-closed on lookup error)
    if target_author_id:
        try:
            from ai_manager import check_user_has_cyberchad_amulet
            if await check_user_has_cyberchad_amulet(target_author_id, board_id):
                await message.reply(
                    "🧿 У цели активный <b>Оберег от Киберчеда</b> — братан своих не разъёбывает! Ваучер не списан.",
                    parse_mode="HTML",
                )
                return
        except Exception as am_err:
            logger.warning("[chad_hit] Amulet check failed (fail-closed, voucher kept): target=%s board=%s err=%s", target_author_id, board_id, am_err)
            await message.reply(
                "⚠️ Не удалось проверить Оберег цели — попробуй чуть позже. Ваучер не списан.",
                parse_mode="HTML",
            )
            return

    # Atomically decrement voucher BEFORE any LLM/TTS call
    ok_dec, left_after = await _atomic_adjust_chad_hit_voucher(db, user_id, board_id, -1)
    if not ok_dec:
        await message.reply(
            "❌ Нет ваучера «Разъёб от Киберчеда»! Лови его в /whale_safe или на /auction.",
            parse_mode="HTML",
        )
        return

    # Generate roast & synthesize voice outside db_lock
    roast_text = ""
    try:
        from summarize import summarize_text_with_hf
        prompt = (
            "Ты — жёсткий, матерный, ехидный Киберчед с /b/. "
            "Заказ пришёл анонимно — НЕ упоминай никакого заказчика, автора заказа или команду. "
            "Разъеби этот пост максимально смешно и грязно, 2-3 коротких предложения, без сои, без moralizing."
        )
        generated = await summarize_text_with_hf(prompt, target_text or "(пустой пост)")
        if isinstance(generated, str) and generated.strip() and "Нейронка сдохла" not in generated:
            roast_text = generated.strip()[:500]
    except Exception as gen_err:
        logger.warning(f"[chad_hit] LLM roast generation failed: {gen_err}")

    if not roast_text:
        roast_text = _random.choice(_CHAD_HIT_FALLBACK_ROASTS)

    voice_bytes = None
    try:
        from common.tts_engine import synthesize_cyberchad_voice_with_meta
        voice_res = await synthesize_cyberchad_voice_with_meta(
            roast_text,
            allow_female_fallback=False,
            persona_id="cyberchad",
        )
        voice_bytes = voice_res[0] if isinstance(voice_res, tuple) else voice_res
    except Exception as tts_err:
        logger.warning(f"[chad_hit] TTS synthesis failed: {tts_err}")

    if not voice_bytes:
        await _atomic_adjust_chad_hit_voucher(db, user_id, board_id, +1)
        await message.reply("⚠️ Голосовой движок Киберчеда слёг — ваучер вернул обратно, попробуй позже.")
        return

    post_ref = f" (>>{target_post_num})" if target_post_num else ""
    content_obj: Dict[str, Any] = {
        "type": "voice",
        "voice_bytes": voice_bytes,
        "caption": f"🎙️ <b>Анонимный разъёб от Киберчеда</b>{post_ref}",
        "roast_text": roast_text,
        "text": roast_text,
        "transcription": roast_text,
        "persona_id": "cyberchad",
        "is_ai_roast": True,
        "is_ai": True,
        "is_cyberchad": True,
        "is_chad_hit": True,
        "reply_to": target_post_num,
    }

    try:
        from post_processor import process_new_post
        from shared_state import NewPostParams
        await process_new_post(NewPostParams(
            bot_instance=message.bot,
            board_id=board_id,
            user_id=0,  # Strictly anonymous — NEVER expose caller ID!
            content=content_obj,
            reply_to_post=target_post_num,
            is_shadow_muted=False,
            stream="ru",
        ))
    except Exception as post_err:
        logger.error(f"[chad_hit] Delivery failed: {post_err}", exc_info=True)
        await _atomic_adjust_chad_hit_voucher(db, user_id, board_id, +1)
        await message.reply("⚠️ Не удалось доставить голосовой разъёб — ваучер вернул обратно.")
        return

    await message.reply(
        f"🎙️ <b>Заказ исполнен анонимно!</b> Киберчед залетел{post_ref}.\n"
        f"Осталось ваучеров: <b>{left_after}</b>. Кто заказал — никто хуй узнает.",
        parse_mode="HTML",
    )
