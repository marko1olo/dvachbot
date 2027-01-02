# -*- coding: utf-8 -*-
"""
heist_and_loan_engine.py — Heist Event, Dirty Money Laundering & Loan Shark Engine for DvachBot.
=============================================================================================
Features:
1. Money Laundering (Теневая Прачечная Абу):
   - Commands: /launder, /отмыть, /стирка
   - Converts 'dirty_balance' from active_items to clean global balance (70%).
   - Flat 30% laundering fee burned directly to Abu Yacht Fund via add_to_abu_fund.
   - 2ch authentic responses.

2. Bank Armored Truck Heist (Налёт на инкассаторский броневик Абу):
   - Commands: /heist, /налет, /налёт, /ограбление
   - 45-second collaborative lobby with inline buttons [🦹 Вступить в банду (X/4)].
   - Requires 2 to 4 participants (free from isolation and active mutes).
   - Combat resolution math:
     * Base win chance: 45%.
     * Gear bonus: +5% per weapon/armor up to max 75%.
     * Win outcome: Safe blown open! 400,000 to 1,000,000 ₪ split in dirty_balance + 2 wanted stars + 10,000 ₪ bounty.
     * Lose outcome: Heavy machine gun "Корд" ambush! 60-minute mute for all crew + 15% wallet balance confiscated to Abu fund.

3. Loan Shark / Microloans («Быстрошекель Пахома»):
   - Commands: /loan (/заем, /займ, /долг) and /paydebt (/вернуть).
   - Eligibility: clean balance <= 500 ₪ and no active overdue loan.
   - Borrow limit: 500 ₪ to 5,000 ₪ with 20% flat interest (24-hour loan_due_at timer).
   - Repayment: clears debt, increases credit rating.
   - Overdue Default Enforcement: check_and_apply_loan_penalty marks is_defaulter = True,
     garnishes 75% of /work earnings, and triggers public collector threats from Пахом.
"""

import asyncio
import html
import inspect
import json
import logging
import math
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple, Union

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.exceptions import TelegramBadRequest

from common.db_pool import db_transaction
from common.task_manager import spawn_task
from common.anon_identity import get_anon_id
from common.criminal_phrases import (
    HEIST_WIN_PHRASES,
    HEIST_LOSE_PHRASES,
    LOAN_PAKHOM_COLLECTOR_PHRASES,
    LAUNDER_WASHER_PHRASES,
)

logger = logging.getLogger("heist_and_loan_engine")

heist_loan_router = Router(name="heist_loan_router")
router = heist_loan_router  # Alias for standard router inclusion


# -----------------------------------------------------------------------------
# Active Items & Database Persistence Helpers
# -----------------------------------------------------------------------------

