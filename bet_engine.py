# -*- coding: utf-8 -*-
"""
bet_engine.py — «Анонимный тотализатор треда» (/bet, /ставка, /тотализатор, /пари).

Provides scam-proof, 100% anonymous pari-mutuel board markets:
1. Auto-settled live presets (polled cleanly from DB `Posts` with zero message_router hooks):
   - even_odd:   will the timestamp second of the 15th next board post be even or odd?
   - double:     will a double (00..99) appear in the next 7 posts?
   - ai_roast:   will an AI persona post on the board within 10 minutes (after betting closes)?
   - post_burst: will >=4 distinct human anons post within 10 minutes (after betting closes)?
2. Custom community markets (`/bet Вопрос | Вариант А | Вариант Б`):
   - 300s betting window followed by 120s anonymous oracle voting (min 3 unique voters).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from common.anon_identity import get_anon_id
from common.bot_helpers import safe_callback_answer
from common.cyberchad_coordinator import AI_AUTHOR_IDS, is_ai_authored_post, is_mimicry_uid
from common.database import (
    add_to_abu_fund,
    add_user_global_balance,
    deduct_user_global_balance,
    record_user_transaction,
)
from common.db_pool import LazyLock, db_transaction, get_pool
from common.task_manager import spawn_task

logger = logging.getLogger("bet_engine")

bet_router = Router(name="bet_router")

# Canonical betting parameters
BET_MIN_AMOUNT: int = 100
BET_MAX_PER_USER: int = 2000
BET_BURN_RATE: float = 0.10
BET_QUICK_AMOUNTS: Tuple[int, ...] = (100, 250, 500)
BET_USER_COOLDOWN_SEC: float = 300.0
BET_POLL_INTERVAL_SEC: float = 12.0
BET_ORACLE_MIN_VOTES: int = 3
BET_ORACLE_MIN_POSTS: int = 3

BET_CUSTOM_BET_WINDOW_SEC: float = 300.0
BET_CUSTOM_VOTE_WINDOW_SEC: float = 120.0

BET_EVEN_ODD_TARGET_OFFSET: int = 15
BET_EVEN_ODD_CLOSE_OFFSET: int = 10
BET_EVEN_ODD_BET_WINDOW_SEC: float = 300.0
BET_EVEN_ODD_MAX_SEC: float = 900.0

BET_DOUBLE_TARGET_POSTS: int = 7
BET_DOUBLE_CLOSE_POSTS: int = 2
BET_DOUBLE_BET_WINDOW_SEC: float = 180.0
BET_DOUBLE_MAX_SEC: float = 900.0

BET_AI_ROAST_BET_WINDOW_SEC: float = 180.0
BET_AI_ROAST_MAX_SEC: float = 600.0

BET_POST_BURST_TARGET_AUTHORS: int = 4
BET_POST_BURST_BET_WINDOW_SEC: float = 180.0
BET_POST_BURST_MAX_SEC: float = 780.0

BET_QUESTION_MIN_LEN: int = 6
BET_QUESTION_MAX_LEN: int = 140
BET_OPTION_MIN_LEN: int = 1
BET_OPTION_MAX_LEN: int = 32

BET_MAX_PUSH_RECIPIENTS: int = 30
BET_PUSH_DELAY_SEC: float = 0.05
BET_ACTIVE_WINDOW_SEC: float = 1800.0
BET_PEAK_AUTOSEED_SLOTS_UTC: Tuple[Tuple[int, int], ...] = ((15, 0), (18, 30))
BET_PEAK_AUTOSEED_MIN_POSTS_30M: int = 25
BET_RECENT_RESULTS_LIMIT: int = 3

_EXCLUDED_NEWS_BOARDS: frozenset[str] = frozenset({"news", "updates", "announcements", "новости"})
_VALID_PRESETS: Tuple[str, ...] = ("even_odd", "double", "ai_roast", "post_burst")
_AUTOSEED_PRESETS: Tuple[str, ...] = ("double", "ai_roast", "post_burst")
_SPACE_RE = re.compile(r"\s+")

_PRESET_TITLES: Dict[str, str] = {
    "even_odd": "🎲 Чёт/Нечёт секунды",
    "double": "🎰 Дубль в 7 постах",
    "ai_roast": "🤖 Влёт ИИ за 10 мин",
    "post_burst": f"🔥 Жар треда ({BET_POST_BURST_TARGET_AUTHORS}+ анона)",
    "custom": "📊 Пари анонов",
}

_REFUND_REASON_LABELS: Dict[str, str] = {
    "timeout": "вышло время ожидания события",
    "no_quorum": f"не набрано {BET_ORACLE_MIN_VOTES} голосов оракулов",
    "tie": "ничья в голосовании оракулов",
    "no_winners": "никто не поставил на победивший исход",
    "no_losers": "ставки были только на одну сторону",
    "shutdown": "остановка бота",
}


@dataclass
class BetMarket:
    market_id: str
    board_id: str
    market_type: str  # "even_odd" | "double" | "ai_roast" | "custom"
    creator_id: int
    question: str
    option_a: str
    option_b: str
    created_at: float
    bet_close_at: float
    expires_at: float
    anchor_post_num: int = 0
    target_post_num: int = 0
    stream: str = "ru"
    creator_label: str = "Анон"
    phase: str = "betting"  # "betting" | "locked" | "voting" | "resolved"
    bet_sides: Dict[int, str] = field(default_factory=dict)
    bet_amounts: Dict[int, int] = field(default_factory=dict)
    oracle_votes: Dict[int, str] = field(default_factory=dict)
    cards: List[Tuple[int, int]] = field(default_factory=list)
    poll_task: Optional[asyncio.Task[Any]] = None
    resolved: bool = False
    resolution_note: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def pot_a(self) -> int:
        return sum(amt for uid, amt in self.bet_amounts.items() if self.bet_sides.get(uid) == "a")

    @property
    def pot_b(self) -> int:
        return sum(amt for uid, amt in self.bet_amounts.items() if self.bet_sides.get(uid) == "b")

    @property
    def total_pot(self) -> int:
        return self.pot_a + self.pot_b

    @property
    def bettors_a(self) -> int:
        return sum(1 for uid, amt in self.bet_amounts.items() if amt > 0 and self.bet_sides.get(uid) == "a")

    @property
    def bettors_b(self) -> int:
        return sum(1 for uid, amt in self.bet_amounts.items() if amt > 0 and self.bet_sides.get(uid) == "b")

    @property
    def votes_a(self) -> int:
        return sum(1 for side in self.oracle_votes.values() if side == "a")

    @property
    def votes_b(self) -> int:
        return sum(1 for side in self.oracle_votes.values() if side == "b")

    @property
    def total_votes(self) -> int:
        return len(self.oracle_votes)


_active_markets: Dict[str, BetMarket] = {}
_board_active_market: Dict[str, str] = {}
_user_bet_cooldowns: Dict[int, float] = {}
_recent_results: Dict[str, Deque[str]] = {}
_autoseed_rotation_idx: int = 0
_state_lock = LazyLock()


def _format_public_label(user_id: Optional[int], is_isolated: bool = False) -> str:
    """Returns deterministic Anon [Tag] for non-isolated human creators, bare 'Анон' otherwise."""
    if is_isolated or not user_id or user_id <= 0:
        return "Анон"
    return f"Анон [{get_anon_id(int(user_id))}]"


async def ensure_escrow_tables(db: Any) -> None:
    """Ensures lightweight persistent escrow state table exists."""
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS ChaosEscrowState (
            engine TEXT NOT NULL,
            item_id TEXT NOT NULL,
            board_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (engine, item_id)
        )
        """
    )


async def _persist_market_escrow(db: Any, market: BetMarket) -> None:
    stakes = {str(uid): int(amt) for uid, amt in market.bet_amounts.items() if amt > 0}
    if not stakes:
        return
    now = time.time()
    payload = json.dumps({
        "market_id": market.market_id,
        "board_id": market.board_id,
        "market_type": market.market_type,
        "stakes": stakes,
    }, ensure_ascii=False)
    await ensure_escrow_tables(db)
    await db.execute(
        """
        INSERT INTO ChaosEscrowState (engine, item_id, board_id, payload_json, created_at, updated_at)
        VALUES ('bet', ?, ?, ?, ?, ?)
        ON CONFLICT(engine, item_id) DO UPDATE SET
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """,
        (market.market_id, market.board_id, payload, market.created_at, now),
    )


async def _delete_market_escrow(db: Any, market_id: str) -> None:
    try:
        await ensure_escrow_tables(db)
        await db.execute(
            "DELETE FROM ChaosEscrowState WHERE engine = 'bet' AND item_id = ?",
            (market_id,),
        )
    except Exception as exc:
        logger.debug("bet: escrow delete skipped for %s: %s", market_id, exc)


async def reconcile_stale_escrows(db: Any = None) -> int:
    """Refunds orphaned active bet stakes stored in ChaosEscrowState after crash/restart."""
    conn = db or await get_pool()
    async with db_transaction(conn):
        await ensure_escrow_tables(conn)
        async with conn.execute(
            "SELECT item_id, board_id, payload_json FROM ChaosEscrowState WHERE engine = 'bet'"
        ) as cur:
            rows = await cur.fetchall()
    if not rows:
        return 0

    async with _state_lock:
        live_ids = set(_active_markets.keys())

    refunded_entries = 0
    for item_id, board_id, raw_json in rows:
        if item_id in live_ids:
            continue
        try:
            payload = json.loads(raw_json) if raw_json else {}
        except (TypeError, ValueError):
            payload = {}
        stakes = payload.get("stakes") if isinstance(payload, dict) else {}
        if not isinstance(stakes, dict):
            stakes = {}
        eff_board = str(payload.get("board_id") or board_id or "b")
        async with db_transaction(conn):
            cur_del = await conn.execute(
                "DELETE FROM ChaosEscrowState WHERE engine = 'bet' AND item_id = ?",
                (item_id,),
            )
            if not getattr(cur_del, "rowcount", 0):
                continue
            for uid_str, amt_raw in stakes.items():
                try:
                    uid = int(uid_str)
                    amt = int(amt_raw)
                except (TypeError, ValueError):
                    continue
                if uid > 0 and amt > 0:
                    await add_user_global_balance(conn, uid, eff_board, amt)
                    await record_user_transaction(
                        conn, uid, amt, "bet_refund",
                        f"Автовозврат ставки #{item_id} после перезапуска",
                    )
                    refunded_entries += 1
    return refunded_entries


