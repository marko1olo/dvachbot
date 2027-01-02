# -*- coding: utf-8 -*-
"""
whale_economy_engine.py
Milestone 3: Whale Money Sinks & Currency Dilution
- F3.1: High-Level Whale Safes with exponential daily pricing P(n) = 50,000 * 1.5^n and 70% burn to Abu Yacht Fund.
- F3.2: Atomic Auction System (Auctions & AuctionBids) with escrow deduction, instant outbid refund, and anti-sniping.
- F3.3: Super-Wealth Tax (progressive brackets + idle surcharge) and Class Wars (/raid_oligarch).
"""

import datetime
import json
import logging
import math
import random
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from common.database import (
    add_to_abu_fund,
    add_user_global_balance,
    deduct_user_global_balance,
    get_user_global_balance,
    record_user_transaction,
)
from common.db_pool import db_lock, db_transaction


def _is_tax_holiday_active(now_ts: Optional[float] = None) -> bool:
    """Lazy check for common.season_config.is_tax_holiday_active() without circular imports."""
    try:
        from common.season_config import is_tax_holiday_active
        return bool(is_tax_holiday_active(now_ts))
    except ImportError:
        return False


def _tax_holiday_remaining_str(now_ts: Optional[float] = None) -> str:
    """Lazy helper for common.season_config.tax_holiday_remaining_str()."""
    try:
        from common.season_config import tax_holiday_remaining_str
        return str(tax_holiday_remaining_str(now_ts))
    except ImportError:
        return ""