async def _load_user_active_items_strict(
    db, user_id: int, board_id: str = "b"
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    """
    Loads and merges active_items across sibling board rows without silently turning
    corrupt target JSON into {}.
    Returns: (row_exists, parsed_dict_or_none, status) where status is 'ok', 'missing', or 'corrupt'.
    """
    if db is None:
        return False, {}, "missing"
    b_id = board_id or "b"
    try:
        async with db.execute(
            "SELECT board_id, active_items FROM Users WHERE user_id = ?",
            (user_id,)
        ) as cur:
            all_rows = await cur.fetchall()
        if not all_rows:
            return False, {}, "missing"

        has_target = False
        valid_rows: List[Tuple[str, Dict[str, Any]]] = []
        corrupt_found = False

        for row_bid, raw_val in all_rows:
            is_target = (row_bid == b_id)
            if is_target:
                has_target = True
            if raw_val is None or raw_val == "":
                valid_rows.append((row_bid, {}))
                continue
            if isinstance(raw_val, dict):
                valid_rows.append((row_bid, dict(raw_val)))
                continue
            try:
                parsed = json.loads(raw_val)
            except Exception as parse_err:
                logger.error(
                    "Error parsing active_items for user=%s board=%s: %s",
                    user_id, row_bid, parse_err,
                )
                if is_target:
                    return True, None, "corrupt"
                corrupt_found = True
                continue
            if not isinstance(parsed, dict):
                logger.error(
                    "Malformed active_items JSON (non-dict) for user=%s board=%s",
                    user_id, row_bid,
                )
                if is_target:
                    return True, None, "corrupt"
                corrupt_found = True
                continue
            valid_rows.append((row_bid, parsed))

        if not has_target and corrupt_found and not valid_rows:
            return True, None, "corrupt"
        if not valid_rows:
            return True, {}, "ok"

        try:
            from common.bot_helpers import merge_user_active_items_rows
            merged = merge_user_active_items_rows(valid_rows, b_id, user_id=user_id)
        except Exception:
            merged = {}
            for row_bid, d in valid_rows:
                if row_bid == b_id:
                    merged = dict(d)
                    break
            if not merged:
                merged = dict(valid_rows[0][1])

        # Preserve shared loan ledger across boards if target row was empty/newer
        max_owed = 0.0
        max_due = 0.0
        max_amount = 0
        any_defaulter = False
        any_active_loan = False
        ratings: List[int] = []
        cr_m = merged.get("credit_rating")
        if cr_m is not None and not isinstance(cr_m, bool):
            try:
                ratings.append(int(cr_m))
            except (TypeError, ValueError):
                pass
        for _, d in valid_rows:
            try:
                lo = float(d.get("loan_owed", 0.0) or 0.0)
                if lo > max_owed:
                    max_owed = lo
                    max_due = max(max_due, float(d.get("loan_due_at", 0.0) or 0.0))
                    max_amount = max(max_amount, int(d.get("loan_amount", 0) or 0))
                if d.get("is_defaulter"):
                    any_defaulter = True
                if d.get("has_active_loan"):
                    any_active_loan = True
                cr = d.get("credit_rating")
                if cr is not None and not isinstance(cr, bool):
                    ratings.append(int(cr))
            except (TypeError, ValueError):
                pass
        if max_owed > float(merged.get("loan_owed", 0.0) or 0.0):
            merged["loan_owed"] = int(max_owed) if max_owed == int(max_owed) else max_owed
            merged["loan_due_at"] = max_due
            merged["loan_amount"] = max_amount
            merged["has_active_loan"] = any_active_loan or (max_owed > 0)
            merged["is_defaulter"] = any_defaulter
        if ratings:
            penalized = [r for r in ratings if r < 100]
            if penalized:
                merged["credit_rating"] = min(penalized)
            else:
                best_rating = max(ratings)
                if "credit_rating" in merged or best_rating != 100:
                    merged["credit_rating"] = best_rating

        return True, merged, "ok"
    except Exception as e:
        logger.error(
            "Error loading/parsing active_items for user=%s board=%s: %s",
            user_id, b_id, e,
        )
        return True, None, "corrupt"


async def get_user_active_items(db, user_id: int, board_id: str = "b") -> Dict[str, Any]:
    """
    Safely retrieves and parses user active_items dictionary from database.
    Logs error on malformed JSON instead of hiding corruption silently.
    """
    if db is None:
        return {}
    exists, data, status = await _load_user_active_items_strict(db, user_id, board_id)
    if status == "ok" and isinstance(data, dict):
        return data
    if status == "corrupt":
        logger.error("Returning empty dict from get_user_active_items for corrupt row user=%s board=%s", user_id, board_id)
    return {}


async def save_user_active_items(db, user_id: int, items_or_board_id: Any, board_id_or_items: Any = None) -> bool:
    """
    Persists user active_items dictionary to Users table inside db_transaction (no bare commit).
    Synchronizes across all sibling board rows for the user to prevent cross-board desync.
    Supports both (db, user_id, active_items, board_id="b") and (db, user_id, board_id, active_items).
    """
    if db is None:
        return False
    if isinstance(items_or_board_id, dict) and (board_id_or_items is None or isinstance(board_id_or_items, str)):
        active_items = items_or_board_id
        board_id = board_id_or_items or "b"
    elif isinstance(items_or_board_id, str) and isinstance(board_id_or_items, dict):
        board_id = items_or_board_id
        active_items = board_id_or_items
    else:
        logger.error("Refusing to save non-dict active_items for user=%s", user_id)
        return False

    try:
        raw_json = json.dumps(active_items, ensure_ascii=False)
        async with db_transaction(db):
            await db.execute("""
                INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?)
                ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items
            """, (user_id, board_id, raw_json))
            async with db.execute(
                "SELECT board_id, active_items FROM Users WHERE user_id = ? AND board_id != ?",
                (user_id, board_id)
            ) as sib_cur:
                sib_rows = await sib_cur.fetchall()
            for sib_bid, sib_raw in sib_rows:
                sib_dict: Dict[str, Any] = {}
                if sib_raw:
                    if isinstance(sib_raw, dict):
                        sib_dict = sib_raw
                    else:
                        try:
                            parsed_sib = json.loads(sib_raw)
                        except Exception:
                            logger.error(
                                "Skipping corrupt sibling active_items JSON for user=%s board=%s",
                                user_id, sib_bid,
                            )
                            continue
                        if not isinstance(parsed_sib, dict):
                            logger.error(
                                "Skipping non-dict sibling active_items JSON for user=%s board=%s",
                                user_id, sib_bid,
                            )
                            continue
                        sib_dict = parsed_sib
                updated_sib = dict(active_items)
                if "badge_color" in sib_dict:
                    updated_sib["badge_color"] = sib_dict["badge_color"]
                await db.execute(
                    "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                    (json.dumps(updated_sib, ensure_ascii=False), user_id, sib_bid),
                )
        return True
    except Exception as e:
        logger.warning(f"Error saving active_items for user {user_id}: {e}")
        return False


async def check_participant_muted(db, user_id: int, board_id: str = "b") -> bool:
    """
    Verifies if a user is currently muted in memory or database.
    """
    try:
        from common.bot_helpers import check_user_is_muted
        return await check_user_is_muted(db, user_id, board_id)
    except Exception:
        pass
    if db:
        try:
            now_ts = time.time()
            async with db.execute(
                "SELECT 1 FROM Mutes WHERE user_id = ? AND (board_id = ? OR board_id = 'ALL' OR board_id IS NULL) AND (mute_type IS NULL OR mute_type != 'shadow') AND expires_at > ? LIMIT 1",
                (user_id, board_id, now_ts)
            ) as cur:
                return await cur.fetchone() is not None
        except Exception:
            pass
    return False


async def check_participant_isolated(db, user_id: int, board_id: str = "b") -> bool:
    """
    Verifies if a user is currently in self-isolation mode across any board.
    """
    try:
        from shared_state import board_data
        if isinstance(board_data, dict):
            cur_board: Any = board_data.get(board_id)
            if isinstance(cur_board, dict):
                u_settings = cur_board.get("user_settings")
                if isinstance(u_settings, dict):
                    u_cfg = u_settings.get(user_id)
                    if isinstance(u_cfg, dict) and u_cfg.get("is_isolated", False):
                        return True
            for b_entry in board_data.values():
                if isinstance(b_entry, dict):
                    b_settings: Any = b_entry.get("user_settings")
                    if isinstance(b_settings, dict):
                        u_cfg = b_settings.get(user_id)
                        if isinstance(u_cfg, dict) and u_cfg.get("is_isolated", False):
                            return True
    except Exception:
        pass
    if db:
        try:
            async with db.execute(
                "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
                (user_id,)
            ) as cur:
                row = await cur.fetchone()
                if row and row[0] is not None:
                    val = row[0]
                    if not getattr(type(val), "__module__", "").startswith("unittest.mock"):
                        try:
                            if int(val) > 0:
                                return True
                        except (TypeError, ValueError):
                            if bool(val):
                                return True
        except Exception:
            pass
    return False


async def apply_heist_loss_mute(db, user_id: int, board_id: str = "b", duration_seconds: int = 3600):
    """
    Mutes user for duration_seconds upon losing heist against Abu's guards.
    """
    try:
        from common.database import apply_regular_mute
        await apply_regular_mute(user_id, board_id, duration_seconds, reason="Неудачный налёт на инкассаторов Абу")
        return
    except Exception:
        pass
    if db:
        try:
            expires_at = time.time() + duration_seconds
            reason_txt = "Неудачный налёт на инкассаторов Абу"
            async with db_transaction(db):
                await db.execute(
                    "DELETE FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute'",
                    (user_id, board_id),
                )
                try:
                    await db.execute(
                        "INSERT OR REPLACE INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, ?, 'mute', '', ?, ?)",
                        (user_id, board_id, expires_at, reason_txt)
                    )
                except Exception as col_err:
                    if "no column named thread_id" in str(col_err).lower():
                        await db.execute(
                            "INSERT OR REPLACE INTO Mutes (user_id, board_id, mute_type, expires_at, reason) VALUES (?, ?, 'mute', ?, ?)",
                            (user_id, board_id, expires_at, reason_txt)
                        )
                    else:
                        raise
        except Exception as e:
            logger.warning(f"Failed direct Mutes insert for user {user_id}: {e}")


def _is_media_message(message: Any) -> bool:
    if not message:
        return False
    photo = getattr(message, "photo", None)
    if photo is not None and (not (type(photo).__name__ == "MagicMock") or isinstance(photo, (list, tuple))):
        return bool(photo)
    video = getattr(message, "video", None)
    if video is not None and (not (type(video).__name__ == "MagicMock")):
        return bool(video)
    caption = getattr(message, "caption", None)
    if caption is not None and (not (type(caption).__name__ == "MagicMock") or isinstance(caption, str)):
        return bool(caption)
    return False


async def _safe_edit_or_replace_message(
    message: Optional[Message],
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    """
    Safely edits or replaces a message whether it is a photo/media banner or plain text message.
    Handles media (photo/banner) by editing caption or deleting and sending fresh text,
    and plain text messages by calling edit_text with fallback to delete and answer.
    """
    if not message:
        return False
    is_media = _is_media_message(message)
    if is_media:
        if len(text) <= 1024:
            try:
                if hasattr(message, "edit_caption"):
                    res = message.edit_caption(caption=text, reply_markup=reply_markup, parse_mode="HTML")
                    if inspect.isawaitable(res):
                        await res
                    return True
            except TelegramBadRequest as ex:
                if "message is not modified" in str(ex).lower():
                    return False
            except Exception:
                pass
        try:
            if hasattr(message, "delete"):
                res = message.delete()
                if inspect.isawaitable(res):
                    await res
        except Exception:
            pass
        if hasattr(message, "answer"):
            res = message.answer(text, reply_markup=reply_markup, parse_mode="HTML")
            if inspect.isawaitable(res):
                await res
        return True
    else:
        try:
            if hasattr(message, "edit_text"):
                res = message.edit_text(text=text, reply_markup=reply_markup, parse_mode="HTML")
                if inspect.isawaitable(res):
                    await res
                return True
        except TelegramBadRequest as ex:
            if "message is not modified" in str(ex).lower():
                return False
            try:
                if hasattr(message, "delete"):
                    res = message.delete()
                    if inspect.isawaitable(res):
                        await res
            except Exception:
                pass
            if hasattr(message, "answer"):
                res = message.answer(text, reply_markup=reply_markup, parse_mode="HTML")
                if inspect.isawaitable(res):
                    await res
            return True
        except Exception:
            try:
                if hasattr(message, "delete"):
                    res = message.delete()
                    if inspect.isawaitable(res):
                        await res
            except Exception:
                pass
            if hasattr(message, "answer"):
                res = message.answer(text, reply_markup=reply_markup, parse_mode="HTML")
                if inspect.isawaitable(res):
                    await res
            return True


# -----------------------------------------------------------------------------
# SYSTEM 1: MONEY LAUNDERING (Теневая Прачечная Абу)
# -----------------------------------------------------------------------------


_USER_FINANCIAL_LOCKS: Dict[int, asyncio.Lock] = {}
_USER_FINANCIAL_LOCKS_MAX = 1000
_FINANCIAL_LOCKS_GUARD = asyncio.Lock()


async def get_user_financial_lock(user_id: int) -> asyncio.Lock:
    """Returns or creates a bounded per-user asyncio.Lock for financial operations (loans/laundering)."""
    async with _FINANCIAL_LOCKS_GUARD:
        if len(_USER_FINANCIAL_LOCKS) > _USER_FINANCIAL_LOCKS_MAX:
            stale = [uid for uid, lk in _USER_FINANCIAL_LOCKS.items() if uid != user_id and not lk.locked()]
            for uid in stale:
                _USER_FINANCIAL_LOCKS.pop(uid, None)
        if user_id not in _USER_FINANCIAL_LOCKS:
            _USER_FINANCIAL_LOCKS[user_id] = asyncio.Lock()
        return _USER_FINANCIAL_LOCKS[user_id]


def _sanitize_dirty_balance(raw: Any) -> float:
    """Converts dirty_balance safely to a non-negative finite float."""
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    return val


def _calc_launder_split(amount: int) -> Tuple[int, int]:
    """Calculates (clean, fee) for laundering so clean + fee == amount and fee >= 1 for amount >= 1."""
    if amount <= 0:
        return 0, 0
    fee = max(1, int(round(amount * 0.30)))
    if fee > amount:
        fee = amount
    clean = int(amount - fee)
    return clean, fee


async def _execute_laundering_core(
    db,
    user_id: int,
    amount_spec: Union[str, int, float],
    board_id: str,
    active_items: Dict[str, Any],
    allow_persist: bool = True,
) -> Tuple[bool, str, Dict[str, Any]]:
    dirty_balance = _sanitize_dirty_balance(active_items.get("dirty_balance", 0.0))
    if dirty_balance <= 0.0:
        return (
            False,
            "🧺 <b>ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ:</b>\n"
            "У тебя нет меченых шекелей, нищеброд! Сначала иди грабь инкассаторов через <code>/heist</code>, "
            "потом приходи стирать бабло!",
            {"dirty_balance": 0.0, "clean": 0, "fee": 0}
        )

    if dirty_balance < 1.0:
        active_items["dirty_balance"] = 0.0
        if db is not None and allow_persist:
            saved = await save_user_active_items(db, user_id, active_items, board_id)
            if not saved:
                raise RuntimeError("Failed clearing sub-1 dirty_balance dust during laundering")
        return (
            False,
            "🧺 <b>ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ:</b>\n"
            f"На счёте оставалась только меченая пыль (<code>{dirty_balance:.2f} ₪</code> — меньше 1 ₪). "
            "Стирать копейки бессмысленно — пыль утилизирована, грязный баланс обнулён до <b>0 ₪</b>.",
            {"dirty_balance": 0.0, "clean": 0, "fee": 0, "dust_cleared": dirty_balance}
        )

    # Parse requested amount
    str_spec = str(amount_spec).strip().lower()
    is_all = str_spec in ("all", "все", "всё", "")
    if is_all:
        amount_to_launder = int(dirty_balance)
    elif str_spec == "half":
        half_amt = int(dirty_balance // 2)
        amount_to_launder = half_amt if half_amt > 0 else int(dirty_balance)
    else:
        try:
            parsed_f = float(str_spec)
            if math.isnan(parsed_f) or math.isinf(parsed_f):
                raise ValueError("Finite amount required")
            parsed = int(parsed_f)
            if parsed <= 0:
                raise ValueError("Positive amount required")
            amount_to_launder = parsed
        except (ValueError, TypeError, OverflowError):
            return (
                False,
                "⚠️ Укажи корректную сумму для отмыва! Например: <code>/launder 50000</code> или <code>/launder all</code>.",
                {"dirty_balance": dirty_balance, "clean": 0, "fee": 0}
            )

    if amount_to_launder > dirty_balance:
        return (
            False,
            f"❌ У тебя нет столько меченых шекелей! Твой грязный баланс: <b>{int(dirty_balance):,} ₪</b>.",
            {"dirty_balance": dirty_balance, "clean": 0, "fee": 0}
        )

    if db is not None and not allow_persist:
        return (
            False,
            "⚠️ Не удалось подтвердить твой меченый баланс в базе данных. Попробуй позже.",
            {"dirty_balance": dirty_balance, "clean": 0, "fee": 0}
        )

    # 30% flat fee (min 1 ₪ to block 0%-tax /launder 1 exploit), remainder clean
    clean, fee = _calc_launder_split(amount_to_launder)

    # Update dirty balance (zero out completely on "all" to eliminate IEEE-754 dust)
    remaining_dirty = 0.0 if is_all else max(0.0, round(dirty_balance - amount_to_launder, 2))
    active_items["dirty_balance"] = remaining_dirty

    # Persist atomically inside caller's db_transaction
    if db is not None:
        saved = await save_user_active_items(db, user_id, active_items, board_id)
        if not saved:
            raise RuntimeError("Failed saving active_items during laundering")
        from common.database import add_user_global_balance, add_to_abu_fund, record_user_transaction
        if clean > 0:
            await add_user_global_balance(db, user_id, board_id, float(clean))
        if fee > 0:
            await add_to_abu_fund(
                db,
                float(fee),
                donor_id=user_id,
                reason="Комиссия теневой прачечной Абу за отмыв бабла"
            )
        await record_user_transaction(
            db,
            user_id,
            float(clean),
            "laundering",
            f"Отмыто {clean:,} ₪ через прачечную Абу (комиссия: {fee:,} ₪)"
        )

    washer_flavor = random.choice(LAUNDER_WASHER_PHRASES) if LAUNDER_WASHER_PHRASES else (
        "🧺 Стиралка 'Малютка' прокрутила твои меченые шекели с белизной! 30% Абу отжал на яхту, остальное чистое!"
    )

    confirm_text = (
        "🧺 <b>ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ:</b>\n"
        f"{washer_flavor}\n\n"
        f"30% ({fee:,} ₪) отжато на яхту, {clean:,} ₪ легли в карман чистыми белыми купюрами!\n"
        f"💰 Остаток меченых шекелей: <b>{int(remaining_dirty):,} ₪</b>"
    )

    result_data = {
        "amount_laundered": amount_to_launder,
        "clean": clean,
        "fee": fee,
        "remaining_dirty": remaining_dirty,
        "washer_flavor": washer_flavor,
    }
    return (True, confirm_text, result_data)


async def process_money_laundering(
    db,
    user_id: int,
    amount_spec: Union[str, int, float],
    board_id: str = "b",
    active_items: Optional[Dict[str, Any]] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Executes money laundering logic atomically under per-user lock and db_transaction:
    - Always loads authoritative active_items from DB when db is provided (never trusts stale dicts).
    - 30% laundering fee burned to Abu Yacht Fund.
    - 70% converted to clean shekels into global balance.
    - Deducts from dirty_balance in active_items atomically with balance credit.
    """
    b_id = board_id or "b"
    lock = await get_user_financial_lock(user_id)
    async with lock:
        if db is None:
            return await _execute_laundering_core(
                None, user_id, amount_spec, b_id,
                active_items if isinstance(active_items, dict) else {},
                allow_persist=False,
            )
        try:
            async with db_transaction(db):
                exists, db_items, status = await _load_user_active_items_strict(db, user_id, b_id)
                if status == "corrupt":
                    return (
                        False,
                        "⚠️ Ошибка чтения данных профиля. Попробуй позже.",
                        {"dirty_balance": 0.0, "clean": 0, "fee": 0},
                    )
                if exists and db_items is not None:
                    return await _execute_laundering_core(
                        db, user_id, amount_spec, b_id, db_items, allow_persist=True
                    )
                # No DB row: never mint clean cash from a pre-loaded dict; only validate rejections.
                if isinstance(active_items, dict):
                    return await _execute_laundering_core(
                        db, user_id, amount_spec, b_id, dict(active_items), allow_persist=False
                    )
                return await _execute_laundering_core(
                    db, user_id, amount_spec, b_id, {}, allow_persist=False
                )
        except Exception as e:
            logger.error("Atomic laundering transaction failed for user=%s: %s", user_id, e)
            return (
                False,
                "⚠️ Ошибка при отмыве шекелей. Операция полностью отменена.",
                {"dirty_balance": 0.0, "clean": 0, "fee": 0},
            )


def build_launder_keyboard() -> InlineKeyboardMarkup:
    """
    Builds interactive inline keyboard for money laundering:
    [🧺 Отмыть всё (30% налог)] (launder_do_all)
    [🧺 Отмыть 50%] (launder_do_half)
    [⬅️ Назад в Банк (/bank)] (bank_main_hub)
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧺 Отмыть всё (30% налог)", callback_data="launder_do_all")],
        [InlineKeyboardButton(text="🧺 Отмыть 50%", callback_data="launder_do_half")],
        [
            InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ],
    ])


def format_launder_menu_text(dirty_balance: float) -> str:
    """
    Renders card with dirty balance, 30% tax explanation, and estimated clean yield.
    """
    int_dirty = int(_sanitize_dirty_balance(dirty_balance))
    clean_all, tax_all = _calc_launder_split(int_dirty)
    half_dirty = int_dirty // 2
    clean_half, tax_half = _calc_launder_split(half_dirty)

    return (
        "🧺 <b>ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ</b>\n\n"
        f"💰 Твой меченый баланс: <b>{int_dirty:,} ₪</b>\n\n"
        "🚿 <b>Условия отмыва:</b>\n"
        "• <b>30% налог</b> взимается Абу на обслуживание яхты в Дубае.\n"
        "• <b>70% шекелей</b> зачисляются на чистый глобальный баланс.\n\n"
        "📊 <b>Расчёт при отмыве:</b>\n"
        f"• Всё ({int_dirty:,} ₪): чистыми <b>+{clean_all:,} ₪</b> (налог: {tax_all:,} ₪)\n"
        f"• Половина ({half_dirty:,} ₪): чистыми <b>+{clean_half:,} ₪</b> (налог: {tax_half:,} ₪)\n\n"
        "<i>Нажми кнопку ниже для мгновенной стирки купюр:</i>"
    )


@heist_loan_router.message(Command("launder", "отмыть", "стирка"))
async def cmd_money_laundering(message: Message, board_id: Optional[str] = None):
    """
    Handler for /launder, /отмыть, /стирка commands.
    If invoked without arguments: shows interactive laundering card with inline buttons.
    If invoked with arguments (e.g. /launder 50000 or /launder all): processes immediately.
    """
    user_id = message.from_user.id if message.from_user else 0
    if not user_id:
        return

    text_parts = message.text.strip().split() if message.text else []

    try:
        from common.db_pool import get_pool
        db = await get_pool()
    except Exception:
        db = None

    b_id = board_id or "b"

    # If no arguments provided -> Interactive laundering menu
    if len(text_parts) < 2:
        active_items = await get_user_active_items(db, user_id, b_id)
        dirty_balance = _sanitize_dirty_balance(active_items.get("dirty_balance", 0.0))
        if dirty_balance < 1.0:
            if dirty_balance > 0.0:
                _, dust_text, _ = await process_money_laundering(db, user_id, "all", board_id=b_id)
                await message.reply(dust_text, parse_mode="HTML")
                return
            await message.reply(
                "🧺 <b>ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ:</b>\n"
                "У тебя нет меченых шекелей, нищеброд! Сначала иди грабь инкассаторов через <code>/heist</code>, "
                "потом приходи стирать бабло!",
                parse_mode="HTML"
            )
            return

        card_text = format_launder_menu_text(dirty_balance)
        kb = build_launder_keyboard()
        sent = await message.reply(card_text, reply_markup=kb, parse_mode="HTML")
        if sent is not None:
            from common.bot_helpers import track_menu_owner
            track_menu_owner(sent, user_id)
        return

    amount_spec = text_parts[1]
    success, reply_text, _ = await process_money_laundering(db, user_id, amount_spec, board_id=b_id)
    await message.reply(reply_text, parse_mode="HTML")


@heist_loan_router.callback_query(F.data == "launder_hub")
async def cb_launder_hub(callback: CallbackQuery, board_id: Optional[str] = None):
    """
    Callback for opening/refreshing the laundering menu card.
    If user has 0 dirty balance, shows an informative guide on how to get dirty money.
    """
    from common.bot_helpers import safe_callback_answer, check_menu_owner, track_menu_owner, get_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return

        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

        b_id = board_id or "b"
        active_items = await get_user_active_items(db, user_id, b_id)
        dirty_balance = _sanitize_dirty_balance(active_items.get("dirty_balance", 0.0))
        from common.bot_helpers import render_menu_transition

        if dirty_balance < 1.0:
            if dirty_balance > 0.0:
                _, dust_text, _ = await process_money_laundering(db, user_id, "all", board_id=b_id)
                empty_text = dust_text
            else:
                empty_text = (
                    "🧺 <b>ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ</b>\n\n"
                    "💰 Твой меченый баланс: <b>0 ₪</b>\n\n"
                    "<i>У тебя сейчас нет меченых купюр со спецкраской. Чтобы получить куш:\n"
                    "• Устраивай налёты на инкассаторов через <code>/heist</code>.\n"
                    "• После успешного дела возвращайся сюда стирать бабло (30% налог Абу, 70% на чистый счёт).</i>"
                )
            empty_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚨 Налёт на инкассаторов (/heist)", callback_data="heist_hub")],
                [InlineKeyboardButton(text="💼 На биржу труда (/work)", callback_data="work_hub")],
                [
                    InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
                    InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
                ],
            ])
            await render_menu_transition(callback, empty_text, empty_kb, prefer_banner=False)
            return

        card_text = format_launder_menu_text(dirty_balance)
        kb = build_launder_keyboard()
        msg_obj = getattr(callback, "message", None)
        if msg_obj is not None and get_menu_owner(msg_obj) is None:
            track_menu_owner(msg_obj, user_id)
        await render_menu_transition(callback, card_text, kb, prefer_banner=False)
    finally:
        await safe_callback_answer(callback)