def _record_recent_result(market: BetMarket, summary: Dict[str, Any]) -> None:
    winner_side = summary.get("winner_side")
    pot = int(summary.get("total_pot", 0) or 0)
    has_payouts = bool(summary.get("payouts"))
    if winner_side in ("a", "b") and (pot <= 0 or has_payouts):
        outcome_short = f"🏆 {html.escape(_side_label(market, winner_side))}"
    elif pot <= 0:
        outcome_short = "⚪ Без ставок"
    else:
        outcome_short = "↩️ Возврат"
    q_short = html.escape(market.question[:42] + ("…" if len(market.question) > 42 else ""))
    line = f"• {outcome_short} ({_fmt_shekels(pot)}) — <i>{q_short}</i>"
    dq = _recent_results.setdefault(market.board_id, deque(maxlen=BET_RECENT_RESULTS_LIMIT))
    dq.appendleft(line)


def _fmt_shekels(amount: int) -> str:
    return f"{int(amount):,}".replace(",", " ") + " ₪"


def _fmt_mmss(seconds: float) -> str:
    rem = max(0, int(seconds))
    mins, secs = divmod(rem, 60)
    return f"{mins:02d}:{secs:02d}"


def _clean_text(raw: str) -> str:
    return _SPACE_RE.sub(" ", str(raw or "")).strip()


def _is_double(post_num: int) -> bool:
    n = abs(int(post_num))
    return n >= 10 and (n % 100) % 11 == 0


def _side_label(market: BetMarket, side: str) -> str:
    return market.option_a if side == "a" else market.option_b


def _is_news_board(board_id: Optional[str]) -> bool:
    return str(board_id or "").lower().strip() in _EXCLUDED_NEWS_BOARDS


def _is_non_private_chat(message: Any) -> bool:
    chat = getattr(message, "chat", None)
    if not chat:
        return False
    ctype = str(getattr(chat, "type", "") or "").lower()
    if ctype in ("channel", "group", "supergroup"):
        return True
    cid = getattr(chat, "id", 0)
    return isinstance(cid, (int, float)) and not isinstance(cid, bool) and cid < 0


async def _send_dm_panel(
    callback: types.CallbackQuery,
    text: str,
    kb: Optional[InlineKeyboardMarkup],
    cmd_hint: str = "/bet",
) -> Optional[Any]:
    bot = callback.bot
    uid = callback.from_user.id if callback.from_user else 0
    if not bot or not uid:
        await safe_callback_answer(callback, f"Напиши {cmd_hint} в личку боту!", show_alert=True)
        return None
    try:
        sent = await bot.send_message(chat_id=uid, text=text, reply_markup=kb, parse_mode="HTML")
        await safe_callback_answer(callback, "📩 Открыл в личке с ботом!")
        return sent
    except (TelegramForbiddenError, TelegramBadRequest):
        await safe_callback_answer(callback, f"Напиши {cmd_hint} в личку боту!", show_alert=True)
        return None


def _format_hub_text(board_id: str, active: Optional[BetMarket]) -> str:
    safe_board = html.escape(board_id)
    lines = [
        f"🎲 <b>ТОТАЛИЗАТОР /{safe_board}/</b>",
    ]
    if active is not None and not active.resolved:
        phase_map = {
            "betting": f"приём ставок ({_fmt_mmss(active.bet_close_at - time.time())})",
            "locked": "ставки закрыты, ждём исход",
            "voting": f"голосование оракулов ({_fmt_mmss(active.expires_at - time.time())})",
        }
        lines.append(
            f"🔥 <b>Активный рынок:</b> {html.escape(active.question)}\n"
            f"🅰️ {html.escape(active.option_a)}: {_fmt_shekels(active.pot_a)} · "
            f"🅱️ {html.escape(active.option_b)}: {_fmt_shekels(active.pot_b)}\n"
            f"💰 Банк: <b>{_fmt_shekels(active.total_pot)}</b> · {phase_map.get(active.phase, active.phase)}"
        )
    else:
        lines.append(
            "Жми кнопку — рынок стартует в 1 тап, авто-расчёт прямо по БД (никого ждать не надо!):"
        )

    recent_lines = list(_recent_results.get(board_id) or ())
    if recent_lines:
        lines.append("")
        lines.append("🕘 <b>Последние исходы:</b>")
        lines.extend(recent_lines)

    lines.extend([
        "",
        "🌶 <b>Своё горячее пари (расчёт оракулами):</b>",
        "<code>/bet Сгорит ли тред за час? | Да | Нет</code>",
        f"<i>Ставки: {_fmt_shekels(BET_MIN_AMOUNT)}–{_fmt_shekels(BET_MAX_PER_USER)} · "
        f"комиссия {int(BET_BURN_RATE * 100)}% (+остаток округления) в Фонд Абу · "
        f"ставки в одну сторону = 100% возврат.</i>",
        "<i>Пополнить баланс: /work · переводы: /pay</i>",
    ])
    return "\n".join(lines)


def _build_hub_keyboard(active: Optional[BetMarket]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    if active is not None and not active.resolved:
        rows.append([
            InlineKeyboardButton(text="🔥 Открыть рынок и поставить", callback_data=f"bet:refresh:{active.market_id}"),
        ])
    else:
        rows.append([
            InlineKeyboardButton(text="🎲 Чёт/Нечёт сек. (+15)", callback_data="bet:preset:even_odd"),
        ])
        rows.append([
            InlineKeyboardButton(text="🎰 Дубль в 7 постах", callback_data="bet:preset:double"),
            InlineKeyboardButton(text="🤖 Влёт ИИ за 10м", callback_data="bet:preset:ai_roast"),
        ])
        rows.append([
            InlineKeyboardButton(
                text=f"🔥 {BET_POST_BURST_TARGET_AUTHORS}+ анона за 10м",
                callback_data="bet:preset:post_burst",
            ),
        ])
    rows.append([
        InlineKeyboardButton(text="⚖️ Суд (/court)", callback_data="court:info"),
        InlineKeyboardButton(text="🎤 Баттл (/battle)", callback_data="battle:hub"),
    ])
    rows.append([
        InlineKeyboardButton(text="💼 /work", callback_data="work_main_hub"),
        InlineKeyboardButton(text="🎰 /casino", callback_data="casino_main_hub"),
        InlineKeyboardButton(text="🏛 /auction", callback_data="auc_page:1"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _trunc_btn_label(label: str, limit: int) -> str:
    s = str(label or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


def _format_implied_odds(total_pot: int, side_pot: int) -> str:
    if side_pot <= 0 or total_pot <= side_pot:
        return "—"
    dist = int(total_pot * (1.0 - BET_BURN_RATE))
    if dist <= 0:
        return "—"
    return f"x{dist / side_pot:.2f}"


def _build_market_keyboard(market: BetMarket) -> Optional[InlineKeyboardMarkup]:
    mid = market.market_id
    if market.resolved:
        return None
    if market.phase == "betting":
        short_a = _trunc_btn_label(market.option_a, 8)
        short_b = _trunc_btn_label(market.option_b, 8)
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🅰️ {short_a} {BET_QUICK_AMOUNTS[0]}₪",
                    callback_data=f"bet:pick:{mid}:a:{BET_QUICK_AMOUNTS[0]}",
                ),
                InlineKeyboardButton(
                    text=f"🅰️ {BET_QUICK_AMOUNTS[1]}₪",
                    callback_data=f"bet:pick:{mid}:a:{BET_QUICK_AMOUNTS[1]}",
                ),
                InlineKeyboardButton(
                    text=f"🅰️ {BET_QUICK_AMOUNTS[2]}₪",
                    callback_data=f"bet:pick:{mid}:a:{BET_QUICK_AMOUNTS[2]}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🅱️ {short_b} {BET_QUICK_AMOUNTS[0]}₪",
                    callback_data=f"bet:pick:{mid}:b:{BET_QUICK_AMOUNTS[0]}",
                ),
                InlineKeyboardButton(
                    text=f"🅱️ {BET_QUICK_AMOUNTS[1]}₪",
                    callback_data=f"bet:pick:{mid}:b:{BET_QUICK_AMOUNTS[1]}",
                ),
                InlineKeyboardButton(
                    text=f"🅱️ {BET_QUICK_AMOUNTS[2]}₪",
                    callback_data=f"bet:pick:{mid}:b:{BET_QUICK_AMOUNTS[2]}",
                ),
            ],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"bet:refresh:{mid}"),
                InlineKeyboardButton(text="📋 Меню", callback_data="bet:hub"),
            ],
        ])
    if market.phase == "voting":
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🅰️ {_trunc_btn_label(market.option_a, 12)} ({market.votes_a})",
                    callback_data=f"bet:vote:{mid}:a",
                ),
                InlineKeyboardButton(
                    text=f"🅱️ {_trunc_btn_label(market.option_b, 12)} ({market.votes_b})",
                    callback_data=f"bet:vote:{mid}:b",
                ),
            ],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"bet:refresh:{mid}"),
            ],
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Статус", callback_data=f"bet:refresh:{mid}")],
    ])


