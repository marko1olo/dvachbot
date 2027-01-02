# -*- coding: utf-8 -*-
"""
common/referral_engine.py — Centralized, Secure Referral & Virality UX Engine for ТГАЧ (dvachbot).

Responsibilities:
1. Phonetic alias generation and resolution (via common.anon_identity).
2. Anti-abuse verification (cross-board global checks):
   - Self-referral and mutual A<->B referral loop prevention.
   - Duplicate prevention (atomic INSERT OR IGNORE rowcount check + UNIQUE referred_id).
   - Banned/blocked referrer & referee rejection.
   - Global multi-board veteran detection (SUM(Users.posts_count) + Posts.author_id check).
   - Active economy detection (UserTransactions outside passive grants/drops).
   - Passive late-bind support: newcomers who received a passive drop/gift (e.g. ny_helicopter,
     newbie_grant, airdrop, daily_airdrop, or <=15 ₪ legacy seed) before clicking ref_<code>
     are NOT killed as not_new_user; instead they bind as 'pending' and unlock rewards after
     REFERRAL_MIN_POSTS_FOR_ACTIVATION non-shadow posts.
   - Per-referrer 24h reward cap (REFERRAL_MAX_DAILY_REWARDS).
   - Service bot filtering (TELEGRAM_SERVICE_BOT_IDS, user_id <= 0).
3. Financial ledger execution (atomic balance update + UserTransactions + Referrals persistence).
4. One-tap mobile UX formatting (isolated monospace <code> blocks for Telegram tap-to-copy,
   pending/progress status, verified economy cross-link buttons).
5. Realtime DM notifications with masked anon names (ZERO raw user_id / is_isolated leakage).
6. Telegram native 1-tap sharing links (t.me/share/url).
"""

import logging
import time
import urllib.parse
from typing import Optional, Dict, Any, Tuple, List, Set

from aiogram import types
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from common.anon_identity import get_referral_code, generate_anon_name, get_anon_id
from common.html_utils import escape_html
from common.db_pool import get_pool, db_lock, db_transaction
from common.config import SITE_PUBLIC_BASE_URL

logger = logging.getLogger("referral_engine")

# Canonical Financial Constants (15x boosted by user demand)
REFERRAL_REWARD_REFERRER: float = 22320.0  # 1488 * 15
REFERRAL_REWARD_REFEREE: float = 7500.0    # 500 * 15

# Anti-abuse & late-bind policy
REFERRAL_MIN_POSTS_FOR_ACTIVATION: int = 3
REFERRAL_GRACE_WINDOW_SEC: float = 7 * 86400.0  # 7 days for late-bound passive newcomers
PASSIVE_SEED_BALANCE_MAX: float = 15.0          # Legacy unexplained seed balance cap (live: 8..15)
REFERRAL_MAX_DAILY_REWARDS: int = 10            # Max active referral payouts per referrer / 24h

# Passive grant / drop categories that do NOT indicate active economy participation
PASSIVE_TX_CATEGORIES: frozenset[str] = frozenset({
    "newbie_grant",
    "daily_airdrop",
    "airdrop",
    "ny_auto_gift",
    "ny_helicopter",
    "reaction_bonus",
    "reaction_mimicry_bonus",
    "block_rain_in",
})

# Telegram Service Bot IDs that cannot participate
TELEGRAM_SERVICE_BOT_IDS = {777000, 1087968824, 136817688}

# Localized promo snippets for share/copy
VIRAL_SNIPPETS = {
    "ru": "Залетай в анонимный ТГАЧ без цензуры, регистрации и мамкиных вахтёров! Забирай 7,500 ₪ подгон на старт по ссылке:",
    "en": "Crawl into anonymous TGACH — zero censorship, zero jannies, pure chaos. Claim your 7,500 ₪ starter stash here:",
    "jp": "検閲なし・登録なしの匿名掲示板ТГАЧへ来い！リンク踏んで初期資金ボーナスを回収しろ:"
}


def _lock_owned() -> bool:
    return bool(getattr(db_lock, "is_owned_by_current_task", lambda: False)())


async def _table_exists(db, table_name: str) -> bool:
    async with db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ) as cur:
        return (await cur.fetchone()) is not None


async def _get_table_columns(db, table_name: str) -> Set[str]:
    if table_name not in {"Users", "Posts", "Referrals", "UserTransactions", "ReferralAliases"}:
        return set()
    async with db.execute(f"PRAGMA table_info({table_name})") as cur:
        rows = await cur.fetchall()
    return {str(r[1]) for r in rows}