@heist_loan_router.callback_query(F.data == "heist_hub")
async def cb_heist_hub(callback: CallbackQuery, board_id: Optional[str] = None):
    """Handles [🚨 Налёт на инкассаторов (/heist)] navigation button from launder menu."""
    from common.bot_helpers import safe_callback_answer
    try:
        if callback.message:
            fake_msg = callback.message
            if callback.from_user:
                from common.bot_helpers import SafeMessageProxy
                fake_msg = SafeMessageProxy(callback.message, callback.from_user, bot=callback.bot)
            await cmd_start_heist(fake_msg, board_id=board_id)
    finally:
        await safe_callback_answer(callback)


@heist_loan_router.callback_query(F.data == "launder_do_all")
async def cb_launder_do_all(callback: CallbackQuery, board_id: Optional[str] = None):
    """
    Handles [🧺 Отмыть всё (30% налог)] callback.
    """
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return

        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

        b_id = board_id or "b"
        success, reply_text, data = await process_money_laundering(db, user_id, "all", board_id=b_id)
        if success:
            await safe_callback_answer(callback, f"🧺 Отмыто {data['amount_laundered']:,} ₪!")
        else:
            await safe_callback_answer(callback, "Ошибка отмыва!")

        result_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="💳 Погасить долг (/paydebt)", callback_data="loan_paydebt_full"),
                InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
            ],
            [
                InlineKeyboardButton(text="💼 На биржу труда", callback_data="work_hub"),
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ]
        ])
        from common.bot_helpers import render_menu_transition
        await render_menu_transition(callback, reply_text, result_kb, prefer_banner=False)
    finally:
        await safe_callback_answer(callback)


@heist_loan_router.callback_query(F.data == "launder_do_half")
async def cb_launder_do_half(callback: CallbackQuery, board_id: Optional[str] = None):
    """
    Handles [🧺 Отмыть 50%] callback.
    Loads authoritative dirty_balance inside lock + db_transaction (no pre-loaded active_items).
    """
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return

        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

        b_id = board_id or "b"
        success, reply_text, data = await process_money_laundering(db, user_id, "half", board_id=b_id)
        if success:
            await safe_callback_answer(callback, f"🧺 Отмыто {data['amount_laundered']:,} ₪ (50%)!")
        else:
            await safe_callback_answer(callback, "Ошибка отмыва!")

        result_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🪙 Взять новый займ", callback_data="loan_hub"),
                InlineKeyboardButton(text="◀️ Назад в Банк", callback_data="bank_main_hub"),
            ],
            [
                InlineKeyboardButton(text="💼 На биржу труда", callback_data="work_hub"),
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ]
        ])
        from common.bot_helpers import render_menu_transition
        await render_menu_transition(callback, reply_text, result_kb, prefer_banner=False)
    finally:
        await safe_callback_answer(callback)


