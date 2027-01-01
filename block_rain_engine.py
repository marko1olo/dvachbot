# -*- coding: utf-8 -*-
"""
block_rain_engine.py — Departed Anon Money Rain.

Triggered after broadcaster circuit-breaker checks and deactivate_users_from_board_batch
confirm a real block. Atomically rains loose Users.balance funds (leaving locked
BankDeposits untouched) onto up to 5 distinct active anons on that board.
"""
from __future__ import annotations

import logging
import math
import random
import time
from typing import Any, Iterable, Optional

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from common import config as _config
from common.anon_identity import get_anon_id
from common.cyberchad_coordinator import AI_AUTHOR_IDS, is_mimicry_uid

logger = logging.getLogger("block_rain_engine")

BLOCK_RAIN_MIN_BALANCE: float = 1000.0
BLOCK_RAIN_WHALE_THRESHOLD: float = 100_000.0
BLOCK_RAIN_WHALE_BURN_RATE: float = 0.10
BLOCK_RAIN_WINNER_COUNT: int = 5
BLOCK_RAIN_COOLDOWN_SEC: float = 300.0
BLOCK_RAIN_LEAVER_ACTIVE_DAYS: int = 30
BLOCK_RAIN_WINNER_ACTIVE_DAYS: int = 7
BLOCK_RAIN_LAST_TS_KEY: str = "block_rain_last_ts"

_ALLOWED_PRAGMA_TABLES = frozenset({"Users", "Posts", "Mutes"})


def _normalize_board_id(board_id: str) -> str:
    return str(board_id or "b").strip().lower() or "b"


def _rain_cooldown_key(board_id: str) -> str:
    b = _normalize_board_id(board_id)
    return BLOCK_RAIN_LAST_TS_KEY if b == "b" else f"{BLOCK_RAIN_LAST_TS_KEY}:{b}"


def _fmt_money(amount: float) -> str:
    rounded = round(float(amount), 2)
    return f"{int(round(rounded)):,}" if abs(rounded - round(rounded)) < 1e-6 else f"{rounded:,.2f}"


def _is_eligible_user_id(user_id: Any) -> bool:
    return (
        isinstance(user_id, int)
        and not isinstance(user_id, bool)
        and user_id > 0
        and user_id not in _config.ADMIN_IDS
        and user_id not in AI_AUTHOR_IDS
        and not is_mimicry_uid(user_id)
    )


def compute_block_rain_split(wallet_total: float, winner_count: int) -> tuple[float, float, list[float]]:
    """Returns (burn, pool, shares) with round(sum(shares) + burn, 2) == round(wallet_total, 2)."""
    if winner_count <= 0:
        raise ValueError("winner_count must be positive")
    total_cents = int(round(max(0.0, float(wallet_total)) * 100))
    total = total_cents / 100.0
    burn = round(total * BLOCK_RAIN_WHALE_BURN_RATE, 2) if total > BLOCK_RAIN_WHALE_THRESHOLD else 0.0
    pool_cents = total_cents - int(round(burn * 100))
    whole_shekels, frac_cents = divmod(pool_cents, 100)
    base, rem = divmod(whole_shekels, winner_count)
    shares = [
        round(((base + (1 if idx < rem else 0)) * 100 + (frac_cents if idx == 0 else 0)) / 100.0, 2)
        for idx in range(winner_count)
    ]
    return burn, round(pool_cents / 100.0, 2), shares


def _format_leaver_label(leaver_id: int, is_isolated: bool) -> str:
    return "Анон" if is_isolated else f"Анон [{get_anon_id(leaver_id)}]"


def _format_winners_line(winners: list[tuple[int, bool]]) -> str:
    public_tags = [f"[{get_anon_id(uid)}]" for uid, iso in winners if not iso]
    iso_count = sum(1 for _, iso in winners if iso)
    if public_tags and iso_count:
        return f"{', '.join(public_tags)} +{iso_count} анон(а)"
    if public_tags:
        return ", ".join(public_tags)
    return f"{iso_count} анон(а)" if iso_count else "Аноны"


def _plural_live_anons(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} живого анона"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} живых анона"
    return f"{count} живых анонов"