async def _get_user_global_snapshot(db, user_id: int) -> Dict[str, Any]:
    """Aggregates Users state across ALL boards (never LIMIT 1)."""
    cols = await _get_table_columns(db, "Users")
    if not cols:
        return {"row_count": 0, "posts_sum": 0, "balance_sum": 0.0, "is_banned": False, "min_created_at": 0.0}

    status_expr = "MAX(CASE WHEN status IN ('banned', 'blocked') THEN 1 ELSE 0 END)" if "status" in cols else "0"
    created_expr = "MIN(CASE WHEN created_at > 0 THEN created_at ELSE NULL END)" if "created_at" in cols else "NULL"
    posts_expr = "COALESCE(SUM(COALESCE(posts_count, 0)), 0)" if "posts_count" in cols else "0"
    bal_expr = "COALESCE(SUM(COALESCE(balance, 0.0)), 0.0)" if "balance" in cols else "0.0"

    async with db.execute(
        f"SELECT COUNT(*), {posts_expr}, {bal_expr}, {status_expr}, {created_expr} FROM Users WHERE user_id = ?",
        (user_id,),
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return {"row_count": 0, "posts_sum": 0, "balance_sum": 0.0, "is_banned": False, "min_created_at": 0.0}

    return {
        "row_count": int(row[0] or 0),
        "posts_sum": int(row[1] or 0),
        "balance_sum": float(row[2] or 0.0),
        "is_banned": bool(row[3]),
        "min_created_at": float(row[4] or 0.0),
    }


async def _has_any_post_row(db, user_id: int) -> bool:
    """Checks Posts.author_id directly to catch stale Users.posts_count=0 rows."""
    if not await _table_exists(db, "Posts"):
        return False
    p_cols = await _get_table_columns(db, "Posts")
    if "author_id" not in p_cols:
        return False
    async with db.execute("SELECT 1 FROM Posts WHERE author_id = ? LIMIT 1", (user_id,)) as cur:
        return (await cur.fetchone()) is not None


async def _count_qualifying_posts(db, user_id: int) -> int:
    """
    Counts real non-shadow posts for unlocking a pending referral.
    When Posts table exists and holds rows for the user, shadow / shadow-rejected posts
    do NOT count toward unlocking rewards. Falls back to SUM(Users.posts_count) when
    Posts table is absent or has no rows for the user (e.g. minimal test schemas).
    """
    if await _table_exists(db, "Posts"):
        p_cols = await _get_table_columns(db, "Posts")
        if "author_id" in p_cols:
            async with db.execute("SELECT COUNT(*) FROM Posts WHERE author_id = ?", (user_id,)) as cur:
                total_rows = int((await cur.fetchone())[0] or 0)
            if total_rows > 0:
                filters = ["author_id = ?"]
                if "is_shadow" in p_cols:
                    filters.append("COALESCE(is_shadow, 0) = 0")
                if "is_shadow_reject" in p_cols:
                    filters.append("COALESCE(is_shadow_reject, 0) = 0")
                where_sql = " AND ".join(filters)
                async with db.execute(f"SELECT COUNT(*) FROM Posts WHERE {where_sql}", (user_id,)) as cur:
                    return int((await cur.fetchone())[0] or 0)

    snap = await _get_user_global_snapshot(db, user_id)
    return snap["posts_sum"]


async def _get_tx_categories(db, user_id: int) -> Set[str]:
    if not await _table_exists(db, "UserTransactions"):
        return set()
    async with db.execute(
        "SELECT DISTINCT category FROM UserTransactions WHERE user_id = ?",
        (user_id,),
    ) as cur:
        rows = await cur.fetchall()
    return {str(r[0]) for r in rows if r and r[0] is not None}


async def _referrer_daily_active_count(db, referrer_id: int, now_ts: float) -> int:
    cutoff = now_ts - 86400.0
    async with db.execute(
        "SELECT COUNT(*) FROM Referrals WHERE referrer_id = ? AND status = 'active' AND created_at >= ?",
        (referrer_id, cutoff),
    ) as cur:
        row = await cur.fetchone()
    return int(row[0] or 0) if row else 0


async def _credit_referral_rewards_in_tx(
    db,
    referrer_id: int,
    referred_id: int,
    board_id: str,
    now_int: int,
) -> Tuple[float, float]:
    """
    Credits referrer + referee balances, increments referrer's referrals_count,
    and writes UserTransactions rows. Caller MUST already hold db_transaction(db).
    Returns: (new_referrer_total_balance, new_referee_total_balance)
    """
    referee_anon = get_anon_id(referred_id, stream="ru")
    referrer_anon = get_anon_id(referrer_id, stream="ru")

    await db.execute("""
        INSERT INTO Users (user_id, board_id, balance, referrals_count)
        VALUES (?, ?, ?, 1)
        ON CONFLICT(user_id, board_id) DO UPDATE SET
        balance = balance + ?,
        referrals_count = referrals_count + 1
    """, (referrer_id, board_id, REFERRAL_REWARD_REFERRER, REFERRAL_REWARD_REFERRER))

    await db.execute("""
        INSERT INTO Users (user_id, board_id, balance)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id, board_id) DO UPDATE SET
        balance = balance + ?
    """, (referred_id, board_id, REFERRAL_REWARD_REFEREE, REFERRAL_REWARD_REFEREE))

    await db.execute("""
        INSERT INTO UserTransactions (user_id, amount, category, description, timestamp)
        VALUES (?, ?, 'referral', ?, ?)
    """, (referrer_id, REFERRAL_REWARD_REFERRER, f"Реферальный бонус за Анон [{referee_anon}]", now_int))

    await db.execute("""
        INSERT INTO UserTransactions (user_id, amount, category, description, timestamp)
        VALUES (?, ?, 'referral_welcome', ?, ?)
    """, (referred_id, REFERRAL_REWARD_REFEREE, f"Приветственный бонус от Анон [{referrer_anon}]", now_int))

    async with db.execute("SELECT SUM(balance) FROM Users WHERE user_id = ?", (referrer_id,)) as c_sum:
        sum_row = await c_sum.fetchone()
        new_ref_balance = float(sum_row[0] if sum_row and sum_row[0] is not None else REFERRAL_REWARD_REFERRER)

    async with db.execute("SELECT SUM(balance) FROM Users WHERE user_id = ?", (referred_id,)) as c_esum:
        esum_row = await c_esum.fetchone()
        new_referee_balance = float(esum_row[0] if esum_row and esum_row[0] is not None else REFERRAL_REWARD_REFEREE)

    return new_ref_balance, new_referee_balance


async def _send_referrer_active_dm(
    bot,
    referrer_id: int,
    referred_id: int,
    new_ref_balance: float,
    stream: str = "ru",
    unlocked_from_pending: bool = False,
) -> None:
    if not bot:
        return
    try:
        masked_referee_name = generate_anon_name(referred_id, stream=stream)
        if stream in ("en", "int"):
            title = "🤝 <b>REFERRAL UNLOCKED IN TGACH!</b>" if unlocked_from_pending else "🤝 <b>NEW REFERRAL IN TGACH!</b>"
            lead = (
                f"Recruit <b>{escape_html(masked_referee_name)}</b> finished starter posts and unlocked your payout!"
                if unlocked_from_pending
                else f"Fresh meat <b>{escape_html(masked_referee_name)}</b> just crawled in using your link!"
            )
            notif_msg = (
                f"{title}\n\n"
                f"{lead}\n"
                f"💰 Recruitment cut: <b>+{REFERRAL_REWARD_REFERRER:,.2f} ₪</b>\n"
                f"💳 Your balance: <code>{new_ref_balance:,.2f} ₪</code>\n\n"
                "<i>Drag more lurkers in via /ref — Abu pays for fresh bodies!</i>"
            )
        elif stream == "jp":
            title = "🤝 <b>紹介報酬が確定！</b>" if unlocked_from_pending else "🤝 <b>新しい紹介（リファラル）！</b>"
            notif_msg = (
                f"{title}\n\n"
                f"お前のリンクから新参 <b>{escape_html(masked_referee_name)}</b> が釣れたぞ！\n"
                f"💰 獲得ボーナス: <b>+{REFERRAL_REWARD_REFERRER:,.2f} ₪</b>\n"
                f"💳 現在の残高: <code>{new_ref_balance:,.2f} ₪</code>"
            )
        else:
            title = "🤝 <b>РЕФЕРАЛ РАЗБЛОКИРОВАН В ТГАЧ!</b>" if unlocked_from_pending else "🤝 <b>НОВЫЙ РЕФЕРАЛ В ТГАЧ!</b>"
            lead = (
                f"Приглашённый <b>{escape_html(masked_referee_name)}</b> добил стартовые посты — выплата зачислена!"
                if unlocked_from_pending
                else f"По твоей наводке на доску вкатился <b>{escape_html(masked_referee_name)}</b>!"
            )
            notif_msg = (
                f"{title}\n\n"
                f"{lead}\n"
                f"💰 Капнуло за вербовку: <b>+{REFERRAL_REWARD_REFERRER:,.2f} ₪</b>\n"
                f"💳 Твой баланс: <code>{new_ref_balance:,.2f} ₪</code>\n\n"
                "<i>Тащи ещё сычей через /ref — Абу щедро платит за свежее мясо!</i>"
            )
        await bot.send_message(referrer_id, notif_msg, parse_mode="HTML")
        logger.info(f"Referral notification sent to {referrer_id} for referee {referred_id}")
    except Exception as e:
        logger.warning(f"Could not send PM notification to referrer {referrer_id}: {e}")


async def _send_pending_dms(
    bot,
    referrer_id: int,
    referred_id: int,
    required_posts: int,
    stream: str = "ru",
) -> None:
    if not bot:
        return
    try:
        masked_referee = generate_anon_name(referred_id, stream=stream)
        if stream in ("en", "int"):
            ref_msg = (
                "⏳ <b>NEW RECRUIT LOCKED IN (PENDING)</b>\n\n"
                f"<b>{escape_html(masked_referee)}</b> joined via your link!\n"
                f"Since they already opened the bot before, payout unlocks automatically once they publish "
                f"<b>{required_posts}</b> posts.\n"
                f"💰 Pending cut: <b>+{REFERRAL_REWARD_REFERRER:,.2f} ₪</b> (check /ref)"
            )
        elif stream == "jp":
            ref_msg = (
                "⏳ <b>新しい紹介を仮登録！</b>\n\n"
                f"<b>{escape_html(masked_referee)}</b> がリンクを踏んだぞ。\n"
                f"<b>{required_posts}件</b> 投稿すると報酬が確定する。\n"
                f"💰 予定ボーナス: <b>+{REFERRAL_REWARD_REFERRER:,.2f} ₪</b>（/ref で確認）"
            )
        else:
            ref_msg = (
                "⏳ <b>НОВЫЙ РЕФЕРАЛ НА ПРОВЕРКЕ</b>\n\n"
                f"По твоей ссылке пришёл <b>{escape_html(masked_referee)}</b>!\n"
                f"На аккаунте уже был пассивный дроп без постов, поэтому анти-твинк держит награду до "
                f"<b>{required_posts}</b> обычных постов.\n"
                f"💰 К выплате: <b>+{REFERRAL_REWARD_REFERRER:,.2f} ₪</b> (статус в /ref)"
            )
        await bot.send_message(referrer_id, ref_msg, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"Could not send pending PM to referrer {referrer_id}: {e}")

    try:
        masked_referrer = generate_anon_name(referrer_id, stream=stream)
        if stream in ("en", "int"):
            ee_msg = (
                "⏳ <b>REFERRAL BONUS RESERVED</b>\n\n"
                f"Linked to inviter <b>{escape_html(masked_referrer)}</b>.\n"
                f"Post <b>{required_posts}</b> messages on the board to unlock your "
                f"<b>+{REFERRAL_REWARD_REFEREE:,.2f} ₪</b> starter stash!\n"
                "<i>Progress: /ref</i>"
            )
        elif stream == "jp":
            ee_msg = (
                "⏳ <b>紹介ボーナスを予約済み</b>\n\n"
                f"招待者: <b>{escape_html(masked_referrer)}</b>\n"
                f"<b>{required_posts}件</b> 投稿すると初期資金 "
                f"<b>+{REFERRAL_REWARD_REFEREE:,.2f} ₪</b> が付与される！\n"
                "<i>進捗: /ref</i>"
            )
        else:
            ee_msg = (
                "⏳ <b>РЕФЕРАЛЬНЫЙ ПОДГОН ЗАБРОНИРОВАН</b>\n\n"
                f"Привязка к пригласившему: <b>{escape_html(masked_referrer)}</b>.\n"
                f"Напиши <b>{required_posts}</b> обычных поста на борде — и тебе сразу капнет "
                f"<b>+{REFERRAL_REWARD_REFEREE:,.2f} ₪</b> на старт!\n"
                "<i>Прогресс: /ref</i>"
            )
        await bot.send_message(referred_id, ee_msg, parse_mode="HTML")
    except Exception as e:
        logger.debug(f"Could not send pending PM to referee {referred_id}: {e}")


async def _send_referee_activated_dm(
    bot,
    referrer_id: int,
    referred_id: int,
    new_referee_balance: float,
    stream: str = "ru",
) -> None:
    if not bot:
        return
    try:
        masked_referrer = generate_anon_name(referrer_id, stream=stream)
        if stream in ("en", "int"):
            msg = (
                "💰 <b>REFERRAL WELCOME BONUS UNLOCKED!</b>\n\n"
                f"Starter posts done — thanks to <b>{escape_html(masked_referrer)}</b> you pocketed "
                f"<b>+{REFERRAL_REWARD_REFEREE:,.2f} ₪</b>!\n"
                f"💳 Your balance: <code>{new_referee_balance:,.2f} ₪</code>\n"
                "<i>Check /wallet or /work to keep stacking.</i>"
            )
        elif stream == "jp":
            msg = (
                "💰 <b>紹介ボーナス確定！</b>\n\n"
                f"招待者 <b>{escape_html(masked_referrer)}</b> からの初期資金 "
                f"<b>+{REFERRAL_REWARD_REFEREE:,.2f} ₪</b> を回収したぞ！\n"
                f"💳 現在の残高: <code>{new_referee_balance:,.2f} ₪</code>"
            )
        else:
            msg = (
                "💰 <b>РЕФЕРАЛЬНЫЙ ПОДГОН ЗАЧИСЛЕН!</b>\n\n"
                f"Стартовые посты засчитаны — за переход от <b>{escape_html(masked_referrer)}</b> тебе капнуло "
                f"<b>+{REFERRAL_REWARD_REFEREE:,.2f} ₪</b>!\n"
                f"💳 Твой баланс: <code>{new_referee_balance:,.2f} ₪</code>\n"
                "<i>Залетай в /wallet, /daily или /work.</i>"
            )
        await bot.send_message(referred_id, msg, parse_mode="HTML")
    except Exception as e:
        logger.debug(f"Could not send activation PM to referee {referred_id}: {e}")


async def get_or_create_referral_code(db, user_id: int) -> str:
    """
    Returns the deterministic, phonetic ASCII referral code for user_id.
    Ensures it is registered in ReferralAliases table.
    """
    if not user_id or user_id <= 0:
        return "Anon0"

    ref_code = get_referral_code(user_id)
    try:
        if _lock_owned():
            await db.execute(
                "INSERT OR IGNORE INTO ReferralAliases (code, user_id) VALUES (?, ?)",
                (ref_code, user_id)
            )
        else:
            async with db_lock:
                await db.execute(
                    "INSERT OR IGNORE INTO ReferralAliases (code, user_id) VALUES (?, ?)",
                    (ref_code, user_id)
                )
    except Exception as e:
        logger.warning(f"Failed to ensure ReferralAlias for {user_id}: {e}")
    return ref_code


def build_referral_link(bot_username: str, ref_code: str) -> str:
    """
    Constructs the canonical deep link: https://t.me/<username>?start=ref_<ref_code>
    """
    clean_username = bot_username.lstrip("@").strip()
    return f"https://t.me/{clean_username}?start=ref_{ref_code}"


def build_share_url(ref_link: str, share_text: str) -> str:
    """
    Constructs Telegram native 1-tap share URL (opens chat picker on iOS/Android/Desktop).
    """
    return f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}&text={urllib.parse.quote(share_text)}"