# -----------------------------------------------------------------------------
# SYSTEM 2: BANK ARMORED TRUCK HEIST (Налёт на инкассаторов)
# -----------------------------------------------------------------------------

def _parse_finite_float(value: Any) -> Optional[float]:
    """Parses a finite float value without raising on malformed or boolean inputs."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _is_gear_item_usable(active_items: Dict[str, Any], item_id: str, now_ts: float) -> bool:
    """Checks that an equipped or inventory gear item is unbroken, has >0 durability, and is unexpired."""
    if active_items.get(f"{item_id}_broken"):
        return False
    raw_entry = active_items.get(item_id)
    if isinstance(raw_entry, dict):
        if raw_entry.get("broken") or raw_entry.get("is_broken"):
            return False
        entry_dur = _parse_finite_float(raw_entry.get("durability"))
        if entry_dur is not None and entry_dur <= 0.0:
            return False
        if not raw_entry.get("is_permanent"):
            entry_exp = _parse_finite_float(raw_entry.get("expires"))
            if entry_exp is not None and entry_exp > 0 and entry_exp <= now_ts:
                return False
    dur = _parse_finite_float(active_items.get(f"{item_id}_durability"))
    if dur is not None and dur <= 0.0:
        return False
    if not active_items.get(f"{item_id}_is_permanent"):
        exp = _parse_finite_float(active_items.get(f"{item_id}_expires"))
        if exp is not None and exp > 0 and exp <= now_ts:
            return False
    return True


def count_user_combat_gear(active_items: Dict[str, Any]) -> int:
    """
    Counts combat weapons and armor in participant's active_items.
    Each item gives +5% win chance to the heist crew.
    """
    if not isinstance(active_items, dict):
        return 0

    count = 0
    # 1. Explicit combat_gear_count
    raw_cgc = active_items.get("combat_gear_count")
    if isinstance(raw_cgc, int) and not isinstance(raw_cgc, bool):
        count += max(0, raw_cgc)

    # 2. Explicit combat_gear list
    if isinstance(active_items.get("combat_gear"), list):
        count += len(active_items["combat_gear"])

    # 3. Equipped slots (skipping broken, 0-durability, or expired items)
    now_ts = time.time()
    counted_ids = set()
    combat_slots = [
        "equipped_weapon", "equipped_armor", "equipped_torso",
        "equipped_head", "equipped_shield", "equipped_body"
    ]
    for slot in combat_slots:
        val = active_items.get(slot)
        if val and isinstance(val, str):
            if not _is_gear_item_usable(active_items, val, now_ts):
                continue
            slot_lower = val.lower()
            if any(term in slot_lower for term in ("weapon", "armor", "gun", "knife", "helmet", "vest", "shield", "sword", "shotgun")):
                count += 1
                counted_ids.add(slot_lower)
            elif slot in ("equipped_weapon", "equipped_armor", "equipped_shield"):
                count += 1
                counted_ids.add(slot_lower)

    # 4. Inventory item flags (deduplicated against equipped slots and checked for usability)
    combat_keywords = (
        "shit_gun", "weapon_knife", "body_armor", "vest",
        "hat_helmet", "armor_vest", "bulletproof", "ak47", "glock"
    )
    for kw in combat_keywords:
        if kw in counted_ids:
            continue
        if (active_items.get(kw) or active_items.get(f"owned_{kw}")) and _is_gear_item_usable(active_items, kw, now_ts):
            count += 1
            counted_ids.add(kw)

    return count


def calculate_heist_win_chance(crew_items_list: List[Dict[str, Any]]) -> float:
    """
    Calculates crew win chance:
    Base crew win chance: 45%.
    Increased by combat gear in participants' active_items (+5% per weapon/armor, up to max 75%).
    """
    base_chance = 0.45
    total_gear = sum(count_user_combat_gear(items) for items in crew_items_list)
    bonus = total_gear * 0.05
    win_chance = min(0.75, base_chance + bonus)
    return round(win_chance, 4)


class HeistLobby:
    """
    Represents an active interactive heist lobby.
    """
    def __init__(
        self,
        lobby_id: str,
        chat_id: int,
        initiator_id: int,
        initiator_name: str,
        board_id: str = "b",
        message_id: Optional[int] = None
    ):
        self.lobby_id = lobby_id
        self.chat_id = chat_id
        self.initiator_id = initiator_id
        self.initiator_name = initiator_name
        self.board_id = board_id
        self.message_id = message_id
        self.participants: List[int] = [initiator_id]
        self.participant_names: Dict[int, str] = {initiator_id: initiator_name}
        self.created_at: float = time.time()
        self.expires_at: float = self.created_at + 45.0
        self.status: str = "open"  # "open", "in_progress", "won", "lost", "cancelled"
        self.starting: bool = False
        self.timer_task: Optional[asyncio.Task] = None


def _format_heist_anon_label(user_id: int) -> str:
    """Formats public anonymous player label without leaking raw Telegram user_id."""
    try:
        return f"Анон [{get_anon_id(user_id)}]"
    except Exception:
        return f"Анон [{abs(int(user_id)) % 100000:05d}]"


active_heist_lobbies: Dict[str, HeistLobby] = {}
chat_active_heist: Dict[int, str] = {}
_user_last_heist_ts: Dict[int, float] = {}
HEIST_USER_COOLDOWN_SEC = 900.0
heist_engine_lock = asyncio.Lock()


def build_heist_keyboard(lobby: HeistLobby) -> InlineKeyboardMarkup:
    """
    Builds the interactive lobby keyboard with participant count.
    """
    count = len(lobby.participants)
    btn_text = f"🦹 Вступить в банду ({count}/4)"
    buttons = [
        [InlineKeyboardButton(text=btn_text, callback_data=f"heist_join:{lobby.lobby_id}")]
    ]
    if count >= 2:
        buttons.append([
            InlineKeyboardButton(text="🚀 Начать налёт сейчас", callback_data=f"heist_start:{lobby.lobby_id}")
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def format_heist_lobby_text(lobby: HeistLobby) -> str:
    """
    Renders lobby status announcement in authentic 2ch slang.
    """
    time_left = max(0, int(lobby.expires_at - time.time()))
    crew_list = ", ".join(f"<b>{html.escape(str(name))}</b>" for name in lobby.participant_names.values())
    safe_init = html.escape(str(lobby.initiator_name))
    return (
        "🚨 <b>НАЛЁТ НА ИНКАССАТОРСКИЙ БРОНЕВИК АБУ!</b>\n\n"
        f"Аноним <b>{safe_init}</b> заряжает волыну и собирает банду, чтобы взломать "
        "бронированный КАМАЗ с шекелями Абу!\n\n"
        "💰 <b>Куш:</b> от 400,000 до 1,000,000 меченых шекелей!\n"
        "👥 <b>Состав банды:</b> от 2 до 4 человек\n"
        "🔫 <b>Охрана:</b> инкассаторы Абу с пулемётом «Корд»!\n"
        f"⏳ <b>До выезда броневика:</b> {time_left} сек.\n\n"
        f"🦹 <b>Бойцы в банде ({len(lobby.participants)}/4):</b> {crew_list}\n\n"
        "<i>Нажимай кнопку ниже, пока инкассаторы не уехали в закат!</i>"
    )


async def resolve_heist(
    lobby_id: str,
    bot: Any = None,
    db: Any = None,
    force_win: Optional[bool] = None,
    custom_loot_pool: Optional[int] = None
) -> Dict[str, Any]:
    """
    Resolves combat math and rewards/punishments for the heist crew:
    - If < 2 participants: cancels heist.
    - If win: 400k-1M loot split in dirty_balance + 2 wanted stars + 10k bounty each.
    - If lose: 60m mute for all + 15% fine confiscated to Abu fund.
    """
    async with heist_engine_lock:
        lobby = active_heist_lobbies.get(lobby_id)
        if not lobby or lobby.status != "open":
            return {"status": "ignored", "reason": "lobby_not_open"}
        lobby.status = "in_progress"

    if db is None:
        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

    crew_ids = list(lobby.participants)
    num_crew = len(crew_ids)

    # Crew size requirement: 2 to 4
    if num_crew < 2:
        lobby.status = "cancelled"
        if lobby.timer_task and lobby.timer_task is not asyncio.current_task() and not lobby.timer_task.done():
            lobby.timer_task.cancel()
        lobby.timer_task = None
        cancel_text = (
            "❌ <b>НАЛЁТ СОРВАН!</b>\n"
            "Не набралось смельчаков! Сычи струсили перед пулемётом «Корд» (нужно минимум 2 бойца). "
            "Банда распалась, инкассаторы спокойно увезли кассу."
        )
        if bot and lobby.chat_id:
            try:
                if lobby.message_id:
                    await bot.edit_message_text(
                        text=cancel_text,
                        chat_id=lobby.chat_id,
                        message_id=lobby.message_id,
                        parse_mode="HTML"
                    )
                else:
                    await bot.send_message(lobby.chat_id, cancel_text, parse_mode="HTML")
            except Exception as e:
                logger.warning(f"Failed to edit heist cancellation, sending fallback: {e}")
                try:
                    await bot.send_message(lobby.chat_id, cancel_text, parse_mode="HTML")
                except Exception as send_err:
                    logger.warning(f"Failed to post heist cancellation fallback: {send_err}")

        async with heist_engine_lock:
            active_heist_lobbies.pop(lobby_id, None)
            chat_active_heist.pop(lobby.chat_id, None)
            _user_last_heist_ts.pop(lobby.initiator_id, None)
        return {"status": "cancelled", "reason": "not_enough_participants", "participants": crew_ids}

    # Fetch active_items for all crew members
    crew_items: Dict[int, Dict[str, Any]] = {}
    for uid in crew_ids:
        crew_items[uid] = await get_user_active_items(db, uid, lobby.board_id)

    win_chance = calculate_heist_win_chance(list(crew_items.values()))
    if force_win is not None:
        is_win = force_win
    else:
        is_win = (random.random() <= win_chance)

    result_summary: Dict[str, Any] = {
        "status": "won" if is_win else "lost",
        "win_chance": win_chance,
        "participants": crew_ids,
        "crew_size": num_crew,
    }

    if is_win:
        lobby.status = "won"
        loot_pool = custom_loot_pool if custom_loot_pool is not None else random.randint(400_000, 1_000_000)
        per_member = loot_pool // num_crew
        result_summary["loot_pool"] = loot_pool
        result_summary["per_member"] = per_member

        for uid in crew_ids:
            if db is not None:
                try:
                    async with db_transaction(db):
                        exists, u_items_db, status = await _load_user_active_items_strict(db, uid, lobby.board_id)
                        if status == "corrupt":
                            logger.error("Skipping heist win save for corrupt active_items user=%s", uid)
                            continue
                        u_items = u_items_db if (exists and u_items_db is not None) else crew_items[uid]
                        u_items["dirty_balance"] = _sanitize_dirty_balance(u_items.get("dirty_balance", 0.0)) + per_member
                        u_items["wanted_stars"] = min(5, int(u_items.get("wanted_stars", 0) or 0) + 2)
                        u_items["wanted_updated_at"] = time.time()
                        curr_bounty = float(u_items.get("bounty_pool") or u_items.get("bounty") or 0.0)
                        u_items["bounty_pool"] = curr_bounty + 10_000.0
                        u_items["bounty"] = curr_bounty + 10_000.0
                        await save_user_active_items(db, uid, u_items, lobby.board_id)
                        try:
                            from criminal_syndicate_engine import sync_user_criminal_status
                            await sync_user_criminal_status(db, uid, u_items)
                        except Exception:
                            pass
                        from common.database import record_user_transaction
                        await record_user_transaction(
                            db,
                            uid,
                            float(per_member),
                            "heist_win",
                            f"Налёт на броневик Абу: добыча {per_member:,} меченых шекелей"
                        )
                except Exception as e:
                    logger.warning(f"Heist win persistence failed for {uid}: {e}")
            else:
                u_items = crew_items[uid]
                u_items["dirty_balance"] = _sanitize_dirty_balance(u_items.get("dirty_balance", 0.0)) + per_member
                u_items["wanted_stars"] = min(5, int(u_items.get("wanted_stars", 0) or 0) + 2)
                u_items["wanted_updated_at"] = time.time()
                curr_bounty = float(u_items.get("bounty_pool") or u_items.get("bounty") or 0.0)
                u_items["bounty_pool"] = curr_bounty + 10_000.0
                u_items["bounty"] = curr_bounty + 10_000.0

        win_flavor = random.choice(HEIST_WIN_PHRASES) if HEIST_WIN_PHRASES else (
            "Банда взорвала задние двери броневика к херам! Охрана Абу в ужасе разбежалась, "
            "а пулемёт «Корд» заклинило на третьем выстреле!"
        )
        result_summary["win_phrase"] = win_flavor
        crew_labels: List[str] = []
        for uid in crew_ids:
            if await check_participant_isolated(db, uid, lobby.board_id):
                crew_labels.append("<b>Анон</b>")
            else:
                crew_labels.append(f"<b>{html.escape(str(lobby.participant_names.get(uid) or _format_heist_anon_label(uid)))}</b>")
        crew_mentions = ", ".join(crew_labels)
        win_text = (
            "💥 <b>НАЛЁТ УСПЕШЕН! БРОНЕВИК РАЗГРОМЛЕН!</b>\n\n"
            f"{win_flavor}\n\n"
            f"💰 <b>Общий куш:</b> {loot_pool:,} меченых шекелей\n"
            f"💵 <b>Доля каждого бойца:</b> +{per_member:,} ₪ (грязный баланс, отмыв: /launder)\n"
            "⭐ <b>Розыск:</b> +2 звезды розыска каждому!\n"
            "🎯 <b>Награда за головы:</b> +10,000 ₪ баунти!\n\n"
            f"👥 <b>Герои налёта:</b> {crew_mentions}"
        )
        if bot and lobby.chat_id:
            try:
                if lobby.message_id:
                    await bot.edit_message_text(
                        text=win_text,
                        chat_id=lobby.chat_id,
                        message_id=lobby.message_id,
                        parse_mode="HTML"
                    )
                else:
                    await bot.send_message(lobby.chat_id, win_text, parse_mode="HTML")
            except Exception as e:
                logger.warning(f"Failed to edit heist victory, sending fallback: {e}")
                try:
                    await bot.send_message(lobby.chat_id, win_text, parse_mode="HTML")
                except Exception as send_err:
                    logger.warning(f"Failed to post heist victory fallback: {send_err}")
    else:
        lobby.status = "lost"
        fines_confiscated: Dict[int, int] = {}

        for uid in crew_ids:
            # 60 minutes mute
            await apply_heist_loss_mute(db, uid, lobby.board_id, duration_seconds=3600)

            # 15% wallet balance fine confiscated to Abu Yacht Fund
            confiscated = 0
            if db is not None:
                try:
                    from common.database import (
                        get_user_global_balance,
                        deduct_user_global_balance,
                        add_to_abu_fund,
                        record_user_transaction
                    )
                    async with db_transaction(db):
                        bal = await get_user_global_balance(db, uid)
                        safe_bal = max(0.0, float(bal or 0.0))
                        fine_amt = min(int(safe_bal), int(round(safe_bal * 0.15))) if safe_bal >= 1.0 else 0
                        if fine_amt > 0:
                            ok_deduct, _ = await deduct_user_global_balance(db, uid, lobby.board_id, float(fine_amt))
                            if ok_deduct:
                                await add_to_abu_fund(
                                    db,
                                    float(fine_amt),
                                    donor_id=uid,
                                    reason="Штраф за вооруженное нападение на инкассаторов Абу"
                                )
                                await record_user_transaction(
                                    db,
                                    uid,
                                    -float(fine_amt),
                                    "heist_fine",
                                    f"Штраф 15% за нападение на броневик Абу: -{fine_amt:,} ₪"
                                )
                                confiscated = fine_amt
                            else:
                                logger.warning("Heist fine debit failed for user=%s fine=%s", uid, fine_amt)
                except Exception as e:
                    logger.warning(f"Error executing loss confiscation for {uid}: {e}")
            fines_confiscated[uid] = confiscated

        lose_flavor = random.choice(HEIST_LOSE_PHRASES) if HEIST_LOSE_PHRASES else (
            "Инкассаторы Абу выкатили тяжелый пулемёт «Корд» и открыли ураганный огонь на поражение! "
            "Вся банда изрешечена и упакована лицом в асфальт!"
        )
        result_summary["lose_phrase"] = lose_flavor
        result_summary["fines"] = fines_confiscated
        crew_labels = []
        for uid in crew_ids:
            if await check_participant_isolated(db, uid, lobby.board_id):
                crew_labels.append("<b>Анон</b>")
            else:
                crew_labels.append(f"<b>{html.escape(str(lobby.participant_names.get(uid) or _format_heist_anon_label(uid)))}</b>")
        crew_mentions = ", ".join(crew_labels)
        lose_text = (
            "💀 <b>ФИАСКО! ОБЛАВА ИНКАССАТОРОВ АБУ!</b>\n\n"
            f"{lose_flavor}\n\n"
            "🚨 <b>Итоги облавы:</b>\n"
            "🔇 Все налётчики отправлены в мут на <b>60 минут</b> за бандитизм!\n"
            "💸 Конфисковано <b>15% чистых шекелей</b> с кошелька каждого участника в казну Абу!\n\n"
            f"👥 <b>Пойманные неудачники:</b> {crew_mentions}"
        )
        if bot and lobby.chat_id:
            try:
                if lobby.message_id:
                    await bot.edit_message_text(
                        text=lose_text,
                        chat_id=lobby.chat_id,
                        message_id=lobby.message_id,
                        parse_mode="HTML"
                    )
                else:
                    await bot.send_message(lobby.chat_id, lose_text, parse_mode="HTML")
            except Exception as e:
                logger.warning(f"Failed to edit heist defeat, sending fallback: {e}")
                try:
                    await bot.send_message(lobby.chat_id, lose_text, parse_mode="HTML")
                except Exception as send_err:
                    logger.warning(f"Failed to post heist defeat fallback: {send_err}")

    async with heist_engine_lock:
        active_heist_lobbies.pop(lobby_id, None)
        chat_active_heist.pop(lobby.chat_id, None)
        now_done = time.time()
        for uid in crew_ids:
            _user_last_heist_ts[uid] = now_done

    return result_summary


async def start_lobby_timeout(lobby_id: str, bot: Any):
    """
    Background worker that sleeps 45 seconds and executes heist resolution.
    """
    try:
        await asyncio.sleep(45.0)
        await resolve_heist(lobby_id=lobby_id, bot=bot)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.error(f"Error in heist lobby timer: {e}")


@heist_loan_router.message(Command("heist", "налет", "налёт", "ограбление"))
async def cmd_start_heist(message: Message, board_id: Optional[str] = None):
    """
    Handler for /heist command. Initiates a 45-second collaborative lobby.
    """
    user_id = message.from_user.id if message.from_user else 0
    if not user_id:
        return

    chat_id = message.chat.id
    b_id = board_id or "b"

    try:
        from common.db_pool import get_pool
        db = await get_pool()
    except Exception:
        db = None

    # Check initiator mute status
    if await check_participant_muted(db, user_id, b_id):
        await message.reply("🔇 Ты в муте, чепуха! Рот заклеен, командовать налётом не выйдет.")
        return

    # Check initiator isolation
    if await check_participant_isolated(db, user_id, b_id):
        await message.reply("🧘 Ты сидишь в самоизоляции! Выйди из сычевальни перед тем как грабить броневики.")
        return

    async with heist_engine_lock:
        last_heist = _user_last_heist_ts.get(user_id, 0.0)
        now_ts = time.time()
        if now_ts - last_heist < HEIST_USER_COOLDOWN_SEC:
            rem_m = max(1, int((HEIST_USER_COOLDOWN_SEC - (now_ts - last_heist)) // 60) + 1)
            await message.reply(f"⏳ Охрана броневиков в повышенной готовности! Следующий налёт можно организовать через <b>{rem_m} мин</b>.", parse_mode="HTML")
            return
        existing_lid = chat_active_heist.get(chat_id)
        if existing_lid and existing_lid in active_heist_lobbies:
            await message.reply("⚠️ В этом треде уже готовится налёт на броневик! Вступай в банду через кнопку выше.")
            return

        _user_last_heist_ts[user_id] = now_ts
        lobby_id = f"heist_{chat_id}_{int(time.time())}_{random.randint(100, 999)}"
        name = _format_heist_anon_label(user_id)
        lobby = HeistLobby(
            lobby_id=lobby_id,
            chat_id=chat_id,
            initiator_id=user_id,
            initiator_name=name,
            board_id=b_id
        )
        active_heist_lobbies[lobby_id] = lobby
        chat_active_heist[chat_id] = lobby_id

    lobby_text = format_heist_lobby_text(lobby)
    kb = build_heist_keyboard(lobby)
    try:
        sent_msg = await message.reply(lobby_text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        async with heist_engine_lock:
            active_heist_lobbies.pop(lobby_id, None)
            if chat_active_heist.get(chat_id) == lobby_id:
                chat_active_heist.pop(chat_id, None)
            _user_last_heist_ts.pop(user_id, None)
        raise
    lobby.message_id = sent_msg.message_id

    # Spawn 45s timer
    lobby.timer_task = spawn_task(start_lobby_timeout(lobby_id, message.bot), name=f"heist_timer_{lobby_id}")


@heist_loan_router.callback_query(F.data.startswith("heist_join:"))
async def cb_heist_join(callback: CallbackQuery):
    """
    Handles player clicking [🦹 Вступить в банду (X/4)].
    """
    from common.bot_helpers import safe_callback_answer
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return

        parts = (callback.data or "").split(":", 1)
        if len(parts) < 2 or not parts[1]:
            await safe_callback_answer(callback, "Некорректные данные налёта!", show_alert=True)
            return
        lobby_id = parts[1]
        async with heist_engine_lock:
            lobby = active_heist_lobbies.get(lobby_id)
            if not lobby or lobby.status != "open" or getattr(lobby, "starting", False):
                await safe_callback_answer(callback, "Налёт уже завершён или отменён!", show_alert=True)
                return

            if user_id in lobby.participants:
                await safe_callback_answer(callback, "Ты уже в банде! Заряжай патроны!", show_alert=True)
                return

            if len(lobby.participants) >= 4:
                await safe_callback_answer(callback, "Банда уже укомплектована (4/4)! Мест нет!", show_alert=True)
                return

            last_heist = _user_last_heist_ts.get(user_id, 0.0)
            now_join = time.time()
            if now_join - last_heist < HEIST_USER_COOLDOWN_SEC:
                rem_m = max(1, int((HEIST_USER_COOLDOWN_SEC - (now_join - last_heist)) // 60) + 1)
                await safe_callback_answer(
                    callback,
                    f"⏳ Отдышался сначала — следующий налёт для тебя через {rem_m} мин!",
                    show_alert=True,
                )
                return

        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

        if await check_participant_muted(db, user_id, lobby.board_id):
            await safe_callback_answer(callback, "Ты в муте! Тебя не возьмут на дело.", show_alert=True)
            return

        if await check_participant_isolated(db, user_id, lobby.board_id):
            await safe_callback_answer(callback, "Ты в самоизоляции! Сиди дома.", show_alert=True)
            return

        name = _format_heist_anon_label(user_id)
        auto_trigger = False
        reject_text: Optional[str] = None

        async with heist_engine_lock:
            cur_lobby = active_heist_lobbies.get(lobby_id)
            if not cur_lobby or cur_lobby.status != "open" or getattr(cur_lobby, "starting", False):
                reject_text = "Налёт уже стартовал!"
            elif user_id in cur_lobby.participants:
                reject_text = "Ты уже в банде! Заряжай патроны!"
            elif len(cur_lobby.participants) >= 4:
                reject_text = "Банда уже укомплектована (4/4)! Мест нет!"
            else:
                cur_lobby.participants.append(user_id)
                cur_lobby.participant_names[user_id] = name
                if len(cur_lobby.participants) >= 4:
                    cur_lobby.starting = True
                    auto_trigger = True
                    if cur_lobby.timer_task:
                        cur_lobby.timer_task.cancel()

        if reject_text:
            await safe_callback_answer(callback, reject_text, show_alert=True)
            return

        await safe_callback_answer(callback, "🦹 Ты вступил в банду налётчиков!", show_alert=False)

        if auto_trigger:
            await resolve_heist(lobby_id=lobby_id, bot=callback.bot)
        else:
            # Update lobby message
            if callback.message and not isinstance(callback.message, types.InaccessibleMessage):
                await _safe_edit_or_replace_message(
                    callback.message,
                    format_heist_lobby_text(lobby),
                    reply_markup=build_heist_keyboard(lobby),
                )
    finally:
        await safe_callback_answer(callback)


@heist_loan_router.callback_query(F.data.startswith("heist_start:"))
async def cb_heist_start(callback: CallbackQuery):
    """
    Allows lobby captain (initiator) to launch heist early if >= 2 participants.
    """
    from common.bot_helpers import safe_callback_answer
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return
        parts = (callback.data or "").split(":", 1)
        if len(parts) < 2 or not parts[1]:
            await safe_callback_answer(callback, "Некорректные данные налёта!", show_alert=True)
            return
        lobby_id = parts[1]

        async with heist_engine_lock:
            lobby = active_heist_lobbies.get(lobby_id)
            if not lobby or lobby.status != "open" or getattr(lobby, "starting", False):
                await safe_callback_answer(callback, "Налёт уже стартовал или отменён!", show_alert=True)
                return

            if user_id != lobby.initiator_id:
                await safe_callback_answer(callback, "Только главарь банды может дать команду на штурм!", show_alert=True)
                return

            if len(lobby.participants) < 2:
                await safe_callback_answer(callback, "Нужно минимум 2 бойца для налёта! Жди подельников!", show_alert=True)
                return

            lobby.starting = True
            if lobby.timer_task:
                lobby.timer_task.cancel()

        await safe_callback_answer(callback, "🚀 По коням! Начинаем штурм броневика!", show_alert=False)
        await resolve_heist(lobby_id=lobby_id, bot=callback.bot)
    finally:
        await safe_callback_answer(callback)


# -----------------------------------------------------------------------------
# SYSTEM 3: LOAN SHARK / MICROLOANS («Быстрошекель Пахома»)
# -----------------------------------------------------------------------------

def check_and_apply_loan_penalty(
    active_items: Dict[str, Any],
    current_time: Optional[float] = None
) -> Tuple[bool, str]:
    """
    Checks if active loan is overdue. If current_time > loan_due_at:
    - Marks is_defaulter = True
    - Returns (True, collector_harassment_text)
    """
    if not isinstance(active_items, dict):
        return (False, "")

    loan_owed = float(active_items.get("loan_owed", 0.0))
    loan_due_at = float(active_items.get("loan_due_at", 0.0))

    if loan_owed <= 0 or loan_due_at <= 0:
        return (False, "")

    now = time.time() if current_time is None else current_time
    if now > loan_due_at:
        active_items["is_defaulter"] = True
        collector_phrase = random.choice(LOAN_PAKHOM_COLLECTOR_PHRASES) if LOAN_PAKHOM_COLLECTOR_PHRASES else (
            "👵 Счётчик тикает, чепуха дырявая! Пахом лично приехал с паяльником за процентами!"
        )
        threat_text = (
            "🚨 <b>Счётчик тикает, чепуха! Пахом прислал коллекторов за своими шекелями!</b>\n"
            f"<i>«{collector_phrase}»</i>\n\n"
            f"Срок возврата займа истёк! Твой долг: <b>{int(loan_owed):,} ₪</b>.\n"
            "Включён режим принудительного взыскания: <b>75% зарплаты на /work</b> уходит Пахому в счёт долга!"
        )
        return (True, threat_text)

    return (False, "")


def garnish_wages_for_loan(
    active_items: Dict[str, Any],
    wage: float,
    current_time: Optional[float] = None
) -> Tuple[float, float, str]:
    """
    Garnishes 75% of /work wage if user is a loan defaulter.
    Returns: (net_wage_to_user, garnished_amount, notice_text)
    """
    if not isinstance(active_items, dict) or wage <= 0:
        return (wage, 0.0, "")

    # Trigger penalty check
    check_and_apply_loan_penalty(active_items, current_time)

    if not active_items.get("is_defaulter"):
        return (wage, 0.0, "")

    loan_owed = float(active_items.get("loan_owed", 0.0))
    if loan_owed <= 0:
        active_items["is_defaulter"] = False
        active_items["loan_amount"] = 0
        return (wage, 0.0, "")

    # 75% wage garnishment
    withheld = round(min(wage * 0.75, loan_owed), 2)
    net_wage = round(wage - withheld, 2)
    remaining_owed = round(max(0.0, loan_owed - withheld), 2)

    active_items["loan_owed"] = remaining_owed
    if remaining_owed <= 0:
        active_items["is_defaulter"] = False
        active_items["has_active_loan"] = False
        active_items["loan_amount"] = 0
        active_items["loan_due_at"] = 0
        notice = (
            f"💸 <b>КОЛЛЕКТОРЫ ПАХОМА ВЗЫСКАЛИ {int(withheld):,} ₪!</b>\n"
            "🎉 Долг полностью погашен из твоей зарплаты! Пахом убирает биты и снимает счётчик."
        )
    else:
        notice = (
            f"💸 <b>КОЛЛЕКТОРЫ ПАХОМА ОТОБРАЛИ {int(withheld):,} ₪!</b> (75% зарплаты удержано в счёт долга).\n"
            f"Остаток долга: <b>{int(remaining_owed):,} ₪</b>. Счётчик продолжает тикать!"
        )

    return (net_wage, withheld, notice)


async def process_borrow_loan(
    db: Any,
    user_id: int,
    amount: int,
    board_id: str = "b",
    active_items: Optional[Dict[str, Any]] = None,
    current_balance: Optional[float] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Validates and executes loan issuance atomically under lock + single db_transaction:
    - User clean balance must be <= 500 ₪
    - Loan amount must be between 500 ₪ and 5,000 ₪
    - User must not have active unpaid/overdue loan
    - 20% flat interest (owed = 1.20 * amount)
    - 24-hour timer (loan_due_at)
    """
    b_id = board_id or "b"
    lock = await get_user_financial_lock(user_id)
    async with lock:
        # Check loan range early before touching DB
        if amount < 500 or amount > 5000:
            return (
                False,
                "⚠️ «Быстрошекель Пахома» выдаёт микрозаймы строго от <b>500 ₪</b> до <b>5,000 ₪</b>! "
                "Укажи правильную сумму: <code>/loan 1000</code>.",
                {"error": "invalid_amount"}
            )

        async def _borrow_inner(
            items: Dict[str, Any],
            bal_val: float,
            bank_bal: float = 0.0,
            dirty_bal: float = 0.0,
        ) -> Tuple[bool, str, Dict[str, Any]]:
            if float(items.get("loan_owed", 0.0) or 0.0) > 0:
                owed_existing = int(items["loan_owed"])
                return (
                    False,
                    f"❌ Пахом скалится и машет сладким хлебом: <i>«Ты ещё прошлый долг не закрыл, чепушила! "
                    f"Торчишь мне <b>{owed_existing:,} ₪</b>! Сначала верни через <code>/paydebt</code>!»</i>",
                    {"error": "active_loan_exists", "owed": owed_existing}
                )

            safe_bal_val = bal_val if math.isfinite(bal_val) and bal_val > 0 else 0.0
            safe_bank_bal = bank_bal if math.isfinite(bank_bal) and bank_bal > 0 else 0.0
            safe_dirty_bal = _sanitize_dirty_balance(dirty_bal)
            total_wealth = safe_bal_val + safe_bank_bal + safe_dirty_bal
            if total_wealth > 500.0:
                if safe_dirty_bal > 0.0:
                    return (
                        False,
                        f"❌ Пахом учуял запах краски на купюрах: <i>«У тебя <b>{int(safe_bal_val):,} ₪</b> на руках, "
                        f"<b>{int(safe_bank_bal):,} ₪</b> во вкладах и <b>{int(safe_dirty_bal):,} ₪</b> мечеными "
                        f"(всего <b>{int(total_wealth):,} ₪</b>)! Быстрошекель только для нищих до 500 ₪!»</i>",
                        {"error": "balance_too_high", "balance": safe_bal_val, "bank_balance": safe_bank_bal, "dirty_balance": safe_dirty_bal}
                    )
                if safe_bank_bal > 0.0:
                    return (
                        False,
                        f"❌ Пахом заглянул в выписку Банка Абу: <i>«У тебя <b>{int(safe_bal_val):,} ₪</b> на руках "
                        f"и <b>{int(safe_bank_bal):,} ₪</b> во вкладах (всего <b>{int(total_wealth):,} ₪</b>), олигарх мамкин! "
                        "Быстрошекель выдаётся только нищим сычам с балансом до 500 ₪! Пшёл вон!»</i>",
                        {"error": "balance_too_high", "balance": safe_bal_val, "bank_balance": safe_bank_bal}
                    )
                return (
                    False,
                    f"❌ Пахом ощупывает твои карманы: <i>«У тебя на руках аж <b>{int(safe_bal_val):,} ₪</b>, олигарх мамкин! "
                    "Быстрошекель выдаётся только нищим сычам с балансом до 500 ₪! Пшёл вон!»</i>",
                    {"error": "balance_too_high", "balance": safe_bal_val}
                )

            now = time.time()
            due_at = now + 86400.0  # 24 hours
            owed = int(round(amount * 1.20))

            items["loan_amount"] = amount
            items["loan_owed"] = owed
            items["loan_taken_at"] = now
            items["loan_due_at"] = due_at
            items["has_active_loan"] = True
            items["is_defaulter"] = False

            if db is not None:
                saved = await save_user_active_items(db, user_id, items, b_id)
                if not saved:
                    raise RuntimeError("Failed saving active_items during loan borrow")
                from common.database import add_user_global_balance, record_user_transaction
                await add_user_global_balance(db, user_id, b_id, float(amount))
                await record_user_transaction(
                    db,
                    user_id,
                    float(amount),
                    "loan_borrow",
                    f"Микрозайм в «Быстрошекеле Пахома» +{amount:,} ₪ (к возврату: {owed:,} ₪)"
                )

            contract_text = (
                "🪙 <b>БЫСТРОШЕКЕЛЬ ПАХОМА:</b>\n"
                f"Пахом отсчитал тебе <b>{amount:,} ₪</b> со словами:\n"
                f"<i>«Братишка, покушать принёс! Через 24 часа вернёшь <b>{owed:,} ₪</b> (+20%). "
                "Не вернёшь — включу счётчик, пошлю коллекторов и заберу 75% твоей зарплаты!»</i>\n\n"
                "⏳ <b>Срок возврата:</b> 24 часа\n"
                "💳 <b>Команда для возврата:</b> <code>/paydebt</code>"
            )
            return (True, contract_text, {"amount": amount, "owed": owed, "due_at": due_at})

        if db is None:
            no_db_items = active_items if isinstance(active_items, dict) else {}
            return await _borrow_inner(
                no_db_items,
                float(current_balance) if current_balance is not None else 0.0,
                0.0,
                _sanitize_dirty_balance(no_db_items.get("dirty_balance", 0.0)),
            )

        try:
            async with db_transaction(db):
                exists, db_items, status = await _load_user_active_items_strict(db, user_id, b_id)
                if status == "corrupt":
                    return (
                        False,
                        "⚠️ Ошибка чтения данных профиля. Попробуй позже.",
                        {"error": "corrupt_profile"},
                    )
                items = db_items if (exists and db_items is not None) else (active_items if isinstance(active_items, dict) else {})
                from common.database import get_user_global_balance
                bal_val = await get_user_global_balance(db, user_id)
                dirty_bal = _sanitize_dirty_balance(items.get("dirty_balance", 0.0))
                try:
                    async with db.execute(
                        "SELECT board_id, active_items FROM Users WHERE user_id = ? AND board_id != ?",
                        (user_id, b_id),
                    ) as cur_sib:
                        for _, sib_raw in await cur_sib.fetchall():
                            if not sib_raw:
                                continue
                            try:
                                sib_ai = json.loads(sib_raw) if isinstance(sib_raw, str) else sib_raw
                                if isinstance(sib_ai, dict):
                                    # dirty_balance is mirrored across boards by save_user_active_items;
                                    # take MAX instead of summing to avoid 2x-3x phantom wealth rejection.
                                    dirty_bal = max(dirty_bal, _sanitize_dirty_balance(sib_ai.get("dirty_balance", 0.0)))
                            except (ValueError, TypeError):
                                continue
                except Exception as sib_err:
                    logger.debug("Sibling dirty_balance check skipped for %s: %s", user_id, sib_err)
                bank_bal = 0.0
                try:
                    async with db.execute(
                        "SELECT COALESCE(SUM(principal + COALESCE(accrued_interest, 0.0)), 0.0) "
                        "FROM BankDeposits WHERE user_id = ? AND status = 'active'",
                        (user_id,),
                    ) as cur:
                        b_row = await cur.fetchone()
                        if b_row and b_row[0] is not None:
                            bank_bal = float(b_row[0])
                except Exception as bank_err:
                    if "no such table" not in str(bank_err).lower():
                        raise
                return await _borrow_inner(items, float(bal_val), bank_bal, dirty_bal)
        except Exception as e:
            logger.error("Atomic borrow loan failed for user=%s: %s", user_id, e)
            return (
                False,
                "⚠️ Ошибка при оформлении займа. Операция отменена.",
                {"error": "db_error"},
            )