async def _fetch_isolated_user_ids(db: Any, user_ids: List[int]) -> set[int]:
    """Returns subset of user_ids with MAX(COALESCE(is_isolated, 0)) = 1 across Users."""
    clean_ids = list({int(uid) for uid in user_ids if uid and int(uid) > 0})
    if not clean_ids:
        return set()
    try:
        async with db.execute("PRAGMA table_info(Users)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "is_isolated" not in cols:
            return set()
    except Exception:
        return set()
    isolated: set[int] = set()
    for i in range(0, len(clean_ids), 500):
        chunk = clean_ids[i:i + 500]
        ph = ",".join("?" for _ in chunk)
        try:
            async with db.execute(
                f"SELECT user_id FROM Users WHERE user_id IN ({ph}) GROUP BY user_id HAVING MAX(COALESCE(is_isolated, 0)) = 1",
                tuple(chunk),
            ) as cur:
                for row in await cur.fetchall():
                    if row[0]:
                        isolated.add(int(row[0]))
        except Exception:
            continue
    return isolated


# =============================================================================
# PART 1: WHALE SAFES (F3.1)
# =============================================================================

def calculate_whale_safe_price(n: int) -> int:
    """
    Returns exponential daily price for the n-th Whale Safe:
    P(n) = int(50000 * (1.5 ** n))
    """
    if n < 0:
        n = 0
    if n > 40:
        n = 40
    return int(50000 * (1.5 ** n))


def get_next_utc_midnight_ts(current_ts: Optional[int] = None) -> int:
    """Returns unix timestamp of the upcoming 00:00:00 UTC."""
    current_dt = datetime.datetime.fromtimestamp(
        current_ts if current_ts is not None else time.time(),
        tz=datetime.timezone.utc
    )
    next_midnight = (current_dt + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(next_midnight.timestamp())


def roll_whale_safe(active_items: Optional[Dict[str, Any]] = None) -> Tuple[str, str, str, Dict[str, Any], int]:
    """
    Rolls a Whale Safe (Сейф Олигарха).
    Nominal RTP <= 65% <= 85%, Liquid Cash RTP <= 20%.
    P_0 = 50,000 ₪, burns 70% of case cost to abu_yacht_fund.
    Returns: (tier, title, description, payload, base_cash)
    """
    if isinstance(active_items, str):
        try:
            parsed = json.loads(active_items) if active_items.strip() else {}
            active_items = parsed if isinstance(parsed, dict) else {}
        except Exception:
            active_items = {}
    elif not isinstance(active_items, dict):
        active_items = {}

    now = int(time.time())
    r = random.random()

    # Tier 4: Mythic Chaos Rewards (10% total — zero dead pins or vanity titles)
    if r < 0.05:
        # 5% Anonymous Cyberchad Voice Hit Voucher
        return (
            "🧿 АНОНИМНЫЙ ЗАКАЗ КИБЕРЧЕДА",
            "🎙️ Ваучер «Разъёб от Киберчеда» (/chad_hit)",
            "Один анонимный голосовой разнос любого поста командой /chad_hit (или /разъеби) реплаем — заказчика хуй кто спалит!",
            {
                "cyberchad_hit_vouchers": 1
            },
            0
        )
    elif r < 0.10:
        # 5% Double ОБЭП Extinguisher Pack
        return (
            "🧯 СКЛАД ОБЭП",
            "🧯 Два Огнетушителя ОБЭП (×2)",
            "Два заряда против раскулачивания (/raid_oligarch) — вместо мёртвых закрепов реальная защита заначки!",
            {
                "extinguisher_obep": True,
                "extinguisher_obep_charges": 2
            },
            0
        )

    # Tier 3: Prestige Gear (25% total -> r < 0.35)
    elif r < 0.225:
        # 12.5% Platinum Monocle (Face)
        is_perm = (random.random() < 0.10)
        dur_h = 0 if is_perm else 720
        title_suffix = " 🌟 [НАВСЕГДА]" if is_perm else " [на 30 дней]"
        tier_str = "🌟 ПРЕСТИЖНЫЙ ШМОТ (НАВСЕГДА)" if is_perm else "⚜️ ПРЕСТИЖНЫЙ ШМОТ (30 ДНЕЙ)"
        return (
            tier_str,
            f"⚜️ Платиновый Монокль{title_suffix}",
            "+50 к Рассудку и +10 к Защите (в заголовках постов не светится — анонимность святое, блядь).",
            {
                "item_id": "face_monocle",
                "is_permanent": is_perm,
                "dur_hours": dur_h,
                "slot": "face"
            },
            0
        )
    elif r < 0.35:
        # 12.5% Padishah Mantle (Torso)
        is_perm = (random.random() < 0.10)
        dur_h = 0 if is_perm else 720
        title_suffix = " 🌟 [НАВСЕГДА]" if is_perm else " [на 30 дней]"
        tier_str = "🌟 ПРЕСТИЖНЫЙ ШМОТ (НАВСЕГДА)" if is_perm else "🦹 ПРЕСТИЖНЫЙ ШМОТ (30 ДНЕЙ)"
        return (
            tier_str,
            f"🦹 Мантия Падишаха{title_suffix}",
            "+45 к Защите, 50% шанс отражения грабежей /rob.",
            {
                "item_id": "body_padishah_mantle",
                "is_permanent": is_perm,
                "dur_hours": dur_h,
                "slot": "torso"
            },
            0
        )

    # Tier 2: Elite Utility Consumables (20% total -> r < 0.55)
    elif r < 0.45:
        # 10% Diplomatic Passport (72 hours)
        return (
            "🛡️ ЭЛИТНЫЙ ИММУНИТЕТ",
            "🛡️ Дипломатический Паспорт (на 72 часа)",
            "100% дипломатический иммунитет от /shoot и /partyvan на 3 суток!",
            {
                "diplomatic_passport_until": now + 72 * 3600,
                "diplomatic_passport": True
            },
            0
        )
    elif r < 0.55:
        # 10% ОБЭП Extinguisher
        return (
            "🧯 ЭЛИТНЫЙ ПРЕДМЕТ",
            "🧯 Огнетушитель ОБЭП",
            "Однократная защита от раскулачивания и классового бунта (/raid_oligarch)!",
            {
                "extinguisher_obep": True,
                "extinguisher_obep_charges": 1
            },
            0
        )

    # Tier 1: Gold Ingot (15% -> r < 0.70)
    elif r < 0.70:
        # 15% Gold Ingot (+15,000 ₪)
        return (
            "🪙 СОКРОВИЩЕ АБУ",
            "🪙 Слиток Золота Абу (+15 000 ₪)",
            "Слиток банковского золота высшей пробы! Продано банку за +15,000 ₪.",
            {
                "gold_ingot": True
            },
            15000
        )

    # Tier 0: Dvach Troll (30% -> r >= 0.70)
    else:
        return (
            "📜 ДВАЧЕВСКИЙ ТРОЛЛИНГ",
            "📜 Сертификат Почётного Лоха (+1 ₪)",
            "Ты въебал 50,000 ₪ в яхту Абу и вытащил туалетную бумагу. Макулатура принята за 1 ₪, не плачь.",
            {
                "certificate_sucker": True
            },
            1
        )


async def buy_whale_safe(db: Any, user_id: int, board_id: str = "b") -> Dict[str, Any]:
    """
    Purchases and opens a Whale Safe for the user.
    - Calculates price P(n) = 50000 * 1.5^n.
    - Burns 70% of case cost directly to abu_yacht_fund.
    - Applies drop rewards and handles duplicate cashback (capped at 15,000 ₪).
    """
    import lootbox_engine
    now = int(time.time())

    async with db_lock:
        async with db_transaction(db):
            # Fetch cross-board active_items so daily 1.5x escalation & owned items cannot be bypassed on another board
            from common.bot_helpers import _get_user_active_items, sync_cross_board_combat_state
            ai = await _get_user_active_items(db, user_id, board_id)

            max_day_opens = int(ai.get("whale_safes_opened_today", 0) or 0)
            max_reset_ts = int(ai.get("whale_safes_reset_ts", 0) or 0)
            async with db.execute(
                "SELECT active_items FROM Users WHERE user_id = ?",
                (user_id,),
            ) as c:
                for (raw_ai,) in await c.fetchall():
                    if isinstance(raw_ai, str) and raw_ai.strip():
                        try:
                            parsed = json.loads(raw_ai)
                        except Exception:
                            parsed = {}
                    elif isinstance(raw_ai, dict):
                        parsed = raw_ai
                    else:
                        parsed = {}
                    if isinstance(parsed, dict):
                        o_reset = int(parsed.get("whale_safes_reset_ts", 0) or 0)
                        o_cnt = int(parsed.get("whale_safes_opened_today", 0) or 0)
                        if o_reset > max_reset_ts:
                            max_reset_ts = o_reset
                            max_day_opens = o_cnt
                        elif o_reset == max_reset_ts and o_cnt > max_day_opens:
                            max_day_opens = o_cnt

            # Check daily escalation counter reset
            reset_ts = max_reset_ts
            if now >= reset_ts:
                ai["whale_safes_opened_today"] = 0
                ai["whale_safes_reset_ts"] = get_next_utc_midnight_ts(now)
            else:
                ai["whale_safes_opened_today"] = max_day_opens
                ai["whale_safes_reset_ts"] = reset_ts

            n = ai.get("whale_safes_opened_today", 0)
            price = calculate_whale_safe_price(n)

            # Validate balance
            bal = await get_user_global_balance(db, user_id)
            if bal < price:
                bank_bal = 0.0
                try:
                    async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='BankDeposits'") as tc:
                        if await tc.fetchone():
                            async with db.execute(
                                "SELECT COALESCE(SUM(principal + accrued_interest), 0.0) FROM BankDeposits WHERE user_id = ? AND status = 'active'",
                                (user_id,),
                            ) as bc:
                                brow = await bc.fetchone()
                                if brow and brow[0]:
                                    bank_bal = float(brow[0])
                except Exception:
                    bank_bal = 0.0
                bank_hint = (
                    f" В банке лежит {int(bank_bal):,} ₪ — сними через /bank!"
                    if bank_bal > 0
                    else ""
                )
                return {
                    "ok": False,
                    "needed": int(price),
                    "balance": int(bal),
                    "deficit": max(0, int(price - bal)),
                    "bank_balance": int(bank_bal),
                    "error": (
                        f"Недостаточно шекелей для Сейфа Китов #{n+1} (требуется {price:,} ₪, у тебя {int(bal):,} ₪). "
                        f"Цена растёт в 1.5x за каждый открытый сегодня сейф (сегодня открыто: {n}). "
                        f"Сброс счётчика завтра в 00:00 UTC.{bank_hint}"
                    ),
                }

            # Deduct price from user
            ok, _ = await deduct_user_global_balance(db, user_id, board_id, price)
            if not ok:
                return {"ok": False, "error": "Ошибка списания средств."}
            await record_user_transaction(db, user_id, -price, 'shop', f'Покупка: Сейф Китов #{n+1}')

            # 70% burn to Abu Yacht Fund
            burn_to_abu = round(price * 0.70, 2)
            await add_to_abu_fund(db, burn_to_abu)

            # Roll safe
            tier, title, desc, payload, base_cash = roll_whale_safe(ai)

            # Apply reward
            ai, final_cash, recycle_note = lootbox_engine.apply_lootbox_reward(
                ai, payload, base_cash, case_type="whale"
            )

            # Award cashback/prize money if any
            if final_cash > 0:
                await add_user_global_balance(db, user_id, board_id, final_cash)
                await record_user_transaction(db, user_id, final_cash, 'shop', f'Награда/кешбэк: {title}')

            # Increment daily open counter
            ai["whale_safes_opened_today"] = n + 1

            # Save state reliably (UPSERT) and sync across sibling board rows
            await db.execute(
                """
                INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?)
                ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items
                """,
                (user_id, board_id, json.dumps(ai, ensure_ascii=False))
            )
            await sync_cross_board_combat_state(db, user_id, board_id, ai)
            if "cyberchad_hit_vouchers" in ai:
                await sync_cross_board_combat_state(
                    db, user_id, board_id, ai,
                    keys=("cyberchad_hit_vouchers",),
                )

    new_balance = await get_user_global_balance(db, user_id)
    return {
        "ok": True,
        "price": price,
        "burned_to_abu": burn_to_abu,
        "tier": tier,
        "title": title,
        "desc": desc,
        "final_cash": final_cash,
        "recycle_note": recycle_note,
        "new_balance": new_balance,
        "opened_today": n + 1
    }


# =============================================================================
# PART 2: ATOMIC AUCTION SYSTEM (F3.2)
# =============================================================================

ALLOWED_AUCTION_LOT_TYPES = {
    "cyberchad_hit",
    "diplomatic_passport",
    "extinguisher_pack",
    "lootbox_bundle",
}
LEGACY_AUCTION_LOT_CONVERSIONS = {
    "board_pin": "extinguisher_pack",
    "custom_role": "cyberchad_hit",
    "custom_badge": "cyberchad_hit",
}


async def ensure_auction_schema(db: Any):
    """Initializes auction tables and indices idempotently under db_lock."""
    if getattr(db, "_auction_schema_ensured", False):
        return
    async with db_lock:
        if getattr(db, "_auction_schema_ensured", False):
            return
        await db.execute("""
        CREATE TABLE IF NOT EXISTS Auctions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lot_type TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            start_price REAL NOT NULL,
            min_bid_step REAL NOT NULL,
            current_bid REAL NOT NULL,
            current_winner_id INTEGER,
            current_winner_name TEXT,
            board_id TEXT NOT NULL DEFAULT 'b',
            status TEXT NOT NULL DEFAULT 'active',
            starts_at REAL NOT NULL,
            ends_at REAL NOT NULL,
            anti_snipe_sec INTEGER NOT NULL DEFAULT 300,
            created_at REAL NOT NULL,
            finished_at REAL
        );
        """)
        await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_auctions_status_ends ON Auctions(status, ends_at);
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS AuctionBids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            auction_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            bid_amount REAL NOT NULL,
            placed_at REAL NOT NULL,
            FOREIGN KEY (auction_id) REFERENCES Auctions(id) ON DELETE CASCADE
        );
        """)
        await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_auction_bids_auc_time ON AuctionBids(auction_id, placed_at DESC);
        """)
        try:
            setattr(db, "_auction_schema_ensured", True)
        except Exception:
            pass


