# -*- coding: utf-8 -*-
"""
stats_hub_router.py — Interactive Next-Gen Telegram Stats Hub Router for DvachBot.
100% standalone, comprehensive alias support and full inline navigation matrix.
"""

import os
import time
import asyncio
import logging

from aiogram import Router, types, F
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    WebAppInfo
)

import stats_v2
import my_wrapped_generator
from common import config as _common_config
from common.anon_identity import get_anon_id
from common.bot_helpers import safe_callback_answer, check_menu_owner

logger = logging.getLogger("stats_hub")
router = Router(name="stats_hub_router")

WEBAPP_STATS_URL = os.environ.get("WEBAPP_STATS_URL", "https://tgach.top/app/stats")
_POSTER_COOLDOWN_SEC = 3.0
_MAX_COOLDOWN_KEYS = 5000
_poster_cooldowns: dict[int, float] = {}


def _check_poster_cooldown(user_id: int) -> float:
    """Returns remaining cooldown seconds (0.0 if allowed) and updates bounded dict."""
    now = time.monotonic()
    last_ts = _poster_cooldowns.get(user_id)
    if last_ts is not None and (now - last_ts) < _POSTER_COOLDOWN_SEC:
        return _POSTER_COOLDOWN_SEC - (now - last_ts)
    if len(_poster_cooldowns) >= _MAX_COOLDOWN_KEYS:
        cutoff = now - _POSTER_COOLDOWN_SEC
        stale_keys = [uid for uid, ts in _poster_cooldowns.items() if ts < cutoff]
        for uid in stale_keys:
            _poster_cooldowns.pop(uid, None)
        while len(_poster_cooldowns) >= _MAX_COOLDOWN_KEYS:
            _poster_cooldowns.pop(next(iter(_poster_cooldowns)), None)
    _poster_cooldowns[user_id] = now
    return 0.0


async def _safe_edit_status(status_msg: types.Message, text: str) -> None:
    try:
        await status_msg.edit_text(text)
    except Exception:
        pass


async def _build_live_activity_section(board_id: str | None = None) -> str:
    """
    Aggregates live economy & arena activity counts WITHOUT exposing any user_id or isolated tag.
    Degrades cleanly to empty string if any backing table/module is unavailable.
    """
    import math
    auc_count = 0
    auc_min_next = 0
    market_count = 0
    bet_count = 0
    court_count = 0
    battle_count = 0

    try:
        from common.db_pool import get_pool
        db = await get_pool()
        if db is not None:
            now_ts = time.time()
            try:
                if board_id:
                    sql_auc = (
                        "SELECT start_price, current_bid, min_bid_step, current_winner_id "
                        "FROM Auctions WHERE status = 'active' AND ends_at > ? AND board_id = ?"
                    )
                    params_auc: tuple = (now_ts, board_id)
                else:
                    sql_auc = (
                        "SELECT start_price, current_bid, min_bid_step, current_winner_id "
                        "FROM Auctions WHERE status = 'active' AND ends_at > ?"
                    )
                    params_auc = (now_ts,)
                async with db.execute(sql_auc, params_auc) as cur:
                    rows = await cur.fetchall()
                auc_count = len(rows)
                next_bids = []
                for start_p, cur_b, min_s, winner_id in rows:
                    sp = float(start_p or cur_b or 0.0)
                    cb = float(cur_b or sp)
                    ms = float(min_s or 1000.0)
                    next_bids.append(int(math.ceil((cb + ms) if winner_id else sp)))
                if next_bids:
                    auc_min_next = min(next_bids)
            except Exception as e_auc:
                logger.debug("Live activity Auctions query skipped: %s", e_auc)

            try:
                async with db.execute("SELECT COUNT(*) FROM MarketListings WHERE status = 'active'") as cur:
                    m_row = await cur.fetchone()
                    market_count = int(m_row[0] or 0) if m_row else 0
            except Exception as e_mkt:
                logger.debug("Live activity MarketListings query skipped: %s", e_mkt)
    except Exception as e_db:
        logger.debug("Live activity DB pool unavailable: %s", e_db)

    now_ts = time.time()
    try:
        import bet_engine
        markets = list(getattr(bet_engine, "_active_markets", {}).values())
        bet_count = sum(
            1
            for m in markets
            if not getattr(m, "resolved", False)
            and (not board_id or getattr(m, "board_id", None) == board_id)
        )
    except Exception as e_bet:
        logger.debug("Live activity bet_engine skipped: %s", e_bet)

    try:
        import court_engine
        trials = list(getattr(court_engine, "_active_trials", {}).values())
        court_count = sum(
            1
            for t in trials
            if not getattr(t, "resolved", False)
            and now_ts < float(getattr(t, "expires_at", 0.0) or 0.0)
            and (not board_id or getattr(t, "board_id", None) == board_id)
        )
    except Exception as e_crt:
        logger.debug("Live activity court_engine skipped: %s", e_crt)

    try:
        import battle_engine
        battles = list(getattr(battle_engine, "_active_battles", {}).values())
        battle_count = sum(
            1
            for b in battles
            if getattr(b, "status", "") != "resolved"
            and not getattr(b, "resolved", False)
            and (not board_id or getattr(b, "board_id", None) == board_id)
        )
    except Exception as e_btl:
        logger.debug("Live activity battle_engine skipped: %s", e_btl)

    auc_txt = (
        f"<b>{auc_count} лот.</b> (от <code>{auc_min_next:,} ₪</code>)"
        if auc_count > 0 and auc_min_next > 0
        else (f"<b>{auc_count} лот.</b>" if auc_count > 0 else "<b>нет</b>")
    )
    return (
        "\n\n🔥 <b>ЖИВОЙ ОБОРОТ СЕЙЧАС:</b>\n"
        f"🏛 Аукцион: {auc_txt} • 🛒 Барахолка: <b>{market_count}</b>\n"
        f"📈 Ставки: <b>{bet_count}</b> • ⚖️ Суд: <b>{court_count}</b> • 🎤 Баттл: <b>{battle_count}</b>"
    )