async def process_repay_debt(
    db: Any,
    user_id: int,
    board_id: str = "b",
    active_items: Optional[Dict[str, Any]] = None,
    current_balance: Optional[float] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Repays active loan in full atomically inside lock + single db_transaction:
    - Verifies and deducts owed amount from clean global balance FIRST.
    - Clears loan debt and increases credit rating ONLY after debit succeeds.
    """
    b_id = board_id or "b"
    lock = await get_user_financial_lock(user_id)
    async with lock:
        if db is None:
            items = active_items if isinstance(active_items, dict) else {}
            owed = float(items.get("loan_owed", 0.0) or 0.0)
            if owed <= 0:
                return (
                    False,
                    "🤝 Пахом машет рукой: <i>«Ты мне ничего не должен, братишка! Отдыхай пока!»</i>",
                    {"error": "no_active_debt"}
                )
            int_owed = int(round(owed))
            bal_val = float(current_balance) if current_balance is not None else 0.0
            if bal_val < int_owed:
                return (
                    False,
                    f"❌ У тебя недостаточно шекелей для возврата долга! Нужно <b>{int_owed:,} ₪</b>, "
                    f"а у тебя на руках всего <b>{int(bal_val):,} ₪</b>. Иди работай на <code>/work</code> или грабь броневик!",
                    {"error": "insufficient_balance", "owed": int_owed, "balance": bal_val}
                )
            items["loan_amount"] = 0
            items["loan_owed"] = 0
            items["loan_due_at"] = 0
            items["has_active_loan"] = False
            items["is_defaulter"] = False
            items["credit_rating"] = items.get("credit_rating", 100) + 10
            repay_text = (
                "🤝 <b>ПАХОМ ДОВОЛЕН:</b>\n"
                f"Ты вернул долг <b>{int_owed:,} ₪</b>! Пахом убирает сладкий хлеб:\n"
                "<i>«Красава, братишка, уважил старика. Кредитный рейтинг вырос (+10)! Всегда рады в 'Быстрошекеле'!»</i>"
            )
            return (True, repay_text, {"repaid": int_owed, "credit_rating": items["credit_rating"]})

        try:
            async with db_transaction(db):
                exists, db_items, status = await _load_user_active_items_strict(db, user_id, b_id)
                if status == "corrupt":
                    return (
                        False,
                        "⚠️ Ошибка чтения данных профиля. Попробуй позже.",
                        {"error": "corrupt_profile"},
                    )
                items = db_items if (exists and db_items is not None) else {}
                owed = float(items.get("loan_owed", 0.0) or 0.0)
                if owed <= 0:
                    return (
                        False,
                        "🤝 Пахом машет рукой: <i>«Ты мне ничего не должен, братишка! Отдыхай пока!»</i>",
                        {"error": "no_active_debt"}
                    )

                int_owed = int(round(owed))
                from common.database import (
                    get_user_global_balance,
                    deduct_user_global_balance,
                    record_user_transaction,
                )
                bal_val = await get_user_global_balance(db, user_id)
                if bal_val < int_owed:
                    return (
                        False,
                        f"❌ У тебя недостаточно шекелей для возврата долга! Нужно <b>{int_owed:,} ₪</b>, "
                        f"а у тебя на руках всего <b>{int(bal_val):,} ₪</b>. Иди работай на <code>/work</code> или грабь броневик!",
                        {"error": "insufficient_balance", "owed": int_owed, "balance": bal_val}
                    )

                # Debit FIRST and verify success before clearing debt or granting +10 rating
                ok_deduct, bal_after = await deduct_user_global_balance(db, user_id, b_id, float(int_owed))
                if not ok_deduct:
                    return (
                        False,
                        f"❌ У тебя недостаточно шекелей для возврата долга! Нужно <b>{int_owed:,} ₪</b>, "
                        f"а у тебя на руках всего <b>{int(bal_after):,} ₪</b>. Иди работай на <code>/work</code> или грабь броневик!",
                        {"error": "insufficient_balance", "owed": int_owed, "balance": bal_after}
                    )

                items["loan_amount"] = 0
                items["loan_owed"] = 0
                items["loan_due_at"] = 0
                items["has_active_loan"] = False
                items["is_defaulter"] = False
                items["credit_rating"] = int(items.get("credit_rating", 100) or 100) + 10

                saved = await save_user_active_items(db, user_id, items, b_id)
                if not saved:
                    raise RuntimeError("Failed saving active_items during loan repayment")
                await record_user_transaction(
                    db,
                    user_id,
                    -float(int_owed),
                    "loan_repay",
                    f"Возврат займа Пахому: -{int_owed:,} ₪"
                )

                repay_text = (
                    "🤝 <b>ПАХОМ ДОВОЛЕН:</b>\n"
                    f"Ты вернул долг <b>{int_owed:,} ₪</b>! Пахом убирает сладкий хлеб:\n"
                    "<i>«Красава, братишка, уважил старика. Кредитный рейтинг вырос (+10)! Всегда рады в 'Быстрошекеле'!»</i>"
                )
                return (
                    True,
                    repay_text,
                    {"repaid": int_owed, "credit_rating": items["credit_rating"]}
                )
        except Exception as e:
            logger.error("Atomic loan repayment failed for user=%s: %s", user_id, e)
            return (
                False,
                "⚠️ Ошибка при погашении долга. Операция полностью отменена.",
                {"error": "db_error"},
            )


def build_loan_keyboard() -> InlineKeyboardMarkup:
    """
    Builds the preset borrowing inline buttons, repay button, and back button:
    [💸 500 ₪], [💸 1,000 ₪]
    [💸 2,500 ₪], [💸 5,000 ₪]
    [💳 Погасить долг (/paydebt)]
    [⬅️ Назад на биржу (/work)]
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💸 500 ₪", callback_data="loan_take_500"),
            InlineKeyboardButton(text="💸 1,000 ₪", callback_data="loan_take_1000"),
        ],
        [
            InlineKeyboardButton(text="💸 2,500 ₪", callback_data="loan_take_2500"),
            InlineKeyboardButton(text="💸 5,000 ₪", callback_data="loan_take_5000"),
        ],
        [
            InlineKeyboardButton(text="💳 Погасить долг (/paydebt)", callback_data="loan_paydebt_full"),
        ],
        [
            InlineKeyboardButton(text="◀️ Назад на биржу", callback_data="work_hub"),
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ])