def _format_market_card(market: BetMarket) -> str:
    now = time.time()
    safe_board = html.escape(market.board_id)
    safe_q = html.escape(market.question)
    safe_a = html.escape(market.option_a)
    safe_b = html.escape(market.option_b)
    title_prefix = _PRESET_TITLES.get(market.market_type, "📊 Пари")
    if market.market_type == "even_odd":
        title = f"{title_prefix} (+{BET_EVEN_ODD_TARGET_OFFSET} постов)"
    else:
        title = title_prefix

    if market.phase == "betting":
        status_line = f"⏳ <b>Приём ставок:</b> {_fmt_mmss(market.bet_close_at - now)}"
        if market.market_type == "even_odd":
            status_line += f" (или через {BET_EVEN_ODD_CLOSE_OFFSET} постов)"
        elif market.market_type == "double":
            status_line += f" (или {BET_DOUBLE_CLOSE_POSTS} поста)"
        if market.pot_a == 0 or market.pot_b == 0:
            status_line += "\n<i>💡 Нужны ставки на обе стороны — иначе 100% возврат!</i>"
    elif market.phase == "voting":
        status_line = (
            f"🗳️ <b>Голосование оракулов:</b> {_fmt_mmss(market.expires_at - now)} · "
            f"кворум {BET_ORACLE_MIN_VOTES}+ (🅰️ {market.votes_a} | 🅱️ {market.votes_b})\n"
            f"<i>Судят зрители без ставок (≥{BET_ORACLE_MIN_POSTS} поста).</i>"
        )
    elif market.phase == "locked":
        status_line = f"🔒 <b>Ставки закрыты!</b> Ждём исход (таймаут {_fmt_mmss(market.expires_at - now)})"
    else:
        status_line = "🏁 <b>Рынок завершён</b>"

    odds_a = _format_implied_odds(market.total_pot, market.pot_a)
    odds_b = _format_implied_odds(market.total_pot, market.pot_b)
    odds_a_txt = f" · <code>{odds_a}</code>" if odds_a != "—" else ""
    odds_b_txt = f" · <code>{odds_b}</code>" if odds_b != "—" else ""
    creator_disp = html.escape(market.creator_label or "Анон")
    return (
        f"{title} · <b>/{safe_board}/</b>\n"
        f"<b>{safe_q}</b>\n\n"
        f"🅰️ <b>{safe_a}:</b> {_fmt_shekels(market.pot_a)} ({market.bettors_a} анон.){odds_a_txt}\n"
        f"🅱️ <b>{safe_b}:</b> {_fmt_shekels(market.pot_b)} ({market.bettors_b} анон.){odds_b_txt}\n"
        f"Банк: <b>{_fmt_shekels(market.total_pot)}</b>\n\n"
        f"{status_line}\n"
        f"<i>Создал: {creator_disp} · макс. {_fmt_shekels(BET_MAX_PER_USER)} на одну сторону · "
        f"комиссия {int(BET_BURN_RATE * 100)}% (+остаток округления) в Фонд Абу · "
        f"все ставки на одну сторону — полный возврат.</i>"
    )


def _format_closed_card_summary(market: BetMarket, summary: Dict[str, Any]) -> str:
    safe_q = html.escape(market.question)
    winner_side = summary.get("winner_side")
    total_pot = int(summary.get("total_pot", 0) or 0)
    payouts_count = len(summary.get("payouts", {}))
    if winner_side in ("a", "b") and (total_pot <= 0 or payouts_count > 0):
        outcome_label = f"Победа: {html.escape(_side_label(market, winner_side))}"
    elif total_pot <= 0:
        reason = _REFUND_REASON_LABELS.get(summary.get("refund_reason", ""), "отмена")
        outcome_label = f"Закрыто без ставок ({html.escape(reason)})"
    elif winner_side in ("a", "b"):
        outcome_label = f"Возврат 100% (исход: {html.escape(_side_label(market, winner_side))})"
    else:
        reason = _REFUND_REASON_LABELS.get(summary.get("refund_reason", ""), "отмена")
        outcome_label = f"Возврат 100% ({html.escape(reason)})"
    return (
        f"ТОТАЛИЗАТОР ЗАКРЫТ\n"
        f"{safe_q}\n"
        f"Итог: <b>{outcome_label}</b> · Банк: {_fmt_shekels(total_pot)}"
    )


def _format_result_card(market: BetMarket, summary: Dict[str, Any]) -> str:
    safe_board = html.escape(market.board_id)
    safe_q = html.escape(market.question)
    total_pot = summary["total_pot"]
    abu_burn = summary["abu_burn"]
    payouts_count = len(summary.get("payouts", {}))
    refunds_count = len(summary.get("refunds", {}))
    winner_side = summary.get("winner_side")
    note = html.escape(summary.get("resolution_note") or market.resolution_note or "")

    # 100% refund card: never shout "ПОБЕДА" and skip emoji/divider clutter
    if total_pot > 0 and payouts_count == 0:
        reason_key = summary.get("refund_reason", "")
        reason = _REFUND_REASON_LABELS.get(reason_key, "отмена розыгрыша")
        if winner_side in ("a", "b"):
            win_lbl = html.escape(_side_label(market, winner_side))
            if reason_key == "no_losers":
                header = f"↩️ Ставки вернули — никто не поставил против. Исход: «{win_lbl}»."
            elif reason_key == "no_winners":
                header = f"↩️ Ставки вернули — никто не поставил на исход «{win_lbl}»."
            else:
                header = f"↩️ Ставки вернули — исход: «{win_lbl}» ({html.escape(reason)})."
        else:
            header = f"↩️ Ставки вернули ({html.escape(reason)})."
        parts = [f"<b>{header}</b>", f"Вопрос: {safe_q}"]
        if note:
            parts.append(note)
        parts.append(
            f"«{html.escape(market.option_a)}»: {_fmt_shekels(market.pot_a)} ({market.bettors_a}) | "
            f"«{html.escape(market.option_b)}»: {_fmt_shekels(market.pot_b)} ({market.bettors_b})"
        )
        parts.append(f"Возврат 100%: {_fmt_shekels(total_pot)} ({refunds_count} анон.).")
        return "\n".join(parts)

    if winner_side in ("a", "b"):
        win_lbl = html.escape(_side_label(market, winner_side))
        header = f"🏆 <b>ТОТАЛИЗАТОР /{safe_board}/: ПОБЕДА «{win_lbl}»!</b>"
    elif total_pot <= 0:
        header = f"⚪ <b>ТОТАЛИЗАТОР /{safe_board}/: закрыт без ставок</b>"
    else:
        header = f"↩️ <b>ТОТАЛИЗАТОР /{safe_board}/: возврат ставок</b>"

    if total_pot <= 0:
        money_line = "Банк: 0 ₪ (ставок не было)."
    else:
        distributable = total_pot - abu_burn
        money_line = (
            f"💰 <b>Банк:</b> {_fmt_shekels(total_pot)} → "
            f"выплачено <b>{_fmt_shekels(distributable)}</b> ({payouts_count} анон.) · "
            f"🔥 <b>{_fmt_shekels(abu_burn)}</b> в Фонд Абу."
        )

    parts = [header, f"Вопрос: <b>{safe_q}</b>"]
    if note:
        parts.append(note)
    parts.append(
        f"«{html.escape(market.option_a)}»: {_fmt_shekels(market.pot_a)} ({market.bettors_a}) | "
        f"«{html.escape(market.option_b)}»: {_fmt_shekels(market.pot_b)} ({market.bettors_b})"
    )
    parts.append(money_line)
    return "\n".join(parts)


async def _is_user_isolated_db(db: Any, user_id: int) -> bool:
    if not db or not user_id or user_id <= 0:
        return False
    try:
        async with db.execute(
            "SELECT MAX(COALESCE(is_isolated, 0)) FROM Users WHERE user_id = ?",
            (int(user_id),),
        ) as cur:
            row = await cur.fetchone()
            return bool(row and row[0])
    except Exception as exc:
        logger.debug("bet: failed to read is_isolated for %s: %s", user_id, exc)
        return False


async def _get_user_posts_count_db(db: Any, user_id: int) -> int:
    """Returns total non-shadow posts count for oracle voting anti-abuse gate."""
    if not db or not user_id or user_id <= 0:
        return 0
    try:
        async with db.execute(
            "SELECT COALESCE(MAX(posts_count), 0) FROM Users WHERE user_id = ?",
            (int(user_id),),
        ) as cur:
            row = await cur.fetchone()
            users_cnt = int(row[0] or 0) if row else 0
        if users_cnt >= BET_ORACLE_MIN_POSTS:
            return users_cnt
        async with db.execute(
            "SELECT COUNT(*) FROM Posts WHERE author_id = ? AND IFNULL(is_shadow, 0) = 0",
            (int(user_id),),
        ) as cur:
            row_p = await cur.fetchone()
            return max(users_cnt, int(row_p[0] or 0) if row_p else 0)
    except Exception as exc:
        logger.debug("bet: posts_count lookup failed for %s: %s", user_id, exc)
        return 0


async def _check_mute_state(db: Any, user_id: int, board_id: str) -> Tuple[bool, bool]:
    """Returns (is_public_muted, is_shadow_muted) without leaking shadow mutes."""
    from votemute_engine import _check_public_and_shadow_mute

    return await _check_public_and_shadow_mute(db, user_id, board_id)


async def _get_board_max_post_num(db: Any, board_id: str) -> int:
    async with db.execute(
        "SELECT COALESCE(MAX(post_num), 0) FROM Posts WHERE board_id = ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0",
        (board_id,),
    ) as cur:
        row = await cur.fetchone()
        return int(row[0] or 0) if row else 0


def _parse_post_timestamp_int(raw_ts: Any) -> Optional[int]:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    if isinstance(raw_ts, (int, float)):
        return int(raw_ts)
    if isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        try:
            return int(float(s))
        except ValueError:
            try:
                return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
            except ValueError:
                return None
    return None


async def _find_first_post_at_or_after_with_ts(
    db: Any,
    board_id: str,
    target_post_num: int,
) -> Optional[Tuple[int, Optional[int]]]:
    async with db.execute(
        "SELECT post_num, timestamp FROM Posts "
        "WHERE board_id = ? AND post_num >= ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0 "
        "ORDER BY post_num ASC LIMIT 1",
        (board_id, int(target_post_num)),
    ) as cur:
        row = await cur.fetchone()
        if not row or row[0] is None:
            return None
        return int(row[0]), _parse_post_timestamp_int(row[1])


async def _get_posts_after_anchor(db: Any, board_id: str, anchor_post_num: int, limit: int) -> List[int]:
    async with db.execute(
        "SELECT post_num FROM Posts "
        "WHERE board_id = ? AND post_num > ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0 "
        "ORDER BY post_num ASC LIMIT ?",
        (board_id, int(anchor_post_num), int(limit)),
    ) as cur:
        rows = await cur.fetchall()
        return [int(r[0]) for r in rows if r and r[0] is not None]


async def _get_isolated_user_ids_db(db: Any, user_ids: List[int]) -> Set[int]:
    """Returns subset of user_ids with is_isolated=1 on any board row (chunked <=500)."""
    clean_ids = list({int(uid) for uid in user_ids if uid and int(uid) > 0})
    if not db or not clean_ids:
        return set()
    isolated: Set[int] = set()
    try:
        for idx in range(0, len(clean_ids), 500):
            chunk = clean_ids[idx:idx + 500]
            ph = ",".join("?" for _ in chunk)
            async with db.execute(
                f"SELECT DISTINCT user_id FROM Users WHERE user_id IN ({ph}) AND COALESCE(is_isolated, 0) = 1",
                chunk,
            ) as cur:
                for row in await cur.fetchall():
                    if row and row[0] is not None:
                        isolated.add(int(row[0]))
    except Exception as exc:
        logger.debug("bet: batch is_isolated lookup failed: %s", exc)
    return isolated