def format_block_rain_announcement(
    *, board_id: str, leaver_id: int, leaver_is_isolated: bool,
    wallet_total: float, burn: float, winners: list[tuple[int, bool]], shares: list[float],
) -> str:
    """Formats public board copy without leaking TG names/IDs or isolated tags."""
    b = _normalize_board_id(board_id)
    leaver_label = _format_leaver_label(leaver_id, leaver_is_isolated)
    winners_line = _format_winners_line(winners)
    if shares and shares[0] != shares[-1]:
        per_winner = f"{_fmt_money(shares[-1])}–{_fmt_money(shares[0])} ₪"
    else:
        per_winner = f"{_fmt_money(shares[0])} ₪" if shares else "0 ₪"
    burn_line = f"\n🔥 Анти-инфляция (10% в Фонд Абу): <b>{_fmt_money(burn)} ₪</b>" if burn > 0 else ""
    return (
        "🪦 <b>ЛИВНУВШИЙ СКОТ ПОДЕЛИЛСЯ ЗАНАЧКОЙ!</b>\n\n"
        f"{leaver_label} реально заблокировал бота — наличные с его кошелька "
        f"(<b>{_fmt_money(wallet_total)} ₪</b>) рассыпались денежным дождём на "
        f"<b>{_plural_live_anons(len(winners))}</b> (+<b>{per_winner}</b> каждому):\n"
        f"{winners_line}{burn_line}\n\n"
        f"<i>Будешь активным в /{b}/ — залутаешь ещё!</i>"
    )


async def _get_global_stat_float(db: Any, key: str) -> float:
    async with db.execute("SELECT value FROM GlobalStats WHERE key = ?", (key,)) as cur:
        row = await cur.fetchone()
    if not row or row[0] is None:
        return 0.0
    try:
        val = float(row[0])
        return 0.0 if (math.isnan(val) or math.isinf(val)) else val
    except (TypeError, ValueError):
        return 0.0


async def _set_global_stat(db: Any, key: str, value: str) -> None:
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


async def _get_table_columns(db: Any, table_name: str) -> set[str]:
    if table_name not in _ALLOWED_PRAGMA_TABLES:
        raise ValueError(f"Unexpected table name: {table_name}")
    async with db.execute(f"PRAGMA table_info({table_name})") as cur:
        rows = await cur.fetchall()
    return {str(r[1]) for r in rows if len(r) > 1}


async def _pick_active_winners(
    db: Any, board_id: str, leaver_id: int, now_ts: float, posts_cols: set[str],
    limit: int = BLOCK_RAIN_WINNER_COUNT,
) -> list[tuple[int, bool]]:
    cutoff_ts = now_ts - BLOCK_RAIN_WINNER_ACTIVE_DAYS * 86400.0
    shadow_sql = "AND IFNULL(p.is_shadow, 0) = 0" if "is_shadow" in posts_cols else ""
    query = (
        "SELECT DISTINCT u.user_id, COALESCE("
        "(SELECT MAX(COALESCE(u2.is_isolated, 0)) FROM Users u2 WHERE u2.user_id = u.user_id), "
        "COALESCE(u.is_isolated, 0)) "
        "FROM Users u INNER JOIN Posts p ON p.author_id = u.user_id "
        f"WHERE u.board_id = ? AND u.status = 'active' AND u.user_id > 0 AND u.user_id != ? "
        f"AND p.board_id = ? AND p.timestamp >= ? {shadow_sql} "
        "AND NOT EXISTS (SELECT 1 FROM Users ub WHERE ub.user_id = u.user_id AND ub.status = 'banned')"
    )
    async with db.execute(query, (board_id, leaver_id, board_id, cutoff_ts)) as cur:
        rows = await cur.fetchall()

    muted_ids: set[int] = set()
    try:
        async with db.execute(
            "SELECT DISTINCT user_id FROM Mutes "
            "WHERE (board_id = ? OR board_id = 'ALL') AND mute_type IN ('shadow', 'ban') AND expires_at > ?",
            (board_id, now_ts),
        ) as cur:
            muted_ids = {int(r[0]) for r in await cur.fetchall() if r and r[0] is not None}
    except Exception as exc:
        logger.debug("[BlockRain] Mutes check skipped: %s", exc)

    seen: set[int] = set()
    candidates: list[tuple[int, bool]] = []
    for row in rows:
        uid = int(row[0])
        if uid in seen or uid in muted_ids or not _is_eligible_user_id(uid):
            continue
        seen.add(uid)
        candidates.append((uid, bool(int(row[1] or 0))))

    if len(candidates) <= limit:
        random.shuffle(candidates)
        return candidates
    return random.sample(candidates, limit)