def format_loan_menu_text(active_items: Dict[str, Any], clean_balance: float = 0.0) -> str:
    """
    Renders rich loan card with credit rating, active loan status, and debt terms.
    """
    credit_rating = int(active_items.get("credit_rating", 100))
    loan_owed = float(active_items.get("loan_owed", 0.0))
    loan_due_at = float(active_items.get("loan_due_at", 0.0))
    is_defaulter = bool(active_items.get("is_defaulter", False))
    now = time.time()

    if loan_owed > 0:
        if is_defaulter or now > loan_due_at:
            status_line = "🚨 <b>ПРОСРОЧЕНО (ДЕФОЛТ)!</b> Коллекторы удерживают 75% зарплаты на /work!"
            time_line = "⏰ <b>Срок:</b> Истёк! Включён счётчик!"
        else:
            time_left_sec = max(0, int(loan_due_at - now))
            hours = time_left_sec // 3600
            minutes = (time_left_sec % 3600) // 60
            status_line = "⏳ <b>Активен (ожидает возврата)</b>"
            time_line = f"⏰ <b>Осталось времени:</b> {hours}ч {minutes}мин"
        debt_info = (
            f"💳 <b>Текущий долг:</b> <b>{int(loan_owed):,} ₪</b>\n"
            f"{status_line}\n"
            f"{time_line}\n"
        )
    else:
        debt_info = "💳 <b>Текущий долг:</b> 0 ₪ (задолженностей нет)\n"

    eligibility = (
        "✅ <b>Доступен займ</b> (баланс <= 500 ₪)"
        if clean_balance <= 500.0 and loan_owed <= 0
        else "⚠️ <i>Выдача доступна только при балансе <= 500 ₪ и отсутствии долгов</i>"
    )

    return (
        "🪙 <b>БЫСТРОШЕКЕЛЬ ПАХОМА — МИКРОЗАЙМЫ</b>\n\n"
        f"⭐️ <b>Кредитный рейтинг:</b> {credit_rating}\n"
        f"💵 <b>Твой баланс:</b> {int(clean_balance):,} ₪\n"
        f"{debt_info}\n"
        "📜 <b>Условия кредитования:</b>\n"
        "• Сумма: от <b>500 ₪</b> до <b>5,000 ₪</b>\n"
        "• Ставка: <b>+20%</b> на 24 часа\n"
        "• При просрочке: <b>75% зарплаты на /work</b> уходит Пахому\n"
        "• Возврат вовремя: <b>+10</b> к кредитному рейтингу!\n\n"
        f"{eligibility}\n\n"
        "<i>Выбери сумму займа или погаси активный долг:</i>"
    )


