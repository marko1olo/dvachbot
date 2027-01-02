# -*- coding: utf-8 -*-
"""
ny_event_engine.py — Новогодний ивент ТГАЧ 2027 (/ny_gift, авто-раздача, вертолётные деньги, расписание МСК).

Компоненты:
1. /ny_gift (/подарок, /нг):
   - Идемпотентная выдача подарка один раз на аккаунт (ny_2027_gift_claimed: true синхронно по всем доскам).
   - Анти-сибил: >= 3 нетеневых поста ИЛИ возраст аккаунта >= 48ч.
   - Финансируется из abu_yacht_fund (soft fallback 1 000 ₪ при просадке казны).
   - Пакет: 2 027 ₪ + roll_gold_safe() + 2x roll_trash_lootbox() + pills_gun + shit_gun + extinguisher_obep
     + 10% сюрприз (5% 24ч cyberchad_amulet, 4% 7д трэш-гардероб, 1% доп. Gold Safe + 2 027 ₪).
2. run_auto_ny_gift_wave(bots):
   - Охраняется ключом GlobalStats['ny_2027_auto_gift_done'].
   - Запускается ОДИН раз автоматически при старте, пока is_ny_event_active() == True.
   - Раздаёт тот же пакет всем активным небаненным пользователям, проходящим анти-сибил,
     помечает ny_2027_gift_claimed=true (0 двойных клеймов через /ny_gift!), рассылает ЛС
     и публикует грязный /b/ анонс (is_system_message=True) с напоминанием про /ny_gift.
3. ny_helicopter_money_loop(bots):
   - Пока is_ny_event_active() == True, каждые 90–180 мин (GlobalStats['last_ny_heli_drop_ts'])
     выбирает 5–15 случайных активных небаненных юзеров (посты за 7д, фолбэк — активные Users)
     и сыплет 500–3 500 ₪ каждому из abu_yacht_fund (с безопасным полом) + шанс на bonus trash_lootbox.
   - Публикует грязный /b/ анонс БЕЗ get_anon_id для is_isolated=1 (только "Анон" или счётчик).
4. ny_event_scheduler_loop(bots):
   - Одноразовые вехи по МСК (UTC+3), хранятся в GlobalStats (переживают рестарты):
     * 2026-12-31 23:00 MSK — обратный отсчёт + напоминание про /ny_gift + налоговые каникулы 0%
     * 2026-12-31 23:59 MSK — пьяный новогодний тост Киберчеда (текст + голос через Piper/Gemini TTS)
                              + праздничный вертолётный дроп по 2 027 ₪ случайным активным анонам
     * 2027-01-01 11:00 MSK — похмельное утро (+1 000 ₪ на рассол + pills в /daily)
     * 2027-01-06 16:00 MSK — предупреждение за 12ч до возвращения налогов
     * 2027-01-07 04:00 MSK — финальный разнос и закрытие новогодней халявы
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

logger = logging.getLogger("ny_event_engine")

MSK = timezone(timedelta(hours=3))

NY_GIFT_CLAIM_KEY = "ny_2027_gift_claimed"
NY_AUTO_GIFT_DONE_KEY = "ny_2027_auto_gift_done"
NY_HELI_LAST_TS_KEY = "last_ny_heli_drop_ts"
NY_AUTO_GIFT_CHUNK_SIZE = 15
NY_AUTO_GIFT_RETRY_COOLDOWN_SEC = 120

NY_GIFT_BASE_CASH = 2_027
NY_GIFT_SOFT_FALLBACK_CASH = 1_000
NY_GIFT_MIN_POSTS = 3
NY_GIFT_MIN_ACCOUNT_AGE_SEC = 48 * 3600

NY_HELI_INTERVAL_MIN_SEC = 90 * 60
NY_HELI_INTERVAL_MAX_SEC = 180 * 60
NY_HELI_MIN_WINNERS = 5
NY_HELI_MAX_WINNERS = 15
NY_HELI_MIN_AMOUNT = 500
NY_HELI_MAX_AMOUNT = 3_500
NY_HELI_BONUS_TRASH_CHANCE = 0.25
NY_HELI_MIN_FUND_FLOOR = 5_000.0
NY_NYE_BONUS_CASH = 2_027

# Вехи расписания в МСК (UTC+3)
MILESTONE_COUNTDOWN_KEY = "ny_2027_ms_countdown_2300"
MILESTONE_TOAST_KEY = "ny_2027_ms_nye_toast_2359"
MILESTONE_HANGOVER_KEY = "ny_2027_ms_hangover_0101"
MILESTONE_TAX_WARN_KEY = "ny_2027_ms_tax_warn_0106"
MILESTONE_CLOSING_KEY = "ny_2027_ms_closing_0107"

MILESTONE_SCHEDULE: List[Tuple[str, datetime]] = [
    (MILESTONE_COUNTDOWN_KEY, datetime(2026, 12, 31, 23, 0, 0, tzinfo=MSK)),
    (MILESTONE_TOAST_KEY, datetime(2026, 12, 31, 23, 59, 0, tzinfo=MSK)),
    (MILESTONE_HANGOVER_KEY, datetime(2027, 1, 1, 11, 0, 0, tzinfo=MSK)),
    (MILESTONE_TAX_WARN_KEY, datetime(2027, 1, 6, 16, 0, 0, tzinfo=MSK)),
    (MILESTONE_CLOSING_KEY, datetime(2027, 1, 7, 4, 0, 0, tzinfo=MSK)),
]

NY_HELI_ANNOUNCEMENTS = [
    (
        "🚁 <b>ВЕРТОЛЁТНЫЕ ШЕКЕЛИ НАД ПОМОЙКОЙ /b/!</b> 💸\n\n"
        "Бухой пилот Абу снова промахнулся мимо яхты и высыпал мешок бабок прямо на головы "
        "<b>{count}</b> случайным живым анонам!\n"
        "💰 Всего с неба ебануло: <code>{total:,} ₪</code> (от <code>{min_amt:,}</code> до <code>{max_amt:,} ₪</code> на рыло).\n"
        "{winners_line}"
        "{bonus_line}\n"
        "<i>Не спи в салате — пиши посты и забирай /ny_gift, пока налоговая бухает!</i>"
    ),
    (
        "🍾 <b>ВНЕЗАПНЫЙ НОВОГОДНИЙ ДОЖДЬ ИЗ ШЕКЕЛЕЙ!</b> 🎆\n\n"
        "Печатный станок в подвале Абу сорвало с катушек: <b>{count}</b> рандомных дегенератов "
        "получили по куску праздничного пирога!\n"
        "💸 Раздано в толпу: <code>{total:,} ₪</code>.\n"
        "{winners_line}"
        "{bonus_line}\n"
        "<i>Без деанона — только анон-теги, а теневые вообще не светятся. Кто ещё не забрал халяву — жми /ny_gift!</i>"
    ),
    (
        "🎅 <b>ДЕД АБУ РАСКИДЫВАЕТ НАЛИЧКУ С БАЛКОНА!</b> 🚁\n\n"
        "Пока нормальные люди жрут бутерброды с икрой, мы залили <b>{total:,} ₪</b> "
        "прямо в карманы <b>{count}</b> случайным обитателям /b/!\n"
        "{winners_line}"
        "{bonus_line}\n"
        "<i>Шитпости чаще, проверяй /wallet и не забудь про /ny_gift — скоро каникулы 0% кончатся.</i>"
    ),
]

_milestone_tts_failures: Dict[str, int] = {}
NY_MILESTONE_TTS_MAX_RETRIES = 3

NYE_DRUNK_CYBERCHAD_TOAST_TEXT = (
    "С Новым 2027-м, блядь, дегенераты! Куранты ебашат, оливье уже с душком, "
    "налоги заморожены нахуй, а я всё равно с вами в этой цифровой яме. "
    "Желаю, чтобы сервак не падал, печень пережила праздники, "
    "а майор нахуй забыл пароль от админки. Поднимайте стаканы с боярой и рассолом — "
    "за /b/, за анонимность и за то, чтобы ни один долбоёб не спалил ваш айпишник! Чин-чин, ебать!"
)

ny_event_router = Router(name="ny_event_router")


def _is_ny_event_active(now_ts: Optional[float] = None) -> bool:
    try:
        from common.season_config import is_ny_event_active
        return bool(is_ny_event_active(now_ts))
    except ImportError:
        return False


def _tax_holiday_remaining_str(now_ts: Optional[float] = None) -> str:
    try:
        from common.season_config import tax_holiday_remaining_str
        return str(tax_holiday_remaining_str(now_ts))
    except ImportError:
        return ""


async def _get_global_stat(db: Any, key: str) -> Optional[str]:
    try:
        async with db.execute("SELECT value FROM GlobalStats WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return str(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


async def _set_global_stat(db: Any, key: str, value: str) -> None:
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


async def _get_users_columns(db: Any) -> set[str]:
    try:
        async with db.execute("PRAGMA table_info(Users)") as cur:
            return {str(row[1]) for row in await cur.fetchall()}
    except Exception:
        return set()


async def _is_user_banned(db: Any, user_id: int, users_cols: set[str]) -> bool:
    if "status" not in users_cols:
        return False
    async with db.execute(
        "SELECT 1 FROM Users WHERE user_id = ? AND status = 'banned' LIMIT 1",
        (int(user_id),),
    ) as cur:
        return bool(await cur.fetchone())


async def _check_gift_eligibility(
    db: Any,
    user_id: int,
    now_ts: float,
    users_cols: Optional[set[str]] = None,
) -> Tuple[bool, str, int, float]:
    """
    Returns (eligible, reason, non_shadow_posts, account_age_sec).
    Anti-sybil: >= 3 non-shadow posts OR account age >= 48h.
    """
    cols = users_cols if users_cols is not None else await _get_users_columns(db)
    if await _is_user_banned(db, user_id, cols):
        return False, "Забаненным хрен на воротник, а не подарок.", 0, 0.0

    non_shadow_posts = 0
    try:
        async with db.execute("PRAGMA table_info(Posts)") as cur:
            post_cols = {str(r[1]) for r in await cur.fetchall()}
        shadow_cond = "AND IFNULL(is_shadow, 0) = 0" if "is_shadow" in post_cols else ""
        async with db.execute(
            f"SELECT COUNT(*) FROM Posts WHERE author_id = ? {shadow_cond}",
            (int(user_id),),
        ) as cur:
            row = await cur.fetchone()
            non_shadow_posts = int(row[0] or 0) if row else 0
    except Exception:
        non_shadow_posts = 0

    earliest_ts: Optional[float] = None

    def _consider_ts(val: Any) -> None:
        nonlocal earliest_ts
        if val is None:
            return
        try:
            fval = float(val)
        except (TypeError, ValueError):
            return
        if 0 < fval <= now_ts and (earliest_ts is None or fval < earliest_ts):
            earliest_ts = fval

    if "created_at" in cols:
        try:
            async with db.execute(
                "SELECT MIN(CASE WHEN created_at > 0 THEN created_at ELSE NULL END) FROM Users WHERE user_id = ?",
                (int(user_id),),
            ) as cur:
                row = await cur.fetchone()
                if row and row[0]:
                    _consider_ts(row[0])
        except Exception:
            pass

    if earliest_ts is None or (now_ts - earliest_ts) < NY_GIFT_MIN_ACCOUNT_AGE_SEC:
        try:
            async with db.execute(
                "SELECT MIN(timestamp) FROM Posts WHERE author_id = ? AND timestamp > 0",
                (int(user_id),),
            ) as cur:
                row_p = await cur.fetchone()
                if row_p and row_p[0]:
                    _consider_ts(row_p[0])
        except Exception:
            pass
    if earliest_ts is None or (now_ts - earliest_ts) < NY_GIFT_MIN_ACCOUNT_AGE_SEC:
        try:
            async with db.execute(
                "SELECT MIN(timestamp) FROM UserTransactions WHERE user_id = ? AND timestamp > 0",
                (int(user_id),),
            ) as cur:
                row_tx = await cur.fetchone()
                if row_tx and row_tx[0]:
                    _consider_ts(row_tx[0])
        except Exception:
            pass

    account_age_sec = max(0.0, now_ts - earliest_ts) if earliest_ts is not None else 0.0

    if non_shadow_posts >= NY_GIFT_MIN_POSTS or account_age_sec >= NY_GIFT_MIN_ACCOUNT_AGE_SEC:
        return True, "", non_shadow_posts, account_age_sec

    hours_old = int(account_age_sec // 3600)
    return (
        False,
        f"Анти-твинк: нужно минимум {NY_GIFT_MIN_POSTS} нетеневых поста "
        f"(у тебя {non_shadow_posts}) ИЛИ возраст аккаунта >= 48ч (у тебя {hours_old}ч).",
        non_shadow_posts,
        account_age_sec,
    )


async def _load_user_board_rows(db: Any, user_id: int) -> List[Tuple[str, Dict[str, Any]]]:
    rows_out: List[Tuple[str, Dict[str, Any]]] = []
    async with db.execute(
        "SELECT board_id, active_items FROM Users WHERE user_id = ?",
        (int(user_id),),
    ) as cur:
        for b_id, raw_ai in await cur.fetchall():
            parsed: Dict[str, Any] = {}
            if isinstance(raw_ai, str) and raw_ai.strip():
                try:
                    tmp = json.loads(raw_ai)
                    if isinstance(tmp, dict):
                        parsed = tmp
                except (json.JSONDecodeError, TypeError, ValueError):
                    parsed = {}
            elif isinstance(raw_ai, dict):
                parsed = dict(raw_ai)
            rows_out.append((str(b_id), parsed))
    return rows_out


def _has_claimed_gift(board_rows: List[Tuple[str, Dict[str, Any]]]) -> bool:
    return any(bool(ai.get(NY_GIFT_CLAIM_KEY)) for _, ai in board_rows)


async def _sync_gift_claim_cross_board(
    db: Any,
    user_id: int,
    primary_board: str,
    merged_ai: Dict[str, Any],
    board_rows: List[Tuple[str, Dict[str, Any]]],
) -> None:
    """Writes updated active_items to primary_board and syncs ny_2027_gift_claimed across all sibling rows."""
    merged_ai[NY_GIFT_CLAIM_KEY] = True
    await db.execute(
        "INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items",
        (int(user_id), primary_board, json.dumps(merged_ai, ensure_ascii=False)),
    )
    for b_id, sibling_ai in board_rows:
        if b_id == primary_board:
            continue
        sibling_ai[NY_GIFT_CLAIM_KEY] = True
        await db.execute(
            "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
            (json.dumps(sibling_ai, ensure_ascii=False), int(user_id), b_id),
        )


def _roll_ny_surprise(now_ts: int) -> Tuple[Optional[str], Dict[str, Any], int]:
    """
    10% surprise roll inside /ny_gift:
    - 5%: 24h cyberchad_amulet
    - 4%: 7d random trash wardrobe item
    - 1%: extra Gold Safe + 2 027 ₪
    Returns (label_or_None, extra_payload, extra_cash).
    """
    r = random.random()
    if r < 0.05:
        return (
            "🧿 СЮРПРИЗ (5%): Оберег от Киберчеда на 24ч!",
            {
                "cyberchad_amulet": True,
                "cyberchad_amulet_enabled": True,
                "cyberchad_amulet_expires": now_ts + 24 * 3600,
            },
            0,
        )
    if r < 0.09:
        import lootbox_engine
        cid, base_name, _, slot, dur = random.choice(lootbox_engine.TRASH_PITY_WARDROBE_POOL)
        return (
            f"🧥 СЮРПРИЗ (4%): {base_name}",
            {"item_id": cid, "dur_hours": dur, "slot": slot},
            0,
        )
    if r < 0.10:
        return (
            f"💎 ДЖЕКПОТ (1%): Доп. Золотой Сейф + {NY_GIFT_BASE_CASH:,} ₪!",
            {"__extra_gold_safe__": True},
            NY_GIFT_BASE_CASH,
        )
    return None, {}, 0


async def _grant_ny_gift_in_tx(
    db: Any,
    user_id: int,
    board_id: str,
    now_ts: float,
    users_cols: set[str],
    source_tag: str = "ny_gift",
) -> Dict[str, Any]:
    """
    Grants the full NY 2027 gift package atomically. Caller MUST hold db_lock + db_transaction.
    """
    import lootbox_engine
    from common.database import (
        add_user_global_balance,
        deduct_from_abu_fund,
        get_abu_fund_total,
        record_user_transaction,
    )
    from common.bot_helpers import _get_user_active_items, sync_cross_board_combat_state

    board_rows = await _load_user_board_rows(db, user_id)
    if _has_claimed_gift(board_rows):
        return {"ok": False, "already_claimed": True, "error": "Ты уже забрал свой новогодний подарок, жадная харя!"}

    eligible, reason, _, _ = await _check_gift_eligibility(db, user_id, now_ts, users_cols=users_cols)
    if not eligible:
        return {"ok": False, "error": reason}

    ai = await _get_user_active_items(db, user_id, board_id)
    if ai.get(NY_GIFT_CLAIM_KEY):
        return {"ok": False, "already_claimed": True, "error": "Ты уже забрал свой новогодний подарок, жадная харя!"}

    now_int = int(now_ts)
    drops_summary: List[str] = []

    # 1. Funding from abu_yacht_fund with soft fallback 1 000 ₪ if fund is low
    fund_total = await get_abu_fund_total(db)
    base_cash = NY_GIFT_BASE_CASH if fund_total >= NY_GIFT_BASE_CASH else NY_GIFT_SOFT_FALLBACK_CASH
    used_fallback = base_cash < NY_GIFT_BASE_CASH
    orig_ai = dict(ai)

    # 2. Roll 1x Gold Safe + 2x Trash Lootbox
    _, g_title, _, g_payload, g_cash = lootbox_engine.roll_gold_safe(ai)
    ai, g_final_cash, _ = lootbox_engine.apply_lootbox_reward(ai, g_payload, g_cash, case_type="gold")
    drops_summary.append(f"👑 Золотой Сейф: {g_title}")

    trash_total_cash = 0
    for idx in range(2):
        _, t_title, _, t_payload, t_cash = lootbox_engine.roll_trash_lootbox(ai)
        ai, t_final_cash, _ = lootbox_engine.apply_lootbox_reward(ai, t_payload, t_cash, case_type="trash")
        trash_total_cash += int(t_final_cash)
        drops_summary.append(f"🗑️ Пакет #{idx + 1}: {t_title}")

    # 3. Guaranteed combat/survival goodies: pills + shit + extinguisher_obep
    # Increment pills_count & shit_charges (not just legacy *_gun flags) so existing holders receive +1 net charge.
    raw_pills = ai.get("pills_count", 0)
    prev_pills = int(raw_pills) if isinstance(raw_pills, (int, float)) and not isinstance(raw_pills, bool) and raw_pills > 0 else (1 if ai.get("pills_gun") else 0)
    ai["pills_count"] = prev_pills + 1
    ai["pills_gun"] = True
    raw_shit = ai.get("shit_charges")
    prev_shit = int(raw_shit) if isinstance(raw_shit, (int, float)) and not isinstance(raw_shit, bool) and raw_shit >= 0 else (1 if ai.get("shit_gun") else 0)
    ai["shit_charges"] = min(20, prev_shit + 1)
    ai["shit_gun"] = True
    prev_ext = int(ai.get("extinguisher_obep_charges", 1 if ai.get("extinguisher_obep") else 0) or 0)
    new_ext = min(3, max(0, prev_ext) + 1)
    ai["extinguisher_obep"] = True
    ai["extinguisher_obep_charges"] = new_ext
    ext_note = "макс. 3/3" if new_ext == prev_ext else f"{new_ext}/3 зар."
    drops_summary.append(f"💊 Аминазин (+1) + 💩 Кусок говна ({ai['shit_charges']}/20) + 🧯 Огнетушитель ОБЭП ({ext_note})")

    # 4. 10% surprise roll
    surprise_label, surprise_payload, surprise_cash = _roll_ny_surprise(now_int)
    extra_gold_cash = 0
    if surprise_label:
        if surprise_payload.get("__extra_gold_safe__"):
            _, eg_title, _, eg_payload, eg_cash = lootbox_engine.roll_gold_safe(ai)
            ai, eg_final, _ = lootbox_engine.apply_lootbox_reward(ai, eg_payload, eg_cash, case_type="gold")
            extra_gold_cash = int(eg_final)
            drops_summary.append(f"{surprise_label} ({eg_title})")
        elif "cyberchad_amulet" in surprise_payload:
            cur_am = int(ai.get("cyberchad_amulet_expires", 0) or 0)
            base_am = cur_am if cur_am > now_int else now_int
            ai["cyberchad_amulet"] = True
            ai["cyberchad_amulet_enabled"] = True
            ai["cyberchad_amulet_expires"] = max(base_am + 24 * 3600, int(surprise_payload["cyberchad_amulet_expires"]))
            drops_summary.append(surprise_label)
        else:
            ai, sc_final, _ = lootbox_engine.apply_lootbox_reward(ai, surprise_payload, 0, case_type="trash")
            extra_gold_cash += int(sc_final)
            drops_summary.append(surprise_label)

    # Deduct FULL total_cash (capped at fund_total so fund never goes negative) to eliminate unbacked mints
    total_cash = int(base_cash + g_final_cash + trash_total_cash + surprise_cash + extra_gold_cash)
    fund_deduct = min(fund_total, float(total_cash)) if fund_total > 0 else 0.0
    if fund_total < float(total_cash):
        logger.warning(
            f"[ny_event] {source_tag} user={user_id} fund shortfall: "
            f"total_cash={total_cash}, fund_total={fund_total:.2f}, unbacked={float(total_cash) - fund_deduct:.2f}"
        )
    if fund_deduct > 0:
        await deduct_from_abu_fund(db, fund_deduct, reason=f"{source_tag}_{user_id}")

    await add_user_global_balance(db, int(user_id), board_id, float(total_cash))
    base_cash_fmt = f"{int(base_cash):,}".replace(",", " ")
    await record_user_transaction(
        db=db,
        user_id=int(user_id),
        amount=float(total_cash),
        category=source_tag,
        description=f"Новогодний подарок Абу-2027 ({base_cash_fmt} ₪ + сейф + 2 пакета + расходники)",
    )

    ai[NY_GIFT_CLAIM_KEY] = True
    changed_inv_keys = {
        k for k, v in ai.items()
        if isinstance(k, str) and (k not in orig_ai or orig_ai.get(k) != v)
    }
    sync_keys = tuple(sorted(changed_inv_keys | {
        "pills_gun", "pills_count", "shit_gun", "shit_charges",
        "extinguisher_obep", "extinguisher_obep_charges",
        "cyberchad_amulet", "cyberchad_amulet_enabled", "cyberchad_amulet_expires",
        NY_GIFT_CLAIM_KEY,
    }))
    await _sync_gift_claim_cross_board(db, int(user_id), board_id, ai, board_rows)
    await sync_cross_board_combat_state(
        db, int(user_id), board_id, ai,
        keys=sync_keys,
        sync_wardrobe_wear=True,
    )

    return {
        "ok": True,
        "user_id": int(user_id),
        "base_cash": base_cash,
        "total_cash": total_cash,
        "used_fallback": used_fallback,
        "drops": drops_summary,
        "surprise": surprise_label,
    }


def format_ny_gift_message(res: Dict[str, Any], is_auto: bool = False) -> str:
    header = (
        "🎄 <b>ДЕД АБУ АВТОМАТОМ СКИНУЛ ТЕБЕ ПОДАРОК НА 2027-Й!</b> 🍾"
        if is_auto
        else "🎄 <b>ВОТ ТВОЙ НОВОГОДНИЙ ПОДГОН НА 2027-Й, ДЕГЕНЕРАТ!</b> 🍾"
    )
    drops_block = "\n".join(f"• {line}" for line in res.get("drops", []))
    fb_note = (
        "\n<i>(Казна на подсосе — базовый нал урезан до 1 000 ₪, зато лутбокс-шмурдяк полный!)</i>"
        if res.get("used_fallback")
        else ""
    )
    return (
        f"{header}\n\n"
        f"💰 <b>Шекелей на баланс:</b> <code>+{int(res['total_cash']):,} ₪</code>{fb_note}\n"
        f"🎁 <b>Что внутри мешка:</b>\n{drops_block}\n\n"
        f"<i>Не слей всё за пять минут в /casino — хотя кого я нахуй обманываю.</i>\n"
        f"Кошелёк: /wallet • Налоговые каникулы: 0%"
    )


async def claim_ny_gift(db: Any, user_id: int, board_id: str = "b", now_ts: Optional[float] = None) -> Dict[str, Any]:
    """Public atomic API for claiming /ny_gift."""
    from common.db_pool import db_lock, db_transaction

    ts = time.time() if now_ts is None else float(now_ts)
    if not _is_ny_event_active(ts):
        return {"ok": False, "error": "Новогодняя халява уже закрыта — ешь прокисший оливье и жди следующего года."}

    users_cols = await _get_users_columns(db)
    async with db_lock:
        async with db_transaction(db):
            return await _grant_ny_gift_in_tx(db, int(user_id), board_id, ts, users_cols, source_tag="ny_gift")


async def _publish_ny_board_post(
    bots: Any,
    text: str,
    banner_category: str = "newyear",
    voice_bytes: Optional[bytes] = None,
    voice_caption: Optional[str] = None,
) -> Optional[int]:
    """Publishes a system announcement to /b/ (and optionally enqueues broadcast to active users)."""
    from common.database import create_post

    b_bot = None
    if isinstance(bots, dict):
        b_bot = bots.get("b") or bots.get("ru") or next(iter(bots.values()), None)
    elif bots is not None and hasattr(bots, "send_message"):
        b_bot = bots

    if voice_bytes:
        content: Dict[str, Any] = {
            "type": "voice",
            "voice_bytes": voice_bytes,
            "caption": voice_caption or text[:900],
            "text": text,
            "transcription": text,
            "persona_id": "cyberchad",
            "is_ai": True,
            "is_cyberchad": True,
            "is_system_message": True,
            "archive_allowed": True,
        }
    else:
        fname, fid, img_bytes = "", None, None
        media_type = "text"
        try:
            from banner_manager import get_banner_delivery_payload_async, is_video_banner
            raw_bid = getattr(b_bot, "id", None)
            b_bot_id = raw_bid if isinstance(raw_bid, int) and not isinstance(raw_bid, bool) else None
            fname, fid, img_bytes = await get_banner_delivery_payload_async(category=banner_category, bot_id=b_bot_id)
            if fid or img_bytes:
                media_type = "video" if is_video_banner(fname) else "photo"
        except Exception:
            fname, fid, img_bytes, media_type = "", None, None, "text"
        is_media = media_type in ("photo", "video")
        content = {
            "type": media_type,
            "file_id": fid if is_media else None,
            "image_bytes": img_bytes if is_media else None,
            "banner_filename": fname if is_media else None,
            "caption": text if is_media else None,
            "text": text,
            "is_system_message": True,
            "is_sage": True,
            "archive_allowed": True,
        }

    pnum = await create_post(
        author_id=0,
        board_id="b",
        content=content,
        timestamp=time.time(),
        stream="ru",
    )
    if pnum:
        try:
            from shared_state import (
                board_data,
                enqueue_board_message,
                messages_storage,
                post_to_messages,
                state,
                storage_lock,
            )
            b_users = board_data.get("b", {}).get("users", {})
            active_users = set(b_users.get("active", set())) - set(b_users.get("banned", set()))
            if active_users:
                async with storage_lock:
                    state["post_counter"] = max(state.get("post_counter", 0), pnum)
                    post_to_messages.setdefault(pnum, {})
                    messages_storage.setdefault(pnum, {
                        "board_id": "b",
                        "author_id": 0,
                        "content": content,
                        "timestamp": time.time(),
                    })
                await enqueue_board_message("b", {
                    "recipients": active_users,
                    "board_id": "b",
                    "post_num": pnum,
                    "author_id": 0,
                    "author_name": "Абу",
                    "content": content,
                    "reply_to": None,
                    "is_op": False,
                })
        except Exception as bc_err:
            logger.debug(f"[ny_event] Board broadcast skipped: {bc_err}")
    return pnum


async def _send_dm_safe(bots: Any, user_id: int, text: str) -> bool:
    bot_list = []
    if isinstance(bots, dict):
        bot_list = list(bots.values())
    elif bots is not None and hasattr(bots, "send_message"):
        bot_list = [bots]
    for b in bot_list:
        try:
            await b.send_message(chat_id=int(user_id), text=text, parse_mode="HTML")
            return True
        except (TelegramForbiddenError, TelegramBadRequest):
            return False
        except Exception:
            continue
    return False


async def run_auto_ny_gift_wave(db: Any, bots: Any = None, now_ts: Optional[float] = None) -> Dict[str, Any]:
    """
    Runs ONCE automatically when is_ny_event_active() is True (guarded by GlobalStats['ny_2027_auto_gift_done']).
    Distributes /ny_gift atomically to every eligible active non-banned user, DMs them, and posts a public /b/ announcement
    reminding newcomers/returnees about /ny_gift.
    """
    from common.db_pool import db_lock, db_transaction

    ts = time.time() if now_ts is None else float(now_ts)
    if not _is_ny_event_active(ts):
        return {"status": "skipped", "reason": "event_inactive"}

    async with db_lock:
        if await _get_global_stat(db, NY_AUTO_GIFT_DONE_KEY) == "1":
            return {"status": "skipped", "reason": "already_done"}

        users_cols = await _get_users_columns(db)
        status_clause = "AND COALESCE(status, 'active') != 'banned'" if "status" in users_cols else ""
        async with db.execute(
            f"SELECT DISTINCT user_id FROM Users WHERE user_id > 0 {status_clause}"
        ) as cur:
            candidate_ids = [int(r[0]) for r in await cur.fetchall() if r[0]]

    granted_results: List[Dict[str, Any]] = []
    skipped_count = 0
    failed_count = 0
    total_cash = 0
    already_done_mid_wave = False

    for start_idx in range(0, len(candidate_ids), NY_AUTO_GIFT_CHUNK_SIZE):
        chunk = candidate_ids[start_idx:start_idx + NY_AUTO_GIFT_CHUNK_SIZE]
        async with db_lock:
            async with db_transaction(db):
                if await _get_global_stat(db, NY_AUTO_GIFT_DONE_KEY) == "1":
                    if not granted_results:
                        return {"status": "skipped", "reason": "already_done"}
                    already_done_mid_wave = True
                    break

                for uid in chunk:
                    try:
                        async with db_transaction(db):
                            res = await _grant_ny_gift_in_tx(db, uid, "b", ts, users_cols, source_tag="ny_auto_gift")
                        if res.get("ok"):
                            granted_results.append(res)
                            total_cash += int(res["total_cash"])
                        else:
                            skipped_count += 1
                    except Exception as grant_err:
                        failed_count += 1
                        logger.warning(f"[ny_auto_gift] Failed for user {uid}: {grant_err}")
        await asyncio.sleep(0)

    if not already_done_mid_wave:
        async with db_lock:
            async with db_transaction(db):
                if await _get_global_stat(db, NY_AUTO_GIFT_DONE_KEY) == "1" and not granted_results:
                    return {"status": "skipped", "reason": "already_done"}
                await _set_global_stat(db, NY_AUTO_GIFT_DONE_KEY, "1")

    dm_sent = 0
    for res in granted_results:
        ok = await _send_dm_safe(bots, int(res["user_id"]), format_ny_gift_message(res, is_auto=True))
        if ok:
            dm_sent += 1
        await asyncio.sleep(0.02)

    announce_text = (
        "🎄 <b>МАССОВАЯ РАЗДАЧА ПОДАРКОВ НА 2027-Й ЗАПУЩЕНА!</b> 🍾\n\n"
        f"Бухой Дед Абу прошёлся по всем живым норам /b/ и АВТОМАТОМ закинул подарки "
        f"<b>{len(granted_results)}</b> активным дегенератам (всего насыпано <code>{total_cash:,} ₪</code> + сейфы, пакеты и расходники)!\n\n"
        "🎁 <b>Опоздал или зашёл позже?</b> Не ссы — команда <code>/ny_gift</code> "
        "(алиасы: <code>/подарок</code>, <code>/нг_подарок</code>) открыта всю новогоднюю неделю!\n"
        "📉 <b>Налоговые каникулы:</b> налог на богатство = <b>0%</b>.\n"
        "<i>Кто уже получил автоматом — второй раз хуй, анти-дюп не спит.</i>"
    )
    await _publish_ny_board_post(bots, announce_text, banner_category="newyear")

    return {
        "status": "success",
        "granted_count": len(granted_results),
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "total_cash": total_cash,
        "dm_sent": dm_sent,
    }


async def _fetch_heli_candidate_pool(db: Any, now_ts: float) -> Tuple[List[int], set[int]]:
    """Active non-banned users from last 7d posts (fallback: all active non-banned Users)."""
    users_cols = await _get_users_columns(db)
    banned_posts_clause = (
        "AND author_id NOT IN (SELECT user_id FROM Users WHERE status = 'banned')"
        if "status" in users_cols
        else ""
    )
    since_7d = now_ts - 7 * 86400.0
    pool: List[int] = []
    try:
        async with db.execute("PRAGMA table_info(Posts)") as cur:
            post_cols = {str(r[1]) for r in await cur.fetchall()}
        shadow_cond = "AND IFNULL(is_shadow, 0) = 0" if "is_shadow" in post_cols else ""
        async with db.execute(
            f"SELECT DISTINCT author_id FROM Posts WHERE timestamp >= ? AND author_id > 0 {shadow_cond} "
            f"{banned_posts_clause}",
            (since_7d,),
        ) as cur:
            pool = [int(r[0]) for r in await cur.fetchall() if r[0]]
    except Exception:
        pool = []

    if not pool:
        try:
            u_status = "AND COALESCE(status, 'active') != 'banned'" if "status" in users_cols else ""
            async with db.execute(
                f"SELECT DISTINCT user_id FROM Users WHERE user_id > 0 {u_status}"
            ) as cur:
                pool = [int(r[0]) for r in await cur.fetchall() if r[0]]
        except Exception:
            pool = []

    isolated_ids: set[int] = set()
    if pool and "is_isolated" in users_cols:
        for i in range(0, len(pool), 500):
            chunk = pool[i:i + 500]
            ph = ",".join("?" for _ in chunk)
            try:
                async with db.execute(
                    f"SELECT user_id FROM Users WHERE user_id IN ({ph}) GROUP BY user_id HAVING MAX(COALESCE(is_isolated, 0)) = 1",
                    tuple(chunk),
                ) as cur:
                    for r in await cur.fetchall():
                        if r[0]:
                            isolated_ids.add(int(r[0]))
            except Exception:
                continue

    return list(dict.fromkeys(pool)), isolated_ids


async def execute_helicopter_money_drop(
    db: Any,
    bots: Any = None,
    now_ts: Optional[float] = None,
    fixed_amount: Optional[int] = None,
    reason_label: str = "Вертолётные шекели Абу",
) -> Dict[str, Any]:
    """Drops random 500–3 500 ₪ (or fixed_amount) to 5–15 active users from abu_yacht_fund."""
    import lootbox_engine
    from common.database import (
        add_user_global_balance,
        deduct_from_abu_fund,
        get_abu_fund_total,
        record_user_transaction,
    )
    from common.db_pool import db_lock, db_transaction
    from common.bot_helpers import _get_user_active_items, sync_cross_board_combat_state

    ts = time.time() if now_ts is None else float(now_ts)
    pool, isolated_ids = await _fetch_heli_candidate_pool(db, ts)
    if not pool:
        return {"status": "skipped", "reason": "no_active_users"}

    target_k = random.randint(NY_HELI_MIN_WINNERS, NY_HELI_MAX_WINNERS)
    winners = random.sample(pool, min(len(pool), target_k))

    payouts: Dict[int, int] = {}
    bonus_trash_uids: List[int] = []
    total_paid = 0
    total_bonus_cash = 0
    min_amt = 0
    max_amt = 0

    async with db_lock:
        async with db_transaction(db):
            fund_total = await get_abu_fund_total(db)
            if fund_total < NY_HELI_MIN_FUND_FLOOR:
                logger.info(f"[ny_heli] Fund below safe floor ({fund_total:.0f} < {NY_HELI_MIN_FUND_FLOOR:.0f})")
                return {"status": "skipped", "reason": "fund_below_floor", "fund_total": fund_total}

            spendable = max(0.0, fund_total - NY_HELI_MIN_FUND_FLOOR)
            max_per_winner_budget = int(spendable // max(1, len(winners)))
            if max_per_winner_budget < 100:
                return {"status": "skipped", "reason": "fund_below_floor", "fund_total": fund_total}

            planned_payouts: List[Tuple[int, int]] = []
            for uid in winners:
                if fixed_amount is not None:
                    amt = min(int(fixed_amount), max_per_winner_budget)
                else:
                    raw = random.randint(NY_HELI_MIN_AMOUNT // 100, NY_HELI_MAX_AMOUNT // 100) * 100
                    amt = min(raw, max_per_winner_budget)
                if amt > 0:
                    planned_payouts.append((uid, amt))
            remaining_spendable = max(0.0, spendable - float(sum(a for _, a in planned_payouts)))

            for uid, amt in planned_payouts:
                await add_user_global_balance(db, uid, "b", float(amt))
                await record_user_transaction(
                    db=db,
                    user_id=uid,
                    amount=float(amt),
                    category="ny_helicopter",
                    description=f"{reason_label} (+{amt:,} ₪)",
                )
                payouts[uid] = amt
                total_paid += amt

                if random.random() < NY_HELI_BONUS_TRASH_CHANCE:
                    try:
                        async with db_transaction(db):
                            ai = await _get_user_active_items(db, uid, "b")
                            orig_ai = dict(ai)
                            _, t_title, _, t_payload, t_cash = lootbox_engine.roll_trash_lootbox(ai)
                            ai, t_final_cash, _ = lootbox_engine.apply_lootbox_reward(ai, t_payload, t_cash, case_type="trash")
                            bonus_cash = min(int(t_final_cash), int(remaining_spendable)) if t_final_cash > 0 else 0
                            if bonus_cash > 0:
                                await add_user_global_balance(db, uid, "b", float(bonus_cash))
                                await record_user_transaction(
                                    db=db,
                                    user_id=uid,
                                    amount=float(bonus_cash),
                                    category="ny_helicopter",
                                    description=f"Бонусный Мусорный Пакет (вертолёт): {t_title} (+{bonus_cash:,} ₪)",
                                )
                            await db.execute(
                                "INSERT INTO Users (user_id, board_id, active_items) VALUES (?, 'b', ?) "
                                "ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items",
                                (uid, json.dumps(ai, ensure_ascii=False)),
                            )
                            changed_keys = tuple(sorted({
                                k for k, v in ai.items()
                                if isinstance(k, str) and (k not in orig_ai or orig_ai.get(k) != v)
                            }))
                            if changed_keys:
                                await sync_cross_board_combat_state(
                                    db, uid, "b", ai, keys=changed_keys, sync_wardrobe_wear=True
                                )
                        if bonus_cash > 0:
                            total_bonus_cash += bonus_cash
                            remaining_spendable = max(0.0, remaining_spendable - float(bonus_cash))
                        bonus_trash_uids.append(uid)
                        logger.debug(f"[ny_heli] Bonus trash drop for {uid}: {t_title}")
                    except Exception as bt_err:
                        logger.debug(f"[ny_heli] Bonus trash failed for {uid}: {bt_err}")

            total_fund_deduct = total_paid + total_bonus_cash
            if total_fund_deduct > 0:
                await deduct_from_abu_fund(db, float(total_fund_deduct), reason="ny_helicopter")
                await _set_global_stat(db, NY_HELI_LAST_TS_KEY, str(ts))

    if not payouts:
        return {"status": "skipped", "reason": "nothing_paid"}

    min_amt = min(payouts.values())
    max_amt = max(payouts.values())

    for uid, amt in payouts.items():
        bonus_note = "\n🎁 Бонусом прилетел Мусорный Пакет!" if uid in bonus_trash_uids else ""
        dm = (
            f"🚁 <b>{reason_label.upper()}!</b>\n\n"
            f"С неба прямо тебе в карман упало <code>+{amt:,} ₪</code>!{bonus_note}\n"
            f"<i>Проверяй /wallet и забери /ny_gift, если ещё не лутал!</i>"
        )
        await _send_dm_safe(bots, uid, dm)
        await asyncio.sleep(0.02)

    bonus_line = (
        f"🎁 Плюс <b>{len(bonus_trash_uids)}</b> счастливчикам бонусом вскрылся Мусорный Пакет!"
        if bonus_trash_uids
        else ""
    )
    # Strict isolation safety: show [anon_id] ONLY for non-isolated winners; isolated users stay count-only.
    from common.anon_identity import get_anon_id
    visible_labels = [f"<code>[{get_anon_id(uid)}]</code>" for uid in payouts if uid not in isolated_ids]
    iso_count = sum(1 for uid in payouts if uid in isolated_ids)
    winner_parts: List[str] = []
    if visible_labels:
        shown = ", ".join(visible_labels[:10])
        if len(visible_labels) > 10:
            shown += f" и ещё +{len(visible_labels) - 10}"
        winner_parts.append(shown)
    if iso_count > 0:
        winner_parts.append(f"+{iso_count} анон(а) в тени")
    winners_line = f"🏆 <b>Счастливчики:</b> {' '.join(winner_parts)}\n" if winner_parts else ""
    announce = random.choice(NY_HELI_ANNOUNCEMENTS).format(
        count=len(payouts),
        total=total_paid + total_bonus_cash,
        min_amt=min_amt,
        max_amt=max_amt,
        winners_line=winners_line,
        bonus_line=bonus_line,
    )
    await _publish_ny_board_post(bots, announce, banner_category="newyear")

    return {
        "status": "success",
        "winner_count": len(payouts),
        "total_paid": total_paid,
        "bonus_trash_cash": total_bonus_cash,
        "bonus_trash_count": len(bonus_trash_uids),
        "isolated_in_winners": len(set(payouts) & isolated_ids),
    }


async def run_ny_milestone(db: Any, bots: Any, milestone_key: str, now_ts: Optional[float] = None) -> Dict[str, Any]:
    """Executes one-shot milestone exactly once (restart-safe via GlobalStats); flag is set AFTER publish."""
    from common.db_pool import db_lock, db_transaction

    ts = time.time() if now_ts is None else float(now_ts)
    async with db_lock:
        if await _get_global_stat(db, milestone_key) == "1":
            return {"status": "skipped", "reason": "already_done"}

    async def _mark_milestone_done() -> None:
        async with db_lock:
            async with db_transaction(db):
                await _set_global_stat(db, milestone_key, "1")

    if milestone_key == MILESTONE_COUNTDOWN_KEY:
        text = (
            "⏰ <b>ДО 2027-ГО ОСТАЛСЯ ЧАС, ДЕГЕНЕРАТЫ!</b> 🍾\n\n"
            "Доливай пойло, выгребай горошек из ковра и проверяй заначку:\n"
            "• 🎁 Подарок (кто ещё не лутал): <code>/ny_gift</code>\n"
            "• 📉 Налоговые каникулы: <b>0%</b> на всё богачество (инспекция бухает до 7 января!)\n"
            "• 🚁 Вертолётные шекели продолжают сыпаться на рандоме!"
        )
        pnum = await _publish_ny_board_post(bots, text, banner_category="newyear")
        if not pnum:
            return {"status": "failed", "reason": "publish_failed", "milestone": milestone_key}
        await _mark_milestone_done()
        return {"status": "success", "milestone": milestone_key}

    if milestone_key == MILESTONE_TOAST_KEY:
        voice_bytes = None
        try:
            from common.tts_engine import synthesize_cyberchad_voice_with_meta
            res = await synthesize_cyberchad_voice_with_meta(
                NYE_DRUNK_CYBERCHAD_TOAST_TEXT,
                allow_female_fallback=False,
                persona_id="cyberchad",
            )
            voice_bytes = res[0] if isinstance(res, tuple) else res
        except Exception as tts_err:
            logger.warning(f"[ny_event] NYE voice toast TTS failed: {tts_err}")

        if not voice_bytes:
            fails = _milestone_tts_failures.get(milestone_key, 0) + 1
            _milestone_tts_failures[milestone_key] = fails
            if fails < NY_MILESTONE_TTS_MAX_RETRIES:
                logger.warning(
                    f"[ny_event] Deferring {milestone_key} (TTS empty/failed {fails}/{NY_MILESTONE_TTS_MAX_RETRIES})"
                )
                return {"status": "failed", "reason": "tts_failed", "milestone": milestone_key, "attempt": fails}
        else:
            _milestone_tts_failures.pop(milestone_key, None)

        toast_caption = (
            "🥂 <b>С НОВЫМ 2027 ГОДОМ, /b/! ПЬЯНЫЙ ТОСТ КИБЕРЧЕДА!</b> 🎆\n\n"
            f"{NYE_DRUNK_CYBERCHAD_TOAST_TEXT}\n\n"
            "🎁 Забирай <code>/ny_gift</code> • Сейчас летит праздничный вертолёт по <code>2 027 ₪</code>!"
        )
        pnum = await _publish_ny_board_post(
            bots,
            toast_caption,
            banner_category="newyear",
            voice_bytes=voice_bytes,
            voice_caption=toast_caption[:900],
        )
        if not pnum:
            return {"status": "failed", "reason": "publish_failed", "milestone": milestone_key}
        await _mark_milestone_done()
        heli_res = await execute_helicopter_money_drop(
            db,
            bots,
            now_ts=ts,
            fixed_amount=NY_NYE_BONUS_CASH,
            reason_label="Новогодний салют Абу (2 027 ₪)",
        )
        return {"status": "success", "milestone": milestone_key, "voice": bool(voice_bytes), "heli": heli_res}

    if milestone_key == MILESTONE_HANGOVER_KEY:
        text = (
            "🤢 <b>ДОБРОЕ ПОХМЕЛЬНОЕ УТРО 1 ЯНВАРЯ, ВЫЖИВШИЕ!</b> 🥒\n\n"
            "Кто проснулся в одежде и без почек — дышите ровно.\n"
            "В <code>/daily</code> сегодня выдаётся <b>+1 000 ₪ на рассол + пачка Аминазина (pills)</b>!\n"
            "🎁 И не тормози: <code>/ny_gift</code> всё ещё раздаётся всем, кто не забрал."
        )
        pnum = await _publish_ny_board_post(bots, text, banner_category="newyear")
        if not pnum:
            return {"status": "failed", "reason": "publish_failed", "milestone": milestone_key}
        await _mark_milestone_done()
        return {"status": "success", "milestone": milestone_key}

    if milestone_key == MILESTONE_TAX_WARN_KEY:
        text = (
            "🚨 <b>ВНИМАНИЕ, ОЛИГАРХИ: ДО КОНЦА НАЛОГОВЫХ КАНИКУЛ 12 ЧАСОВ!</b> 🧾\n\n"
            "Ровно в 04:00 МСК 7 января ОБЭП выйдет из запоя и снова начнёт стричь налог на богатство.\n"
            "Прячьте лишнее в банк (скидка 50%), сливайте в /whale_safe и /auction "
            "или успевайте урвать <code>/ny_gift</code>, пока лавочка не захлопнулась!"
        )
        pnum = await _publish_ny_board_post(bots, text, banner_category="newyear")
        if not pnum:
            return {"status": "failed", "reason": "publish_failed", "milestone": milestone_key}
        await _mark_milestone_done()
        return {"status": "success", "milestone": milestone_key}

    if milestone_key == MILESTONE_CLOSING_KEY:
        text = (
            "⚰️ <b>НОВОГОДНИЙ ЗАПОЙ 2027 ОФИЦИАЛЬНО ЗАКРЫТ!</b> 🧾\n\n"
            "Ёлки на помойку, оливье в биореактор, налоговая снова на смене — каникулы 0% закончились.\n"
            "Спасибо, что проебали эти праздники в /b/ вместе с нами. Дальше — суровые будни, "
            "ежедневный налог, <code>/raid_oligarch</code> и вечный распил казны Абу (<code>/abu_fund</code>)!"
        )
        pnum = await _publish_ny_board_post(bots, text, banner_category="newyear")
        if not pnum:
            return {"status": "failed", "reason": "publish_failed", "milestone": milestone_key}
        await _mark_milestone_done()
        return {"status": "success", "milestone": milestone_key}

    return {"status": "skipped", "reason": "unknown_milestone"}


@ny_event_router.message(F.text.regexp(r"^/(ny_gift|подарок|нг_подарок)(?:@\w+)?(?:\s|$)", flags=re.IGNORECASE))
async def cmd_ny_gift(message: types.Message, board_id: str | None = None, **kwargs):
    """Handler for /ny_gift (aliases: /подарок, /нг_подарок; /нг kept free for /holiday mode)."""
    from common.db_pool import get_pool

    user_id = message.from_user.id if message.from_user else 0
    if not user_id:
        return
    eff_board = board_id or (message.board_id if isinstance(getattr(message, "board_id", None), str) else "b")
    db = await get_pool()
    res = await claim_ny_gift(db, user_id, board_id=eff_board)
    if not res.get("ok"):
        await message.reply(f"❌ {res.get('error', 'Подарок недоступен.')}")
        return
    await message.reply(format_ny_gift_message(res, is_auto=False), parse_mode="HTML")


@ny_event_router.callback_query(F.data == "ny:claim_gift")
async def cb_ny_claim_gift(callback: types.CallbackQuery, board_id: str | None = None, **kwargs):
    """Inline button callback handler for onboarding /ny_gift claim."""
    from common.bot_helpers import safe_callback_answer
    from common.db_pool import get_pool

    user_id = callback.from_user.id if callback.from_user else 0
    if not user_id:
        await safe_callback_answer(callback)
        return
    eff_board = board_id or "b"
    db = await get_pool()
    res = await claim_ny_gift(db, user_id, board_id=eff_board)
    if not res.get("ok"):
        await safe_callback_answer(callback, f"❌ {res.get('error', 'Подарок недоступен.')}"[:190], show_alert=True)
        return
    gift_text = format_ny_gift_message(res, is_auto=False)
    msg_target = callback.message
    chat_obj = getattr(msg_target, "chat", None)
    chat_type = str(getattr(chat_obj, "type", "") or "").lower()
    chat_id_val = getattr(chat_obj, "id", 0)
    is_non_private = chat_type in ("channel", "group", "supergroup") or (
        isinstance(chat_id_val, (int, float)) and not isinstance(chat_id_val, bool) and chat_id_val < 0
    )
    if is_non_private:
        if callback.bot is not None:
            try:
                await callback.bot.send_message(user_id, gift_text, parse_mode="HTML")
                await safe_callback_answer(callback, f"📩 +{int(res['total_cash']):,} ₪ — детали в личке!")
            except (TelegramForbiddenError, TelegramBadRequest):
                await safe_callback_answer(
                    callback,
                    f"🎁 +{int(res['total_cash']):,} ₪ получено! Напиши /ny_gift в личку боту.",
                    show_alert=True,
                )
        else:
            await safe_callback_answer(callback, f"🎁 +{int(res['total_cash']):,} ₪ получено!")
        return
    await safe_callback_answer(callback, f"🎁 +{int(res['total_cash']):,} ₪ получено!")
    if msg_target is not None:
        try:
            await msg_target.answer(gift_text, parse_mode="HTML")
        except Exception:
            if callback.bot is not None:
                await callback.bot.send_message(user_id, gift_text, parse_mode="HTML")
    elif callback.bot is not None:
        await callback.bot.send_message(user_id, gift_text, parse_mode="HTML")


async def ny_helicopter_money_loop(bots: dict) -> None:
    """Periodically drops random helicopter money while is_ny_event_active() is True."""
    from common.db_pool import get_pool, db_lock

    await asyncio.sleep(45)
    while True:
        try:
            now_ts = time.time()
            if not _is_ny_event_active(now_ts):
                await asyncio.sleep(1800)
                continue

            db = await get_pool()
            async with db_lock:
                raw_last = await _get_global_stat(db, NY_HELI_LAST_TS_KEY)
            last_ts = float(raw_last) if raw_last else 0.0
            next_interval = random.randint(NY_HELI_INTERVAL_MIN_SEC, NY_HELI_INTERVAL_MAX_SEC)

            if last_ts > 0 and (now_ts - last_ts) < next_interval:
                wait_sec = max(60.0, (last_ts + next_interval) - now_ts)
                await asyncio.sleep(min(wait_sec, 1800.0))
                continue

            res = await execute_helicopter_money_drop(db, bots, now_ts=now_ts)
            logger.info(f"[ny_heli] Drop result: {res}")
            await asyncio.sleep(random.randint(NY_HELI_INTERVAL_MIN_SEC, NY_HELI_INTERVAL_MAX_SEC))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[ny_heli] Loop error: {e}", exc_info=True)
            await asyncio.sleep(120)


async def ny_event_scheduler_loop(bots: dict) -> None:
    """
    One-shot MSK scheduler for NY 2027:
    - Runs run_auto_ny_gift_wave() once automatically on startup when is_ny_event_active().
    - Fires scheduled MSK milestones (23:00, 23:59 voice toast + drop, 01.01 11:00, 06.01 16:00, 07.01 04:00).
    """
    from common.db_pool import get_pool, db_lock

    await asyncio.sleep(25)
    auto_checked = False
    next_auto_retry_ts = 0.0
    while True:
        try:
            db = await get_pool()
            now_ts = time.time()
            now_msk = datetime.fromtimestamp(now_ts, tz=MSK)

            if not auto_checked and now_ts >= next_auto_retry_ts and _is_ny_event_active(now_ts):
                try:
                    wave_res = await run_auto_ny_gift_wave(db, bots, now_ts=now_ts)
                    logger.info(f"[ny_scheduler] Auto gift wave: {wave_res}")
                    if isinstance(wave_res, dict) and wave_res.get("status") in ("success", "skipped"):
                        if wave_res.get("reason") != "event_inactive":
                            auto_checked = True
                    else:
                        next_auto_retry_ts = time.time() + NY_AUTO_GIFT_RETRY_COOLDOWN_SEC
                except asyncio.CancelledError:
                    raise
                except Exception as wave_err:
                    next_auto_retry_ts = time.time() + NY_AUTO_GIFT_RETRY_COOLDOWN_SEC
                    logger.error(
                        f"[ny_scheduler] Auto gift wave failed, will retry after "
                        f"{NY_AUTO_GIFT_RETRY_COOLDOWN_SEC}s: {wave_err}",
                        exc_info=True,
                    )

            for ms_key, ms_dt in MILESTONE_SCHEDULE:
                # Fire if milestone time reached and within 24h catch-up window (never fire ancient milestones)
                age_sec = (now_msk - ms_dt).total_seconds()
                if 0 <= age_sec <= 86400:
                    async with db_lock:
                        done = await _get_global_stat(db, ms_key)
                    if done != "1":
                        ms_res = await run_ny_milestone(db, bots, ms_key, now_ts=now_ts)
                        logger.info(f"[ny_scheduler] Milestone {ms_key}: {ms_res}")

            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[ny_scheduler] Loop error: {e}", exc_info=True)
            await asyncio.sleep(60)