async def create_auction(
    db: Any,
    lot_type: str,
    title: str,
    description: str,
    start_price: float,
    min_bid_step: float,
    duration_sec: float,
    board_id: str = "b"
) -> int:
    """
    Creates a new active auction with strict validation.
    Returns auction_id.
    """
    norm_type = (lot_type or "").strip().lower()
    if norm_type not in ALLOWED_AUCTION_LOT_TYPES:
        raise ValueError(f"Недопустимый тип лота: {lot_type}. Разрешены: {', '.join(sorted(ALLOWED_AUCTION_LOT_TYPES))}")

    if not isinstance(start_price, (int, float)) or isinstance(start_price, bool) or math.isnan(start_price) or math.isinf(start_price) or start_price < 1.0:
        raise ValueError("Стартовая цена должна быть положительным числом не менее 1.0 ₪.")
    if start_price > 10_000_000_000:
        raise ValueError("Стартовая цена не может превышать 10 000 000 000 ₪.")

    if not isinstance(min_bid_step, (int, float)) or isinstance(min_bid_step, bool) or math.isnan(min_bid_step) or math.isinf(min_bid_step) or min_bid_step < 1.0:
        raise ValueError("Минимальный шаг должен быть положительным числом не менее 1.0 ₪.")
    if min_bid_step > 1_000_000_000:
        raise ValueError("Минимальный шаг не может превышать 1 000 000 000 ₪.")

    if not isinstance(duration_sec, (int, float)) or math.isnan(duration_sec) or math.isinf(duration_sec) or duration_sec <= 0:
        raise ValueError("Длительность аукциона должна быть положительным числом больше 0 секунд.")

    if duration_sec > 30 * 86400:
        raise ValueError("Длительность аукциона не может превышать 30 дней.")

    await ensure_auction_schema(db)
    now = time.time()
    ends_at = now + duration_sec

    async with db_lock:
        async with db_transaction(db):
            async with db.execute("""
                INSERT INTO Auctions (
                    lot_type, title, description, start_price, min_bid_step,
                    current_bid, current_winner_id, current_winner_name,
                    board_id, status, starts_at, ends_at, anti_snipe_sec, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, 'active', ?, ?, 300, ?)
            """, (
                norm_type, title, description, float(start_price), float(min_bid_step),
                float(start_price), board_id, now, ends_at, now
            )) as cur:
                return cur.lastrowid


async def place_auction_bid(
    db: Any,
    auction_id: int,
    user_id: int,
    user_name: str,
    bid_amount: float,
    board_id: str = "b"
) -> Dict[str, Any]:
    """
    Places an auction bid under strict atomic locking and transactions.
    - Validates: bid_amount > 0, not NaN/Inf, bid_amount >= current_bid + min_bid_step.
    - Refunds previous winner 100% of their escrowed bid via add_user_global_balance.
    - Deducts bid_amount from current bidder via deduct_user_global_balance.
    - Updates current_bid, current_winner_id in Auctions and inserts record in AuctionBids.
    - Anti-sniping: If remaining time < 300s, extends ends_at by 300s.
    """
    await ensure_auction_schema(db)

    # 1. Numerical validation
    if isinstance(auction_id, bool) or not isinstance(auction_id, int) or auction_id <= 0:
        return {"ok": False, "error": "Некорректный ID аукциона."}
    if bid_amount is None or isinstance(bid_amount, bool) or not isinstance(bid_amount, (int, float)):
        return {"ok": False, "error": "Некорректная сумма ставки."}
    if math.isnan(bid_amount) or math.isinf(bid_amount) or bid_amount <= 0:
        return {"ok": False, "error": "Ставка должна быть положительным конечным числом."}
    bid_amount = round(float(bid_amount), 2)
    if bid_amount > 10_000_000_000:
        return {"ok": False, "error": "Ставка превышает максимальный лимит аукциона (10 млрд ₪)."}

    now = time.time()

    async with db_lock:
        async with db_transaction(db):
            # 2. Fetch auction
            async with db.execute(
                "SELECT id, lot_type, title, start_price, min_bid_step, current_bid, current_winner_id, ends_at, status, anti_snipe_sec FROM Auctions WHERE id = ?",
                (auction_id,)
            ) as c:
                row = await c.fetchone()

            if not row:
                return {"ok": False, "error": "Аукцион не найден."}

            _, lot_type, title, start_price, min_step, cur_bid, cur_winner, ends_at, status, anti_snipe_sec = row

            if status != "active":
                return {"ok": False, "error": "Аукцион уже завершен или отменен."}

            if now >= ends_at:
                return {"ok": False, "error": "Время аукциона истекло."}

            # Required minimum bid
            if cur_winner is None:
                min_required = max(start_price, cur_bid)
            else:
                min_required = cur_bid + min_step

            if bid_amount < min_required:
                return {
                    "ok": False,
                    "code": "bid_too_low",
                    "min_required": float(min_required),
                    "min_bid_step": float(min_step),
                    "error": f"Слишком маленькая ставка! Минимальная ставка: {min_required:,} ₪ (шаг: +{min_step:,} ₪)."
                }

            if cur_winner == user_id:
                return {"ok": False, "error": "Твоя ставка уже наивысшая!"}

            # Check user balance
            user_bal = await get_user_global_balance(db, user_id)
            if user_bal < bid_amount:
                return {
                    "ok": False,
                    "error": f"Недостаточно шекелей для ставки! Требуется {bid_amount:,} ₪, у тебя {int(user_bal):,} ₪."
                }

            # 3. Deduct new bid from current bidder FIRST (fail-safe before any refund)
            ok, _ = await deduct_user_global_balance(db, user_id, board_id, bid_amount)
            if not ok:
                return {"ok": False, "error": "Ошибка списания средств с баланса."}
            await record_user_transaction(
                db, user_id, -bid_amount, 'auction',
                f'Ставка на аукционе #{auction_id} ({title})'
            )

            # 4. Refund previous winner 100% of their escrowed bid ONLY AFTER new bid is deducted
            if cur_winner is not None and cur_bid > 0:
                refund_board = board_id
                async with db.execute(
                    "SELECT board_id FROM Users WHERE user_id = ? ORDER BY (CASE WHEN board_id = ? THEN 0 ELSE 1 END), balance DESC LIMIT 1",
                    (cur_winner, board_id),
                ) as rb_cur:
                    rb_row = await rb_cur.fetchone()
                    if rb_row and rb_row[0]:
                        refund_board = rb_row[0]
                await add_user_global_balance(db, cur_winner, refund_board, cur_bid)
                await record_user_transaction(
                    db, cur_winner, cur_bid, 'auction_refund',
                    f'Возврат ставки на аукционе #{auction_id} ({title})'
                )

            # 5. Anti-sniping extension
            new_ends_at = ends_at
            effective_anti_snipe = max(60, int(anti_snipe_sec or 300))
            if ends_at - now < effective_anti_snipe:
                new_ends_at = now + effective_anti_snipe

            # 6. Update Auctions and insert AuctionBids
            await db.execute("""
                UPDATE Auctions
                SET current_bid = ?, current_winner_id = ?, current_winner_name = ?, ends_at = ?
                WHERE id = ?
            """, (bid_amount, user_id, user_name, new_ends_at, auction_id))

            await db.execute("""
                INSERT INTO AuctionBids (auction_id, user_id, bid_amount, placed_at)
                VALUES (?, ?, ?, ?)
            """, (auction_id, user_id, bid_amount, now))

    return {
        "ok": True,
        "auction_id": auction_id,
        "bid_amount": bid_amount,
        "min_bid_step": float(min_step),
        "ends_at": new_ends_at,
        "extended": (new_ends_at > ends_at),
        "previous_winner": cur_winner,
        "previous_bid": (cur_bid if cur_winner is not None else 0.0),
        "title": title,
    }