async def _publish_block_rain_announcement(board_id: str, announcement_text: str, now_ts: float) -> Optional[int]:
    content = {
        "type": "text", "text": announcement_text,
        "is_system_message": True, "is_sage": True, "archive_allowed": True,
    }
    try:
        from common.database import create_post
        pnum = await create_post(author_id=0, board_id=board_id, content=content, timestamp=now_ts, stream="ru")
    except Exception as exc:
        logger.debug("[BlockRain] create_post skipped: %s", exc)
        return None
    if not pnum:
        return None

    try:
        from shared_state import (
            board_data, enqueue_board_message, messages_storage,
            post_to_messages, state, storage_lock,
        )
        board_entry = board_data.get(board_id)
        b_users = board_entry.get("users") if isinstance(board_entry, dict) else None
        active_users = (
            set(b_users.get("active") or ()) - set(b_users.get("banned") or ())
            if isinstance(b_users, dict) else set()
        )
        if active_users:
            async with storage_lock:
                state["post_counter"] = max(state.get("post_counter", 0), pnum)
                post_to_messages.setdefault(pnum, {})
                messages_storage.setdefault(pnum, {
                    "board_id": board_id, "author_id": 0, "content": content, "timestamp": now_ts,
                })
            await enqueue_board_message(board_id, {
                "recipients": active_users, "board_id": board_id, "post_num": pnum,
                "author_id": 0, "author_name": "Абу", "content": content,
                "reply_to": None, "is_op": False,
            })
    except Exception as exc:
        logger.debug("[BlockRain] enqueue_board_message skipped: %s", exc)
    return pnum


async def _notify_winners_dm(
    board_id: str, winners: list[tuple[int, bool]], shares: list[float], bot_instance: Any = None,
) -> int:
    bots_to_try: list[Any] = []
    if bot_instance is not None and hasattr(bot_instance, "send_message"):
        bots_to_try.append(bot_instance)
    else:
        try:
            from shared_state import GLOBAL_BOTS
            b = GLOBAL_BOTS.get(board_id) or GLOBAL_BOTS.get("b")
            if b is not None and hasattr(b, "send_message"):
                bots_to_try.append(b)
        except Exception as exc:
            logger.debug("[BlockRain] GLOBAL_BOTS lookup skipped: %s", exc)
    if not bots_to_try:
        return 0

    sent = 0
    for (uid, _), share in zip(winners, shares):
        dm_text = (
            "🌧 <b>Денежный дождь!</b>\n"
            f"Ливнувший анон оставил заначку в /{board_id}/ — "
            f"тебе прилетело <b>+{_fmt_money(share)} ₪</b> на кошелёк. /wallet"
        )
        for bot in bots_to_try:
            try:
                await bot.send_message(chat_id=uid, text=dm_text, parse_mode="HTML", disable_notification=True)
                sent += 1
                break
            except (TelegramForbiddenError, TelegramBadRequest):
                break
            except Exception as exc:
                logger.debug("[BlockRain] Winner DM failed for uid=%s: %s", uid, exc)
    return sent