async def resolve_referral_code(db, code_or_payload: str) -> Optional[int]:
    """
    Resolves a start payload or referral code to the referrer's user_id.
    Handles 'ref_Sholter5', 'ref-Sholter5', 'r_Sholter5', 'Sholter5', and legacy numeric strings.
    """
    if not code_or_payload:
        return None

    raw = str(code_or_payload).strip()
    for prefix in ("ref_", "ref-", "r_"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix):].strip()
            break

    if not raw:
        return None

    try:
        if _lock_owned():
            async with db.execute(
                "SELECT user_id FROM ReferralAliases WHERE code = ? COLLATE NOCASE LIMIT 1", (raw,)
            ) as cursor:
                row = await cursor.fetchone()
                if row and row[0] is not None:
                    return int(row[0])
        else:
            async with db_lock:
                async with db.execute(
                    "SELECT user_id FROM ReferralAliases WHERE code = ? COLLATE NOCASE LIMIT 1", (raw,)
                ) as cursor:
                    row = await cursor.fetchone()
                    if row and row[0] is not None:
                        return int(row[0])
    except Exception as e:
        logger.warning(f"Error querying ReferralAliases: {e}")

    if raw.isascii() and raw.isdecimal() and len(raw) >= 7:
        return int(raw)

    return None