async def finish_active_auctions(
    db: Any,
    bots: Any = None,
    board_data: Any = None
) -> List[Dict[str, Any]]:
    """
    Checks for ended auctions, marks status = 'finished',
    burns 100% of winning bids to abu_yacht_fund, and awards rewards.
    Optionally dispatches DM to winner and board announcement if bots is provided.
    Returns list of processed auction records.
    """
    await ensure_auction_schema(db)
    now = time.time()
    finished_list = []

    async with db_lock:
        async with db_transaction(db):
            async with db.execute("""
                SELECT id, lot_type, title, description, current_bid, current_winner_id, current_winner_name, board_id
                FROM Auctions
                WHERE status = 'active' AND ends_at <= ?
            """, (now,)) as c:
                ended_auctions = await c.fetchall()

            for row in ended_auctions:
                auc_id, lot_type, title, desc, winning_bid, winner_id, winner_name, board_id = row
                norm_lot_type = (lot_type or "").strip().lower()

                try:
                    async with db_transaction(db):
                        await db.execute("""
                            UPDATE Auctions SET status = 'finished', finished_at = ? WHERE id = ?
                        """, (now, auc_id))

                        if winner_id is not None and winning_bid > 0:
                            from common.bot_helpers import sync_cross_board_combat_state
                            # 1. 100% Burn to Abu Yacht Fund (escrow was already deducted before auction ended)
                            await add_to_abu_fund(db, winning_bid)

                            reward_board = board_id or "b"
                            winner_status = None
                            async with db.execute(
                                """
                                SELECT board_id, status FROM Users
                                WHERE user_id = ?
                                ORDER BY (CASE WHEN status = 'active' THEN 0 ELSE 1 END),
                                         (CASE WHEN board_id = ? THEN 0 ELSE 1 END),
                                         balance DESC
                                LIMIT 1
                                """,
                                (winner_id, reward_board),
                            ) as wb_cur:
                                wb_row = await wb_cur.fetchone()
                                if wb_row:
                                    if wb_row[0]:
                                        reward_board = wb_row[0]
                                    winner_status = (wb_row[1] or "active").strip().lower()

                            effective_lot_type = LEGACY_AUCTION_LOT_CONVERSIONS.get(norm_lot_type, norm_lot_type)
                            reward_converted_from = norm_lot_type if effective_lot_type != norm_lot_type else None
                            reward_skipped_reason = None
                            if wb_row is None:
                                # Do not resurrect a deleted user row when granting auction prizes.
                                reward_skipped_reason = "winner_deleted"
                            elif winner_status == "banned":
                                reward_skipped_reason = "winner_banned"

                            if reward_skipped_reason is None:
                                # 2. Award Reward (anonymous chaos lots; legacy DB rows converted without vanity writes)
                                async with db.execute(
                                    "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
                                    (winner_id, reward_board)
                                ) as sc:
                                    srow = await sc.fetchone()
                                ai: Dict[str, Any] = {}
                                ai_valid = True
                                if srow and srow[0]:
                                    try:
                                        parsed = json.loads(srow[0])
                                        ai = parsed if isinstance(parsed, dict) else {}
                                    except (json.JSONDecodeError, TypeError, ValueError) as je:
                                        logger.error(
                                            f"[finish_active_auctions] Corrupt active_items JSON for winner {winner_id} auction #{auc_id}: {je}"
                                        )
                                        ai_valid = False
                                        reward_skipped_reason = "corrupt_active_items"

                                if ai_valid and effective_lot_type in ALLOWED_AUCTION_LOT_TYPES:
                                    sync_keys: Tuple[str, ...] = ()
                                    if effective_lot_type == "cyberchad_hit":
                                        ai["cyberchad_hit_vouchers"] = int(ai.get("cyberchad_hit_vouchers", 0) or 0) + 1
                                        sync_keys = ("cyberchad_hit_vouchers",)
                                    elif effective_lot_type == "diplomatic_passport":
                                        cur_dp = float(ai.get("diplomatic_passport_until") or 0.0)
                                        base_dp = cur_dp if cur_dp > now else now
                                        ai["diplomatic_passport"] = True
                                        ai["diplomatic_passport_until"] = int(min(base_dp + 72 * 3600, now + 7 * 86400))
                                        sync_keys = ("diplomatic_passport", "diplomatic_passport_until")
                                    elif effective_lot_type == "extinguisher_pack":
                                        prev_c = int(ai.get("extinguisher_obep_charges", 1 if ai.get("extinguisher_obep") else 0) or 0)
                                        add_c = 2 if reward_converted_from == "board_pin" else 3
                                        ai["extinguisher_obep"] = True
                                        ai["extinguisher_obep_charges"] = max(0, prev_c) + add_c
                                        sync_keys = ("extinguisher_obep", "extinguisher_obep_charges")
                                    elif effective_lot_type == "lootbox_bundle":
                                        ai["lootbox_gold"] = int(ai.get("lootbox_gold", 0) or 0) + 3
                                        ai["lootbox_trash"] = int(ai.get("lootbox_trash", 0) or 0) + 5
                                        sync_keys = ("lootbox_gold", "lootbox_trash")

                                    await db.execute(
                                        """
                                        INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?)
                                        ON CONFLICT(user_id, board_id) DO UPDATE SET active_items = excluded.active_items
                                        """,
                                        (winner_id, reward_board, json.dumps(ai, ensure_ascii=False))
                                    )
                                    if sync_keys:
                                        await sync_cross_board_combat_state(
                                            db, winner_id, reward_board, ai,
                                            keys=sync_keys,
                                        )
                        else:
                            reward_skipped_reason = None

                        finished_list.append({
                            "auction_id": auc_id,
                            "lot_type": lot_type,
                            "effective_lot_type": LEGACY_AUCTION_LOT_CONVERSIONS.get(norm_lot_type, norm_lot_type),
                            "reward_converted_from": (norm_lot_type if norm_lot_type in LEGACY_AUCTION_LOT_CONVERSIONS else None),
                            "reward_skipped_reason": reward_skipped_reason,
                            "title": title,
                            "description": desc or "",
                            "winning_bid": winning_bid,
                            "winner_id": winner_id,
                            "winner_name": winner_name,
                            "board_id": board_id or "b",
                        })
                except Exception as e_auc:
                    logger.error(f"[finish_active_auctions] Failed finishing auction #{auc_id}: {e_auc}", exc_info=True)
                    continue

    winner_ids_fin = [int(a["winner_id"]) for a in finished_list if a.get("winner_id")]
    if winner_ids_fin:
        iso_fin = await _fetch_isolated_user_ids(db, winner_ids_fin)
        for a in finished_list:
            wid = a.get("winner_id")
            a["winner_is_isolated"] = bool(wid and int(wid) in iso_fin)

    if finished_list and bots is not None:
        try:
            from auction_engine import dispatch_auction_completion_notifications
            await dispatch_auction_completion_notifications(bots, finished_list, board_data=board_data, db=db)
        except Exception as e_fanout:
            import logging
            logging.getLogger(__name__).warning(f"Error dispatching auction notifications in finish_active_auctions: {e_fanout}")

    return finished_list


async def cancel_auction(db: Any, auction_id: int) -> Dict[str, Any]:
    """
    Cancels an active auction and refunds 100% of the current highest bid
    to current_winner_id if any bid was placed.
    """
    await ensure_auction_schema(db)
    now = time.time()
    async with db_lock:
        async with db_transaction(db):
            async with db.execute(
                "SELECT id, title, current_bid, current_winner_id, board_id, status FROM Auctions WHERE id = ?",
                (auction_id,)
            ) as c:
                row = await c.fetchone()
            if not row:
                return {"ok": False, "error": "Аукцион не найден."}
            auc_id, title, cur_bid, cur_winner, board_id, status = row
            if status != "active":
                return {"ok": False, "error": f"Аукцион уже не активен (статус: {status})."}

            await db.execute(
                "UPDATE Auctions SET status = 'cancelled', finished_at = ? WHERE id = ?",
                (now, auction_id)
            )

            refunded = 0.0
            if cur_winner is not None and cur_bid > 0:
                refund_board = board_id or "b"
                async with db.execute(
                    "SELECT board_id FROM Users WHERE user_id = ? ORDER BY (CASE WHEN board_id = ? THEN 0 ELSE 1 END), balance DESC LIMIT 1",
                    (cur_winner, refund_board),
                ) as rb_cur:
                    rb_row = await rb_cur.fetchone()
                    if rb_row and rb_row[0]:
                        refund_board = rb_row[0]
                await add_user_global_balance(db, cur_winner, refund_board, cur_bid)
                await record_user_transaction(
                    db, cur_winner, cur_bid, 'auction_refund',
                    f'Возврат ставки при отмене аукциона #{auction_id} ({title})'
                )
                refunded = cur_bid

            return {
                "ok": True,
                "auction_id": auction_id,
                "status": "cancelled",
                "refunded_to": cur_winner,
                "refunded_amount": refunded
            }