async def _count_unique_human_authors_in_window(
    db: Any,
    board_id: str,
    min_ts: float,
    max_ts: float,
) -> int:
    """Counts distinct non-shadow human authors (excluding AI & mimicry UIDs) in (min_ts, max_ts]."""
    async with db.execute(
        "SELECT DISTINCT author_id FROM Posts "
        "WHERE board_id = ? AND timestamp > ? AND timestamp <= ? "
        "AND author_id > 0 AND IFNULL(is_shadow, 0) = 0",
        (board_id, float(min_ts), float(max_ts)),
    ) as cur:
        rows = await cur.fetchall()
    unique_humans: Set[int] = set()
    for row in rows:
        if not row or row[0] is None:
            continue
        aid = int(row[0])
        if aid > 0 and aid not in AI_AUTHOR_IDS and not is_mimicry_uid(aid):
            unique_humans.add(aid)
    return len(unique_humans)


async def _find_ai_post_in_window(
    db: Any,
    board_id: str,
    min_ts: float,
    max_ts: float,
) -> Optional[int]:
    """Matches ONLY spontaneous AI persona interventions (is_sage=True), blocking forced user summons."""
    async with db.execute(
        "SELECT post_num, author_id, content FROM Posts "
        "WHERE board_id = ? AND timestamp > ? AND timestamp <= ? ORDER BY post_num ASC",
        (board_id, float(min_ts), float(max_ts)),
    ) as cur:
        rows = await cur.fetchall()
    for row in rows:
        post_num, author_id, raw_content = row[0], row[1], row[2]
        if not is_ai_authored_post({"author_id": author_id, "content": raw_content}):
            continue
        parsed: Dict[str, Any] = {}
        if isinstance(raw_content, dict):
            parsed = raw_content
        elif isinstance(raw_content, str):
            try:
                loaded = json.loads(raw_content)
                if isinstance(loaded, dict):
                    parsed = loaded
            except (TypeError, ValueError):
                parsed = {}
        if parsed.get("is_sage") is True or parsed.get("is_spontaneous") is True:
            return int(post_num)
    return None


def _compute_settlement_plan(
    market: BetMarket,
    winner_side: Optional[str],
    refund_reason: str = "",
) -> Dict[str, Any]:
    """Computes pure integer payouts/refunds/burn with zero float leakage."""
    all_bets: Dict[int, int] = {
        uid: int(amt) for uid, amt in market.bet_amounts.items() if amt > 0
    }
    total_pot = sum(all_bets.values())

    plan: Dict[str, Any] = {
        "market_id": market.market_id,
        "board_id": market.board_id,
        "market_type": market.market_type,
        "total_pot": total_pot,
        "winner_side": winner_side if winner_side in ("a", "b") else None,
        "refund_reason": refund_reason,
        "payouts": {},
        "refunds": {},
        "abu_burn": 0,
        "resolution_note": market.resolution_note,
    }

    if total_pot <= 0:
        return plan

    if winner_side not in ("a", "b"):
        plan["refund_reason"] = refund_reason or "timeout"
        plan["refunds"] = all_bets
        return plan

    winning_bets = {uid: amt for uid, amt in all_bets.items() if market.bet_sides.get(uid) == winner_side}
    losing_bets = {uid: amt for uid, amt in all_bets.items() if market.bet_sides.get(uid) != winner_side}

    if not winning_bets:
        plan["refund_reason"] = "no_winners"
        plan["refunds"] = all_bets
        return plan

    if not losing_bets:
        plan["refund_reason"] = "no_losers"
        plan["refunds"] = all_bets
        return plan

    winning_pot = sum(winning_bets.values())
    burn = int(total_pot * BET_BURN_RATE)
    distributable = total_pot - burn
    payouts: Dict[int, int] = {}
    paid_total = 0
    for uid, amt in winning_bets.items():
        share = (amt * distributable) // winning_pot
        payouts[uid] = share
        paid_total += share

    remainder = distributable - paid_total
    plan["payouts"] = payouts
    plan["abu_burn"] = burn + remainder
    return plan


def _resolve_bot_for_board(board_id: str, bots: Any = None) -> Any:
    if bots is not None:
        if isinstance(bots, dict):
            return bots.get(board_id) or next(iter(bots.values()), None)
        if isinstance(bots, (list, tuple)):
            return bots[0] if bots else None
        return bots
    try:
        import shared_state

        bot = shared_state.GLOBAL_BOTS.get(board_id)
        if bot is not None:
            return bot
        if shared_state.GLOBAL_BOTS:
            return next(iter(shared_state.GLOBAL_BOTS.values()), None)
    except Exception as exc:
        logger.debug("bet: GLOBAL_BOTS lookup failed: %s", exc)
    try:
        from common.bot_pool import global_bot_pool

        if global_bot_pool is not None:
            return global_bot_pool.get_main_bot()
    except Exception as exc:
        logger.debug("bet: global_bot_pool lookup failed: %s", exc)
    return None


async def _edit_market_cards(
    bot: Any,
    cards: List[Tuple[int, int]],
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    skip_pair: Optional[Tuple[int, int]] = None,
) -> None:
    if not bot or not cards:
        return
    seen: set[Tuple[int, int]] = set()
    for chat_id, msg_id in cards:
        pair = (int(chat_id), int(msg_id))
        if pair in seen or (skip_pair is not None and pair == skip_pair):
            continue
        seen.add(pair)
        try:
            await bot.edit_message_text(
                text=text,
                chat_id=pair[0],
                message_id=pair[1],
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        except TelegramRetryAfter as exc:
            logger.debug("bet: rate limit editing card %s: %ss", pair, exc.retry_after)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.debug("bet: card %s edit skipped: %s", pair, exc)
        except Exception as exc:
            logger.debug("bet: failed to edit card %s: %s", pair, exc)


async def _broadcast_market_card(bot: Any, market: BetMarket, exclude_uid: int) -> None:
    """Delivers lightweight interactive market cards to up to 30 recent 30m active non-isolated users."""
    if not bot:
        return
    try:
        import event_push_engine
        import shared_state

        b_data = shared_state.board_data.get(market.board_id, {})
        banned_users = set(b_data.get("users", {}).get("banned", []))
        exclude_ids = {exclude_uid, market.creator_id} | banned_users | set(AI_AUTHOR_IDS)

        db = await get_pool()
        cutoff_ts = time.time() - BET_ACTIVE_WINDOW_SEC
        recent_uids: List[int] = []
        try:
            async with db.execute(
                "SELECT author_id, MAX(timestamp) AS last_ts FROM Posts "
                "WHERE board_id = ? AND timestamp >= ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0 "
                "GROUP BY author_id ORDER BY last_ts DESC",
                (market.board_id, cutoff_ts),
            ) as cur:
                for row in await cur.fetchall():
                    if row and row[0] is not None:
                        recent_uids.append(int(row[0]))
        except Exception as exc:
            logger.debug("bet: 30m active author query failed: %s", exc)

        recent_clean: List[int] = []
        seen_r: Set[int] = set()
        for uid in recent_uids:
            if uid > 0 and uid not in exclude_ids and not is_mimicry_uid(uid) and uid not in seen_r:
                seen_r.add(uid)
                recent_clean.append(uid)

        active_users = [
            int(u) for u in b_data.get("users", {}).get("active", [])
            if isinstance(u, int) and u > 0
        ]
        fallback_raw = [
            uid for uid in active_users
            if uid not in exclude_ids and uid not in seen_r and not is_mimicry_uid(uid)
        ]
        fallback_ranked = (
            await event_push_engine._prioritize_active_recipients(fallback_raw, market.board_id, db=db)
            if fallback_raw else []
        )
        merged = recent_clean + [uid for uid in fallback_ranked if uid not in seen_r]
        if not merged:
            return

        isolated_ids = await _get_isolated_user_ids_db(db, merged)
        recipients = [uid for uid in merged if uid not in isolated_ids]
        if not recipients:
            return

        text = _format_market_card(market)
        kb = _build_market_keyboard(market)
        for uid in recipients[:BET_MAX_PUSH_RECIPIENTS]:
            if market.resolved:
                break
            try:
                sent = await bot.send_message(
                    chat_id=uid,
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                    disable_notification=True,
                )
                async with market.lock:
                    if not market.resolved and sent:
                        market.cards.append((sent.chat.id, sent.message_id))
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(float(exc.retry_after), 3.0))
            except (TelegramForbiddenError, TelegramBadRequest) as exc:
                logger.debug("bet: push skipped for %s: %s", uid, exc)
            except Exception as exc:
                logger.debug("bet: push failed for %s: %s", uid, exc)
            await asyncio.sleep(BET_PUSH_DELAY_SEC)
    except Exception as exc:
        logger.warning("bet: broadcast error for %s: %s", market.market_id, exc)


async def _post_result_to_board(bot: Any, market: BetMarket, summary: Dict[str, Any]) -> None:
    if not bot:
        return
    from post_processor import process_new_post
    from shared_state import NewPostParams

    card_text = _format_result_card(market, summary)
    try:
        await process_new_post(NewPostParams(
            bot_instance=bot,
            board_id=market.board_id,
            user_id=0,
            content={
                "type": "text",
                "text": card_text,
                "is_system_message": True,
                "archive_allowed": True,
            },
            reply_to_post=None,
            is_shadow_muted=False,
            stream=market.stream,
        ))
    except Exception as exc:
        logger.error("bet: failed to post result card for %s: %s", market.market_id, exc, exc_info=True)