async def classify_referral_eligibility(
    db,
    referred_id: int,
    referrer_id: int,
    now_ts: Optional[float] = None,
) -> Tuple[bool, str, bool]:
    """
    Cross-board anti-abuse eligibility classifier.
    Caller SHOULD hold db_lock when running inside a larger transaction.
    Returns: (eligible: bool, reason: str, is_late_bind: bool)
    """
    if now_ts is None:
        now_ts = time.time()

    if not referred_id or referred_id <= 0 or referred_id in TELEGRAM_SERVICE_BOT_IDS:
        return False, "invalid_referee", False
    if not referrer_id or referrer_id <= 0 or referrer_id in TELEGRAM_SERVICE_BOT_IDS:
        return False, "invalid_referrer", False
    if referred_id == referrer_id:
        return False, "self_referral", False

    # Referrer ban check (across all boards)
    referrer_snap = await _get_user_global_snapshot(db, referrer_id)
    if referrer_snap["is_banned"]:
        return False, "referrer_banned", False

    # Existing claim check
    if await _table_exists(db, "Referrals"):
        async with db.execute("SELECT 1 FROM Referrals WHERE referred_id = ? LIMIT 1", (referred_id,)) as c:
            if await c.fetchone():
                return False, "already_referred", False
        # Anti mutual ping-pong (A -> B already exists, reject B -> A)
        async with db.execute(
            "SELECT 1 FROM Referrals WHERE referrer_id = ? AND referred_id = ? LIMIT 1",
            (referred_id, referrer_id),
        ) as c:
            if await c.fetchone():
                return False, "mutual_referral", False

    # Global cross-board Users check (fixes LIMIT 1 multi-board veteran loophole)
    referee_snap = await _get_user_global_snapshot(db, referred_id)
    if referee_snap["is_banned"]:
        return False, "referee_banned", False
    if referee_snap["posts_sum"] > 0:
        return False, "not_new_user", False

    # Check actual Posts rows (closes stale Users.posts_count=0 loophole)
    if await _has_any_post_row(db, referred_id):
        return False, "not_new_user", False

    # Check UserTransactions provenance
    tx_cats = await _get_tx_categories(db, referred_id)
    active_tx_cats = tx_cats - PASSIVE_TX_CATEGORIES
    if active_tx_cats:
        return False, "not_new_user", False

    total_balance = referee_snap["balance_sum"]
    min_created_at = referee_snap["min_created_at"]
    if min_created_at > 0 and (now_ts - min_created_at) > REFERRAL_GRACE_WINDOW_SEC:
        return False, "grace_window_expired", False

    # Completely clean newcomer (0 balance, 0 tx)
    if total_balance <= 0.0 and not tx_cats:
        return True, "eligible", False

    # Unexplained positive balance above passive seed cap with no passive tx provenance
    if not tx_cats and total_balance > PASSIVE_SEED_BALANCE_MAX:
        return False, "not_new_user", False

    # Passive-only drop/gift or <=15 ₪ legacy seed with 0 posts -> eligible as late-bind!
    return True, "eligible_late_bind", True