async def get_active_auctions(db: Any, board_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Returns list of active auctions.
    """
    await ensure_auction_schema(db)
    now = time.time()
    query = """
        SELECT id, lot_type, title, description, start_price, min_bid_step,
               current_bid, current_winner_id, current_winner_name,
               board_id, starts_at, ends_at, anti_snipe_sec
        FROM Auctions
        WHERE status = 'active' AND ends_at > ?
    """
    params: List[Any] = [now]
    if board_id:
        query += " AND board_id = ?"
        params.append(board_id)
    query += " ORDER BY ends_at ASC"

    async with db_lock:
        async with db.execute(query, tuple(params)) as c:
            rows = await c.fetchall()
        winner_ids = [int(r[7]) for r in rows if r[7]]
        isolated_set = await _fetch_isolated_user_ids(db, winner_ids) if winner_ids else set()

    auctions = []
    for r in rows:
        wid = r[7]
        auctions.append({
            "id": r[0],
            "lot_type": r[1],
            "title": r[2],
            "description": r[3],
            "start_price": r[4],
            "min_bid_step": r[5],
            "current_bid": r[6],
            "current_winner_id": wid,
            "current_winner_name": r[8],
            "current_winner_is_isolated": bool(wid and int(wid) in isolated_set),
            "board_id": r[9],
            "starts_at": r[10],
            "ends_at": r[11],
            "anti_snipe_sec": r[12],
            "time_left": max(0, int(r[11] - now)),
        })
    return auctions


# =============================================================================
# PART 3: SUPER-WEALTH TAX & CLASS WARS (F3.3)
# =============================================================================

def calculate_wealth_tax(
    balance: float,
    idle_hours: float = 0.0,
    deposit_balance: float = 0.0,
    now_ts: Optional[float] = None,
) -> float:
    """
    Progressive super-wealth tax with idle surcharge:
    - Tax holiday (NY 2027): 0% when is_tax_holiday_active(now_ts) is True.
    - <= 5,000 ₪: 0%
    - 5,001 - 50,000 ₪: 0.3% / day
    - 50,001 - 500,000 ₪: 1.0% / day
    - 500,001 - 5,000,000 ₪: 2.5% / day
    - > 5,000,000 ₪: 5.0% / day
    - Idle surcharge: 1.5x multiplier if balance > 500,000 and idle_hours >= 72.0.
    - Deposit discount: bank deposits are taxed at a 50% reduced rate.
    """
    if _is_tax_holiday_active(now_ts):
        return 0.0
    if not isinstance(balance, (int, float)) or math.isnan(balance) or math.isinf(balance) or balance <= 5000:
        return 0.0

    if not isinstance(idle_hours, (int, float)) or math.isnan(idle_hours) or math.isinf(idle_hours) or idle_hours < 0:
        clean_idle = 0.0
    else:
        clean_idle = float(idle_hours)

    if not isinstance(deposit_balance, (int, float)) or math.isnan(deposit_balance) or math.isinf(deposit_balance) or deposit_balance <= 0:
        clean_dep = 0.0
    else:
        clean_dep = float(deposit_balance)

    if balance <= 50000:
        rate = 0.003
    elif balance <= 500000:
        rate = 0.010
    elif balance <= 5000000:
        rate = 0.025
    else:
        rate = 0.050

    if balance > 500000 and clean_idle >= 72.0:
        rate *= 1.5

    base_tax = balance * rate
    if clean_dep > 0 and balance > 0:
        dep_portion = min(clean_dep, float(balance))
        dep_discount = dep_portion * rate * 0.50
        base_tax = max(0.0, base_tax - dep_discount)

    return round(base_tax, 2)


def _accrue_bank_deposit_row(drow: Tuple[Any, ...], now: float) -> Tuple[int, float, float, float]:
    """
    Computes up-to-date deposit interest via bank_engine.calculate_deposit_state(),
    enforcing post-lock downgrade to the base sych rate (0.5%/day) for skuf/mmm_abu
    and guaranteeing zero accrual when principal <= 0.
    Returns (dep_id, d_princ, curr_accr, effective_daily_rate).
    """
    from bank_engine import BANK_TIERS, calculate_deposit_state, normalize_tier_id

    dep_id = drow[0]
    d_princ = float(drow[1] or 0.0)
    d_accr = float(drow[2] or 0.0)
    post_lock_rate = float(BANK_TIERS["sych"]["daily_rate"])
    raw_rate = float(drow[3]) if drow[3] is not None else post_lock_rate
    created_at = float(drow[5] or now)
    last_accr = float(drow[4] or drow[5] or now)
    raw_locked_until = drow[6] if len(drow) > 6 else None
    locked_until = float(raw_locked_until) if raw_locked_until is not None else created_at
    raw_tier = str(drow[7]).strip().lower() if len(drow) > 7 and drow[7] else "sych"
    tier_id = normalize_tier_id(raw_tier) or "sych"

    if math.isnan(d_princ) or math.isinf(d_princ) or d_princ <= 0.0:
        clean_accr = 0.0 if (math.isnan(d_accr) or math.isinf(d_accr) or d_accr < 0.0) else round(d_accr, 2)
        eff_rate = (
            min(raw_rate, post_lock_rate)
            if tier_id in ("skuf", "mmm_abu") and locked_until <= now
            else raw_rate
        )
        return dep_id, 0.0, clean_accr, eff_rate

    # Term deposits (skuf/mmm_abu) without a valid positive lock window (locked_until <= created_at)
    # are already unlocked; clamp input rate so calculate_deposit_state does not retain promo rate.
    effective_input_rate = (
        min(raw_rate, post_lock_rate)
        if tier_id in ("skuf", "mmm_abu") and locked_until <= created_at
        else raw_rate
    )

    dep_state = calculate_deposit_state(
        {
            "id": dep_id,
            "tier_id": tier_id,
            "principal": d_princ,
            "accrued_interest": d_accr,
            "daily_rate": effective_input_rate,
            "last_accrual_at": last_accr,
            "created_at": created_at,
            "locked_until": locked_until,
        },
        current_ts=now,
    )
    return dep_id, d_princ, float(dep_state["accrued_interest"]), float(dep_state["daily_rate"])


MIN_ACTIVITY_POST_CHARS: int = 10


async def process_daily_wealth_tax(db: Any, now_ts: Optional[float] = None) -> Dict[str, Any]:
    """
    Runs daily across all users with total wealth (wallet + bank deposits) > 5,000 ₪.
    Skipped completely during active NY tax holidays (is_tax_holiday_active).
    Calculates tax with idle hours assessment and 50% deposit tax discount,
    deducts from user balance and bank deposits, and transfers 100% of collected tax to abu_yacht_fund.
    """
    now = time.time() if now_ts is None else float(now_ts)
    if _is_tax_holiday_active(now):
        rem = _tax_holiday_remaining_str(now)
        logger.info(f"[WealthTax] Skipped — NY tax holiday active ({rem or '0%'})")
        return {
            "affected_users": 0,
            "total_tax_collected": 0.0,
            "details": [],
            "tax_holiday": True,
            "tax_holiday_remaining": rem,
        }
    affected_count = 0
    total_tax_collected = 0.0
    details = []

    async with db_lock:
        async with db_transaction(db):
            has_bank = False
            async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='BankDeposits'") as tc:
                if await tc.fetchone():
                    has_bank = True

            if has_bank:
                query = """
                    WITH w AS (
                        SELECT user_id, SUM(balance) as wallet_bal FROM Users GROUP BY user_id
                    ),
                    b AS (
                        SELECT user_id, SUM(principal + accrued_interest) as bank_total 
                        FROM BankDeposits
                        WHERE status = 'active' AND (principal > 0 OR accrued_interest > 0)
                        GROUP BY user_id
                    )
                    SELECT u.user_id, COALESCE(w.wallet_bal, 0.0) as wallet_bal, COALESCE(b.bank_total, 0.0) as bank_bal,
                           (COALESCE(w.wallet_bal, 0.0) + COALESCE(b.bank_total, 0.0)) as total_bal
                    FROM (
                        SELECT user_id FROM Users
                        UNION
                        SELECT user_id FROM BankDeposits WHERE status = 'active' AND (principal > 0 OR accrued_interest > 0)
                    ) u
                    LEFT JOIN w ON u.user_id = w.user_id
                    LEFT JOIN b ON u.user_id = b.user_id
                    WHERE (COALESCE(w.wallet_bal, 0.0) + COALESCE(b.bank_total, 0.0)) > 5000
                """
            else:
                query = """
                    SELECT user_id, SUM(balance) as wallet_bal, 0.0 as bank_bal, SUM(balance) as total_bal
                    FROM Users
                    GROUP BY user_id
                    HAVING total_bal > 5000
                """

            async with db.execute(query) as c:
                rich_users = await c.fetchall()

            has_user_tx = False
            async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='UserTransactions'") as txc:
                if await txc.fetchone():
                    has_user_tx = True

            # Preload last meaningful post timestamps in chunks of 500 (eliminates N+1 inside db_lock/tx).
            # Junk text posts shorter than MIN_ACTIVITY_POST_CHARS (e.g. "h", "fg", "fgh") do not reset
            # idle_hours, preventing users from dodging the 1.5x idle surcharge with garbage letters.
            last_post_ts_map: Dict[int, float] = {}
            posts_lookup_failed = False
            rich_uids = [int(r[0]) for r in rich_users]
            try:
                has_text_content_col = False
                async with db.execute("PRAGMA table_info(Posts)") as pinfo_c:
                    for col in await pinfo_c.fetchall():
                        if len(col) > 1 and col[1] == "text_content":
                            has_text_content_col = True
                            break
                if has_text_content_col:
                    text_expr_json = (
                        "COALESCE("
                        "NULLIF(json_extract(content, '$.text'), ''), "
                        "NULLIF(json_extract(content, '$.caption'), ''), "
                        "NULLIF(text_content, ''), ''"
                        ")"
                    )
                    text_expr_plain = "COALESCE(text_content, content, '')"
                else:
                    text_expr_json = (
                        "COALESCE("
                        "NULLIF(json_extract(content, '$.text'), ''), "
                        "NULLIF(json_extract(content, '$.caption'), ''), ''"
                        ")"
                    )
                    text_expr_plain = "COALESCE(content, '')"
                for i in range(0, len(rich_uids), 500):
                    chunk = rich_uids[i:i + 500]
                    ph = ",".join("?" for _ in chunk)
                    async with db.execute(
                        f"""
                        SELECT author_id, MAX(timestamp)
                        FROM Posts
                        WHERE author_id IN ({ph})
                          AND (
                              CASE
                                  WHEN json_valid(content) THEN (
                                      json_extract(content, '$.type') IN (
                                          'photo', 'video', 'audio', 'voice',
                                          'document', 'video_note', 'media_group', 'animation'
                                      )
                                      OR json_extract(content, '$.file_id') IS NOT NULL
                                      OR LENGTH(TRIM({text_expr_json})) >= ?
                                      OR (
                                          json_extract(content, '$.type') IS NULL
                                          AND TRIM({text_expr_json}) = ''
                                      )
                                  )
                                  ELSE LENGTH(TRIM({text_expr_plain})) >= ?
                              END
                          )
                        GROUP BY author_id
                        """,
                        (*chunk, MIN_ACTIVITY_POST_CHARS, MIN_ACTIVITY_POST_CHARS),
                    ) as pc:
                        for a_id, max_ts in await pc.fetchall():
                            if max_ts:
                                last_post_ts_map[int(a_id)] = float(max_ts)
            except Exception:
                posts_lookup_failed = True

            for row in rich_users:
                uid = row[0]
                wallet_bal = float(row[1] or 0.0)
                bank_bal = float(row[2] or 0.0)
                total_bal = float(row[3] or 0.0)

                # Check idle hours from preloaded Posts map
                if posts_lookup_failed:
                    idle_hours = 0.0
                else:
                    last_ts = last_post_ts_map.get(int(uid))
                    if last_ts:
                        idle_hours = max(0.0, (now - last_ts) / 3600.0)
                    else:
                        idle_hours = 100.0  # Inactive user with 0 posts

                # Режим самоизоляции: освобождаем только если ВСЕ активные (status='active') строки
                # пользователя в Users имеют is_isolated=1 (и есть хотя бы 1 активная доска, чтобы
                # нельзя было уйти от налога через одну мёртвую/blocked доску и без orphan BankDeposits)
                # И пользователь реально неактивен (idle >= 24ч и нет активных операций за 24ч).
                async with db.execute(
                    """
                    SELECT
                        MIN(CASE WHEN status = 'active' THEN COALESCE(is_isolated, 0) ELSE 1 END),
                        SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END)
                    FROM Users
                    WHERE user_id = ?
                    """,
                    (uid,)
                ) as iso_c:
                    iso_row = await iso_c.fetchone()
                    is_fully_isolated = bool(
                        iso_row and iso_row[1] and int(iso_row[1]) > 0 and int(iso_row[0] or 0) == 1
                    )

                # Intentionally requires idle_hours >= 24.0 + no active transactions in 24h:
                # prevents active users from toggling /isolation solely to evade wealth tax
                # (enforced by tests/test_economy_audit_fixes.py::test_is_isolated_tax_loophole_and_orphan_bank_deposit).
                if is_fully_isolated and idle_hours >= 24.0:
                    has_recent_tx = False
                    if has_user_tx:
                        try:
                            async with db.execute(
                                """
                                SELECT 1 FROM UserTransactions
                                WHERE user_id = ? AND timestamp >= ?
                                  AND category NOT IN (
                                      'tax', 'bank_wealth_tax', 'confiscation',
                                      'daily_digest_reward', 'interest', 'bank_interest'
                                  )
                                LIMIT 1
                                """,
                                (uid, now - 86400.0)
                            ) as tx_chk:
                                has_recent_tx = bool(await tx_chk.fetchone())
                        except Exception:
                            has_recent_tx = False
                    if not has_recent_tx:
                        continue

                tax = calculate_wealth_tax(total_bal, idle_hours=idle_hours, deposit_balance=bank_bal, now_ts=now)
                if tax <= 0:
                    continue

                rem_tax = tax
                wallet_cut = 0.0
                bank_cut = 0.0

                if wallet_bal > 0:
                    w_amt = min(wallet_bal, rem_tax)
                    ok, _ = await deduct_user_global_balance(db, uid, "b", w_amt)
                    if ok:
                        wallet_cut = w_amt
                        rem_tax -= w_amt

                if rem_tax > 0.001 and bank_bal > 0 and has_bank:
                    async with db.execute("""
                        SELECT id, principal, accrued_interest, daily_rate, last_accrual_at, created_at, locked_until, tier_id
                        FROM BankDeposits
                        WHERE user_id = ? AND status = 'active'
                        ORDER BY principal DESC, id ASC
                    """, (uid,)) as dc:
                        deps = await dc.fetchall()
                    for drow in deps:
                        if rem_tax <= 0.001:
                            break
                        dep_id, d_princ, curr_accr, eff_rate = _accrue_bank_deposit_row(drow, now)
                        d_tot = d_princ + curr_accr
                        if d_tot <= 0:
                            await db.execute("""
                                UPDATE BankDeposits
                                SET principal = 0.0, accrued_interest = 0.0, daily_rate = ?, last_accrual_at = ?, status = 'closed'
                                WHERE id = ?
                            """, (eff_rate, now, dep_id))
                            continue
                        cut = min(d_tot, rem_tax)
                        if d_princ >= cut:
                            new_princ = round(d_princ - cut, 2)
                            new_accr = round(curr_accr, 2)
                        else:
                            new_princ = 0.0
                            rem_c = cut - d_princ
                            new_accr = max(0.0, round(curr_accr - rem_c, 2))
                        if new_princ <= 0.0 and new_accr <= 0.0:
                            await db.execute("""
                                UPDATE BankDeposits
                                SET principal = 0.0, accrued_interest = 0.0, daily_rate = ?, last_accrual_at = ?, status = 'closed'
                                WHERE id = ?
                            """, (eff_rate, now, dep_id))
                        else:
                            await db.execute("""
                                UPDATE BankDeposits
                                SET principal = ?, accrued_interest = ?, daily_rate = ?, last_accrual_at = ?
                                WHERE id = ?
                            """, (new_princ, new_accr, eff_rate, now, dep_id))
                        rem_tax -= cut
                        bank_cut += cut

                actual_tax = round(wallet_cut + bank_cut, 2)
                if actual_tax > 0:
                    affected_count += 1
                    total_tax_collected += actual_tax
                    if wallet_cut > 0:
                        w_amt_str = f"{int(wallet_cut):,}" if wallet_cut == int(wallet_cut) else f"{wallet_cut:,.2f}"
                        await record_user_transaction(
                            db, uid, -round(wallet_cut, 2), 'tax',
                            f'Налог Абу на богатство ({w_amt_str} ₪)'
                        )
                    if bank_cut > 0:
                        b_amt_str = f"{int(bank_cut):,}" if bank_cut == int(bank_cut) else f"{bank_cut:,.2f}"
                        await record_user_transaction(
                            db, uid, -round(bank_cut, 2), 'bank_wealth_tax',
                            f'Налог со вклада (-{b_amt_str} ₪)'
                        )
                    details.append({"user_id": uid, "tax": actual_tax, "balance_before": total_bal})

            if total_tax_collected > 0:
                await add_to_abu_fund(db, total_tax_collected)

    return {
        "affected_users": affected_count,
        "total_tax_collected": total_tax_collected,
        "details": details
    }


async def execute_oligarch_raid(
    db: Any,
    voter_ids: List[int],
    target_id: Optional[int] = None,
    board_id: str = "b",
    *,
    max_voter_wealth: float = 5000.0,
    min_crew: int = 5,
) -> Dict[str, Any]:
    """
    Executes a collaborative proletarian raid (/raid_oligarch).
    - Requires exactly 5 qualified proletarian voters (balance < 5,000 ₪, posts >= 25).
    - Identifies top oligarch (highest balance) if target_id not specified.
    - Checks oligarch defensive gear (extinguisher_obep / diplomatic_passport).
    - Confiscates 10% of target balance (capped at 1,000,000 ₪).
    - Burns 70% to abu_yacht_fund, distributes remaining 30% equally among the 5 proletarian voters.
    - Sterilizes money from M0 permanently.
    """
    now = time.time()

    # 1. Validate qualified proletarian voters
    clean_voters = [
        int(v) for v in (voter_ids or [])
        if not isinstance(v, bool) and isinstance(v, int) and v > 0
    ]
    unique_voters = list(dict.fromkeys(clean_voters))
    qualified_voters = []

    has_bank = False
    async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='BankDeposits'") as tc:
        if await tc.fetchone():
            has_bank = True

    for vid in unique_voters:
        # Изолированные пользователи не могут участвовать в рейдах ОБЭП (проверка по всем доскам)
        async with db.execute("SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?", (vid,)) as iso_c:
            iso_row = await iso_c.fetchone()
            if iso_row and iso_row[0]:
                continue
        bal = await get_user_global_balance(db, vid)
        bank_tot = 0.0
        if has_bank:
            async with db.execute(
                "SELECT COALESCE(SUM(principal + accrued_interest), 0.0) FROM BankDeposits WHERE user_id = ? AND status = 'active'",
                (vid,)
            ) as bc:
                brow = await bc.fetchone()
                if brow and brow[0]:
                    bank_tot = float(brow[0])
        total_voter_wealth = bal + bank_tot

        # Check posts count from Users table (summed across boards)
        posts = 0
        try:
            async with db.execute(
                "SELECT COALESCE(SUM(posts_count), 0) FROM Users WHERE user_id = ?",
                (vid,)
            ) as c:
                p_row = await c.fetchone()
                posts = p_row[0] if p_row else 0
        except Exception:
            posts = 0

        # Fallback to Posts table count if Users.posts_count is not populated
        if posts < 25:
            try:
                async with db.execute(
                    "SELECT COUNT(*) FROM Posts WHERE author_id = ?",
                    (vid,)
                ) as pc:
                    pc_row = await pc.fetchone()
                    posts = max(posts, pc_row[0] if pc_row else 0)
            except Exception:
                pass

        effective_min_crew = max(1, int(min_crew))
        if total_voter_wealth < max_voter_wealth and posts >= 25:
            qualified_voters.append(vid)

    effective_min_crew = max(1, int(min_crew))
    if len(qualified_voters) < effective_min_crew:
        return {
            "ok": False,
            "error": (
                f"Недостаточно квалифицированных рабочих! Требуется {effective_min_crew} пролетариев "
                f"(капитал < {max_voter_wealth:,.0f} ₪, постов >= 25), собрано: {len(qualified_voters)}."
            ),
        }

    # Select exactly effective_min_crew qualified voters
    selected_5_workers = qualified_voters[:effective_min_crew]

    if target_id is not None and target_id in selected_5_workers:
        return {
            "ok": False,
            "error": "Олигарх не может участвовать в рейде против самого себя!"
        }

    async with db_lock:
        async with db_transaction(db):
            # 2. Identify target oligarch
            if target_id is None:
                worker_placeholders = ",".join("?" for _ in selected_5_workers)
                if has_bank:
                    query = f"""
                        WITH w AS (
                            SELECT user_id, SUM(balance) as wallet_bal FROM Users GROUP BY user_id
                        ),
                        b AS (
                            SELECT user_id, SUM(principal + accrued_interest) as bank_total 
                            FROM BankDeposits
                            WHERE status = 'active' AND (principal > 0 OR accrued_interest > 0)
                            GROUP BY user_id
                        )
                        SELECT u.user_id, (COALESCE(w.wallet_bal, 0.0) + COALESCE(b.bank_total, 0.0)) as total_wealth
                        FROM (
                            SELECT user_id FROM Users
                            UNION
                            SELECT user_id FROM BankDeposits WHERE status = 'active' AND (principal > 0 OR accrued_interest > 0)
                        ) u
                        LEFT JOIN w ON u.user_id = w.user_id
                        LEFT JOIN b ON u.user_id = b.user_id
                        WHERE u.user_id NOT IN (SELECT user_id FROM Users WHERE COALESCE(is_isolated, 0) = 1)
                          AND u.user_id NOT IN ({worker_placeholders})
                        ORDER BY total_wealth DESC
                        LIMIT 1
                    """
                    query_params = tuple(selected_5_workers)
                else:
                    query = f"""
                        SELECT user_id, SUM(balance) as total_wealth
                        FROM Users
                        WHERE user_id NOT IN (SELECT user_id FROM Users WHERE COALESCE(is_isolated, 0) = 1)
                          AND user_id NOT IN ({worker_placeholders})
                        GROUP BY user_id
                        ORDER BY total_wealth DESC
                        LIMIT 1
                    """
                    query_params = tuple(selected_5_workers)
                async with db.execute(query, query_params) as c:
                    top_row = await c.fetchone()
                    if not top_row or (top_row[1] or 0.0) <= 5000:
                        return {"ok": False, "error": "На борде нет олигархов для раскулачивания!"}
                    target_id = top_row[0]

            oligarch_wallet = await get_user_global_balance(db, target_id)
            oligarch_bank = 0.0
            if has_bank:
                async with db.execute("""
                    SELECT COALESCE(SUM(principal + accrued_interest), 0.0)
                    FROM BankDeposits WHERE user_id = ? AND status = 'active'
                """, (target_id,)) as bc:
                    b_row = await bc.fetchone()
                    if b_row and b_row[0]:
                        oligarch_bank = float(b_row[0])

            total_oligarch_wealth = round(oligarch_wallet + oligarch_bank, 2)
            if total_oligarch_wealth <= 5000:
                return {"ok": False, "error": "Цель не является олигархом (суммарный капитал <= 5 000 ₪)."}

            # Проверка режима самоизоляции цели (по всем доскам)
            async with db.execute("SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?", (target_id,)) as iso_c:
                iso_row = await iso_c.fetchone()
                if iso_row and iso_row[0]:
                    return {"ok": False, "error": "Цель находится в режиме самоизоляции и защищена от раскулачивания."}

            # 3. Check target defensive gear in active_items (cross-board safe)
            async with db.execute(
                "SELECT board_id, active_items FROM Users WHERE user_id = ?",
                (target_id,)
            ) as c:
                all_tgt_rows = await c.fetchall()

            ai: Dict[str, Any] = {}
            tgt_has_board_row = False
            board_ai_corrupt = False
            max_dp_until = 0.0
            any_perm_dp = False
            max_obep_charges = 0
            any_obep_row = False
            obep_from_other_board = False
            for r_bid, raw_ai in all_tgt_rows:
                parsed_ai: Dict[str, Any] = {}
                row_corrupt = False
                if isinstance(raw_ai, str):
                    try:
                        parsed = json.loads(raw_ai) if raw_ai.strip() else {}
                        parsed_ai = parsed if isinstance(parsed, dict) else {}
                    except Exception:
                        parsed_ai = {}
                        row_corrupt = True
                elif isinstance(raw_ai, dict):
                    parsed_ai = raw_ai
                if r_bid == board_id:
                    ai = parsed_ai
                    tgt_has_board_row = True
                    board_ai_corrupt = row_corrupt
                raw_dp_until = parsed_ai.get("diplomatic_passport_until")
                dp_u_val = 0.0
                if raw_dp_until is not None and not isinstance(raw_dp_until, bool):
                    try:
                        dp_u_val = float(raw_dp_until)
                        if math.isnan(dp_u_val) or math.isinf(dp_u_val):
                            dp_u_val = 0.0
                    except (TypeError, ValueError):
                        dp_u_val = 0.0
                if dp_u_val > max_dp_until:
                    max_dp_until = dp_u_val
                elif dp_u_val == 0.0 and raw_dp_until in (None, 0, 0.0, "") and parsed_ai.get("diplomatic_passport"):
                    any_perm_dp = True
                if parsed_ai.get("extinguisher_obep"):
                    raw_ch = parsed_ai.get("extinguisher_obep_charges")
                    if raw_ch is None:
                        ch_val = 1
                    elif isinstance(raw_ch, bool):
                        ch_val = 0
                    else:
                        try:
                            ch_val = int(raw_ch)
                        except (TypeError, ValueError):
                            ch_val = 0
                    if ch_val > 0:
                        any_obep_row = True
                        if ch_val > max_obep_charges:
                            max_obep_charges = ch_val
                        if r_bid != board_id:
                            obep_from_other_board = True

            # Defense A: Diplomatic Passport (blocks raid completely; expired _until invalidates permanent flag)
            has_dp = (max_dp_until > now) or (max_dp_until == 0.0 and any_perm_dp)
            if has_dp:
                return {
                    "ok": False,
                    "blocked": True,
                    "defense_used": "diplomatic_passport",
                    "target_id": target_id,
                    "error": "🛡️ Олигарх предъявил Дипломатический Паспорт! Рейд ОБЭП заблокирован дипломатическим иммунитетом."
                }

            # Defense B: ОБЭП Extinguisher (consumes 1 charge across all boards and blocks raid)
            if any_obep_row and max_obep_charges > 0:
                from common.bot_helpers import sync_cross_board_combat_state
                charges = max_obep_charges - 1
                if charges <= 0:
                    ai.pop("extinguisher_obep", None)
                    ai.pop("extinguisher_obep_charges", None)
                else:
                    ai["extinguisher_obep"] = True
                    ai["extinguisher_obep_charges"] = charges

                if tgt_has_board_row and not board_ai_corrupt:
                    await db.execute(
                        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                        (json.dumps(ai, ensure_ascii=False), target_id, board_id)
                    )
                await sync_cross_board_combat_state(
                    db, target_id, board_id, ai,
                    keys=("extinguisher_obep", "extinguisher_obep_charges"),
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "defense_used": "extinguisher_obep",
                    "charges_left": max(0, charges),
                    "target_id": target_id,
                    "source_other_board": obep_from_other_board,
                    "error": "🧯 Олигарх применил Огнетушитель ОБЭП! Раскулачивание успешно потушено, заряд огнетушителя израсходован."
                }
            elif ai.get("extinguisher_obep"):
                # Clean up stale 0-charge flag without granting a phantom free block.
                from common.bot_helpers import sync_cross_board_combat_state
                ai.pop("extinguisher_obep", None)
                ai.pop("extinguisher_obep_charges", None)
                if tgt_has_board_row and not board_ai_corrupt:
                    await db.execute(
                        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                        (json.dumps(ai, ensure_ascii=False), target_id, board_id)
                    )
                await sync_cross_board_combat_state(
                    db, target_id, board_id, ai,
                    keys=("extinguisher_obep", "extinguisher_obep_charges"),
                )

            # 4. Confiscation calculations (10% capped at 1,000,000 ₪)
            confiscated = min(round(total_oligarch_wealth * 0.10, 2), 1000000.0)

            # Deduct from oligarch: wallet first, then active bank deposits
            rem_to_deduct = confiscated
            wallet_deducted = 0.0
            bank_deducted = 0.0

            if oligarch_wallet > 0:
                w_cut = min(oligarch_wallet, rem_to_deduct)
                ok, _ = await deduct_user_global_balance(db, target_id, board_id, w_cut)
                if ok:
                    wallet_deducted = w_cut
                    rem_to_deduct -= w_cut

            if rem_to_deduct > 0.001 and oligarch_bank > 0 and has_bank:
                async with db.execute("""
                    SELECT id, principal, accrued_interest, daily_rate, last_accrual_at, created_at, locked_until, tier_id
                    FROM BankDeposits
                    WHERE user_id = ? AND status = 'active'
                    ORDER BY principal DESC, id ASC
                """, (target_id,)) as dc:
                    dep_rows = await dc.fetchall()

                for drow in dep_rows:
                    if rem_to_deduct <= 0.001:
                        break
                    dep_id, d_princ, curr_accr, eff_rate = _accrue_bank_deposit_row(drow, now)
                    d_total = d_princ + curr_accr
                    if d_total <= 0:
                        await db.execute("""
                            UPDATE BankDeposits
                            SET principal = 0.0, accrued_interest = 0.0, daily_rate = ?, last_accrual_at = ?, status = 'closed'
                            WHERE id = ?
                        """, (eff_rate, now, dep_id))
                        continue

                    cut = min(d_total, rem_to_deduct)
                    if d_princ >= cut:
                        new_princ = round(d_princ - cut, 2)
                        new_accr = round(curr_accr, 2)
                    else:
                        new_princ = 0.0
                        rem_cut = cut - d_princ
                        new_accr = max(0.0, round(curr_accr - rem_cut, 2))

                    if new_princ <= 0.0 and new_accr <= 0.0:
                        await db.execute("""
                            UPDATE BankDeposits
                            SET principal = 0.0, accrued_interest = 0.0, daily_rate = ?, last_accrual_at = ?, status = 'closed'
                            WHERE id = ?
                        """, (eff_rate, now, dep_id))
                    else:
                        await db.execute("""
                            UPDATE BankDeposits
                            SET principal = ?, accrued_interest = ?, daily_rate = ?, last_accrual_at = ?
                            WHERE id = ?
                        """, (new_princ, new_accr, eff_rate, now, dep_id))

                    rem_to_deduct -= cut
                    bank_deducted += cut

            actual_confiscated = round(wallet_deducted + bank_deducted, 2)
            if actual_confiscated <= 0:
                return {"ok": False, "error": "Ошибка списания средств у олигарха."}

            confiscated = actual_confiscated
            burn_to_abu = round(confiscated * 0.70, 2)
            distribute_total = round(confiscated * 0.30, 2)
            per_worker = round(distribute_total / float(len(selected_5_workers)), 2)

            desc_parts = []
            if wallet_deducted > 0:
                desc_parts.append(f"{wallet_deducted:,.0f} ₪ из кошелька")
            if bank_deducted > 0:
                desc_parts.append(f"{bank_deducted:,.0f} ₪ из банка")
            source_desc = f" ({', '.join(desc_parts)})" if desc_parts else ""

            await record_user_transaction(
                db, target_id, -confiscated, 'confiscation',
                f'Раскулачивание ОБЭП (/raid_oligarch) работягами{source_desc}'
            )

            # 70% Burn to Abu Yacht Fund
            await add_to_abu_fund(db, burn_to_abu)

            # 30% Distribute equally to the 5 workers
            from common.anon_identity import generate_anon_name
            oligarch_anon = generate_anon_name(target_id)
            for vid in selected_5_workers:
                await add_user_global_balance(db, vid, board_id, per_worker)
                await record_user_transaction(
                    db, vid, per_worker, 'raid_reward',
                    f'Доля от раскулачивания олигарха {oligarch_anon} (/raid_oligarch)'
                )

    return {
        "ok": True,
        "target_id": target_id,
        "confiscated": confiscated,
        "burned_to_abu": burn_to_abu,
        "distributed_total": distribute_total,
        "per_voter": per_worker,
        "voters": selected_5_workers,
        "old_balance": total_oligarch_wealth,
        "new_balance": max(0.0, round(total_oligarch_wealth - confiscated, 2)),
    }