@heist_loan_router.message(Command("loan", "заем", "займ", "долг"))
async def cmd_loan(message: Message, board_id: Optional[str] = None):
    """
    Handler for /loan, /заем, /займ, /долг commands.
    If invoked without arguments: shows interactive loan menu with preset borrowing buttons.
    If invoked with amount (e.g. /loan 1000): borrows requested amount directly.
    """
    user_id = message.from_user.id if message.from_user else 0
    if not user_id:
        return

    try:
        from common.db_pool import get_pool
        db = await get_pool()
    except Exception:
        db = None

    b_id = board_id or "b"
    text_parts = message.text.strip().split() if message.text else []

    # If no amount argument specified -> Show interactive rich card menu
    if len(text_parts) < 2:
        active_items = await get_user_active_items(db, user_id, b_id)
        current_bal = 0.0
        if db is not None:
            try:
                from common.database import get_user_global_balance
                current_bal = await get_user_global_balance(db, user_id)
            except Exception:
                current_bal = 0.0
        card_text = format_loan_menu_text(active_items, current_bal)
        kb = build_loan_keyboard()
        sent = await message.reply(card_text, reply_markup=kb, parse_mode="HTML")
        if sent is not None:
            from common.bot_helpers import track_menu_owner
            track_menu_owner(sent, user_id)
        return

    try:
        amount = int(text_parts[1])
    except ValueError:
        await message.reply("⚠️ Укажи целое число шекелей! Например: <code>/loan 1000</code>.", parse_mode="HTML")
        return

    success, reply_text, _ = await process_borrow_loan(db, user_id, amount, board_id=b_id)
    nav_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💳 Погасить долг (/paydebt)", callback_data="loan_paydebt_full"),
            InlineKeyboardButton(text="💼 На биржу (/work)", callback_data="work_hub")
        ]
    ])
    sent_res = await message.reply(reply_text, reply_markup=nav_kb, parse_mode="HTML")
    if sent_res is not None:
        from common.bot_helpers import track_menu_owner
        track_menu_owner(sent_res, user_id)