def build_stats_hub_keyboard() -> InlineKeyboardMarkup:
    """Builds the main dashboard keyboard with WebApp button, 4 category posters, and live game hubs."""
    kb = [
        [
            InlineKeyboardButton(text="💰 Экономика & Казино", callback_data="shub:economy"),
            InlineKeyboardButton(text="⚔️ Войны & PvP", callback_data="shub:pvp")
        ],
        [
            InlineKeyboardButton(text="🧠 Социология & Бифы", callback_data="shub:drama"),
            InlineKeyboardButton(text="🖼️ Мемы & Баянометр", callback_data="shub:memes")
        ],
        [
            InlineKeyboardButton(text="🏛 Аукцион", callback_data="auc_page:1"),
            InlineKeyboardButton(text="🛒 Барахолка", callback_data="market_main_hub"),
        ],
        [
            InlineKeyboardButton(text="📈 Тотализатор", callback_data="bet:hub"),
            InlineKeyboardButton(text="⚖️ Суд", callback_data="court:info"),
        ],
        [
            InlineKeyboardButton(text="🎤 Баттл", callback_data="battle:hub"),
            InlineKeyboardButton(text="🕶 Даркнет", callback_data="darknet_hub"),
        ],
        [
            InlineKeyboardButton(text="💼 Биржа (/work)", callback_data="work_main_hub"),
            InlineKeyboardButton(text="🏦 Банк Абу", callback_data="bank_main_hub"),
        ],
        [
            InlineKeyboardButton(text="🎴 Мой 2ch Wrapped", callback_data="shub:wrapped"),
            InlineKeyboardButton(text="🔄 Обновить Пульс", callback_data="shub:refresh")
        ]
    ]
    if WEBAPP_STATS_URL and getattr(_common_config, "SITE_ONLINE", False):
        kb.insert(0, [
            InlineKeyboardButton(
                text="📊 Открыть WebApp Дашборд",
                web_app=WebAppInfo(url=WEBAPP_STATS_URL)
            )
        ])
    else:
        kb.insert(0, [
            InlineKeyboardButton(
                text="📊 Дашборд в боте (сайт на техобслуживании)",
                callback_data="shub:site_offline",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=kb)

def build_poster_nav_keyboard(current_category: str) -> InlineKeyboardMarkup:
    """Builds navigation keyboard under rendered HD posters."""
    buttons_row1 = []
    if current_category != "economy":
        buttons_row1.append(InlineKeyboardButton(text="💰 Экономика", callback_data="shub:economy"))
    if current_category != "pvp":
        buttons_row1.append(InlineKeyboardButton(text="⚔️ Войны", callback_data="shub:pvp"))
    if current_category != "drama":
        buttons_row1.append(InlineKeyboardButton(text="🧠 Бифы", callback_data="shub:drama"))
    if current_category != "memes":
        buttons_row1.append(InlineKeyboardButton(text="🖼️ Мемы", callback_data="shub:memes"))

    kb = []
    if buttons_row1:
        kb.append(buttons_row1[:2])
        if len(buttons_row1) > 2:
            kb.append(buttons_row1[2:])

    kb.append([
        InlineKeyboardButton(text="🏛 Аукцион", callback_data="auc_page:1"),
        InlineKeyboardButton(text="🛒 Барахолка", callback_data="market_main_hub"),
    ])
    kb.append([
        InlineKeyboardButton(text="🎴 Мой Wrapped", callback_data="shub:wrapped"),
        InlineKeyboardButton(text="🏠 Главный Пульс", callback_data="shub:home")
    ])
    kb = [row for row in kb if row]
    return InlineKeyboardMarkup(inline_keyboard=kb)


# --- 1. Hub / Pulse / Radar Commands ---
@router.message(Command(
    "stats_hub", "statshub", "stats2", "deck", "shub", "hub", "pulse", "radar", "analytics",
    "пульс", "стата2", "борда", "дашборд",
    ignore_case=True, ignore_mention=True
))
async def cmd_stats_hub(message: types.Message, board_id: str | None = None, **kwargs):
    """Entrypoint for standalone stats hub with instant snapshot and live economy activity."""
    try:
        text, _ = await asyncio.to_thread(stats_v2.generate_instant_snapshot_text, board_id=board_id)
        live_sec = await _build_live_activity_section(board_id=board_id)
        if live_sec:
            text = f"{text}{live_sec}"
        await message.reply(
            text=text,
            parse_mode="HTML",
            reply_markup=build_stats_hub_keyboard(),
            disable_web_page_preview=True
        )
    except Exception as e:
        logger.exception("Error in cmd_stats_hub: %s", e)
        await message.reply("⚠️ Ошибка генерации пульса статистики. Попробуй позже.")


# --- 2. Personal Wrapped Commands ---
@router.message(Command(
    "my_wrapped", "wrapped", "mywrapped", "myposter", "враппед", "мой_срез", "мой_паспорт",
    ignore_case=True, ignore_mention=True
))
async def cmd_my_wrapped(message: types.Message, **kwargs):
    """Generates personalized 2ch Wrapped poster for the user."""
    user_id = message.from_user.id if message.from_user else 0
    status_msg = await message.reply("⏳ <i>Генерирую твой персональный 2ch Wrapped...</i>", parse_mode="HTML")
    try:
        buf = await asyncio.to_thread(my_wrapped_generator.generate_my_wrapped_poster, user_id)
        input_file = BufferedInputFile(buf.getvalue(), filename=f"wrapped_{get_anon_id(user_id)}.png")
        await message.reply_photo(
            photo=input_file,
            caption="🎴 <b>Твой персональный ТГАЧ Wrapped готов!</b>\nПересылай в тред или хвастайся перед анонами.",
            parse_mode="HTML",
            reply_markup=build_poster_nav_keyboard("wrapped")
        )
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        logger.exception("Error in cmd_my_wrapped: %s", e)
        await _safe_edit_status(status_msg, "⚠️ Ошибка генерации Wrapped. Попробуй позже.")


# --- 3. Direct Economy / Casino Commands ---
@router.message(Command("economy_stats", "econ", "heists", "casino_stats", "эконом_стата", "стата_казны", "грабежи", "казино_стата", ignore_case=True, ignore_mention=True))
async def cmd_economy_direct(message: types.Message, **kwargs):
    """Direct command for economy HD poster."""
    status_msg = await message.reply("⏳ <i>Рендерю срез экономики...</i>", parse_mode="HTML")
    try:
        buf = await asyncio.to_thread(stats_v2.generate_economy_heists_poster)
        input_file = BufferedInputFile(buf.getvalue(), filename="stats_economy.png")
        await message.reply_photo(
            photo=input_file,
            caption="💰 <b>ТГАЧ Экономика, Казино и Криминал</b>",
            parse_mode="HTML",
            reply_markup=build_poster_nav_keyboard("economy")
        )
        try: await status_msg.delete()
        except Exception: pass
    except Exception as e:
        logger.exception("Error in cmd_economy_direct: %s", e)
        await _safe_edit_status(status_msg, "⚠️ Ошибка генерации статистики экономики. Попробуй позже.")


# --- 4. Direct PvP / Warfare Commands ---
@router.message(Command("pvp_stats", "war_stats", "combat_stats", "война", "войны", "пвп_стата", "дебаффы", "фольга", ignore_case=True, ignore_mention=True))
async def cmd_pvp_direct(message: types.Message, **kwargs):
    """Direct command for PvP HD poster."""
    status_msg = await message.reply("⏳ <i>Рендерю срез PvP и боевых действий...</i>", parse_mode="HTML")
    try:
        buf = await asyncio.to_thread(stats_v2.generate_pvp_bioweapons_poster)
        input_file = BufferedInputFile(buf.getvalue(), filename="stats_pvp.png")
        await message.reply_photo(
            photo=input_file,
            caption="⚔️ <b>ТГАЧ Войны Дебаффов, Оружие и Броня</b>",
            parse_mode="HTML",
            reply_markup=build_poster_nav_keyboard("pvp")
        )
        try: await status_msg.delete()
        except Exception: pass
    except Exception as e:
        logger.exception("Error in cmd_pvp_direct: %s", e)
        await _safe_edit_status(status_msg, "⚠️ Ошибка генерации PvP-статистики. Попробуй позже.")


# --- 5. Direct Drama / Beefs Commands ---
@router.message(Command("drama_stats", "beefs", "nemesis", "социология", "бифы", "враги", "драма", ignore_case=True, ignore_mention=True))
async def cmd_drama_direct(message: types.Message, **kwargs):
    """Direct command for Drama / Beefs HD poster."""
    status_msg = await message.reply("⏳ <i>Рендерю карту драмы и вражды...</i>", parse_mode="HTML")
    try:
        buf = await asyncio.to_thread(stats_v2.generate_drama_beef_poster)
        input_file = BufferedInputFile(buf.getvalue(), filename="stats_drama.png")
        await message.reply_photo(
            photo=input_file,
            caption="🧠 <b>ТГАЧ Социология, Бифы и Карта Драмы</b>",
            parse_mode="HTML",
            reply_markup=build_poster_nav_keyboard("drama")
        )
        try: await status_msg.delete()
        except Exception: pass
    except Exception as e:
        logger.exception("Error in cmd_drama_direct: %s", e)
        await _safe_edit_status(status_msg, "⚠️ Ошибка генерации карты драмы. Попробуй позже.")


# --- 6. Direct Memes / Bayanometer Commands ---
@router.message(Command("memes_stats", "bayan", "bayans", "баяны", "баян", "мемы", ignore_case=True, ignore_mention=True))
async def cmd_memes_direct(message: types.Message, **kwargs):
    """Direct command for Bayanometer HD poster."""
    status_msg = await message.reply("⏳ <i>Рендерю баянометр и карту мемов...</i>", parse_mode="HTML")
    try:
        buf = await asyncio.to_thread(stats_v2.generate_bayan_memetics_poster)
        input_file = BufferedInputFile(buf.getvalue(), filename="stats_memes.png")
        await message.reply_photo(
            photo=input_file,
            caption="🖼️ <b>ТГАЧ Баянометр, Вирусы и Сленг</b>",
            parse_mode="HTML",
            reply_markup=build_poster_nav_keyboard("memes")
        )
        try: await status_msg.delete()
        except Exception: pass
    except Exception as e:
        logger.exception("Error in cmd_memes_direct: %s", e)
        await _safe_edit_status(status_msg, "⚠️ Ошибка генерации баянометра. Попробуй позже.")


# --- 7. Full Inline Callback Matrix ---
@router.callback_query(F.data.startswith("shub:"))
async def on_stats_v2_callback(callback: types.CallbackQuery, board_id: str | None = None, **kwargs):
    """Handles all interactive category button clicks."""
    parts = (callback.data or "").split(":", 1)
    if len(parts) < 2 or not parts[1]:
        await safe_callback_answer(callback, "⚠️ Некорректная команда.", show_alert=True)
        return
    action = parts[1]
    msg = callback.message if isinstance(callback.message, types.Message) else None
    _chat = getattr(msg, "chat", None) if msg is not None else None
    _cid = getattr(_chat, "id", None) if _chat is not None else None
    is_non_private = bool(
        _chat is not None and (
            getattr(_chat, "type", "private") in ("channel", "group", "supergroup")
            or (isinstance(_cid, int) and _cid < 0)
        )
    )

    if action == "site_offline":
        await safe_callback_answer(
            callback,
            "🛠 Сайт tgach.top временно оффлайн — пользуйся кнопками постеров и Wrapped прямо в боте!",
            show_alert=True,
        )
        return

    if is_non_private:
        # Never post/edit/delete interactive stats hubs inside public channels or groups
        target_uid = callback.from_user.id if callback.from_user else 0
        if not target_uid or not callback.bot:
            await safe_callback_answer(callback, "Напиши /stats_hub в личку боту.", show_alert=True)
            return
        try:
            if action in ("refresh", "home", "menu"):
                text, _ = await asyncio.to_thread(stats_v2.generate_instant_snapshot_text, board_id=board_id)
                live_sec = await _build_live_activity_section(board_id=board_id)
                if live_sec:
                    text = f"{text}{live_sec}"
                await callback.bot.send_message(
                    chat_id=target_uid,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=build_stats_hub_keyboard(),
                    disable_web_page_preview=True,
                )
            elif action == "wrapped":
                buf = await asyncio.to_thread(my_wrapped_generator.generate_my_wrapped_poster, target_uid)
                input_file = BufferedInputFile(buf.getvalue(), filename=f"wrapped_{get_anon_id(target_uid)}.png")
                await callback.bot.send_photo(
                    chat_id=target_uid,
                    photo=input_file,
                    caption="🎴 <b>Твой персональный ТГАЧ Wrapped</b>",
                    parse_mode="HTML",
                    reply_markup=build_poster_nav_keyboard("wrapped"),
                )
            else:
                await callback.bot.send_message(
                    chat_id=target_uid,
                    text="📊 Напиши <code>/stats_hub</code> в личке, чтобы открыть все графики.",
                    parse_mode="HTML",
                    reply_markup=build_stats_hub_keyboard(),
                )
            await safe_callback_answer(callback, "📩 Открыл в личке с ботом!")
        except Exception:
            await safe_callback_answer(callback, "Открой личку с ботом и напиши /stats_hub.", show_alert=True)
        return

    if action in ("refresh", "home", "menu"):
        await safe_callback_answer(callback, "📊 Открываю дашборд..." if action == "menu" else "🔄 Обновляю пульс...")
        try:
            text, _ = await asyncio.to_thread(stats_v2.generate_instant_snapshot_text, board_id=board_id)
            live_sec = await _build_live_activity_section(board_id=board_id)
            if live_sec:
                text = f"{text}{live_sec}"
            if msg:
                is_media = bool(getattr(msg, "photo", None) or getattr(msg, "caption", None) is not None)
                if action == "menu" or is_media:
                    if action != "menu" and is_media:
                        try:
                            await msg.delete()
                        except Exception:
                            pass
                    await msg.answer(
                        text=text,
                        parse_mode="HTML",
                        reply_markup=build_stats_hub_keyboard(),
                        disable_web_page_preview=True
                    )
                else:
                    await msg.edit_text(
                        text=text,
                        parse_mode="HTML",
                        reply_markup=build_stats_hub_keyboard(),
                        disable_web_page_preview=True
                    )
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                logger.debug("Edit message skipped: %s", e)
        return

    if action == "wrapped":
        if not callback.from_user:
            await safe_callback_answer(callback, "⚠️ Не удалось определить пользователя.", show_alert=True)
            return
        if not check_menu_owner(callback):
            await safe_callback_answer(callback, "⚠️ Это не твоё меню статистики.", show_alert=True)
            return
        user_id = callback.from_user.id
        rem = _check_poster_cooldown(user_id)
        if rem > 0:
            await safe_callback_answer(callback, f"⏳ Подожди {rem:.1f} сек. перед следующим постером.", show_alert=False)
            return
        await safe_callback_answer(callback, "🎴 Рендерю твой Wrapped...")
        try:
            buf = await asyncio.to_thread(my_wrapped_generator.generate_my_wrapped_poster, user_id)
            input_file = BufferedInputFile(buf.getvalue(), filename=f"wrapped_{get_anon_id(user_id)}.png")
            if msg:
                await msg.answer_photo(
                    photo=input_file,
                    caption="🎴 <b>Твой персональный ТГАЧ Wrapped</b>",
                    parse_mode="HTML",
                    reply_markup=build_poster_nav_keyboard("wrapped")
                )
                if msg.photo:
                    try:
                        await msg.delete()
                    except Exception:
                        pass
        except Exception as e:
            logger.exception("Error rendering wrapped callback: %s", e)
            if msg:
                try:
                    await msg.answer("⚠️ Ошибка генерации Wrapped. Попробуй позже.")
                except Exception:
                    pass
        return

    generator_map = {
        "economy": (stats_v2.generate_economy_heists_poster, "💰 <b>HD-Срез: Экономика, Казино и Криминал</b>"),
        "pvp": (stats_v2.generate_pvp_bioweapons_poster, "⚔️ <b>HD-Срез: Войны Дебаффов, Оружие и Броня</b>"),
        "drama": (stats_v2.generate_drama_beef_poster, "🧠 <b>HD-Срез: Социология, Бифы и Карта Драмы</b>"),
        "memes": (stats_v2.generate_bayan_memetics_poster, "🖼️ <b>HD-Срез: Баянометр, Вирусы и Сленг</b>")
    }

    if action in generator_map:
        if not callback.from_user:
            await safe_callback_answer(callback, "⚠️ Не удалось определить пользователя.", show_alert=True)
            return
        if not check_menu_owner(callback):
            await safe_callback_answer(callback, "⚠️ Это не твоё меню статистики.", show_alert=True)
            return
        user_id = callback.from_user.id
        rem = _check_poster_cooldown(user_id)
        if rem > 0:
            await safe_callback_answer(callback, f"⏳ Подожди {rem:.1f} сек. перед следующим постером.", show_alert=False)
            return
        func, caption = generator_map[action]
        await safe_callback_answer(callback, "🎨 Рендерю HD-постер (1-2 сек)...")
        try:
            buf = await asyncio.to_thread(func)
            input_file = BufferedInputFile(buf.getvalue(), filename=f"stats_{action}.png")
            if msg:
                await msg.answer_photo(
                    photo=input_file,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=build_poster_nav_keyboard(action)
                )
                if msg.photo:
                    try:
                        await msg.delete()
                    except Exception:
                        pass
        except Exception as e:
            logger.exception("Error in poster callback %s: %s", action, e)
            if msg:
                try:
                    await msg.answer("⚠️ Ошибка генерации постера. Попробуй позже.")
                except Exception:
                    pass
        return

    await safe_callback_answer(callback)