async def get_referral_stats(db, user_id: int) -> Dict[str, Any]:
    """
    Fetches referral statistics for user_id (strictly read-only; never inflates
    total_earned with pending referrals, never exposes raw user_id).
    """
    stats: Dict[str, Any] = {
        "referrals_count": 0,
        "total_earned": 0.0,
        "recent_referrals": [],
        "pending_count": 0,
        "pending_earned": 0.0,
        "incoming_status": None,
        "incoming_posts": 0,
        "incoming_required_posts": REFERRAL_MIN_POSTS_FOR_ACTIVATION,
        "incoming_referrer_masked": None,
    }
    if not user_id or user_id <= 0:
        return stats

    try:
        async with db.execute(
            "SELECT COALESCE(SUM(referrals_count), 0) FROM Users WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row and row[0]:
                stats["referrals_count"] = int(row[0])

        if await _table_exists(db, "Referrals"):
            async with db.execute(
                "SELECT COUNT(*), COALESCE(SUM(reward_amount), 0) FROM Referrals WHERE referrer_id = ? AND status = 'active'",
                (user_id,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    ref_table_count = int(row[0] or 0)
                    ref_table_earned = float(row[1] or 0.0)
                    stats["referrals_count"] = max(stats["referrals_count"], ref_table_count)
                    stats["total_earned"] = max(ref_table_earned, stats["referrals_count"] * REFERRAL_REWARD_REFERRER)
                else:
                    stats["total_earned"] = stats["referrals_count"] * REFERRAL_REWARD_REFERRER

            async with db.execute(
                "SELECT COUNT(*), COALESCE(SUM(reward_amount), 0) FROM Referrals WHERE referrer_id = ? AND status = 'pending'",
                (user_id,),
            ) as cursor:
                p_row = await cursor.fetchone()
                if p_row and p_row[0]:
                    stats["pending_count"] = int(p_row[0])
                    stats["pending_earned"] = float(p_row[1] or (stats["pending_count"] * REFERRAL_REWARD_REFERRER))

            async with db.execute(
                "SELECT referrer_id, status FROM Referrals WHERE referred_id = ? LIMIT 1",
                (user_id,),
            ) as cursor:
                in_row = await cursor.fetchone()
                if in_row and in_row[1]:
                    stats["incoming_status"] = str(in_row[1])
                    stats["incoming_referrer_masked"] = generate_anon_name(int(in_row[0]), stream="ru")
                    if stats["incoming_status"] == "pending":
                        stats["incoming_posts"] = await _count_qualifying_posts(db, user_id)
        else:
            stats["total_earned"] = stats["referrals_count"] * REFERRAL_REWARD_REFERRER
    except Exception as e:
        logger.debug(f"get_referral_stats fallback: {e}")
        stats["total_earned"] = stats["referrals_count"] * REFERRAL_REWARD_REFERRER

    return stats


def format_referral_dashboard_message(
    user_id: int,
    bot_username: str,
    ref_code: str,
    stats: Dict[str, Any],
    board_id: str = "b",
    stream: str = "ru"
) -> Tuple[str, InlineKeyboardMarkup]:
    """
    Generates high-virality, mobile-optimized referral message and keyboard.
    CRITICAL: The referral link and code are wrapped in isolated <code>...</code> blocks
    so users on Telegram mobile can copy them in exactly one tap.
    Zero raw user_id / is_isolated leakage.
    """
    ref_link = build_referral_link(bot_username, ref_code)
    referrals_count = int(stats.get("referrals_count", 0) or 0)
    earned = float(stats.get("total_earned", referrals_count * REFERRAL_REWARD_REFERRER) or 0.0)
    pending_count = int(stats.get("pending_count", 0) or 0)
    pending_earned = float(stats.get("pending_earned", pending_count * REFERRAL_REWARD_REFERRER) or 0.0)
    incoming_status = stats.get("incoming_status")
    incoming_posts = int(stats.get("incoming_posts", 0) or 0)
    incoming_req = int(stats.get("incoming_required_posts", REFERRAL_MIN_POSTS_FOR_ACTIVATION) or REFERRAL_MIN_POSTS_FOR_ACTIVATION)
    incoming_referrer = stats.get("incoming_referrer_masked") or "Анон"

    from common import config as _cfg
    site_online = bool(getattr(_cfg, "SITE_ONLINE", False))
    site_url = f"{SITE_PUBLIC_BASE_URL.rstrip('/')}/{board_id}/"

    snippet = VIRAL_SNIPPETS.get(stream, VIRAL_SNIPPETS["ru"])
    share_url = build_share_url(ref_link, snippet)

    if stream in ("en", "int"):
        pending_line = (
            f"\n• Pending ({incoming_req} posts): <b>{pending_count}</b> (+<b>{int(pending_earned):,} ₪</b>)"
            if pending_count > 0 else ""
        )
        incoming_block = ""
        if incoming_status == "pending":
            left = max(0, incoming_req - incoming_posts)
            incoming_block = (
                f"\n\n⏳ <b>Your starter bonus:</b> {incoming_posts}/{incoming_req} posts "
                f"(+{int(REFERRAL_REWARD_REFEREE):,} ₪ from {escape_html(incoming_referrer)}, {left} left)"
            )
        elif incoming_status == "active":
            incoming_block = (
                f"\n\n✅ <b>Invited by:</b> {escape_html(incoming_referrer)} "
                f"(+{int(REFERRAL_REWARD_REFEREE):,} ₪ claimed)"
            )
        text = (
            "🤝 <b>TGACH REFERRAL SYSTEM</b>\n\n"
            f"Drag fellow degenerates in here and pocket <b>+{int(REFERRAL_REWARD_REFERRER):,} ₪</b> per fresh meat!\n"
            f"Your recruit also gets a <b>+{int(REFERRAL_REWARD_REFEREE):,} ₪</b> starter stash so they don't starve.\n\n"
            "🔗 <b>Your Invite Link (tap to copy):</b>\n"
            f"<code>{ref_link}</code>\n\n"
            "🏷 <b>Your Referral Code (tap to copy):</b>\n"
            f"<code>ref_{ref_code}</code>\n\n"
            "📊 <b>Your Catch:</b>\n"
            f"• Anons recruited: <b>{referrals_count}</b>\n"
            f"• Shekels farmed: <b>{int(earned):,} ₪</b>{pending_line}{incoming_block}\n\n"
            "💬 <b>Ready-to-paste bait for chats (tap to copy):</b>\n"
            f"<code>{escape_html(snippet)}\n{ref_link}</code>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📤 Share with Friend", url=share_url)],
            [
                InlineKeyboardButton(text="🖼 Card with QR", callback_data=f"gen_invite_pic:{board_id}"),
                InlineKeyboardButton(text="🌐 Web Version", url=site_url)
                if site_online
                else InlineKeyboardButton(text="⚡ Main Menu", callback_data="menu_main")
            ],
            [
                InlineKeyboardButton(text="👛 Wallet", callback_data="prof_wallet"),
                InlineKeyboardButton(text="🎁 /daily", callback_data="economy_daily"),
                InlineKeyboardButton(text="💼 /work", callback_data="work_main_hub"),
            ],
        ])
    elif stream == "jp":
        pending_line = (
            f"\n• 承認待ち（{incoming_req}投稿）: <b>{pending_count} 人</b>（+<b>{int(pending_earned):,} ₪</b>）"
            if pending_count > 0 else ""
        )
        incoming_block = ""
        if incoming_status == "pending":
            left = max(0, incoming_req - incoming_posts)
            incoming_block = (
                f"\n\n⏳ <b>あなたの紹介ボーナス:</b> {incoming_posts}/{incoming_req} 投稿 "
                f"（{escape_html(incoming_referrer)} から +{int(REFERRAL_REWARD_REFEREE):,} ₪、残り {left}）"
            )
        elif incoming_status == "active":
            incoming_block = (
                f"\n\n✅ <b>招待元:</b> {escape_html(incoming_referrer)} "
                f"（+{int(REFERRAL_REWARD_REFEREE):,} ₪ 受取済）"
            )
        text = (
            "🤝 <b>ТГАЧ 紹介（リファラル）システム</b>\n\n"
            f"知り合いの陰キャを引きずり込んで1人あたり <b>+{int(REFERRAL_REWARD_REFERRER):,} ₪</b> を回収しろ！\n"
            f"釣られた新参にも初期資金 <b>+{int(REFERRAL_REWARD_REFEREE):,} ₪</b> が支給される。\n\n"
            "🔗 <b>あなたの招待リンク（タップでコピー）:</b>\n"
            f"<code>{ref_link}</code>\n\n"
            "🏷 <b>招待コード（タップでコピー）:</b>\n"
            f"<code>ref_{ref_code}</code>\n\n"
            "📊 <b>あなたの統計:</b>\n"
            f"• 招待した人数: <b>{referrals_count} 人</b>\n"
            f"• 獲得シェケル: <b>{int(earned):,} ₪</b>{pending_line}{incoming_block}\n\n"
            "💬 <b>送信テキスト（タップでコピー）:</b>\n"
            f"<code>{escape_html(snippet)}\n{ref_link}</code>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📤 友達に共有", url=share_url)],
            [
                InlineKeyboardButton(text="🖼 QRカード作成", callback_data=f"gen_invite_pic:{board_id}"),
                InlineKeyboardButton(text="🌐 ウェブ版", url=site_url)
                if site_online
                else InlineKeyboardButton(text="⚡ メニュー", callback_data="menu_main")
            ],
            [
                InlineKeyboardButton(text="👛 財布", callback_data="prof_wallet"),
                InlineKeyboardButton(text="🎁 /daily", callback_data="economy_daily"),
                InlineKeyboardButton(text="💼 /work", callback_data="work_main_hub"),
            ],
        ])
    else:
        pending_line = (
            f"\n• В ожидании ({incoming_req} поста): <b>{pending_count}</b> (+<b>{int(pending_earned):,} ₪</b>)"
            if pending_count > 0 else ""
        )
        incoming_block = ""
        if incoming_status == "pending":
            left = max(0, incoming_req - incoming_posts)
            incoming_block = (
                f"\n\n⏳ <b>Твой стартовый бонус:</b> {incoming_posts}/{incoming_req} постов "
                f"(+{int(REFERRAL_REWARD_REFEREE):,} ₪ от {escape_html(incoming_referrer)}, осталось {left})"
            )
        elif incoming_status == "active":
            incoming_block = (
                f"\n\n✅ <b>Пригласил:</b> {escape_html(incoming_referrer)} "
                f"(+{int(REFERRAL_REWARD_REFEREE):,} ₪ получено)"
            )
        text = (
            "🤝 <b>РЕФЕРАЛЬНАЯ СИСТЕМА ТГАЧА</b>\n\n"
            f"Тащи сюда знакомых сычей и лутай <b>+{int(REFERRAL_REWARD_REFERRER):,} ₪</b> за каждого свежего ньюфага!\n"
            f"Приведённый битард тоже не с голой жопой останется — получит <b>+{int(REFERRAL_REWARD_REFEREE):,} ₪</b> на доширак и ставки.\n\n"
            "🔗 <b>Твоя ссылка-приманка (тапни, чтобы скопировать):</b>\n"
            f"<code>{ref_link}</code>\n\n"
            "🏷 <b>Твой реф-код (тапни, чтобы скопировать):</b>\n"
            f"<code>ref_{ref_code}</code>\n\n"
            "📊 <b>Улов по рефералке:</b>\n"
            f"• Завербовано анонов: <b>{referrals_count}</b>\n"
            f"• Срублено шекелей: <b>{int(earned):,} ₪</b>{pending_line}{incoming_block}\n\n"
            "💬 <b>Готовый зазыв для конф (тапни, чтобы скопировать):</b>\n"
            f"<code>{escape_html(snippet)}\n{ref_link}</code>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📤 Отправить другу", url=share_url)],
            [
                InlineKeyboardButton(text="🖼 Картинка с QR", callback_data=f"gen_invite_pic:{board_id}"),
                InlineKeyboardButton(text="🌐 Веб-версия", url=site_url)
                if site_online
                else InlineKeyboardButton(text="⚡ Всё меню", callback_data="menu_main")
            ],
            [
                InlineKeyboardButton(text="👛 Кошелёк", callback_data="prof_wallet"),
                InlineKeyboardButton(text="🎁 /daily", callback_data="economy_daily"),
                InlineKeyboardButton(text="💼 /work", callback_data="work_main_hub"),
            ],
        ])

    return text, kb