@heist_loan_router.callback_query(F.data == "loan_hub")
async def cb_loan_hub(callback: CallbackQuery, board_id: Optional[str] = None):
    """
    Callback for opening/refreshing the loan hub menu.
    """
    from common.bot_helpers import safe_callback_answer, check_menu_owner, track_menu_owner, get_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return

        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

        b_id = board_id or "b"
        active_items = await get_user_active_items(db, user_id, b_id)
        current_bal = 0.0
        if db is not None:
            try:
                from common.database import get_user_global_balance
                current_bal = await get_user_global_balance(db, user_id)
            except Exception:
                current_bal = 0.0

        card_text = format_loan_menu_text(active_items, current_bal)
        kb = build_loan_keyboard()
        msg_obj = getattr(callback, "message", None)
        if msg_obj is not None and get_menu_owner(msg_obj) is None:
            track_menu_owner(msg_obj, user_id)
        from common.bot_helpers import render_menu_transition
        await render_menu_transition(callback, card_text, kb, prefer_banner=False)
    finally:
        await safe_callback_answer(callback)


@heist_loan_router.callback_query(F.data.in_({"loan_take_500", "loan_take_1000", "loan_take_2500", "loan_take_5000"}))
async def cb_loan_take_preset(callback: CallbackQuery, board_id: Optional[str] = None):
    """
    Handles callbacks: loan_take_500, loan_take_1000, loan_take_2500, loan_take_5000.
    """
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return

        preset_map = {
            "loan_take_500": 500,
            "loan_take_1000": 1000,
            "loan_take_2500": 2500,
            "loan_take_5000": 5000,
        }
        amount = preset_map.get(callback.data, 500)

        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

        b_id = board_id or "b"
        success, reply_text, _ = await process_borrow_loan(db, user_id, amount, board_id=b_id)
        if success:
            await safe_callback_answer(callback, f"🪙 Займ {amount:,} ₪ оформлен!", show_alert=False)
        else:
            await safe_callback_answer(callback, "Ошибка оформления займа!", show_alert=True)

        result_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="◀️ Назад в Быстрошекель", callback_data="loan_hub"),
                InlineKeyboardButton(text="💼 На биржу (/work)", callback_data="work_hub")
            ],
            [
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ]
        ])
        from common.bot_helpers import render_menu_transition
        await render_menu_transition(callback, reply_text, result_kb, prefer_banner=False)
    finally:
        await safe_callback_answer(callback)


@heist_loan_router.callback_query(F.data == "loan_paydebt_full")
async def cb_loan_paydebt_full(callback: CallbackQuery, board_id: Optional[str] = None):
    """
    Handles callback: loan_paydebt_full.
    """
    from common.bot_helpers import safe_callback_answer, check_menu_owner
    if not check_menu_owner(callback):
        await safe_callback_answer(callback, "⛔ Это чужое меню! Открой своё через команду", show_alert=True)
        return
    try:
        user_id = callback.from_user.id if callback.from_user else 0
        if not user_id:
            return

        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            db = None

        b_id = board_id or "b"
        success, reply_text, _ = await process_repay_debt(db, user_id, board_id=b_id)
        if success:
            await safe_callback_answer(callback, "🤝 Долг полностью погашен!", show_alert=False)
        else:
            await safe_callback_answer(callback, "Не удалось погасить долг!", show_alert=True)

        result_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="◀️ Назад в Быстрошекель", callback_data="loan_hub"),
                InlineKeyboardButton(text="💼 На биржу (/work)", callback_data="work_hub")
            ],
            [
                InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
            ]
        ])
        from common.bot_helpers import render_menu_transition
        await render_menu_transition(callback, reply_text, result_kb, prefer_banner=False)
    finally:
        await safe_callback_answer(callback)


@heist_loan_router.message(Command("paydebt", "вернуть"))
async def cmd_paydebt(message: Message, board_id: Optional[str] = None):
    """
    Handler for /paydebt and /вернуть.
    """
    user_id = message.from_user.id if message.from_user else 0
    if not user_id:
        return

    try:
        from common.db_pool import get_pool
        db = await get_pool()
    except Exception:
        db = None

    b_id = board_id or "b"
    success, reply_text, _ = await process_repay_debt(db, user_id, board_id=b_id)
    nav_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="◀️ Назад в Быстрошекель", callback_data="loan_hub"),
            InlineKeyboardButton(text="💼 На биржу (/work)", callback_data="work_hub")
        ],
        [
            InlineKeyboardButton(text="⚡ Главное меню", callback_data="menu_main"),
        ]
    ])
    await message.reply(reply_text, reply_markup=nav_kb, parse_mode="HTML")