async def resolve_bet_market(
    market_id: str,
    winner_side: Optional[str] = None,
    bots: Any = None,
    *,
    refund_reason: str = "",
    resolution_note: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Idempotently settles a bet market, atomically pays winners or refunds stakes,
    burns 10% (+ integer rounding remainder) to Abu Yacht Fund, edits tracked cards,
    and posts a compact anonymous result card to the board.
    """
    async with _state_lock:
        market = _active_markets.get(market_id)
    if market is None:
        return None

    cards_snapshot: List[Tuple[int, int]] = []
    task_to_cancel: Optional[asyncio.Task[Any]] = None
    async with market.lock:
        if market.resolved:
            return None

        prev_note = market.resolution_note
        if resolution_note:
            market.resolution_note = resolution_note
        summary = _compute_settlement_plan(market, winner_side, refund_reason=refund_reason)

        db = await get_pool()
        if summary["refunds"] or summary["payouts"] or summary["abu_burn"] > 0:
            try:
                async with db_transaction(db):
                    for uid, amt in summary["refunds"].items():
                        if amt > 0:
                            await add_user_global_balance(db, uid, market.board_id, amt)
                            await record_user_transaction(
                                db, uid, amt, "bet_refund",
                                f"Возврат ставки #{market.market_id} ({summary['refund_reason']})",
                            )
                    for uid, share in summary["payouts"].items():
                        if share > 0:
                            await add_user_global_balance(db, uid, market.board_id, share)
                            win_lbl = _side_label(market, summary["winner_side"])
                            await record_user_transaction(
                                db, uid, share, "bet_win",
                                f"Выигрыш в тотализаторе #{market.market_id} ({win_lbl})",
                            )
                    if summary["abu_burn"] > 0:
                        await add_to_abu_fund(
                            db, summary["abu_burn"], donor_id=0, reason=f"bet_burn:{market.market_id}",
                        )
                    await _delete_market_escrow(db, market.market_id)
            except Exception:
                market.resolution_note = prev_note
                raise
        else:
            await _delete_market_escrow(db, market.market_id)

        market.resolved = True
        market.phase = "resolved"
        if market.creator_id > 0:
            c_iso = await _is_user_isolated_db(db, market.creator_id)
            market.creator_label = _format_public_label(market.creator_id, is_isolated=c_iso)
        _record_recent_result(market, summary)
        task_to_cancel = market.poll_task
        market.poll_task = None
        cards_snapshot = list(market.cards)

        async with _state_lock:
            _active_markets.pop(market_id, None)
            if _board_active_market.get(market.board_id) == market_id:
                _board_active_market.pop(market.board_id, None)

    if task_to_cancel is not None and task_to_cancel is not asyncio.current_task() and not task_to_cancel.done():
        task_to_cancel.cancel()

    bot = _resolve_bot_for_board(market.board_id, bots=bots)
    if bot is not None:
        closed_text = _format_closed_card_summary(market, summary)
        await _edit_market_cards(bot, cards_snapshot, closed_text, reply_markup=None)
        if int(summary.get("total_pot", 0) or 0) > 0:
            await _post_result_to_board(bot, market, summary)
        else:
            logger.info(
                "bet: market %s (%s) on /%s/ closed with 0 pot — skipping board announcement.",
                market_id,
                market.market_type,
                market.board_id,
            )

    return summary


async def evaluate_market_step(
    market_id: str,
    *,
    now: Optional[float] = None,
    bots: Any = None,
) -> Optional[Dict[str, Any]]:
    """
    Executes a single poll tick for a market: advances phase (betting -> locked/voting),
    checks live DB `Posts` conditions for auto-settled presets, and settles when ready.
    """
    async with _state_lock:
        market = _active_markets.get(market_id)
    if market is None or market.resolved:
        return None

    curr_ts = time.time() if now is None else float(now)
    db = await get_pool()
    phase_changed = False
    cards_snapshot: List[Tuple[int, int]] = []
    card_text = ""
    kb: Optional[InlineKeyboardMarkup] = None

    if market.market_type == "even_odd":
        curr_max = await _get_board_max_post_num(db, market.board_id)
        async with market.lock:
            if market.resolved:
                return None
            if market.phase == "betting" and (
                curr_max >= market.anchor_post_num + BET_EVEN_ODD_CLOSE_OFFSET
                or curr_ts >= market.bet_close_at
            ):
                market.phase = "locked"
                phase_changed = True
                cards_snapshot = list(market.cards)
                card_text = _format_market_card(market)
                kb = _build_market_keyboard(market)

        found = await _find_first_post_at_or_after_with_ts(db, market.board_id, market.target_post_num)
        if found is not None:
            found_post, post_ts_int = found
            if post_ts_int is not None:
                sec = post_ts_int % 60
                winner = "a" if (sec % 2 == 0) else "b"
                parity_lbl = "чётная" if winner == "a" else "нечётная"
                return await resolve_bet_market(
                    market_id,
                    winner_side=winner,
                    bots=bots,
                    resolution_note=f"Выпал пост #{found_post} (время :{sec:02d}, {parity_lbl})",
                )
        if curr_ts >= market.expires_at:
            return await resolve_bet_market(market_id, winner_side=None, bots=bots, refund_reason="timeout")

    elif market.market_type == "double":
        posts = await _get_posts_after_anchor(db, market.board_id, market.anchor_post_num, BET_DOUBLE_TARGET_POSTS)
        hit = next((pn for pn in posts if _is_double(pn)), None)
        async with market.lock:
            if market.resolved:
                return None
            if market.phase == "betting" and (
                len(posts) >= BET_DOUBLE_CLOSE_POSTS
                or hit is not None
                or curr_ts >= market.bet_close_at
            ):
                market.phase = "locked"
                phase_changed = True
                cards_snapshot = list(market.cards)
                card_text = _format_market_card(market)
                kb = _build_market_keyboard(market)

        if hit is not None:
            return await resolve_bet_market(
                market_id,
                winner_side="a",
                bots=bots,
                resolution_note=f"Выпал дубль #{hit}!",
            )
        if len(posts) >= BET_DOUBLE_TARGET_POSTS:
            return await resolve_bet_market(
                market_id,
                winner_side="b",
                bots=bots,
                resolution_note=f"В {BET_DOUBLE_TARGET_POSTS} постах (#{posts[0]}..#{posts[-1]}) дублей не было",
            )
        if curr_ts >= market.expires_at:
            return await resolve_bet_market(market_id, winner_side=None, bots=bots, refund_reason="timeout")

    elif market.market_type == "ai_roast":
        async with market.lock:
            if market.resolved:
                return None
            if market.phase == "betting" and curr_ts >= market.bet_close_at:
                market.phase = "locked"
                phase_changed = True
                cards_snapshot = list(market.cards)
                card_text = _format_market_card(market)
                kb = _build_market_keyboard(market)

        if curr_ts >= market.bet_close_at:
            ai_post_num = await _find_ai_post_in_window(
                db, market.board_id, market.bet_close_at, market.expires_at,
            )
            if ai_post_num is not None:
                return await resolve_bet_market(
                    market_id,
                    winner_side="a",
                    bots=bots,
                    resolution_note=f"ИИ-персона ворвалась в треде (пост #{ai_post_num})",
                )
            if curr_ts >= market.expires_at:
                return await resolve_bet_market(
                    market_id,
                    winner_side="b",
                    bots=bots,
                    resolution_note="За окно наблюдения ИИ-персоны не залетали",
                )

    elif market.market_type == "post_burst":
        async with market.lock:
            if market.resolved:
                return None
            if market.phase == "betting" and curr_ts >= market.bet_close_at:
                market.phase = "locked"
                phase_changed = True
                cards_snapshot = list(market.cards)
                card_text = _format_market_card(market)
                kb = _build_market_keyboard(market)

        if curr_ts >= market.bet_close_at:
            author_cnt = await _count_unique_human_authors_in_window(
                db, market.board_id, market.bet_close_at, market.expires_at,
            )
            if author_cnt >= BET_POST_BURST_TARGET_AUTHORS:
                return await resolve_bet_market(
                    market_id,
                    winner_side="a",
                    bots=bots,
                    resolution_note=f"На борду залетели {author_cnt} живых анонов (нужно ≥{BET_POST_BURST_TARGET_AUTHORS})",
                )
            if curr_ts >= market.expires_at:
                return await resolve_bet_market(
                    market_id,
                    winner_side="b",
                    bots=bots,
                    resolution_note=f"За 10 мин отметились только {author_cnt} живых анонов (нужно ≥{BET_POST_BURST_TARGET_AUTHORS})",
                )

    else:  # custom oracle market
        oracle_outcome: Optional[Tuple[Optional[str], str, str]] = None
        async with market.lock:
            if market.resolved:
                return None
            if market.phase == "betting" and curr_ts >= market.bet_close_at:
                market.phase = "voting"
                phase_changed = True
                cards_snapshot = list(market.cards)
                card_text = _format_market_card(market)
                kb = _build_market_keyboard(market)
            if curr_ts >= market.expires_at:
                if market.total_votes < BET_ORACLE_MIN_VOTES:
                    oracle_outcome = (None, "no_quorum", "")
                elif market.votes_a == market.votes_b:
                    oracle_outcome = (None, "tie", "")
                else:
                    winner = "a" if market.votes_a > market.votes_b else "b"
                    oracle_outcome = (winner, "", f"Оракулы: 🅰️ {market.votes_a} vs 🅱️ {market.votes_b}")

        if oracle_outcome is not None:
            o_winner, o_reason, o_note = oracle_outcome
            return await resolve_bet_market(
                market_id,
                winner_side=o_winner,
                bots=bots,
                refund_reason=o_reason,
                resolution_note=o_note,
            )

    if phase_changed and cards_snapshot:
        bot = _resolve_bot_for_board(market.board_id, bots=bots)
        if bot is not None:
            await _edit_market_cards(bot, cards_snapshot, card_text, kb)

    return None


async def _run_market_poller(market_id: str, bots: Any = None) -> None:
    try:
        while True:
            async with _state_lock:
                market = _active_markets.get(market_id)
            if market is None or market.resolved:
                return
            await evaluate_market_step(market_id, bots=bots)
            async with _state_lock:
                still_active = market_id in _active_markets
            if not still_active:
                return
            await asyncio.sleep(BET_POLL_INTERVAL_SEC)
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.error("bet: poller failed for %s: %s", market_id, exc, exc_info=True)


async def refund_all_active_bets() -> int:
    """
    Atomically refunds all unsettled stakes across active bet markets during shutdown.
    Cancels polling tasks and clears in-memory registries.
    Returns count of refunded user stake entries.
    """
    async with _state_lock:
        markets = list(_active_markets.values())
        _active_markets.clear()
        _board_active_market.clear()

    if not markets:
        return 0

    db = await get_pool()
    refunded_count = 0
    for market in markets:
        task_to_cancel: Optional[asyncio.Task[Any]] = None
        async with market.lock:
            if market.resolved:
                continue
            market.resolved = True
            market.phase = "resolved"
            task_to_cancel = market.poll_task
            market.poll_task = None
            all_bets = {uid: int(amt) for uid, amt in market.bet_amounts.items() if amt > 0}
            if all_bets:
                try:
                    async with db_transaction(db):
                        for uid, amt in all_bets.items():
                            await add_user_global_balance(db, uid, market.board_id, amt)
                            await record_user_transaction(
                                db, uid, amt, "bet_refund",
                                f"Возврат ставки #{market.market_id}: остановка бота",
                            )
                            refunded_count += 1
                        await _delete_market_escrow(db, market.market_id)
                except Exception as exc:
                    logger.error("bet: shutdown refund failed for %s: %s", market.market_id, exc, exc_info=True)

        if task_to_cancel is not None and task_to_cancel is not asyncio.current_task() and not task_to_cancel.done():
            task_to_cancel.cancel()

    return refunded_count


def _parse_custom_bet_args(raw_args: str) -> Tuple[Optional[Tuple[str, str, str]], Optional[str]]:
    parts = [_clean_text(p) for p in raw_args.split("|")]
    if len(parts) != 3:
        return None, (
            "⚠️ Формат: <code>/bet Вопрос | Вариант А | Вариант Б</code>\n"
            f"Вопрос: {BET_QUESTION_MIN_LEN}–{BET_QUESTION_MAX_LEN} симв., "
            f"варианты: {BET_OPTION_MIN_LEN}–{BET_OPTION_MAX_LEN} симв."
        )
    question, opt_a, opt_b = parts
    if not (BET_QUESTION_MIN_LEN <= len(question) <= BET_QUESTION_MAX_LEN):
        return None, f"⚠️ Вопрос должен быть от {BET_QUESTION_MIN_LEN} до {BET_QUESTION_MAX_LEN} символов."
    if not (BET_OPTION_MIN_LEN <= len(opt_a) <= BET_OPTION_MAX_LEN) or not (
        BET_OPTION_MIN_LEN <= len(opt_b) <= BET_OPTION_MAX_LEN
    ):
        return None, f"⚠️ Каждый вариант ответа должен быть от {BET_OPTION_MIN_LEN} до {BET_OPTION_MAX_LEN} символов."
    if opt_a.lower() == opt_b.lower():
        return None, "⚠️ Варианты ответа должны различаться."
    return (question, opt_a, opt_b), None


async def _get_active_market_for_board(board_id: str) -> Optional[BetMarket]:
    async with _state_lock:
        mid = _board_active_market.get(board_id)
        market = _active_markets.get(mid) if mid else None
        if market is not None and not market.resolved:
            return market
    return None


async def _register_market(
    *,
    board_id: str,
    market_type: str,
    creator_id: int,
    stream: str = "ru",
    custom_spec: Optional[Tuple[str, str, str]] = None,
    bypass_cooldown: bool = False,
) -> Tuple[Optional[BetMarket], Optional[str]]:
    """Checks active board lock & 5-min user cooldown, then registers a new market."""
    db = await get_pool()
    anchor_post_num = 0
    if market_type in ("even_odd", "double"):
        anchor_post_num = await _get_board_max_post_num(db, board_id)

    creator_label = "Анон"
    if creator_id > 0:
        is_iso = await _is_user_isolated_db(db, creator_id)
        creator_label = _format_public_label(creator_id, is_isolated=is_iso)

    now = time.time()
    async with _state_lock:
        existing_mid = _board_active_market.get(board_id)
        existing = _active_markets.get(existing_mid) if existing_mid else None
        if existing is not None and not existing.resolved:
            return None, (
                f"🎲 На /{html.escape(board_id)}/ уже идёт тотализатор: "
                f"«{html.escape(existing.question)}». Дождись расчёта!"
            )

        if not bypass_cooldown and creator_id > 0:
            last_cd = _user_bet_cooldowns.get(creator_id, 0.0)
            if now - last_cd < BET_USER_COOLDOWN_SEC:
                rem = int(BET_USER_COOLDOWN_SEC - (now - last_cd))
                return None, f"⏳ Кулдаун на создание пари: подожди ещё {rem // 60} мин. {rem % 60} сек."

        market_id = secrets.token_hex(4)
        while market_id in _active_markets:
            market_id = secrets.token_hex(4)

        target_post_num = 0
        if market_type == "even_odd":
            target_post_num = anchor_post_num + BET_EVEN_ODD_TARGET_OFFSET
            question = f"Секунда отправки {BET_EVEN_ODD_TARGET_OFFSET}-го следующего поста — чётная или нечётная?"
            option_a, option_b = "Чёт", "Нечёт"
            bet_close_at = now + BET_EVEN_ODD_BET_WINDOW_SEC
            expires_at = now + BET_EVEN_ODD_MAX_SEC
        elif market_type == "double":
            question = f"Выпадет ли дубль (00..99) в следующих {BET_DOUBLE_TARGET_POSTS} постах?"
            option_a, option_b = "Да", "Нет"
            bet_close_at = now + BET_DOUBLE_BET_WINDOW_SEC
            expires_at = now + BET_DOUBLE_MAX_SEC
        elif market_type == "ai_roast":
            question = "Влетит ли ИИ-персона спонтанно на доске за 10 минут?"
            option_a, option_b = "Да", "Нет"
            bet_close_at = now + BET_AI_ROAST_BET_WINDOW_SEC
            expires_at = now + BET_AI_ROAST_MAX_SEC
        elif market_type == "post_burst":
            question = (
                f"Зайдут ли минимум {BET_POST_BURST_TARGET_AUTHORS} живых анонов "
                f"на /{board_id}/ за 10 мин после закрытия ставок?"
            )
            option_a, option_b = "Да", "Нет"
            bet_close_at = now + BET_POST_BURST_BET_WINDOW_SEC
            expires_at = now + BET_POST_BURST_MAX_SEC
        else:
            assert custom_spec is not None
            question, option_a, option_b = custom_spec
            bet_close_at = now + BET_CUSTOM_BET_WINDOW_SEC
            expires_at = bet_close_at + BET_CUSTOM_VOTE_WINDOW_SEC

        market = BetMarket(
            market_id=market_id,
            board_id=board_id,
            market_type=market_type,
            creator_id=int(creator_id),
            question=question,
            option_a=option_a,
            option_b=option_b,
            created_at=now,
            bet_close_at=bet_close_at,
            expires_at=expires_at,
            anchor_post_num=anchor_post_num,
            target_post_num=target_post_num,
            stream=stream or "ru",
            creator_label=creator_label,
        )
        _active_markets[market_id] = market
        _board_active_market[board_id] = market_id
        if not bypass_cooldown and creator_id > 0:
            _user_bet_cooldowns[creator_id] = now

    return market, None


BET_AUTOSEED_STAT_KEY: str = "bet_autoseed_last_slot"
BET_AUTOSEED_ROTATION_KEY: str = "bet_autoseed_rotation_idx"


def _derive_slot_rotation_idx(slot_key: str) -> int:
    """Deterministic UTC date+slot rotation so restarts never reset to even_odd."""
    import zlib

    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}):(\d{2}):(\d{2})", slot_key.strip())
    if m:
        try:
            d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            hh_mm = (int(m.group(2)), int(m.group(3)))
            epoch = datetime(2026, 1, 1, tzinfo=timezone.utc).date()
            slot_pos = (
                BET_PEAK_AUTOSEED_SLOTS_UTC.index(hh_mm)
                if hh_mm in BET_PEAK_AUTOSEED_SLOTS_UTC
                else (hh_mm[0] * 60 + hh_mm[1])
            )
            return ((d - epoch).days * len(BET_PEAK_AUTOSEED_SLOTS_UTC) + slot_pos) % len(_VALID_PRESETS)
        except ValueError:
            pass
    return zlib.crc32(slot_key.encode("utf-8")) % len(_VALID_PRESETS)


async def _load_persisted_rotation_idx(db: Any) -> int:
    try:
        async with db.execute(
            "SELECT value FROM GlobalStats WHERE key = ?",
            (BET_AUTOSEED_ROTATION_KEY,),
        ) as cur:
            row = await cur.fetchone()
            if row and row[0] is not None:
                return int(row[0]) % len(_VALID_PRESETS)
    except (TypeError, ValueError) as exc:
        logger.debug("bet: bad persisted rotation idx: %s", exc)
    except Exception as exc:
        logger.debug("bet: failed to read %s: %s", BET_AUTOSEED_ROTATION_KEY, exc)
    return _autoseed_rotation_idx % len(_VALID_PRESETS)


async def _save_persisted_rotation_idx(db: Any, next_idx: int) -> None:
    try:
        async with db_transaction(db):
            await db.execute(
                "INSERT INTO GlobalStats (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (BET_AUTOSEED_ROTATION_KEY, str(next_idx % len(_VALID_PRESETS))),
            )
    except Exception as exc:
        logger.debug("bet: failed to persist %s: %s", BET_AUTOSEED_ROTATION_KEY, exc)


async def _get_autoseed_last_slot(db: Any) -> str:
    try:
        async with db.execute(
            "SELECT value FROM GlobalStats WHERE key = ?",
            (BET_AUTOSEED_STAT_KEY,),
        ) as cur:
            row = await cur.fetchone()
            return str(row[0]) if row and row[0] is not None else ""
    except Exception as exc:
        logger.debug("bet: failed to read %s: %s", BET_AUTOSEED_STAT_KEY, exc)
        return ""


async def _claim_autoseed_slot(db: Any, slot_key: str) -> bool:
    """Atomically persists slot_key in GlobalStats so restarts inside the same minute never double-fire."""
    try:
        async with db_transaction(db):
            async with db.execute(
                "SELECT value FROM GlobalStats WHERE key = ?",
                (BET_AUTOSEED_STAT_KEY,),
            ) as cur:
                row = await cur.fetchone()
                if row and str(row[0]) == slot_key:
                    return False
            await db.execute(
                "INSERT INTO GlobalStats (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (BET_AUTOSEED_STAT_KEY, slot_key),
            )
        return True
    except Exception as exc:
        logger.warning("bet: failed to persist %s=%s: %s", BET_AUTOSEED_STAT_KEY, slot_key, exc)
        return False


async def maybe_autoseed_peak_bet_market(
    bots: Any,
    board_id: str = "b",
    *,
    now_ts: Optional[float] = None,
    min_posts_30m: int = BET_PEAK_AUTOSEED_MIN_POSTS_30M,
    slot_key: Optional[str] = None,
) -> Optional[BetMarket]:
    """Seeds one rotating auto-settled market on /b/ when traffic is hot and lobby is empty."""
    global _autoseed_rotation_idx
    if _is_news_board(board_id):
        return None
    db = await get_pool()
    if slot_key:
        if await _get_autoseed_last_slot(db) == slot_key:
            return None
    if await _get_active_market_for_board(board_id) is not None:
        return None
    curr_ts = time.time() if now_ts is None else float(now_ts)
    cutoff = curr_ts - BET_ACTIVE_WINDOW_SEC
    try:
        async with db.execute(
            "SELECT COUNT(*) FROM Posts WHERE board_id = ? AND timestamp >= ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0",
            (board_id, cutoff),
        ) as cur:
            row = await cur.fetchone()
            recent_posts = int(row[0] or 0) if row else 0
    except Exception as exc:
        logger.debug("bet: autoseed activity check failed: %s", exc)
        return None
    if recent_posts < min_posts_30m:
        return None

    if slot_key and not await _claim_autoseed_slot(db, slot_key):
        return None

    if slot_key:
        preset_idx = _derive_slot_rotation_idx(slot_key)
        preset = _AUTOSEED_PRESETS[preset_idx % len(_AUTOSEED_PRESETS)]
    else:
        preset_idx = await _load_persisted_rotation_idx(db)
        _autoseed_rotation_idx = (preset_idx + 1) % len(_VALID_PRESETS)
        await _save_persisted_rotation_idx(db, _autoseed_rotation_idx)
        preset = _VALID_PRESETS[preset_idx]
    market, err = await _register_market(
        board_id=board_id,
        market_type=preset,
        creator_id=0,
        stream="ru",
        bypass_cooldown=True,
    )
    if err or market is None:
        return None

    bot = _resolve_bot_for_board(board_id, bots=bots)
    if bot is not None:
        try:
            from post_processor import process_new_post
            from shared_state import NewPostParams

            await process_new_post(NewPostParams(
                bot_instance=bot,
                board_id=board_id,
                user_id=0,
                content={
                    "type": "text",
                    "text": _format_market_card(market) + "\n\n<i>👉 Жми /bet, чтобы залететь в банк!</i>",
                    "is_system_message": True,
                    "archive_allowed": True,
                },
                reply_to_post=None,
                is_shadow_muted=False,
                stream="ru",
            ))
        except Exception as exc:
            logger.warning("bet: autoseed board post failed: %s", exc)
        _start_market_background_tasks(bot, market)
    return market


async def bet_peak_autoseed_loop(bots: Any, board_id: str = "b") -> None:
    """
    Background peak-hour auto-seeder: runs at 15:00 UTC (18:00 MSK) and 18:30 UTC (21:30 MSK).
    Persists last fired slot in GlobalStats['bet_autoseed_last_slot'] to prevent restart duplicates.
    """
    while True:
        try:
            now_dt = datetime.now(timezone.utc)
            slot_key = f"{now_dt.strftime('%Y-%m-%d')}:{now_dt.hour:02d}:{now_dt.minute:02d}"
            if (now_dt.hour, now_dt.minute) in BET_PEAK_AUTOSEED_SLOTS_UTC:
                await maybe_autoseed_peak_bet_market(
                    bots, board_id=board_id, now_ts=now_dt.timestamp(), slot_key=slot_key,
                )
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.error("bet: autoseed loop error: %s", exc, exc_info=True)
            await asyncio.sleep(60.0)


def _start_market_background_tasks(bot: Any, market: BetMarket) -> None:
    market.poll_task = spawn_task(
        _run_market_poller(market.market_id, bots=bot),
        name=f"bet_poll_{market.market_id}",
    )
    spawn_task(
        _broadcast_market_card(bot, market, exclude_uid=market.creator_id),
        name=f"bet_push_{market.market_id}",
    )


@bet_router.message(Command("bet", "ставка", "тотализатор", "пари", ignore_case=True, ignore_mention=True))
async def cmd_bet(message: types.Message, board_id: Optional[str] = None, stream: str = "ru") -> None:
    """Opens the interactive /bet hub or creates a custom/preset anonymous market."""
    b_id = board_id or "b"
    if _is_news_board(b_id):
        await message.reply("📰 В новостном разделе тотализатор отключён.")
        return
    caller = message.from_user
    if not caller:
        return
    caller_id = caller.id

    db = await get_pool()
    if await _is_user_isolated_db(db, caller_id):
        await message.reply("🧘 В режиме самоизоляции тотализатор недоступен.")
        return

    is_public_muted, is_shadow_muted = await _check_mute_state(db, caller_id, b_id)
    if is_public_muted:
        await message.reply("🔇 Замученным недоступен тотализатор.")
        return
    if is_shadow_muted:
        await message.reply("🎲 Запрос принят. Ожидай результатов.")
        return

    raw_text = (message.text or "").strip()
    parts = raw_text.split(None, 1)
    raw_args = parts[1].strip() if len(parts) > 1 else ""

    if not raw_args:
        active = await _get_active_market_for_board(b_id)
        await message.answer(
            _format_hub_text(b_id, active),
            reply_markup=_build_hub_keyboard(active),
            parse_mode="HTML",
        )
        return

    lower_arg = raw_args.lower()
    if lower_arg in _VALID_PRESETS:
        market, err = await _register_market(
            board_id=b_id,
            market_type=lower_arg,
            creator_id=caller_id,
            stream=stream,
        )
    elif "|" in raw_args:
        custom_spec, parse_err = _parse_custom_bet_args(raw_args)
        if parse_err:
            await message.reply(parse_err, parse_mode="HTML")
            return
        market, err = await _register_market(
            board_id=b_id,
            market_type="custom",
            creator_id=caller_id,
            stream=stream,
            custom_spec=custom_spec,
        )
    else:
        await message.reply(
            "⚠️ Неверный формат.\n"
            "Жми <code>/bet</code> для авто-рынков в 1 тап или кинь своё пари:\n"
            "<code>/bet Сгорит ли тред за час? | Да | Нет</code>",
            parse_mode="HTML",
        )
        return

    if err or market is None:
        active = await _get_active_market_for_board(b_id)
        err_kb = (
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔥 Открыть активный рынок", callback_data=f"bet:refresh:{active.market_id}")
            ]])
            if active is not None and not active.resolved
            else None
        )
        await message.reply(err or "⚠️ Не удалось создать рынок.", reply_markup=err_kb, parse_mode="HTML")
        return

    sent = await message.answer(
        _format_market_card(market),
        reply_markup=_build_market_keyboard(market),
        parse_mode="HTML",
    )
    if sent and getattr(sent, "chat", None) and getattr(sent, "message_id", None):
        async with market.lock:
            market.cards.append((sent.chat.id, sent.message_id))

    _start_market_background_tasks(message.bot, market)


def _has_real_photo_msg(message: Any) -> bool:
    raw = getattr(message, "photo", None)
    return isinstance(raw, (list, tuple)) and len(raw) > 0


async def _edit_or_send_text_message(
    message: Any,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup],
) -> Optional[Any]:
    """Edits text message in place; falls back to answer() on photo banners or TelegramBadRequest."""
    if not message:
        return None
    if _has_real_photo_msg(message) and hasattr(message, "answer"):
        try:
            return await message.answer(text, reply_markup=reply_markup, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.debug("bet: photo fallback answer failed: %s", exc)
            return None
    if hasattr(message, "edit_text"):
        try:
            edited = await message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
            return edited if getattr(edited, "message_id", None) else message
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return message
            if hasattr(message, "answer"):
                try:
                    return await message.answer(text, reply_markup=reply_markup, parse_mode="HTML")
                except (TelegramBadRequest, TelegramForbiddenError) as send_exc:
                    logger.debug("bet: answer fallback failed: %s", send_exc)
        except TelegramForbiddenError as exc:
            logger.debug("bet: edit forbidden: %s", exc)
    elif hasattr(message, "answer"):
        try:
            return await message.answer(text, reply_markup=reply_markup, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.debug("bet: direct answer failed: %s", exc)
    return None


@bet_router.callback_query(F.data == "bet:hub")
async def cb_bet_hub(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    if not callback.from_user:
        await safe_callback_answer(callback)
        return
    b_id = board_id or "b"
    db = await get_pool()
    if await _is_user_isolated_db(db, callback.from_user.id):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции тотализатор недоступен.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, callback.from_user.id, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным недоступен тотализатор.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "✅ Принято.")
        return

    active = await _get_active_market_for_board(b_id)
    text = _format_hub_text(b_id, active)
    kb = _build_hub_keyboard(active)
    if _is_non_private_chat(callback.message):
        await _send_dm_panel(callback, text, kb, cmd_hint="/bet")
        return
    await safe_callback_answer(callback)
    if callback.message:
        await _edit_or_send_text_message(callback.message, text, kb)


@bet_router.callback_query(F.data.startswith("bet:preset:"))
async def cb_bet_preset(callback: types.CallbackQuery, board_id: Optional[str] = None, stream: str = "ru") -> None:
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    preset = callback.data.split(":", 2)[2]
    if preset not in _VALID_PRESETS:
        await safe_callback_answer(callback, "⚠️ Неизвестный тип рынка.", show_alert=True)
        return

    b_id = board_id or "b"
    if _is_news_board(b_id):
        await safe_callback_answer(callback, "📰 В новостном разделе тотализатор отключён.", show_alert=True)
        return
    uid = callback.from_user.id
    db = await get_pool()
    if await _is_user_isolated_db(db, uid):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции тотализатор недоступен.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, uid, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным недоступен тотализатор.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "🎲 Рынок зарегистрирован.")
        return

    market, err = await _register_market(
        board_id=b_id,
        market_type=preset,
        creator_id=uid,
        stream=stream,
    )
    if err or market is None:
        await safe_callback_answer(callback, re.sub(r"<[^>]+>", "", err or "Ошибка запуска."), show_alert=True)
        return

    text = _format_market_card(market)
    kb = _build_market_keyboard(market)
    if _is_non_private_chat(callback.message):
        sent = await _send_dm_panel(callback, text, kb, cmd_hint="/bet")
        if sent is None:
            async with _state_lock:
                if _active_markets.get(market.market_id) is market:
                    _active_markets.pop(market.market_id, None)
                if _board_active_market.get(market.board_id) == market.market_id:
                    _board_active_market.pop(market.board_id, None)
                _user_bet_cooldowns.pop(uid, None)
            return
    else:
        await safe_callback_answer(callback, "🎲 Рынок открыт!")
        sent = await _edit_or_send_text_message(callback.message, text, kb) if callback.message else None
    if sent and getattr(sent, "chat", None) and getattr(sent, "message_id", None):
        async with market.lock:
            market.cards.append((sent.chat.id, sent.message_id))

    _start_market_background_tasks(callback.bot, market)


@bet_router.callback_query(F.data.startswith("bet:pick:"))
async def cb_bet_pick(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 5:
        await safe_callback_answer(callback, "⚠️ Неверная кнопка ставки.", show_alert=True)
        return
    _, _, market_id, side, raw_amount = parts
    if side not in ("a", "b"):
        await safe_callback_answer(callback, "⚠️ Неверная сторона ставки.", show_alert=True)
        return
    try:
        amount = int(raw_amount)
    except ValueError:
        await safe_callback_answer(callback, "⚠️ Некорректная сумма ставки.", show_alert=True)
        return
    if amount < BET_MIN_AMOUNT or amount > BET_MAX_PER_USER:
        await safe_callback_answer(
            callback,
            f"⚠️ Сумма должна быть от {BET_MIN_AMOUNT} до {BET_MAX_PER_USER} ₪.",
            show_alert=True,
        )
        return

    async with _state_lock:
        market = _active_markets.get(market_id)
    if market is None or market.resolved:
        await safe_callback_answer(callback, "⏳ Этот рынок уже завершён.", show_alert=True)
        return

    uid = callback.from_user.id
    b_id = market.board_id or board_id or "b"
    db = await get_pool()
    if await _is_user_isolated_db(db, uid):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции тотализатор недоступен.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, uid, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным недоступен тотализатор.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "✅ Ставка принята.")
        return

    # Pre-check live DB close condition to block post-outcome front-running between polls
    if market.market_type == "even_odd":
        curr_max = await _get_board_max_post_num(db, market.board_id)
        if curr_max >= market.anchor_post_num + BET_EVEN_ODD_CLOSE_OFFSET:
            async with market.lock:
                if market.phase == "betting":
                    market.phase = "locked"
            await safe_callback_answer(callback, "🔒 Приём ставок уже закрыт по счётчику постов.", show_alert=True)
            return
    elif market.market_type == "double":
        recent = await _get_posts_after_anchor(db, market.board_id, market.anchor_post_num, BET_DOUBLE_TARGET_POSTS)
        if len(recent) >= BET_DOUBLE_CLOSE_POSTS or any(_is_double(pn) for pn in recent):
            async with market.lock:
                if market.phase == "betting":
                    market.phase = "locked"
            await safe_callback_answer(callback, "🔒 Приём ставок на дубль уже закрыт.", show_alert=True)
            return

    toast_text = ""
    toast_alert = False
    should_sync = False
    card_text = ""
    kb: Optional[InlineKeyboardMarkup] = None
    cards_snapshot: List[Tuple[int, int]] = []
    now = time.time()

    async with market.lock:
        if market.resolved or market.phase != "betting" or now >= market.bet_close_at:
            toast_text = "🔒 Приём ставок закрыт."
            toast_alert = True
        else:
            locked_side = market.bet_sides.get(uid)
            curr_stake = market.bet_amounts.get(uid, 0)
            if locked_side is not None and locked_side != side:
                toast_text = "⛔ Нельзя ставить на обе стороны одного рынка!"
                toast_alert = True
            elif curr_stake + amount > BET_MAX_PER_USER:
                toast_text = f"⛔ Лимит на анона: {_fmt_shekels(BET_MAX_PER_USER)} (уже стоит {_fmt_shekels(curr_stake)})."
                toast_alert = True
            else:
                side_lbl = _side_label(market, side)
                deduct_ok = False
                new_bal = 0.0
                async with db_transaction(db):
                    deduct_ok, new_bal = await deduct_user_global_balance(db, uid, market.board_id, amount)
                    if deduct_ok:
                        await record_user_transaction(
                            db, uid, -amount, "bet_stake",
                            f"Ставка в тотализаторе #{market.market_id} ({side_lbl})",
                        )
                        market.bet_sides[uid] = side
                        market.bet_amounts[uid] = curr_stake + amount
                        try:
                            await _persist_market_escrow(db, market)
                        except Exception:
                            if curr_stake == 0:
                                market.bet_sides.pop(uid, None)
                                market.bet_amounts.pop(uid, None)
                            else:
                                market.bet_amounts[uid] = curr_stake
                            raise
                if not deduct_ok:
                    toast_text = (
                        f"❌ Недостаточно шекелей! Нужно {amount} ₪ (баланс: {int(new_bal)} ₪). "
                        f"Попробуй ставку меньше или сгоняй на /work!"
                    )
                    toast_alert = True
                else:
                    toast_text = (
                        f"💸 Ставка {_fmt_shekels(amount)} на «{side_lbl}» принята! "
                        f"(всего: {_fmt_shekels(market.bet_amounts[uid])})"
                    )
                    card_text = _format_market_card(market)
                    kb = _build_market_keyboard(market)
                    cards_snapshot = list(market.cards)
                    should_sync = True

    await safe_callback_answer(callback, toast_text, show_alert=toast_alert)
    if not should_sync:
        return
    await _sync_cards_after_action(callback, market.market_id, card_text, kb, cards_snapshot)


@bet_router.callback_query(F.data.startswith("bet:vote:"))
async def cb_bet_vote(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 4:
        await safe_callback_answer(callback, "⚠️ Неверная кнопка голосования.", show_alert=True)
        return
    _, _, market_id, side = parts
    if side not in ("a", "b"):
        await safe_callback_answer(callback, "⚠️ Неверный вариант ответа.", show_alert=True)
        return

    async with _state_lock:
        market = _active_markets.get(market_id)
    if market is None or market.resolved:
        await safe_callback_answer(callback, "⏳ Этот рынок уже завершён.", show_alert=True)
        return
    if market.market_type != "custom":
        await safe_callback_answer(callback, "⚠️ Авто-рынки рассчитываются автоматически по БД.", show_alert=True)
        return

    uid = callback.from_user.id
    b_id = market.board_id or board_id or "b"
    db = await get_pool()
    if await _is_user_isolated_db(db, uid):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции тотализатор недоступен.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, uid, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным нельзя голосовать.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "✅ Голос учтён.")
        return

    voter_posts = await _get_user_posts_count_db(db, uid)
    if voter_posts < BET_ORACLE_MIN_POSTS:
        await safe_callback_answer(
            callback,
            f"⛔ Чтобы быть оракулом, нужно минимум {BET_ORACLE_MIN_POSTS} поста на борде.",
            show_alert=True,
        )
        return

    now = time.time()
    toast_text = ""
    toast_alert = False
    should_sync = False
    card_text = ""
    kb: Optional[InlineKeyboardMarkup] = None
    cards_snapshot: List[Tuple[int, int]] = []
    async with market.lock:
        if market.resolved or now >= market.expires_at:
            toast_text = "⏳ Голосование уже закрыто."
            toast_alert = True
        elif market.phase != "voting" and now < market.bet_close_at:
            rem_s = _fmt_mmss(market.bet_close_at - now)
            toast_text = f"⏳ Голосование оракулов откроется после приёма ставок (через {rem_s})."
            toast_alert = True
        elif uid == market.creator_id:
            toast_text = "⛔ Создатель пари не может быть оракулом!"
            toast_alert = True
        elif market.bet_amounts.get(uid, 0) > 0:
            toast_text = "⛔ Участники со ставками не могут судить собственный рынок!"
            toast_alert = True
        elif uid in market.oracle_votes:
            toast_text = "⛔ Ты уже проголосовал — менять нельзя!"
            toast_alert = True
        else:
            if market.phase != "voting":
                market.phase = "voting"
            market.oracle_votes[uid] = side
            side_lbl = _side_label(market, side)
            toast_text = f"🗳️ Голос за «{side_lbl}» учтён!"
            card_text = _format_market_card(market)
            kb = _build_market_keyboard(market)
            cards_snapshot = list(market.cards)
            should_sync = True

    await safe_callback_answer(callback, toast_text, show_alert=toast_alert)
    if not should_sync:
        return
    await _sync_cards_after_action(callback, market.market_id, card_text, kb, cards_snapshot)


@bet_router.callback_query(F.data.startswith("bet:refresh:"))
async def cb_bet_refresh(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        await safe_callback_answer(callback, "⚠️ Неверная кнопка.", show_alert=True)
        return
    market_id = parts[2]

    async with _state_lock:
        market = _active_markets.get(market_id)
    if market is None or market.resolved:
        b_id_fallback = board_id or "b"
        active_now = await _get_active_market_for_board(b_id_fallback)
        if not _is_non_private_chat(callback.message) and callback.message:
            await safe_callback_answer(callback, "⏳ Тот рынок уже закрыт — открыл свежее меню!", show_alert=False)
            await _edit_or_send_text_message(
                callback.message,
                _format_hub_text(b_id_fallback, active_now),
                _build_hub_keyboard(active_now),
            )
            return
        await safe_callback_answer(callback, "⏳ Этот рынок уже завершён. Жми /bet, чтобы открыть новый!", show_alert=True)
        return

    b_id = market.board_id or board_id or "b"
    db = await get_pool()
    if await _is_user_isolated_db(db, callback.from_user.id):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции тотализатор недоступен.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, callback.from_user.id, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным недоступен тотализатор.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "🔄 Актуально.")
        return

    creator_iso = await _is_user_isolated_db(db, market.creator_id) if market.creator_id > 0 else False
    async with market.lock:
        if market.creator_id > 0:
            market.creator_label = _format_public_label(market.creator_id, is_isolated=creator_iso)
        card_text = _format_market_card(market)
        kb = _build_market_keyboard(market)
        if callback.message and getattr(callback.message, "chat", None) and getattr(callback.message, "message_id", None):
            pair = (callback.message.chat.id, callback.message.message_id)
            if pair not in market.cards:
                market.cards.append(pair)

    await safe_callback_answer(callback, "🔄 Обновлено.")
    if callback.message:
        await _edit_or_send_text_message(callback.message, card_text, kb)


async def _sync_cards_after_action(
    callback: types.CallbackQuery,
    market_id: str,
    card_text: str,
    kb: Optional[InlineKeyboardMarkup],
    cards_snapshot: List[Tuple[int, int]],
) -> None:
    origin_pair: Optional[Tuple[int, int]] = None
    if callback.message and getattr(callback.message, "chat", None) and getattr(callback.message, "message_id", None):
        origin_pair = (callback.message.chat.id, callback.message.message_id)
        try:
            await callback.message.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.debug("bet: origin card edit skipped: %s", exc)
        except Exception as exc:
            logger.debug("bet: origin card edit failed: %s", exc)

    if callback.bot and cards_snapshot:
        spawn_task(
            _edit_market_cards(callback.bot, cards_snapshot, card_text, kb, skip_pair=origin_pair),
            name=f"bet_sync_{market_id}",
        )