async def process_referral_activation(
    db,
    bot,
    referred_id: int,
    referrer_id: int,
    board_id: str = "b",
    stream: str = "ru",
    require_posts: int = 0,
    defer_late_bind: bool = True,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Executes atomic anti-abuse validation and reward distribution (or deferred 'pending' bind).
    - Brand-new direct referrals (0 posts, 0 balance, 0 tx):
      pay immediately when require_posts <= 0 (preserves existing /start ref_ flow),
      or bind as 'pending' when require_posts > 0.
    - Late-bound passive newcomers (0 posts globally, 0 Posts rows, passive drop/gift or
      <= PASSIVE_SEED_BALANCE_MAX legacy seed, within 7-day grace window if created_at > 0):
      when defer_late_bind=True, bind as 'pending' requiring at least
      max(require_posts, REFERRAL_MIN_POSTS_FOR_ACTIVATION) non-shadow posts.
    Returns: (success: bool, reason: str, details: dict)
    """
    now_ts = time.time()
    now_int = int(now_ts)

    async def _run_locked() -> Tuple[bool, str, Dict[str, Any]]:
        eligible, reason, is_late_bind = await classify_referral_eligibility(
            db, referred_id=referred_id, referrer_id=referrer_id, now_ts=now_ts
        )
        if not eligible:
            return False, reason, {}

        should_defer = (require_posts > 0) or (is_late_bind and defer_late_bind)
        req_posts = (
            max(int(require_posts), REFERRAL_MIN_POSTS_FOR_ACTIVATION)
            if (is_late_bind and defer_late_bind)
            else int(require_posts)
        )

        if not should_defer:
            active_24h = await _referrer_daily_active_count(db, referrer_id, now_ts)
            if active_24h >= REFERRAL_MAX_DAILY_REWARDS:
                return False, "referrer_daily_cap", {"daily_cap": REFERRAL_MAX_DAILY_REWARDS}

        target_status = "pending" if should_defer else "active"

        async with db_transaction(db):
            cur = await db.execute("""
                INSERT OR IGNORE INTO Referrals (referrer_id, referred_id, board_id, reward_amount, created_at, status)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (referrer_id, referred_id, board_id, REFERRAL_REWARD_REFERRER, now_ts, target_status))
            if (cur.rowcount or 0) != 1:
                return False, "already_referred", {}

            if target_status == "pending":
                return True, "pending", {
                    "status": "pending",
                    "required_posts": req_posts,
                    "current_posts": 0,
                    "referrer_reward": REFERRAL_REWARD_REFERRER,
                    "referee_reward": REFERRAL_REWARD_REFEREE,
                    "is_late_bind": is_late_bind,
                }

            new_ref_balance, _ = await _credit_referral_rewards_in_tx(
                db=db,
                referrer_id=referrer_id,
                referred_id=referred_id,
                board_id=board_id,
                now_int=now_int,
            )
            return True, "success", {
                "referrer_reward": REFERRAL_REWARD_REFERRER,
                "referee_reward": REFERRAL_REWARD_REFEREE,
                "new_balance": new_ref_balance,
                "is_late_bind": is_late_bind,
            }

    if _lock_owned():
        ok, status_reason, details = await _run_locked()
    else:
        async with db_lock:
            ok, status_reason, details = await _run_locked()

    if ok and status_reason == "pending":
        await _send_pending_dms(
            bot=bot,
            referrer_id=referrer_id,
            referred_id=referred_id,
            required_posts=int(details["required_posts"]),
            stream=stream,
        )
    elif ok and status_reason == "success":
        await _send_referrer_active_dm(
            bot=bot,
            referrer_id=referrer_id,
            referred_id=referred_id,
            new_ref_balance=float(details["new_balance"]),
            stream=stream,
            unlocked_from_pending=False,
        )

    return ok, status_reason, details