async def execute_block_rain(
    leaver_id: int, board_id: str, *, db: Any = None, bot_instance: Any = None,
    now_ts: Optional[float] = None, announce: bool = True, send_dms: bool = True,
) -> Optional[dict[str, Any]]:
    """Atomically redistributes a confirmed blocked user's loose wallet across up to 5 active anons."""
    if not _is_eligible_user_id(leaver_id):
        return None
    b = _normalize_board_id(board_id)
    ts = time.time() if now_ts is None else float(now_ts)
    cooldown_key = _rain_cooldown_key(b)

    from common.database import add_to_abu_fund, record_user_transaction
    from common.db_pool import db_transaction, get_pool

    conn = db if db is not None else await get_pool()
    payload: Optional[dict[str, Any]] = None

    async with db_transaction(conn):
        last_ts = await _get_global_stat_float(conn, cooldown_key)
        if last_ts > 0.0 and (ts - last_ts) < BLOCK_RAIN_COOLDOWN_SEC:
            return None

        async with conn.execute(
            "SELECT board_id, status, COALESCE(balance, 0.0), COALESCE(is_isolated, 0) FROM Users WHERE user_id = ?",
            (leaver_id,),
        ) as cur:
            user_rows = await cur.fetchall()
        if not user_rows or any(str(r[1] or "").lower() == "banned" for r in user_rows):
            return None

        board_row = next((r for r in user_rows if _normalize_board_id(r[0]) == b), None)
        if board_row is None or str(board_row[1] or "").lower() != "blocked":
            return None

        has_other_active = any(
            _normalize_board_id(r[0]) != b and str(r[1] or "").lower() == "active" for r in user_rows
        )
        if b != "b" and has_other_active:
            return None

        wallet_total = round(sum(float(r[2] or 0.0) for r in user_rows), 2)
        if wallet_total < BLOCK_RAIN_MIN_BALANCE:
            return None

        posts_cols = await _get_table_columns(conn, "Posts")
        shadow_sql = "AND IFNULL(is_shadow, 0) = 0" if "is_shadow" in posts_cols else ""
        async with conn.execute(
            f"SELECT MAX(timestamp) FROM Posts WHERE author_id = ? {shadow_sql}", (leaver_id,)
        ) as cur:
            last_post_row = await cur.fetchone()
        last_post_ts = float(last_post_row[0]) if last_post_row and last_post_row[0] is not None else 0.0
        if last_post_ts <= 0.0 or last_post_ts < ts - BLOCK_RAIN_LEAVER_ACTIVE_DAYS * 86400.0:
            return None

        winners = await _pick_active_winners(conn, b, leaver_id, ts, posts_cols)
        if not winners:
            return None

        async with conn.execute(
            "UPDATE Users SET balance = 0.0 WHERE user_id = ? AND COALESCE(balance, 0.0) != 0.0", (leaver_id,)
        ) as cur:
            if cur.rowcount == 0:
                return None

        async with conn.execute("SELECT COALESCE(SUM(balance), 0.0) FROM Users WHERE user_id = ?", (leaver_id,)) as cur:
            after_row = await cur.fetchone()
        if abs(float(after_row[0] or 0.0)) > 1e-6:
            raise RuntimeError("Leaver wallet was not atomically zeroed")

        burn, pool, shares = compute_block_rain_split(wallet_total, len(winners))
        if burn > 0.0:
            await add_to_abu_fund(conn, burn, donor_id=leaver_id, reason=f"block_rain_burn:{b}")

        tx_ts = int(ts)
        await record_user_transaction(
            conn, leaver_id, -wallet_total, "block_rain_out",
            f"Денежный дождь после блокировки /{b}/ ({len(winners)} анонов)", tx_ts,
        )
        for (winner_id, _), share in zip(winners, shares):
            async with conn.execute(
                "UPDATE Users SET balance = COALESCE(balance, 0.0) + ? WHERE user_id = ? AND board_id = ?",
                (share, winner_id, b),
            ) as cur:
                if cur.rowcount != 1:
                    raise RuntimeError(f"Failed to credit winner {winner_id} on {b}")
            await record_user_transaction(
                conn, winner_id, share, "block_rain_in",
                f"Денежный дождь от ливнувшего анона в /{b}/", tx_ts,
            )

        await _set_global_stat(conn, cooldown_key, str(ts))
        leaver_iso = any(bool(int(r[3] or 0)) for r in user_rows)
        announcement = format_block_rain_announcement(
            board_id=b, leaver_id=leaver_id, leaver_is_isolated=leaver_iso,
            wallet_total=wallet_total, burn=burn, winners=winners, shares=shares,
        )
        payload = {
            "status": "success", "board_id": b,
            "leaver_label": _format_leaver_label(leaver_id, leaver_iso),
            "leaver_is_isolated": leaver_iso, "wallet_total": wallet_total, "burn": burn, "pool": pool,
            "winners": [{"user_id": u, "is_isolated": iso, "share": s} for (u, iso), s in zip(winners, shares)],
            "announcement_text": announcement, "post_num": None, "dms_sent": 0,
        }

    if payload is None:
        return None
    if announce:
        payload["post_num"] = await _publish_block_rain_announcement(b, payload["announcement_text"], ts)
    if send_dms:
        payload["dms_sent"] = await _notify_winners_dm(
            b, [(w["user_id"], w["is_isolated"]) for w in payload["winners"]],
            [w["share"] for w in payload["winners"]], bot_instance=bot_instance,
        )
    logger.info("[BlockRain] Fired on /%s/: total=%s burn=%s winners=%d", b, payload["wallet_total"], payload["burn"], len(payload["winners"]))
    return payload


async def process_block_rain_candidates(
    user_ids: Iterable[int], board_id: str, *, bot_instance: Any = None, db: Any = None,
    now_ts: Optional[float] = None, announce: bool = True, send_dms: bool = True,
) -> list[dict[str, Any]]:
    """Checks newly blocked users in order; triggers at most one rain per cooldown window."""
    results: list[dict[str, Any]] = []
    seen: set[int] = set()
    for raw_uid in user_ids:
        if isinstance(raw_uid, bool) or not isinstance(raw_uid, int) or raw_uid in seen:
            continue
        seen.add(raw_uid)
        try:
            res = await execute_block_rain(
                raw_uid, board_id, db=db, bot_instance=bot_instance,
                now_ts=now_ts, announce=announce, send_dms=send_dms,
            )
            if res is not None:
                results.append(res)
                break
        except Exception as exc:
            logger.debug("[BlockRain] Candidate %s on /%s/ skipped: %s", raw_uid, board_id, exc)
    return results


def schedule_block_rain_for_users(
    user_ids: Iterable[int], board_id: str, *, bot_instance: Any = None,
) -> Any:
    """Fire-and-forget wrapper used by broadcaster._remove_blocked_users()."""
    uids = [uid for uid in user_ids if isinstance(uid, int) and not isinstance(uid, bool)]
    if not uids:
        return None
    from common.task_manager import spawn_task
    return spawn_task(
        process_block_rain_candidates(uids, board_id, bot_instance=bot_instance),
        name=f"block_rain_{_normalize_board_id(board_id)}",
    )
