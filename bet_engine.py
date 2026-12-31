# -*- coding: utf-8 -*-
"""
bet_engine.py — «Анонимный тотализатор треда» (/bet, /ставка, /тотализатор, /пари).

Provides scam-proof, 100% anonymous pari-mutuel board markets:
1. Auto-settled live presets (polled cleanly from DB `Posts` with zero message_router hooks):
   - even_odd: will board post #anchor+15 be even or odd?
   - double:   will a double (00..99) appear in the next 7 posts after #anchor?
   - ai_roast: will an AI persona post on the board within 10 minutes (after betting closes)?
2. Custom community markets (`/bet Вопрос | Вариант А | Вариант Б`):
   - 300s betting window followed by 120s anonymous oracle voting (min 3 unique voters).
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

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

BET_QUESTION_MIN_LEN: int = 6
BET_QUESTION_MAX_LEN: int = 140
BET_OPTION_MIN_LEN: int = 1
BET_OPTION_MAX_LEN: int = 32

BET_MAX_PUSH_RECIPIENTS: int = 50
BET_PUSH_DELAY_SEC: float = 0.05
BET_ACTIVE_WINDOW_SEC: float = 86400.0

_VALID_PRESETS: Tuple[str, ...] = ("even_odd", "double", "ai_roast")
_SPACE_RE = re.compile(r"\s+")

_PRESET_TITLES: Dict[str, str] = {
    "even_odd": "🎲 Чёт/Нечёт #",
    "double": "🎰 Дубль в 7 постах",
    "ai_roast": "🤖 Влёт ИИ за 10 мин",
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
_state_lock = LazyLock()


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


def _format_hub_text(board_id: str, active: Optional[BetMarket]) -> str:
    safe_board = html.escape(board_id)
    lines = [
        f"🎲 <b>АНОНИМНЫЙ ТОТАЛИЗАТОР /{safe_board}/</b>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if active is not None and not active.resolved:
        phase_map = {
            "betting": f"приём ставок ({_fmt_mmss(active.bet_close_at - time.time())})",
            "locked": "ставки закрыты, ждём исход",
            "voting": f"голосование оракулов ({_fmt_mmss(active.expires_at - time.time())})",
        }
        lines.append(
            f"🔥 <b>Активный рынок:</b> {html.escape(active.question)}\n"
            f"💰 Банк: <b>{_fmt_shekels(active.total_pot)}</b> · {phase_map.get(active.phase, active.phase)}"
        )
    else:
        lines.append("Сейчас активного рынка нет — запусти авто-пари в 1 клик или создай своё!")

    lines.extend([
        "",
        "⚡ <b>Быстрые авто-рынки (расчёт по постам БД):</b>",
        "• <code>Чёт/Нечёт</code> — чётность поста #anchor+15",
        "• <code>Дубль</code> — совпадение последних 2 цифр (00..99) в 7 постах",
        "• <code>Влёт ИИ</code> — пост Киберчеда/Кибервайфу/Шизика за 10 мин",
        "",
        "✍️ <b>Своё пари (расчёт оракулами):</b>",
        "<code>/bet Вопрос | Вариант А | Вариант Б</code>",
        f"<i>Ставки: {_fmt_shekels(BET_MIN_AMOUNT)}–{_fmt_shekels(BET_MAX_PER_USER)} · "
        f"1 сторона на анона · комиссия {int(BET_BURN_RATE * 100)}% в Фонд Абу.</i>",
    ])
    return "\n".join(lines)


def _build_hub_keyboard(active: Optional[BetMarket]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    if active is not None and not active.resolved:
        rows.append([
            InlineKeyboardButton(text="🔄 Открыть активный рынок", callback_data=f"bet:refresh:{active.market_id}"),
        ])
    else:
        rows.append([
            InlineKeyboardButton(text="🎲 Чёт / Нечёт (+15)", callback_data="bet:preset:even_odd"),
            InlineKeyboardButton(text="🎰 Дубль (7 постов)", callback_data="bet:preset:double"),
        ])
        rows.append([
            InlineKeyboardButton(text="🤖 Влёт ИИ (10 мин)", callback_data="bet:preset:ai_roast"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_market_keyboard(market: BetMarket) -> Optional[InlineKeyboardMarkup]:
    mid = market.market_id
    if market.resolved:
        return None
    if market.phase == "betting":
        label_a = f"🅰️ {market.option_a} " if len(market.option_a) <= 5 else "🅰️ "
        label_b = f"🅱️ {market.option_b} " if len(market.option_b) <= 5 else "🅱️ "
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"{label_a}{amt} ₪",
                    callback_data=f"bet:pick:{mid}:a:{amt}",
                )
                for amt in BET_QUICK_AMOUNTS
            ],
            [
                InlineKeyboardButton(
                    text=f"{label_b}{amt} ₪",
                    callback_data=f"bet:pick:{mid}:b:{amt}",
                )
                for amt in BET_QUICK_AMOUNTS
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
                    text=f"🅰️ {market.option_a[:22]} ({market.votes_a})",
                    callback_data=f"bet:vote:{mid}:a",
                ),
                InlineKeyboardButton(
                    text=f"🅱️ {market.option_b[:22]} ({market.votes_b})",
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
        title = f"{title_prefix}{market.target_post_num}"
    else:
        title = title_prefix

    if market.phase == "betting":
        status_line = f"⏳ <b>Приём ставок:</b> {_fmt_mmss(market.bet_close_at - now)}"
        if market.market_type == "even_odd":
            close_post = market.anchor_post_num + BET_EVEN_ODD_CLOSE_OFFSET
            status_line += f" (или до поста <code>#{close_post}</code>)"
        elif market.market_type == "double":
            status_line += f" (или {BET_DOUBLE_CLOSE_POSTS} поста)"
    elif market.phase == "voting":
        status_line = (
            f"🗳️ <b>Голосование оракулов:</b> {_fmt_mmss(market.expires_at - now)} · "
            f"кворум {BET_ORACLE_MIN_VOTES}+ (🅰️ {market.votes_a} | 🅱️ {market.votes_b})"
        )
    elif market.phase == "locked":
        status_line = f"🔒 <b>Ставки закрыты!</b> Ждём исход (таймаут {_fmt_mmss(market.expires_at - now)})"
    else:
        status_line = "🏁 <b>Рынок завершён</b>"

    return (
        f"{title} · <b>/{safe_board}/</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"❓ <b>{safe_q}</b>\n\n"
        f"🅰️ <b>{safe_a}:</b> {_fmt_shekels(market.pot_a)} ({market.bettors_a} анон.)\n"
        f"🅱️ <b>{safe_b}:</b> {_fmt_shekels(market.pot_b)} ({market.bettors_b} анон.)\n"
        f"💰 <b>Общий банк:</b> {_fmt_shekels(market.total_pot)}\n\n"
        f"{status_line}\n"
        f"<i>Создал: Анон · макс. {_fmt_shekels(BET_MAX_PER_USER)} на одну сторону · "
        f"комиссия {int(BET_BURN_RATE * 100)}% в Фонд Абу.</i>"
    )


def _format_closed_card_summary(market: BetMarket, summary: Dict[str, Any]) -> str:
    safe_q = html.escape(market.question)
    winner_side = summary.get("winner_side")
    if winner_side in ("a", "b"):
        outcome_label = f"Победа: {html.escape(_side_label(market, winner_side))}"
    else:
        reason = _REFUND_REASON_LABELS.get(summary.get("refund_reason", ""), "отмена")
        outcome_label = f"Возврат 100% ({html.escape(reason)})"
    return (
        f"🏁 <b>ТОТАЛИЗАТОР ЗАКРЫТ</b>\n"
        f"{safe_q}\n"
        f"Итог: <b>{outcome_label}</b> · Банк: {_fmt_shekels(summary['total_pot'])}"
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

    if winner_side in ("a", "b"):
        win_lbl = html.escape(_side_label(market, winner_side))
        header = f"🏆 <b>ТОТАЛИЗАТОР /{safe_board}/: ПОБЕДА «{win_lbl}»!</b>"
    else:
        header = f"↩️ <b>ТОТАЛИЗАТОР /{safe_board}/: ВОЗВРАТ СТАВОК</b>"

    if total_pot <= 0:
        money_line = "💰 <b>Банк:</b> 0 ₪ (ставок не было)."
    elif payouts_count > 0:
        distributable = total_pot - abu_burn
        money_line = (
            f"💰 <b>Банк:</b> {_fmt_shekels(total_pot)} → "
            f"выплачено <b>{_fmt_shekels(distributable)}</b> ({payouts_count} анон.) · "
            f"🔥 <b>{_fmt_shekels(abu_burn)}</b> в Фонд Абу."
        )
    else:
        reason = _REFUND_REASON_LABELS.get(summary.get("refund_reason", ""), "отмена розыгрыша")
        money_line = (
            f"↩️ <b>Возврат 100%:</b> {_fmt_shekels(total_pot)} возвращены "
            f"({refunds_count} анон., {html.escape(reason)})."
        )

    parts = [
        header,
        "━━━━━━━━━━━━━━━━━━",
        f"❓ <b>{safe_q}</b>",
    ]
    if note:
        parts.append(f"📌 {note}")
    parts.append(
        f"🅰️ {html.escape(market.option_a)}: {_fmt_shekels(market.pot_a)} ({market.bettors_a}) | "
        f"🅱️ {html.escape(market.option_b)}: {_fmt_shekels(market.pot_b)} ({market.bettors_b})"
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


async def _check_mute_state(db: Any, user_id: int, board_id: str) -> Tuple[bool, bool]:
    """Returns (is_public_muted, is_shadow_muted) without leaking shadow mutes."""
    from votemute_engine import _check_public_and_shadow_mute

    return await _check_public_and_shadow_mute(db, user_id, board_id)


async def _get_board_max_post_num(db: Any, board_id: str) -> int:
    async with db.execute(
        "SELECT COALESCE(MAX(post_num), 0) FROM Posts WHERE board_id = ?",
        (board_id,),
    ) as cur:
        row = await cur.fetchone()
        return int(row[0] or 0) if row else 0


async def _find_first_post_at_or_after(db: Any, board_id: str, target_post_num: int) -> Optional[int]:
    async with db.execute(
        "SELECT post_num FROM Posts WHERE board_id = ? AND post_num >= ? ORDER BY post_num ASC LIMIT 1",
        (board_id, int(target_post_num)),
    ) as cur:
        row = await cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None


async def _get_posts_after_anchor(db: Any, board_id: str, anchor_post_num: int, limit: int) -> List[int]:
    async with db.execute(
        "SELECT post_num FROM Posts WHERE board_id = ? AND post_num > ? ORDER BY post_num ASC LIMIT ?",
        (board_id, int(anchor_post_num), int(limit)),
    ) as cur:
        rows = await cur.fetchall()
        return [int(r[0]) for r in rows if r and r[0] is not None]


async def _find_ai_post_in_window(
    db: Any,
    board_id: str,
    min_ts: float,
    max_ts: float,
) -> Optional[int]:
    async with db.execute(
        "SELECT post_num, author_id, content FROM Posts "
        "WHERE board_id = ? AND timestamp > ? AND timestamp <= ? ORDER BY post_num ASC",
        (board_id, float(min_ts), float(max_ts)),
    ) as cur:
        rows = await cur.fetchall()
    for row in rows:
        post_num, author_id, raw_content = row[0], row[1], row[2]
        if is_ai_authored_post({"author_id": author_id, "content": raw_content}):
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
    """Delivers lightweight interactive market cards to up to 50 recent 24h active users."""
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
                "SELECT DISTINCT author_id FROM Posts WHERE board_id = ? AND timestamp >= ? AND author_id > 0",
                (market.board_id, cutoff_ts),
            ) as cur:
                for row in await cur.fetchall():
                    if row and row[0] is not None:
                        recent_uids.append(int(row[0]))
        except Exception as exc:
            logger.debug("bet: 24h active author query failed: %s", exc)

        active_users = list(b_data.get("users", {}).get("active", []))
        merged = recent_uids + [u for u in active_users if isinstance(u, int) and u > 0]
        raw_recipients = [
            uid for uid in merged
            if uid > 0 and uid not in exclude_ids and not is_mimicry_uid(uid)
        ]
        if not raw_recipients:
            return

        recipients = await event_push_engine._prioritize_active_recipients(raw_recipients, market.board_id, db=db)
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
            except Exception:
                market.resolution_note = prev_note
                raise

        market.resolved = True
        market.phase = "resolved"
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
        await _post_result_to_board(bot, market, summary)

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

        found_post = await _find_first_post_at_or_after(db, market.board_id, market.target_post_num)
        if found_post is not None:
            winner = "a" if (found_post % 2 == 0) else "b"
            parity_lbl = "чётный" if winner == "a" else "нечётный"
            return await resolve_bet_market(
                market_id,
                winner_side=winner,
                bots=bots,
                resolution_note=f"Выпал пост #{found_post} ({parity_lbl})",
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
) -> Tuple[Optional[BetMarket], Optional[str]]:
    """Checks active board lock & 5-min user cooldown, then registers a new market."""
    db = await get_pool()
    anchor_post_num = 0
    if market_type in ("even_odd", "double"):
        anchor_post_num = await _get_board_max_post_num(db, board_id)

    now = time.time()
    async with _state_lock:
        existing_mid = _board_active_market.get(board_id)
        existing = _active_markets.get(existing_mid) if existing_mid else None
        if existing is not None and not existing.resolved:
            return None, (
                f"🎲 На /{html.escape(board_id)}/ уже идёт тотализатор: "
                f"«{html.escape(existing.question)}». Дождись расчёта!"
            )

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
            question = f"Пост #{target_post_num} будет чётным или нечётным?"
            option_a, option_b = "Чёт", "Нечёт"
            bet_close_at = now + BET_EVEN_ODD_BET_WINDOW_SEC
            expires_at = now + BET_EVEN_ODD_MAX_SEC
        elif market_type == "double":
            question = f"Выпадет ли дубль (00..99) в следующих {BET_DOUBLE_TARGET_POSTS} постах после #{anchor_post_num}?"
            option_a, option_b = "Да", "Нет"
            bet_close_at = now + BET_DOUBLE_BET_WINDOW_SEC
            expires_at = now + BET_DOUBLE_MAX_SEC
        elif market_type == "ai_roast":
            question = "Влетит ли ИИ-персона (Киберчед/Кибервайфу/Шизик) на доске за 10 минут?"
            option_a, option_b = "Да", "Нет"
            bet_close_at = now + BET_AI_ROAST_BET_WINDOW_SEC
            expires_at = now + BET_AI_ROAST_MAX_SEC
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
        )
        _active_markets[market_id] = market
        _board_active_market[board_id] = market_id
        _user_bet_cooldowns[creator_id] = now

    return market, None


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
            "Используй <code>/bet</code> для меню авто-пари или "
            "<code>/bet Вопрос | Вариант А | Вариант Б</code>.",
            parse_mode="HTML",
        )
        return

    if err or market is None:
        await message.reply(err or "⚠️ Не удалось создать рынок.", parse_mode="HTML")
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
    await safe_callback_answer(callback)
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError):
            await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")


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

    await safe_callback_answer(callback, "🎲 Рынок открыт!")
    text = _format_market_card(market)
    kb = _build_market_keyboard(market)
    sent = None
    if callback.message:
        try:
            sent = await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            if not getattr(sent, "message_id", None):
                sent = callback.message
        except (TelegramBadRequest, TelegramForbiddenError):
            sent = await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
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
    card_text = ""
    kb: Optional[InlineKeyboardMarkup] = None
    cards_snapshot: List[Tuple[int, int]] = []
    now = time.time()

    async with market.lock:
        if market.resolved or market.phase != "betting" or now >= market.bet_close_at:
            await safe_callback_answer(callback, "🔒 Приём ставок закрыт.", show_alert=True)
            return

        locked_side = market.bet_sides.get(uid)
        if locked_side is not None and locked_side != side:
            await safe_callback_answer(callback, "⛔ Нельзя ставить на обе стороны одного рынка!", show_alert=True)
            return

        curr_stake = market.bet_amounts.get(uid, 0)
        if curr_stake + amount > BET_MAX_PER_USER:
            await safe_callback_answer(
                callback,
                f"⛔ Лимит на анона: {_fmt_shekels(BET_MAX_PER_USER)} (уже стоит {_fmt_shekels(curr_stake)}).",
                show_alert=True,
            )
            return

        side_lbl = _side_label(market, side)
        async with db_transaction(db):
            ok, new_bal = await deduct_user_global_balance(db, uid, market.board_id, amount)
            if not ok:
                await safe_callback_answer(
                    callback,
                    f"❌ Недостаточно шекелей! Нужно {amount} ₪ (баланс: {int(new_bal)} ₪).",
                    show_alert=True,
                )
                return
            await record_user_transaction(
                db, uid, -amount, "bet_stake",
                f"Ставка в тотализаторе #{market.market_id} ({side_lbl})",
            )

        market.bet_sides[uid] = side
        market.bet_amounts[uid] = curr_stake + amount
        toast_text = (
            f"💸 Ставка {_fmt_shekels(amount)} на «{side_lbl}» принята! "
            f"(всего: {_fmt_shekels(market.bet_amounts[uid])})"
        )
        card_text = _format_market_card(market)
        kb = _build_market_keyboard(market)
        cards_snapshot = list(market.cards)

    await safe_callback_answer(callback, toast_text)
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

    now = time.time()
    async with market.lock:
        if market.resolved or now >= market.expires_at:
            await safe_callback_answer(callback, "⏳ Голосование уже закрыто.", show_alert=True)
            return
        if market.phase != "voting":
            if now >= market.bet_close_at:
                market.phase = "voting"
            else:
                await safe_callback_answer(callback, "⏳ Голосование оракулов ещё не началось.", show_alert=True)
                return
        if uid in market.oracle_votes:
            await safe_callback_answer(callback, "⛔ Ты уже проголосовал — менять нельзя!", show_alert=True)
            return

        market.oracle_votes[uid] = side
        side_lbl = _side_label(market, side)
        toast_text = f"🗳️ Голос за «{side_lbl}» учтён!"
        card_text = _format_market_card(market)
        kb = _build_market_keyboard(market)
        cards_snapshot = list(market.cards)

    await safe_callback_answer(callback, toast_text)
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
        await safe_callback_answer(callback, "⏳ Этот рынок уже завершён.", show_alert=True)
        return

    b_id = market.board_id or board_id or "b"
    db = await get_pool()
    is_public_muted, is_shadow_muted = await _check_mute_state(db, callback.from_user.id, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным недоступен тотализатор.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "🔄 Актуально.")
        return

    async with market.lock:
        card_text = _format_market_card(market)
        kb = _build_market_keyboard(market)
        if callback.message and getattr(callback.message, "chat", None) and getattr(callback.message, "message_id", None):
            pair = (callback.message.chat.id, callback.message.message_id)
            if pair not in market.cards:
                market.cards.append(pair)

    await safe_callback_answer(callback, "🔄 Обновлено.")
    if callback.message:
        try:
            await callback.message.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.debug("bet: refresh edit skipped: %s", exc)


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