async def activate_pending_referral(
    db,
    bot,
    referred_id: int,
    board_id: Optional[str] = None,
    stream: str = "ru",
    min_posts: int = REFERRAL_MIN_POSTS_FOR_ACTIVATION,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Atomically promotes a 'pending' referral to 'active' once referred_id reaches
    min_posts qualifying (non-shadow) posts. Safe under concurrent calls: checks
    rowcount == 1 on UPDATE ... WHERE status = 'pending' inside db_transaction.
    """
    if not referred_id or referred_id <= 0:
        return False, "invalid_referee", {}

    now_ts = time.time()
    now_int = int(now_ts)

    async def _run_locked() -> Tuple[bool, str, Dict[str, Any]]:
        if not await _table_exists(db, "Referrals"):
            return False, "no_pending_referral", {}

        async with db.execute(
            "SELECT referrer_id, board_id FROM Referrals WHERE referred_id = ? AND status = 'pending' LIMIT 1",
            (referred_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return False, "no_pending_referral", {}

        referrer_id = int(row[0])
        ref_board_id = str(row[1] or board_id or "b")

        referrer_snap = await _get_user_global_snapshot(db, referrer_id)
        if referrer_snap["is_banned"]:
            return False, "referrer_banned", {}

        referee_snap = await _get_user_global_snapshot(db, referred_id)
        if referee_snap["is_banned"]:
            return False, "referee_banned", {}

        current_posts = await _count_qualifying_posts(db, referred_id)
        if current_posts < min_posts:
            return False, "insufficient_posts", {
                "current_posts": current_posts,
                "required_posts": min_posts,
            }

        active_24h = await _referrer_daily_active_count(db, referrer_id, now_ts)
        if active_24h >= REFERRAL_MAX_DAILY_REWARDS:
            return False, "referrer_daily_cap", {"daily_cap": REFERRAL_MAX_DAILY_REWARDS}

        async with db_transaction(db):
            upd = await db.execute(
                "UPDATE Referrals SET status = 'active' WHERE referred_id = ? AND status = 'pending'",
                (referred_id,),
            )
            if (upd.rowcount or 0) != 1:
                return False, "already_activated", {}

            new_ref_balance, new_referee_balance = await _credit_referral_rewards_in_tx(
                db=db,
                referrer_id=referrer_id,
                referred_id=referred_id,
                board_id=ref_board_id,
                now_int=now_int,
            )
            return True, "activated", {
                "referrer_id": referrer_id,
                "referred_id": referred_id,
                "board_id": ref_board_id,
                "referrer_reward": REFERRAL_REWARD_REFERRER,
                "referee_reward": REFERRAL_REWARD_REFEREE,
                "new_balance": new_ref_balance,
                "new_referee_balance": new_referee_balance,
                "current_posts": current_posts,
                "required_posts": min_posts,
            }

    if _lock_owned():
        ok, status_reason, details = await _run_locked()
    else:
        async with db_lock:
            ok, status_reason, details = await _run_locked()

    if ok and status_reason == "activated":
        await _send_referrer_active_dm(
            bot=bot,
            referrer_id=int(details["referrer_id"]),
            referred_id=referred_id,
            new_ref_balance=float(details["new_balance"]),
            stream=stream,
            unlocked_from_pending=True,
        )
        await _send_referee_activated_dm(
            bot=bot,
            referrer_id=int(details["referrer_id"]),
            referred_id=referred_id,
            new_referee_balance=float(details["new_referee_balance"]),
            stream=stream,
        )

    return ok, status_reason, details


async def settle_pending_referrals_for_referrer(
    db,
    bot,
    referrer_id: int,
    board_id: Optional[str] = None,
    stream: str = "ru",
    min_posts: int = REFERRAL_MIN_POSTS_FOR_ACTIVATION,
    limit: int = 25,
) -> int:
    """
    Lazy self-healing settlement: checks up to `limit` pending referrals of referrer_id
    and activates any whose qualifying post count has reached min_posts.
    Returns number of activated referrals.
    """
    if not referrer_id or referrer_id <= 0:
        return 0
    if not await _table_exists(db, "Referrals"):
        return 0

    pending_ids: List[int] = []
    if _lock_owned():
        async with db.execute(
            "SELECT referred_id FROM Referrals WHERE referrer_id = ? AND status = 'pending' LIMIT ?",
            (referrer_id, int(limit)),
        ) as cur:
            pending_ids = [int(r[0]) for r in await cur.fetchall()]
    else:
        async with db_lock:
            async with db.execute(
                "SELECT referred_id FROM Referrals WHERE referrer_id = ? AND status = 'pending' LIMIT ?",
                (referrer_id, int(limit)),
            ) as cur:
                pending_ids = [int(r[0]) for r in await cur.fetchall()]

    activated = 0
    for rid in pending_ids:
        ok, reason, _ = await activate_pending_referral(
            db=db, bot=bot, referred_id=rid, board_id=board_id, stream=stream, min_posts=min_posts
        )
        if ok and reason == "activated":
            activated += 1
        elif reason == "referrer_daily_cap":
            break
    return activated


async def process_start_referral(
    db,
    bot,
    user_id: int,
    text_payload: str,
    board_id: str = "b",
    stream: str = "ru",
    require_posts: int = 0,
    defer_late_bind: bool = True,
) -> bool:
    """
    Parses /start parameter and processes referral if applicable.
    Called on /start command in main.py.
    """
    if not text_payload:
        return False

    parts = text_payload.strip().split()
    if len(parts) <= 1:
        return False

    raw_token = parts[1].strip()
    if not (raw_token.lower().startswith(("ref_", "ref-", "r_")) or len(raw_token) >= 4):
        return False

    referrer_id = await resolve_referral_code(db, raw_token)
    if not referrer_id:
        logger.debug(f"Could not resolve referral code from token: {raw_token}")
        return False

    success, reason, _ = await process_referral_activation(
        db=db,
        bot=bot,
        referred_id=user_id,
        referrer_id=referrer_id,
        board_id=board_id,
        stream=stream,
        require_posts=require_posts,
        defer_late_bind=defer_late_bind,
    )
    if success:
        logger.info(f"Successfully processed referral ({reason}): referrer={referrer_id}, referee={user_id}")
        return True
    logger.debug(f"Referral activation rejected: {reason}")
    return False


async def handle_referral_command(
    message: types.Message,
    board_id: Optional[str] = "b",
    stream: str = "ru"
) -> None:
    """
    Unified command handler for /ref, /invite, /referral.
    Self-heals any eligible pending referrals for this user before rendering dashboard.
    """
    user_id = message.from_user.id if message.from_user else None
    if not user_id:
        return

    target_board = board_id or "b"
    bot_username = "dvach_chatbot"
    try:
        me = await message.bot.get_me()
        if me and me.username:
            bot_username = me.username
    except Exception as e:
        logger.debug(f"Could not get bot username: {e}")

    db = await get_pool()
    # Self-healing lazy activation for pending incoming/outgoing referrals
    try:
        await activate_pending_referral(db, message.bot, user_id, board_id=target_board, stream=stream)
        await settle_pending_referrals_for_referrer(db, message.bot, user_id, board_id=target_board, stream=stream)
    except Exception as settle_err:
        logger.debug(f"Pending referral lazy settle skipped for {user_id}: {settle_err}")

    ref_code = await get_or_create_referral_code(db, user_id)
    stats = await get_referral_stats(db, user_id)

    text, kb = format_referral_dashboard_message(
        user_id=user_id,
        bot_username=bot_username,
        ref_code=ref_code,
        stats=stats,
        board_id=target_board,
        stream=stream
    )

    await message.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    try:
        await message.delete()
    except Exception:
        pass
