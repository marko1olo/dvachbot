# -*- coding: utf-8 -*-
"""
court_engine.py — «Народный суд /b/» (/court, /суд, /трибунал).

Anonymous 5-minute board trial with free voting, fixed pari-mutuel side-bets,
15% burn to Abu Yacht Fund, 10-minute mute (deflected by Cyberchad Amulet),
and an interrogator voice verdict (Orus / offline ruslan.onnx).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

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
    get_post_by_num,
    get_post_info_by_copy,
    record_user_transaction,
)
from common.db_pool import LazyLock, db_transaction, get_pool
from common.task_manager import spawn_task

logger = logging.getLogger("court_engine")

court_router = Router(name="court_router")

# Canonical court parameters
COURT_DURATION_SEC: float = 300.0
COURT_MUTE_DURATION_SEC: int = 600
COURT_BET_AMOUNT: int = 250
COURT_MAX_BETS_PER_USER: int = 4
COURT_INITIATOR_MAX_BETS: int = 1
COURT_INITIATOR_MIN_POSTS: int = 3
COURT_BURN_RATE: float = 0.15
COURT_MIN_VOTES: int = 3
COURT_USER_COOLDOWN_SEC: float = 600.0
COURT_DEFENDANT_COOLDOWN_SEC: float = 3600.0
COURT_MAX_POST_AGE_SEC: float = 86400.0
COURT_MAX_PUSH_RECIPIENTS: int = 30
COURT_RECENT_WINDOW_SEC: float = 1800.0
COURT_PUSH_DELAY_SEC: float = 0.05
COURT_EXCERPT_MAX_CHARS: int = 220

COURT_FALLBACK_VERDICTS_GUILTY: Tuple[str, ...] = (
    "Приговор оглашён. Подсудимый признан виновным большинством голосов. Десять минут тишины, руки от клавиатуры.",
    "Следствие закончено. Палата вынесла обвинительный вердикт. Нарушитель отправлен в изолятор на десять минут.",
    "Народный суд закрыт. Признан виновным без права на сопли. Десять минут молчанки, следующий по списку.",
)
COURT_FALLBACK_VERDICTS_INNOCENT: Tuple[str, ...] = (
    "Обвинение рассыпалось. Анон признан базовым и оправдан. Доносчику рекомендую пересмотреть свою жизнь.",
    "Вердикт — невиновен. Претензии не подтвердились, палата отпускает подсудимого на свободу. Свободен.",
    "Суд решил: база. Обвинения сняты, ставки разыграны. Расходимся и не тратим время трибунала впустую.",
)
COURT_FALLBACK_VERDICTS_AMULET: Tuple[str, ...] = (
    "Виновен по всем пунктам, но сработал Оберег от Киберчеда. Дубинка отскочила, мут отменён. Повезло в этот раз.",
    "Присяжные кричали виновен, но оберег отразил удар. Срока не будет, хотя осадочек остался.",
)
COURT_FALLBACK_VERDICTS_MISTRIAL: Tuple[str, ...] = (
    "Заседание сорвано. Ни кворума, ни твёрдого решения. Все ставки возвращены до копейки. Свободны.",
    "Дело закрыто за недостатком голосов или ничьёй. Касса возвращает шекели полностью. Позорище.",
)

_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class CourtTrial:
    trial_id: str
    board_id: str
    post_num: int
    defendant_id: int
    initiator_id: int
    excerpt: str
    created_at: float
    expires_at: float
    stream: str = "ru"
    defendant_label: str = "Анон"
    votes: Dict[int, str] = field(default_factory=dict)
    bet_sides: Dict[int, str] = field(default_factory=dict)
    bet_counts: Dict[int, int] = field(default_factory=dict)
    cards: List[Tuple[int, int]] = field(default_factory=list)
    timer_task: Optional[asyncio.Task[Any]] = None
    resolved: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _prev_user_cd: Optional[float] = None
    _prev_def_cd: Optional[float] = None

    def effective_sides(self) -> Dict[int, str]:
        """Each unique voter or bettor counts once toward side tally and quorum."""
        sides = dict(self.bet_sides)
        sides.update(self.votes)
        return sides

    @property
    def guilty_votes(self) -> int:
        return sum(1 for side in self.effective_sides().values() if side == "guilty")

    @property
    def innocent_votes(self) -> int:
        return sum(1 for side in self.effective_sides().values() if side == "innocent")

    @property
    def total_votes(self) -> int:
        return len(self.effective_sides())

    @property
    def guilty_pot(self) -> int:
        return sum(
            count * COURT_BET_AMOUNT
            for uid, count in self.bet_counts.items()
            if self.bet_sides.get(uid) == "guilty"
        )

    @property
    def innocent_pot(self) -> int:
        return sum(
            count * COURT_BET_AMOUNT
            for uid, count in self.bet_counts.items()
            if self.bet_sides.get(uid) == "innocent"
        )

    @property
    def total_pot(self) -> int:
        return self.guilty_pot + self.innocent_pot


_active_trials: Dict[str, CourtTrial] = {}
_board_active_trial: Dict[str, str] = {}
_user_court_cooldowns: Dict[int, float] = {}
_defendant_court_cooldowns: Dict[int, float] = {}
_state_lock = LazyLock()


def _extract_post_timestamp(post_data: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(post_data, dict):
        return None
    raw_ts = post_data.get("timestamp")
    if raw_ts is None:
        return None
    if isinstance(raw_ts, datetime):
        return raw_ts.timestamp()
    try:
        val = float(raw_ts)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _format_public_label(user_id: Optional[int], is_isolated: bool = False) -> str:
    """Returns deterministic Anon [Tag] for non-isolated users, bare 'Анон' otherwise."""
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


async def _persist_trial_escrow(db: Any, trial: CourtTrial) -> None:
    """Persists active trial bets so crashed trials can be refunded on startup."""
    bets = {
        str(uid): int(count * COURT_BET_AMOUNT)
        for uid, count in trial.bet_counts.items()
        if count > 0
    }
    if not bets:
        return
    now = time.time()
    payload = json.dumps({
        "trial_id": trial.trial_id,
        "board_id": trial.board_id,
        "post_num": trial.post_num,
        "bets": bets,
    }, ensure_ascii=False)
    await ensure_escrow_tables(db)
    await db.execute(
        """
        INSERT INTO ChaosEscrowState (engine, item_id, board_id, payload_json, created_at, updated_at)
        VALUES ('court', ?, ?, ?, ?, ?)
        ON CONFLICT(engine, item_id) DO UPDATE SET
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """,
        (trial.trial_id, trial.board_id, payload, trial.created_at, now),
    )


async def _delete_trial_escrow(db: Any, trial_id: str) -> None:
    try:
        await ensure_escrow_tables(db)
        await db.execute(
            "DELETE FROM ChaosEscrowState WHERE engine = 'court' AND item_id = ?",
            (trial_id,),
        )
    except Exception as exc:
        logger.debug("court: escrow delete skipped for %s: %s", trial_id, exc)


async def reconcile_stale_escrows(db: Any = None) -> int:
    """
    Refunds any orphaned active court bets persisted in ChaosEscrowState after a crash/restart.
    Skips trials currently active in RAM. Safe to call repeatedly (idempotent delete inside tx).
    """
    conn = db or await get_pool()
    async with db_transaction(conn):
        await ensure_escrow_tables(conn)
        async with conn.execute(
            "SELECT item_id, board_id, payload_json FROM ChaosEscrowState WHERE engine = 'court'"
        ) as cur:
            rows = await cur.fetchall()
    if not rows:
        return 0

    async with _state_lock:
        live_ids = set(_active_trials.keys())

    refunded_entries = 0
    for item_id, board_id, raw_json in rows:
        if item_id in live_ids:
            continue
        try:
            payload = json.loads(raw_json) if raw_json else {}
        except (TypeError, ValueError):
            payload = {}
        bets = payload.get("bets") if isinstance(payload, dict) else {}
        if not isinstance(bets, dict):
            bets = {}
        eff_board = str(payload.get("board_id") or board_id or "b")
        async with db_transaction(conn):
            cur_del = await conn.execute(
                "DELETE FROM ChaosEscrowState WHERE engine = 'court' AND item_id = ?",
                (item_id,),
            )
            if not getattr(cur_del, "rowcount", 0):
                continue
            for uid_str, amt_raw in bets.items():
                try:
                    uid = int(uid_str)
                    amt = int(amt_raw)
                except (TypeError, ValueError):
                    continue
                if uid > 0 and amt > 0:
                    await add_user_global_balance(conn, uid, eff_board, amt)
                    await record_user_transaction(
                        conn, uid, amt, "court_refund",
                        f"Автовозврат ставки суда #{item_id} после перезапуска",
                    )
                    refunded_entries += 1
    return refunded_entries


def _fmt_shekels(amount: int) -> str:
    return f"{int(amount):,}".replace(",", " ") + " ₪"


def _strip_excerpt(raw: Any) -> str:
    text = ""
    if isinstance(raw, dict):
        text = str(raw.get("text") or raw.get("caption") or "")
    elif isinstance(raw, str):
        text = raw
    text = _TAG_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > COURT_EXCERPT_MAX_CHARS:
        text = text[: COURT_EXCERPT_MAX_CHARS - 1].rstrip() + "…"
    return text or "(пост без текста)"


def _build_trial_keyboard(trial: CourtTrial) -> InlineKeyboardMarkup:
    tid = trial.trial_id
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"🔨 Виновен ({trial.guilty_votes})",
                callback_data=f"court:vote:{tid}:guilty",
            ),
            InlineKeyboardButton(
                text=f"👑 База ({trial.innocent_votes})",
                callback_data=f"court:vote:{tid}:innocent",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"💸 {COURT_BET_AMOUNT} ₪: Виновен",
                callback_data=f"court:bet:{tid}:guilty",
            ),
            InlineKeyboardButton(
                text=f"💸 {COURT_BET_AMOUNT} ₪: База",
                callback_data=f"court:bet:{tid}:innocent",
            ),
        ],
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data=f"court:refresh:{tid}"),
        ],
    ])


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
    cmd_hint: str = "/court",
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


def _format_trial_card(trial: CourtTrial) -> str:
    rem_sec = max(0, int(trial.expires_at - time.time()))
    rem_min, rem_s = divmod(rem_sec, 60)
    safe_excerpt = html.escape(trial.excerpt)
    max_stake = COURT_BET_AMOUNT * COURT_MAX_BETS_PER_USER
    def_label = html.escape(trial.defendant_label or "Анон")
    missing_votes = max(0, COURT_MIN_VOTES - trial.total_votes)
    quorum_note = (
        f"ещё {missing_votes} гол." if missing_votes > 0 else "кворум собран ✅"
    )
    return (
        f"<b>НАРОДНЫЙ СУД /{html.escape(trial.board_id)}/</b>\n"
        f"Подсудимый: <b>{def_label}</b> (пост <code>#{trial.post_num}</code>)\n"
        f"Материалы: «{safe_excerpt}»\n\n"
        f"Голоса ({quorum_note}): Виновен <b>{trial.guilty_votes}</b> | База <b>{trial.innocent_votes}</b>\n"
        f"Банк <b>{_fmt_shekels(trial.total_pot)}</b>: 🔨 {_fmt_shekels(trial.guilty_pot)} | 👑 {_fmt_shekels(trial.innocent_pot)}\n\n"
        f"До вердикта: <b>{rem_min:02d}:{rem_s:02d}</b>\n"
        f"<i>Голос бесплатный! Ставка {COURT_BET_AMOUNT} ₪ (до {COURT_MAX_BETS_PER_USER} шт. / "
        f"{_fmt_shekels(max_stake)}, инициатор — {COURT_INITIATOR_MAX_BETS} шт.). "
        f"Комиссия: {int(COURT_BURN_RATE * 100)}% в Фонд Абу. Виновен → мут на 10 мин.</i>"
    )


def _format_closed_card_summary(trial: CourtTrial, summary: Dict[str, Any]) -> str:
    outcome = summary.get("outcome", "mistrial_quorum")
    if outcome == "guilty":
        if summary.get("isolated_skipped"):
            verdict_label = "🔨 ВИНОВЕН (самоизоляция, без мута)"
        elif summary.get("amulet_deflected"):
            verdict_label = "🔨 ВИНОВЕН (оберег отразил мут)"
        else:
            verdict_label = "🔨 ВИНОВЕН (мут 10 мин)"
    elif outcome == "innocent":
        verdict_label = "👑 БАЗА (оправдан)"
    elif outcome == "mistrial_tie":
        verdict_label = "⚖️ НИЧЬЯ (возврат 100%)"
    elif outcome == "shutdown":
        verdict_label = "🛑 СУД ПРЕРВАН (возврат 100%)"
    else:
        verdict_label = "⚖️ НЕТ КВОРУМА (возврат 100%)"
    return (
        f"⚖️ <b>НАРОДНЫЙ СУД #{trial.post_num} ЗАКРЫТ</b>\n"
        f"Итог: <b>{verdict_label}</b> · "
        f"🔨 {trial.guilty_votes} / 👑 {trial.innocent_votes} · "
        f"Банк: {_fmt_shekels(trial.total_pot)}"
    )


def _format_result_card(trial: CourtTrial, summary: Dict[str, Any]) -> str:
    outcome = summary["outcome"]
    g_votes = summary["guilty_votes"]
    i_votes = summary["innocent_votes"]
    total_pot = summary["total_pot"]
    burn_total = summary["abu_burn"]
    refund_reason = summary.get("refund_reason", "")
    payouts_count = len(summary.get("payouts", {}))
    refunds_count = len(summary.get("refunds", {}))

    def_label = html.escape(trial.defendant_label or "Анон")
    if outcome == "guilty":
        header = "🔨 <b>ПРИГОВОР НАРОДНОГО СУДА: ВИНОВЕН!</b>"
        if summary.get("isolated_skipped"):
            penalty_line = "🧘 <b>Наказание:</b> подсудимый ушёл в самоизоляцию — мут не наложен."
        elif summary.get("amulet_deflected"):
            penalty_line = "🧿 <b>Наказание:</b> Оберег от Киберчеда отклонил дубинку — мут отменён!"
        else:
            penalty_line = f"🔇 <b>Наказание:</b> {def_label} (пост <code>#{trial.post_num}</code>) получил мут на <b>10 минут</b>."
    elif outcome == "innocent":
        header = "👑 <b>ПРИГОВОР НАРОДНОГО СУДА: БАЗА (ОПРАВДАН)!</b>"
        penalty_line = f"🕊️ {def_label} (пост <code>#{trial.post_num}</code>) полностью оправдан."
    elif outcome == "mistrial_tie":
        header = "⚖️ <b>НАРОДНЫЙ СУД: НИЧЬЯ!</b>"
        penalty_line = "Мнения палаты разделились поровну — приговора нет."
    else:
        missing = max(1, COURT_MIN_VOTES - (g_votes + i_votes))
        header = "⚖️ <b>НАРОДНЫЙ СУД: НЕТ КВОРУМА!</b>"
        penalty_line = (
            f"Не хватило <b>{missing}</b> гол. до кворума ({COURT_MIN_VOTES}) — дело закрыто, ставки возвращены на 100%."
        )

    if total_pot <= 0:
        money_line = "💰 <b>Банк:</b> 0 ₪ (ставок не было)."
    elif payouts_count > 0:
        distributable = total_pot - burn_total
        money_line = (
            f"💰 <b>Банк:</b> {_fmt_shekels(total_pot)} → "
            f"выплачено <b>{_fmt_shekels(distributable)}</b> ({payouts_count} поб.) · "
            f"🔥 <b>{_fmt_shekels(burn_total)}</b> в Фонд Абу."
        )
    else:
        reason_label = {
            "no_quorum": "нет кворума",
            "tie": "ничья",
            "no_winners": "никто не поставил на победившую сторону",
            "no_losers": "ставки были только на одну сторону",
        }.get(refund_reason, "отмена розыгрыша")
        money_line = (
            f"↩️ <b>Возврат 100%:</b> {_fmt_shekels(total_pot)} возвращены "
            f"({refunds_count} чел., {reason_label})."
        )

    return (
        f"{header}\n"
        f"Подсудимый: <b>{def_label}</b> (пост <code>#{trial.post_num}</code>)\n"
        f"Итоги: Виновен <b>{g_votes}</b> | База <b>{i_votes}</b>\n"
        f"{penalty_line}\n"
        f"{money_line}"
    )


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
        logger.debug("court: failed to read is_isolated for %s: %s", user_id, exc)
        return False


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
        logger.debug("court: batch is_isolated lookup failed: %s", exc)
    return isolated


async def _get_user_posts_count_db(db: Any, user_id: int) -> int:
    """Returns total non-shadow posts count for initiator anti-abuse gate."""
    if not db or not user_id or user_id <= 0:
        return 0
    try:
        async with db.execute(
            "SELECT COALESCE(MAX(posts_count), 0) FROM Users WHERE user_id = ?",
            (int(user_id),),
        ) as cur:
            row = await cur.fetchone()
            users_cnt = int(row[0] or 0) if row else 0
        if users_cnt >= COURT_INITIATOR_MIN_POSTS:
            return users_cnt
        async with db.execute(
            "SELECT COUNT(*) FROM Posts WHERE author_id = ? AND IFNULL(is_shadow, 0) = 0",
            (int(user_id),),
        ) as cur:
            row_p = await cur.fetchone()
            return max(users_cnt, int(row_p[0] or 0) if row_p else 0)
    except Exception as exc:
        logger.debug("court: posts_count lookup failed for %s: %s", user_id, exc)
        return 0


async def _resolve_post_by_num(post_num: int, board_id: Optional[str] = None) -> Tuple[Optional[int], Optional[int], Optional[Dict[str, Any]]]:
    """Resolves (post_num, author_id, post_data) directly by post_num for 1-tap court:quick."""
    if not post_num or post_num <= 0:
        return None, None, None
    post_data: Optional[Dict[str, Any]] = None
    author_id: Optional[int] = None
    try:
        import shared_state

        async with shared_state.storage_lock:
            stored = shared_state.messages_storage.get(int(post_num))
            if isinstance(stored, dict):
                if board_id is None or stored.get("board_id") == board_id:
                    post_data = dict(stored)
                    raw_author = stored.get("author_id")
                    author_id = int(raw_author) if raw_author is not None else None
    except Exception as exc:
        logger.debug("court: memory post_num lookup failed for #%s: %s", post_num, exc)

    if post_data is None or author_id is None:
        try:
            db_post = await get_post_by_num(int(post_num))
            if isinstance(db_post, dict):
                if board_id is None or db_post.get("board_id") == board_id:
                    post_data = db_post
                    if db_post.get("author_id") is not None:
                        author_id = int(db_post["author_id"])
        except Exception as exc:
            logger.debug("court: DB post_num lookup failed for #%s: %s", post_num, exc)

    if post_data is None or author_id is None:
        return None, None, None
    if int(post_data.get("is_shadow") or 0) == 1:
        return None, None, None
    if "is_shadow" not in post_data:
        try:
            db = await get_pool()
            async with db.execute(
                "SELECT IFNULL(is_shadow, 0) FROM Posts WHERE post_num = ?",
                (int(post_num),),
            ) as cur:
                sh_row = await cur.fetchone()
                if sh_row and int(sh_row[0] or 0) == 1:
                    return None, None, None
        except Exception as exc:
            logger.debug("court: shadow post check skipped for #%s: %s", post_num, exc)
    return int(post_num), author_id, post_data
async def _check_mute_state(db: Any, user_id: int, board_id: str) -> Tuple[bool, bool]:
    """Returns (is_public_muted, is_shadow_muted) without leaking shadow mutes."""
    from votemute_engine import _check_public_and_shadow_mute

    return await _check_public_and_shadow_mute(db, user_id, board_id)


async def _resolve_reply_target(message: types.Message) -> Tuple[Optional[int], Optional[int], Optional[Dict[str, Any]]]:
    """Resolves (post_num, author_id, post_data) strictly from reply_to_message."""
    reply = message.reply_to_message
    if not reply:
        return None, None, None

    post_num: Optional[int] = None
    author_id: Optional[int] = None
    post_data: Optional[Dict[str, Any]] = None
    chat_id = reply.chat.id
    reply_mid = reply.message_id

    try:
        import shared_state

        async with shared_state.storage_lock:
            post_num = shared_state.message_to_post.get((chat_id, reply_mid))
            if post_num and post_num in shared_state.messages_storage:
                stored = shared_state.messages_storage[post_num]
                if isinstance(stored, dict):
                    post_data = dict(stored)
                    raw_author = stored.get("author_id")
                    author_id = int(raw_author) if raw_author is not None else None
    except Exception as exc:
        logger.debug("court: memory reply lookup failed: %s", exc)

    if not post_num or author_id is None:
        try:
            info = await get_post_info_by_copy(chat_id, reply_mid)
            if info:
                post_num, raw_author = info
                author_id = int(raw_author) if raw_author is not None else None
        except Exception as exc:
            logger.debug("court: DB copy reply lookup failed: %s", exc)

    if post_num and (post_data is None or author_id is None):
        try:
            db_post = await get_post_by_num(post_num)
            if isinstance(db_post, dict):
                post_data = db_post
                if author_id is None and db_post.get("author_id") is not None:
                    author_id = int(db_post["author_id"])
        except Exception as exc:
            logger.debug("court: DB post lookup failed for #%s: %s", post_num, exc)

    return post_num, author_id, post_data


async def _apply_court_mute(db: Any, defendant_id: int, board_id: str, duration_sec: int = COURT_MUTE_DURATION_SEC) -> bool:
    """
    Applies a 10-minute mute unless Cyberchad Amulet is active on defendant.
    Never shortens an existing longer mute. Returns True if mute applied, False if deflected.
    """
    try:
        from ai_manager import check_user_has_cyberchad_amulet

        if await check_user_has_cyberchad_amulet(defendant_id, board_id):
            return False
    except Exception as exc:
        logger.warning("court: amulet check failed for %s: %s", defendant_id, exc)

    now_ts = time.time()
    new_exp = now_ts + float(duration_sec)

    async with db_transaction(db):
        existing_exp = 0.0
        async with db.execute(
            "SELECT MAX(expires_at) FROM Mutes "
            "WHERE user_id = ? AND board_id = ? AND mute_type = 'mute' AND (thread_id IS NULL OR thread_id = '')",
            (defendant_id, board_id),
        ) as cur:
            row = await cur.fetchone()
            if row and row[0] is not None:
                existing_exp = float(row[0])
        target_exp = max(existing_exp, new_exp)
        await db.execute(
            "DELETE FROM Mutes "
            "WHERE user_id = ? AND board_id = ? AND mute_type = 'mute' AND (thread_id IS NULL OR thread_id = '')",
            (defendant_id, board_id),
        )
        await db.execute(
            "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) "
            "VALUES (?, ?, 'mute', NULL, ?, 'court_mute')",
            (defendant_id, board_id, target_exp),
        )

    try:
        import shared_state

        b_data = shared_state.board_data.get(board_id)
        if b_data is not None:
            mutes_map = b_data.setdefault("mutes", {})
            new_dt = datetime.now(timezone.utc) + timedelta(seconds=duration_sec)
            prev_dt = mutes_map.get(defendant_id)
            if not isinstance(prev_dt, datetime) or prev_dt < new_dt:
                mutes_map[defendant_id] = new_dt
    except Exception as exc:
        logger.warning("court: RAM mute sync failed for %s: %s", defendant_id, exc)

    return True


def _pick_fallback_verdict(summary: Dict[str, Any]) -> str:
    outcome = summary.get("outcome")
    if outcome == "guilty":
        pool = COURT_FALLBACK_VERDICTS_AMULET if summary.get("amulet_deflected") else COURT_FALLBACK_VERDICTS_GUILTY
    elif outcome == "innocent":
        pool = COURT_FALLBACK_VERDICTS_INNOCENT
    else:
        pool = COURT_FALLBACK_VERDICTS_MISTRIAL
    return random.choice(pool)


async def _generate_verdict_speech(trial: CourtTrial, summary: Dict[str, Any]) -> str:
    """Generates a crisp 15-20s Russian interrogator verdict with deterministic fallback."""
    outcome = summary.get("outcome")
    if outcome == "guilty":
        if summary.get("amulet_deflected"):
            verdict_desc = "ВИНОВЕН, но у подсудимого сработал Оберег от Киберчеда и отразил мут — пошути про это."
        else:
            verdict_desc = "ВИНОВЕН. Приговор: мут 10 минут."
    elif outcome == "innocent":
        verdict_desc = "БАЗА (ОПРАВДАН). Подсудимый свободен."
    elif outcome == "mistrial_tie":
        verdict_desc = "НИЧЬЯ. Голоса поровну, ставки возвращены."
    else:
        verdict_desc = "НЕТ КВОРУМА. Не хватило людей, ставки возвращены."

    prompt = (
        "Ты — жёсткий, холодный дознаватель-судья Народного суда /b/ (persona interrogator). "
        "Озвучь вердикт на русском языке для голосовой заметки 15-20 секунд: ровно 2-3 хлестких предложения, "
        "до 400 символов, без HTML, без эмодзи, без имён и ID (только 'Анон' или 'подсудимый')."
    )
    dump = (
        f"Исход: {verdict_desc}\n"
        f"Пост #{trial.post_num}: {trial.excerpt}\n"
        f"Голоса: виновен={summary['guilty_votes']}, база={summary['innocent_votes']}\n"
        f"Банк: {summary['total_pot']} шекелей, сожжено={summary['abu_burn']}"
    )
    try:
        from summarize import summarize_text_with_hf

        raw = await summarize_text_with_hf(prompt, dump, model_preference="persona", output_format="text")
        if isinstance(raw, str) and raw.strip() and "Нейронка сдохла" not in raw:
            cleaned = _TAG_RE.sub(" ", raw)
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            if len(cleaned) >= 12:
                return cleaned[:440]
    except Exception as exc:
        logger.warning("court: LLM verdict generation failed for %s: %s", trial.trial_id, exc)

    return _pick_fallback_verdict(summary)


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
        logger.debug("court: GLOBAL_BOTS lookup failed: %s", exc)
    try:
        from common.bot_pool import global_bot_pool

        if global_bot_pool is not None:
            return global_bot_pool.get_main_bot()
    except Exception as exc:
        logger.debug("court: global_bot_pool lookup failed: %s", exc)
    return None


async def _edit_trial_cards(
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
            logger.debug("court: rate limit editing card %s: %ss", pair, exc.retry_after)
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        except Exception as exc:
            logger.debug("court: failed to edit card %s: %s", pair, exc)


async def _broadcast_trial_card(bot: Any, trial: CourtTrial, exclude_uid: int) -> None:
    """Delivers lightweight interactive trial cards to hottest 30m active posters first (non-isolated)."""
    if not bot:
        return
    try:
        import event_push_engine
        import shared_state

        b_data = shared_state.board_data.get(trial.board_id, {})
        banned_users = set(b_data.get("users", {}).get("banned", []))
        exclude_ids = {exclude_uid, trial.defendant_id, trial.initiator_id} | banned_users | set(AI_AUTHOR_IDS)
        db = await get_pool()

        recent_30m: List[int] = []
        cutoff_30m = time.time() - COURT_RECENT_WINDOW_SEC
        try:
            async with db.execute(
                "SELECT author_id, MAX(timestamp) AS last_ts FROM Posts "
                "WHERE board_id = ? AND timestamp >= ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0 "
                "GROUP BY author_id ORDER BY last_ts DESC",
                (trial.board_id, cutoff_30m),
            ) as cur:
                for row in await cur.fetchall():
                    if row and row[0] is not None:
                        recent_30m.append(int(row[0]))
        except Exception as exc:
            logger.debug("court: 30m active query failed: %s", exc)

        active_users = [
            int(uid) for uid in b_data.get("users", {}).get("active", [])
            if isinstance(uid, int) and uid > 0
        ]
        recent_clean: List[int] = []
        seen_r: Set[int] = set()
        for uid in recent_30m:
            if uid > 0 and uid not in exclude_ids and not is_mimicry_uid(uid) and uid not in seen_r:
                seen_r.add(uid)
                recent_clean.append(uid)

        fallback_raw = [
            uid for uid in active_users
            if uid not in exclude_ids and uid not in seen_r and not is_mimicry_uid(uid)
        ]
        fallback_ranked = (
            await event_push_engine._prioritize_active_recipients(fallback_raw, trial.board_id, db=db)
            if fallback_raw else []
        )
        merged = recent_clean + [uid for uid in fallback_ranked if uid not in seen_r]
        if not merged:
            return

        isolated_ids = await _get_isolated_user_ids_db(db, merged)
        recipients = [uid for uid in merged if uid not in isolated_ids]
        if not recipients:
            return

        text = _format_trial_card(trial)
        kb = _build_trial_keyboard(trial)
        for uid in recipients[:COURT_MAX_PUSH_RECIPIENTS]:
            if trial.resolved:
                break
            try:
                sent = await bot.send_message(
                    chat_id=uid,
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                    disable_notification=True,
                )
                async with trial.lock:
                    if not trial.resolved and sent:
                        trial.cards.append((sent.chat.id, sent.message_id))
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(float(exc.retry_after), 3.0))
            except (TelegramForbiddenError, TelegramBadRequest):
                pass
            except Exception as exc:
                logger.debug("court: push card failed for %s: %s", uid, exc)
            await asyncio.sleep(COURT_PUSH_DELAY_SEC)
    except Exception as exc:
        logger.warning("court: broadcast error for %s: %s", trial.trial_id, exc)


async def _post_verdict_to_board(bot: Any, trial: CourtTrial, summary: Dict[str, Any]) -> None:
    """Always posts the result card, then safely attempts the interrogator voice verdict."""
    if not bot:
        return
    from post_processor import process_new_post
    from shared_state import NewPostParams

    card_text = _format_result_card(trial, summary)
    try:
        await process_new_post(NewPostParams(
            bot_instance=bot,
            board_id=trial.board_id,
            user_id=0,
            content={
                "type": "text",
                "text": card_text,
                "is_system_message": True,
                "is_ai": True,
                "persona_id": "interrogator",
            },
            reply_to_post=trial.post_num,
            is_shadow_muted=False,
            stream=trial.stream,
        ))
    except Exception as exc:
        logger.error("court: failed to post verdict card for %s: %s", trial.trial_id, exc, exc_info=True)

    # Voice verdict is best-effort and must never break settlement
    try:
        speech_text = await _generate_verdict_speech(trial, summary)
        from common.tts_engine import synthesize_cyberchad_voice_with_meta

        voice_res = await synthesize_cyberchad_voice_with_meta(
            speech_text,
            persona_id="interrogator",
            allow_female_fallback=False,
            max_tts_chars=450,
        )
        voice_bytes = voice_res[0] if isinstance(voice_res, tuple) else voice_res
        if voice_bytes:
            await process_new_post(NewPostParams(
                bot_instance=bot,
                board_id=trial.board_id,
                user_id=0,
                content={
                    "type": "voice",
                    "voice_bytes": voice_bytes,
                    "caption": f"⚖️ <b>Вердикт суда (пост #{trial.post_num})</b>",
                    "text": speech_text,
                    "transcription": speech_text,
                    "roast_text": speech_text,
                    "is_system_message": True,
                    "is_ai": True,
                    "persona_id": "interrogator",
                },
                reply_to_post=trial.post_num,
                is_shadow_muted=False,
                stream=trial.stream,
            ))
    except Exception as exc:
        logger.warning("court: interrogator voice verdict failed for %s: %s", trial.trial_id, exc)


def _compute_settlement_plan(trial: CourtTrial) -> Dict[str, Any]:
    """Computes pure deterministic payouts/refunds/burn with zero float leakage."""
    guilty_votes = trial.guilty_votes
    innocent_votes = trial.innocent_votes
    total_votes = guilty_votes + innocent_votes
    total_pot = trial.total_pot
    all_bets: Dict[int, int] = {
        uid: count * COURT_BET_AMOUNT
        for uid, count in trial.bet_counts.items()
        if count > 0
    }

    result: Dict[str, Any] = {
        "trial_id": trial.trial_id,
        "board_id": trial.board_id,
        "post_num": trial.post_num,
        "defendant_id": trial.defendant_id,
        "guilty_votes": guilty_votes,
        "innocent_votes": innocent_votes,
        "total_votes": total_votes,
        "total_pot": total_pot,
        "outcome": "mistrial_quorum",
        "winning_side": None,
        "refund_reason": "",
        "payouts": {},
        "refunds": {},
        "abu_burn": 0,
        "amulet_deflected": False,
        "muted": False,
    }

    if total_votes < COURT_MIN_VOTES:
        result["outcome"] = "mistrial_quorum"
        result["refund_reason"] = "no_quorum"
        result["refunds"] = all_bets
        return result

    if guilty_votes == innocent_votes:
        result["outcome"] = "mistrial_tie"
        result["refund_reason"] = "tie"
        result["refunds"] = all_bets
        return result

    winning_side = "guilty" if guilty_votes > innocent_votes else "innocent"
    result["outcome"] = winning_side
    result["winning_side"] = winning_side

    if total_pot <= 0:
        return result

    winning_bets = {uid: amt for uid, amt in all_bets.items() if trial.bet_sides.get(uid) == winning_side}
    losing_bets = {uid: amt for uid, amt in all_bets.items() if trial.bet_sides.get(uid) != winning_side}

    if not winning_bets:
        result["refund_reason"] = "no_winners"
        result["refunds"] = all_bets
        return result

    if not losing_bets:
        result["refund_reason"] = "no_losers"
        result["refunds"] = all_bets
        return result

    winning_pot = sum(winning_bets.values())
    burn = int(total_pot * COURT_BURN_RATE)
    distributable = total_pot - burn
    payouts: Dict[int, int] = {}
    paid_total = 0
    for uid, amt in winning_bets.items():
        share = (amt * distributable) // winning_pot
        payouts[uid] = share
        paid_total += share

    remainder = distributable - paid_total
    result["payouts"] = payouts
    result["abu_burn"] = burn + remainder
    return result


async def resolve_court_trial(trial_id: str, bots: Any = None) -> Optional[Dict[str, Any]]:
    """
    Idempotently settles a court trial, executes atomic payouts/refunds/burn,
    applies 10-minute mute (unless Cyberchad Amulet is active), edits cards,
    and posts result card + optional interrogator voice verdict.
    """
    async with _state_lock:
        trial = _active_trials.get(trial_id)
    if trial is None:
        return None

    cards_snapshot: List[Tuple[int, int]] = []
    timer_to_cancel: Optional[asyncio.Task[Any]] = None
    async with trial.lock:
        if trial.resolved:
            return None

        summary = _compute_settlement_plan(trial)
        db = await get_pool()
        if summary["refunds"] or summary["payouts"] or summary["abu_burn"] > 0:
            async with db_transaction(db):
                for uid, amt in summary["refunds"].items():
                    if amt > 0:
                        await add_user_global_balance(db, uid, trial.board_id, amt)
                        await record_user_transaction(
                            db, uid, amt, "court_refund",
                            f"Возврат ставки суда #{trial.trial_id} ({summary['refund_reason']})",
                        )
                for uid, share in summary["payouts"].items():
                    if share > 0:
                        await add_user_global_balance(db, uid, trial.board_id, share)
                        await record_user_transaction(
                            db, uid, share, "court_win",
                            f"Выигрыш в народном суде #{trial.trial_id} ({summary['winning_side']})",
                        )
                if summary["abu_burn"] > 0:
                    await add_to_abu_fund(
                        db, summary["abu_burn"], donor_id=0, reason=f"court_burn:{trial.trial_id}",
                    )
                await _delete_trial_escrow(db, trial.trial_id)
        else:
            await _delete_trial_escrow(db, trial.trial_id)

        trial.resolved = True
        timer_to_cancel = trial.timer_task
        trial.timer_task = None
        cards_snapshot = list(trial.cards)

        async with _state_lock:
            _active_trials.pop(trial_id, None)
            if _board_active_trial.get(trial.board_id) == trial_id:
                _board_active_trial.pop(trial.board_id, None)

    if timer_to_cancel is not None and timer_to_cancel is not asyncio.current_task() and not timer_to_cancel.done():
        timer_to_cancel.cancel()

    db_iso = await get_pool()
    def_iso = await _is_user_isolated_db(db_iso, trial.defendant_id)
    if summary["outcome"] == "guilty":
        if def_iso:
            summary["muted"] = False
            summary["amulet_deflected"] = False
            summary["isolated_skipped"] = True
        else:
            try:
                muted = await _apply_court_mute(db_iso, trial.defendant_id, trial.board_id)
                summary["muted"] = muted
                summary["amulet_deflected"] = not muted
            except Exception as exc:
                logger.error("court: failed to apply guilty mute for %s: %s", trial.trial_id, exc, exc_info=True)
                summary["muted"] = False
                summary["amulet_deflected"] = False

    trial.defendant_label = _format_public_label(trial.defendant_id, is_isolated=def_iso)

    bot = _resolve_bot_for_board(trial.board_id, bots=bots)
    if bot is not None:
        closed_text = _format_closed_card_summary(trial, summary)
        await _edit_trial_cards(bot, cards_snapshot, closed_text, reply_markup=None)
        await _post_verdict_to_board(bot, trial, summary)

    return summary


async def _run_trial_timer(trial_id: str, duration_sec: float, bots: Any = None) -> None:
    try:
        await asyncio.sleep(max(0.0, float(duration_sec)))
        await resolve_court_trial(trial_id, bots=bots)
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.error("court: timer failed for %s: %s", trial_id, exc, exc_info=True)


async def refund_all_active_court_bets() -> int:
    """
    Atomically refunds all unsettled bets from active court trials during graceful shutdown.
    Cancels pending timer tasks and clears in-memory registries.
    Returns count of refunded user bet entries.
    """
    async with _state_lock:
        trials = list(_active_trials.values())
        _active_trials.clear()
        _board_active_trial.clear()

    if not trials:
        return 0

    db = await get_pool()
    refunded_count = 0
    for trial in trials:
        timer_to_cancel: Optional[asyncio.Task[Any]] = None
        async with trial.lock:
            if trial.resolved:
                continue
            trial.resolved = True
            timer_to_cancel = trial.timer_task
            trial.timer_task = None
            all_bets = {
                uid: count * COURT_BET_AMOUNT
                for uid, count in trial.bet_counts.items()
                if count > 0
            }
            if all_bets:
                try:
                    async with db_transaction(db):
                        for uid, amt in all_bets.items():
                            await add_user_global_balance(db, uid, trial.board_id, amt)
                            await record_user_transaction(
                                db, uid, amt, "court_refund",
                                f"Возврат ставки суда #{trial.trial_id}: остановка бота",
                            )
                            refunded_count += 1
                        await _delete_trial_escrow(db, trial.trial_id)
                except Exception as exc:
                    logger.error("court: shutdown refund failed for %s: %s", trial.trial_id, exc, exc_info=True)

        if timer_to_cancel is not None and timer_to_cancel is not asyncio.current_task() and not timer_to_cancel.done():
            timer_to_cancel.cancel()

    return refunded_count


async def _open_court_trial(
    *,
    bot: Any,
    db: Any,
    b_id: str,
    caller_id: int,
    post_num: int,
    defendant_id: int,
    post_data: Optional[Dict[str, Any]],
    fallback_text: str = "",
    stream: str = "ru",
) -> Tuple[Optional[CourtTrial], Optional[str]]:
    """Validates gates and creates a new anonymous CourtTrial (shared by /court & court:quick)."""
    if defendant_id == caller_id:
        return None, "❌ Нельзя подавать в суд на самого себя."

    if (
        defendant_id in AI_AUTHOR_IDS
        or defendant_id <= 0
        or is_mimicry_uid(defendant_id)
        or (bot is not None and defendant_id == getattr(bot, "id", None))
        or is_ai_authored_post(post_data)
    ):
        return None, "❌ Системные и ИИ-посты не подсудны народному суду."

    now = time.time()
    post_ts = _extract_post_timestamp(post_data)
    if post_ts is not None and (now - post_ts) > COURT_MAX_POST_AGE_SEC:
        return None, "❌ Можно судить только свежие посты (не старше 24 часов)."

    if await _is_user_isolated_db(db, defendant_id):
        return None, "❌ Этот пост сейчас недоступен для народного суда."

    caller_posts = await _get_user_posts_count_db(db, caller_id)
    if caller_posts < COURT_INITIATOR_MIN_POSTS:
        return None, f"❌ Чтобы созывать суд, нужно минимум {COURT_INITIATOR_MIN_POSTS} поста на борде."

    defendant_label = _format_public_label(defendant_id, is_isolated=False)
    async with _state_lock:
        existing_tid = _board_active_trial.get(b_id)
        existing = _active_trials.get(existing_tid) if existing_tid else None
        if existing is not None and not existing.resolved and now < existing.expires_at:
            rem_sec = max(1, int(existing.expires_at - now))
            return None, (
                f"⚖️ На /{html.escape(b_id)}/ уже идёт заседание по посту <code>#{existing.post_num}</code> "
                f"(осталось {rem_sec // 60}:{rem_sec % 60:02d}). Дождись вердикта!"
            )

        last_cd = _user_court_cooldowns.get(caller_id, 0.0)
        if now - last_cd < COURT_USER_COOLDOWN_SEC:
            rem = int(COURT_USER_COOLDOWN_SEC - (now - last_cd))
            return None, f"⏳ Кулдаун на созыв суда: подожди ещё {max(1, rem // 60)} мин. {rem % 60} сек."

        def_last_cd = _defendant_court_cooldowns.get(defendant_id, 0.0)
        if now - def_last_cd < COURT_DEFENDANT_COOLDOWN_SEC:
            rem_def = int(COURT_DEFENDANT_COOLDOWN_SEC - (now - def_last_cd))
            return None, f"⏳ На этого анона недавно уже подавали в суд — подожди {max(1, rem_def // 60)} мин."

        trial_id = secrets.token_hex(4)
        while trial_id in _active_trials:
            trial_id = secrets.token_hex(4)

        excerpt = _strip_excerpt(post_data.get("content") if isinstance(post_data, dict) else None)
        if excerpt == "(пост без текста)" and fallback_text:
            excerpt = _strip_excerpt(fallback_text)

        prev_user_cd = _user_court_cooldowns.get(caller_id)
        prev_def_cd = _defendant_court_cooldowns.get(defendant_id)
        trial = CourtTrial(
            trial_id=trial_id,
            board_id=b_id,
            post_num=int(post_num),
            defendant_id=int(defendant_id),
            initiator_id=int(caller_id),
            excerpt=excerpt,
            created_at=now,
            expires_at=now + COURT_DURATION_SEC,
            stream=stream or "ru",
            defendant_label=defendant_label,
            _prev_user_cd=prev_user_cd,
            _prev_def_cd=prev_def_cd,
        )
        _active_trials[trial_id] = trial
        _board_active_trial[b_id] = trial_id
        _user_court_cooldowns[caller_id] = now
        _defendant_court_cooldowns[defendant_id] = now

    return trial, None


async def _rollback_failed_trial_open(trial: CourtTrial) -> None:
    """Rolls back active registry and cooldowns if sending the initial court card fails."""
    async with _state_lock:
        if _active_trials.get(trial.trial_id) is trial:
            _active_trials.pop(trial.trial_id, None)
        if _board_active_trial.get(trial.board_id) == trial.trial_id:
            _board_active_trial.pop(trial.board_id, None)
        if trial._prev_user_cd is None:
            _user_court_cooldowns.pop(trial.initiator_id, None)
        else:
            _user_court_cooldowns[trial.initiator_id] = trial._prev_user_cd
        if trial._prev_def_cd is None:
            _defendant_court_cooldowns.pop(trial.defendant_id, None)
        else:
            _defendant_court_cooldowns[trial.defendant_id] = trial._prev_def_cd


@court_router.message(Command("court", "суд", "трибунал", ignore_case=True, ignore_mention=True))
async def cmd_court(message: types.Message, board_id: Optional[str] = None, stream: str = "ru") -> None:
    """Starts an anonymous 5-minute Народный суд trial as a reply to another anon's post."""
    b_id = board_id or "b"
    caller = message.from_user
    if not caller:
        return
    caller_id = caller.id

    db = await get_pool()
    if await _is_user_isolated_db(db, caller_id):
        await message.reply("🧘 В режиме самоизоляции народный суд недоступен.")
        return

    is_public_muted, is_shadow_muted = await _check_mute_state(db, caller_id, b_id)
    if is_public_muted:
        await message.reply("🔇 Замученным нельзя открывать народный суд.")
        return
    if is_shadow_muted:
        await message.reply("⚖️ Заседание зарегистрировано. Ожидай кворума.")
        return

    post_num, defendant_id, post_data = await _resolve_reply_target(message)
    if not post_num or defendant_id is None:
        now = time.time()
        async with _state_lock:
            active_tid = _board_active_trial.get(b_id)
            live_trial = _active_trials.get(active_tid) if active_tid else None
            if live_trial is not None and (live_trial.resolved or now >= live_trial.expires_at):
                live_trial = None
        if live_trial is not None and not message.reply_to_message:
            async with live_trial.lock:
                card_txt = _format_trial_card(live_trial)
                card_kb = _build_trial_keyboard(live_trial)
            await message.reply(card_txt, reply_markup=card_kb, parse_mode="HTML")
            return
        reply_warn = (
            "⚠️ <i>Не нашёл этот пост на борде — отвечай реплаем именно на пост живого анона (а не на меню или старое сообщение).</i>\n\n"
            if message.reply_to_message
            else ""
        )
        idle_kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🎲 Тотализатор (/bet)", callback_data="bet:hub"),
                InlineKeyboardButton(text="🎤 Баттл (/battle)", callback_data="battle:hub"),
            ],
            [InlineKeyboardButton(text="🔙 В меню", callback_data="menu_main")],
        ])
        await message.reply(
            f"⚖️ <b>Народный суд /{html.escape(b_id)}/</b>\n\n"
            f"{reply_warn}"
            "Ответь реплаем на пост другого анона и напиши <code>/court</code> "
            "(или <code>/суд</code>, <code>/трибунал</code>) — либо жми кнопку ⚖️ под заминусованным постом.\n\n"
            f"⏳ Длительность: <b>5 мин</b> · Кворум: <b>{COURT_MIN_VOTES}+</b> (голос бесплатный!)\n"
            f"💸 Ставка: <b>{COURT_BET_AMOUNT} ₪</b> (до {COURT_MAX_BETS_PER_USER} шт., "
            f"{int(COURT_BURN_RATE * 100)}% в Фонд Абу)\n"
            "🔨 Виновен → мут на <b>10 мин</b> (отбивается <code>/amulet</code>).",
            reply_markup=idle_kb,
            parse_mode="HTML",
        )
        return

    fallback_txt = ""
    if message.reply_to_message:
        fallback_txt = getattr(message.reply_to_message, "text", None) or getattr(message.reply_to_message, "caption", None) or ""
    trial, err = await _open_court_trial(
        bot=message.bot,
        db=db,
        b_id=b_id,
        caller_id=caller_id,
        post_num=post_num,
        defendant_id=defendant_id,
        post_data=post_data,
        fallback_text=fallback_txt,
        stream=stream,
    )
    if err or trial is None:
        err_kb = None
        if err and "уже идёт заседание" in err:
            err_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⚖️ Открыть активный суд", callback_data="court:info")
            ]])
        await message.reply(err or "❌ Не удалось открыть суд.", reply_markup=err_kb, parse_mode="HTML")
        return

    card_text = _format_trial_card(trial)
    kb = _build_trial_keyboard(trial)
    reply_mid = message.reply_to_message.message_id if message.reply_to_message else None
    try:
        sent = await message.answer(
            card_text,
            reply_markup=kb,
            parse_mode="HTML",
            reply_to_message_id=reply_mid,
        )
    except Exception:
        await _rollback_failed_trial_open(trial)
        raise
    if sent and getattr(sent, "chat", None) and getattr(sent, "message_id", None):
        async with trial.lock:
            trial.cards.append((sent.chat.id, sent.message_id))

    trial.timer_task = spawn_task(
        _run_trial_timer(trial.trial_id, COURT_DURATION_SEC, bots=message.bot),
        name=f"court_timer_{trial.trial_id}",
    )
    spawn_task(_broadcast_trial_card(message.bot, trial, exclude_uid=caller_id), name=f"court_push_{trial.trial_id}")


@court_router.callback_query(F.data.startswith("court:quick:"))
async def cb_court_quick(callback: types.CallbackQuery, board_id: Optional[str] = None, stream: str = "ru") -> None:
    """1-tap viral launcher: opens a Народный суд trial directly by post_num (no manual Reply)."""
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not (parts[2].isascii() and parts[2].isdecimal()):
        await safe_callback_answer(callback, "⚠️ Неверная ссылка на пост.", show_alert=True)
        return
    post_num = int(parts[2])
    b_id = board_id or "b"
    caller_id = callback.from_user.id

    db = await get_pool()
    if await _is_user_isolated_db(db, caller_id):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции суд недоступен.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, caller_id, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным нельзя открывать суд.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "⚖️ Заседание зарегистрировано.")
        return

    resolved_num, defendant_id, post_data = await _resolve_post_by_num(post_num, board_id=b_id)
    if not resolved_num or defendant_id is None:
        await safe_callback_answer(callback, "⚠️ Пост не найден.", show_alert=True)
        return

    trial, err = await _open_court_trial(
        bot=callback.bot,
        db=db,
        b_id=b_id,
        caller_id=caller_id,
        post_num=resolved_num,
        defendant_id=defendant_id,
        post_data=post_data,
        stream=stream,
    )
    if err or trial is None:
        await safe_callback_answer(callback, _TAG_RE.sub("", err or "Не удалось открыть суд."), show_alert=True)
        return

    card_text = _format_trial_card(trial)
    kb = _build_trial_keyboard(trial)
    if _is_non_private_chat(callback.message):
        sent = await _send_dm_panel(callback, card_text, kb, cmd_hint="/court")
        if sent is None:
            await _rollback_failed_trial_open(trial)
            return
    elif not callback.message:
        await _rollback_failed_trial_open(trial)
        await safe_callback_answer(callback, "⚠️ Не удалось открыть суд.", show_alert=True)
        return
    else:
        try:
            sent = await callback.message.answer(card_text, reply_markup=kb, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError):
            await _rollback_failed_trial_open(trial)
            await safe_callback_answer(callback, "⚠️ Не удалось отправить карточку суда.", show_alert=True)
            return
        except Exception:
            await _rollback_failed_trial_open(trial)
            raise
        await safe_callback_answer(callback, f"⚖️ Суд по #{trial.post_num} открыт!")
    if sent and getattr(sent, "chat", None) and getattr(sent, "message_id", None):
        async with trial.lock:
            trial.cards.append((sent.chat.id, sent.message_id))

    trial.timer_task = spawn_task(
        _run_trial_timer(trial.trial_id, COURT_DURATION_SEC, bots=callback.bot),
        name=f"court_timer_{trial.trial_id}",
    )
    spawn_task(_broadcast_trial_card(callback.bot, trial, exclude_uid=caller_id), name=f"court_push_{trial.trial_id}")


@court_router.callback_query(F.data == "court:info")
async def cb_court_info(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    """Shows live active trial status (with vote/bet buttons) or concise /court launch rules."""
    b_id = board_id or "b"
    now = time.time()
    async with _state_lock:
        active_tid = _board_active_trial.get(b_id)
        trial = _active_trials.get(active_tid) if active_tid else None
        if trial is not None and (trial.resolved or now >= trial.expires_at):
            trial = None

    if trial is not None:
        async with trial.lock:
            text = _format_trial_card(trial)
            kb = _build_trial_keyboard(trial)
    else:
        text = (
            f"⚖️ <b>Народный суд /{html.escape(b_id)}/</b>\n\n"
            "Сейчас активного заседания нет.\n"
            "1️⃣ Ответь <b>реплаем</b> на кринжовый пост → <code>/court</code> (или <code>/суд</code>, <code>/трибунал</code>)\n"
            "2️⃣ Аноны голосуют <b>бесплатно</b> или ставят по <b>250 ₪</b>\n"
            f"3️⃣ За <b>5 мин</b> при кворуме <b>{COURT_MIN_VOTES}+</b> — приговор голосом дознавателя!\n\n"
            f"💸 До {COURT_MAX_BETS_PER_USER} ставок ({int(COURT_BURN_RATE * 100)}% в Фонд Абу)\n"
            "🔨 Виновен → мут на <b>10 мин</b> (отклоняется <code>/amulet</code>)."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🎲 Тотализатор (/bet)", callback_data="bet:hub"),
                InlineKeyboardButton(text="🎤 Баттл (/battle)", callback_data="battle:hub"),
            ],
            [InlineKeyboardButton(text="🔙 В меню", callback_data="menu_main")],
        ])

    if _is_non_private_chat(callback.message):
        await _send_dm_panel(callback, text, kb, cmd_hint="/court")
        return

    await safe_callback_answer(callback)
    if callback.message:
        try:
            await callback.message.answer(
                text,
                reply_markup=kb,
                parse_mode="HTML",
                disable_notification=True,
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            pass


def _has_real_photo_msg(message: Any) -> bool:
    raw = getattr(message, "photo", None)
    return isinstance(raw, (list, tuple)) and len(raw) > 0


@court_router.callback_query(F.data.startswith("court:refresh:"))
async def cb_court_refresh(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    """Refreshes an active court card in place (with photo-banner answer fallback)."""
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    parts = callback.data.split(":", 2)
    trial_id = parts[2] if len(parts) == 3 else ""
    async with _state_lock:
        trial = _active_trials.get(trial_id)
    if trial is None or trial.resolved or time.time() >= trial.expires_at:
        await safe_callback_answer(callback, "⏳ Это заседание уже завершено. Новое: реплай → /court", show_alert=True)
        return
    async with trial.lock:
        card_text = _format_trial_card(trial)
        kb = _build_trial_keyboard(trial)
        if callback.message and getattr(callback.message, "chat", None) and getattr(callback.message, "message_id", None):
            pair = (callback.message.chat.id, callback.message.message_id)
            if pair not in trial.cards:
                trial.cards.append(pair)
    await safe_callback_answer(callback, "🔄 Обновлено.")
    msg = callback.message
    if not msg:
        return
    if _has_real_photo_msg(msg) and hasattr(msg, "answer"):
        try:
            await msg.answer(card_text, reply_markup=kb, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        return
    if hasattr(msg, "edit_text"):
        try:
            await msg.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower() and hasattr(msg, "answer"):
                try:
                    await msg.answer(card_text, reply_markup=kb, parse_mode="HTML")
                except (TelegramBadRequest, TelegramForbiddenError):
                    pass
        except TelegramForbiddenError:
            pass


@court_router.callback_query(F.data.startswith("court:"))
async def cb_court_action(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    """Handles free votes and fixed 250 ₪ pari-mutuel bets on active court trials."""
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return

    parts = callback.data.split(":")
    if len(parts) != 4:
        await safe_callback_answer(callback, "⚠️ Неверная кнопка суда.", show_alert=True)
        return
    _, action, trial_id, side = parts
    if action not in ("vote", "bet") or side not in ("guilty", "innocent"):
        await safe_callback_answer(callback, "⚠️ Неверное действие.", show_alert=True)
        return

    async with _state_lock:
        trial = _active_trials.get(trial_id)
    if trial is None or trial.resolved or time.time() >= trial.expires_at:
        await safe_callback_answer(callback, "⏳ Это заседание уже завершено. Новое: реплай → /court", show_alert=True)
        return

    uid = callback.from_user.id
    b_id = trial.board_id or board_id or "b"
    db = await get_pool()

    if await _is_user_isolated_db(db, uid):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции суд недоступен.", show_alert=True)
        return

    is_public_muted, is_shadow_muted = await _check_mute_state(db, uid, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным нельзя участвовать в суде.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "✅ Учтено.")
        return

    if uid == trial.defendant_id:
        await safe_callback_answer(callback, "⛔ Подсудимый не может голосовать и ставить!", show_alert=True)
        return

    if action == "vote":
        voter_posts = await _get_user_posts_count_db(db, uid)
        if voter_posts < COURT_INITIATOR_MIN_POSTS:
            await safe_callback_answer(
                callback,
                f"⛔ Голосовать в суде можно от {COURT_INITIATOR_MIN_POSTS} постов на борде.",
                show_alert=True,
            )
            return

    toast_text = ""
    toast_alert = False
    should_sync = False
    card_text = ""
    kb: Optional[InlineKeyboardMarkup] = None
    cards_snapshot: List[Tuple[int, int]] = []

    async with trial.lock:
        if trial.resolved or time.time() >= trial.expires_at:
            toast_text = "⏳ Заседание уже закрыто."
            toast_alert = True
        elif action == "vote":
            if uid in trial.votes:
                toast_text = "⛔ Ты уже проголосовал — менять нельзя!"
                toast_alert = True
            else:
                locked_bet_side = trial.bet_sides.get(uid)
                if locked_bet_side and locked_bet_side != side:
                    toast_text = "⛔ Нельзя голосовать против своей ставки!"
                    toast_alert = True
                else:
                    trial.votes[uid] = side
                    toast_text = "🔨 Голос «Виновен» учтён!" if side == "guilty" else "👑 Голос «База» учтён!"
                    should_sync = True
        else:
            locked_vote_side = trial.votes.get(uid)
            locked_bet_side = trial.bet_sides.get(uid)
            max_bets = COURT_INITIATOR_MAX_BETS if uid == trial.initiator_id else COURT_MAX_BETS_PER_USER
            curr_cnt = trial.bet_counts.get(uid, 0)
            if (locked_bet_side and locked_bet_side != side) or (locked_vote_side and locked_vote_side != side):
                toast_text = "⛔ Можно ставить только на одну сторону!"
                toast_alert = True
            elif curr_cnt >= max_bets:
                if uid == trial.initiator_id:
                    toast_text = f"⛔ Инициатор суда может сделать максимум {COURT_INITIATOR_MAX_BETS} ставку!"
                else:
                    toast_text = f"⛔ Лимит: макс. {COURT_MAX_BETS_PER_USER} ставок ({_fmt_shekels(COURT_MAX_BETS_PER_USER * COURT_BET_AMOUNT)})."
                toast_alert = True
            else:
                deduct_ok = False
                new_bal = 0.0
                async with db_transaction(db):
                    deduct_ok, new_bal = await deduct_user_global_balance(db, uid, trial.board_id, COURT_BET_AMOUNT)
                    if deduct_ok:
                        await record_user_transaction(
                            db, uid, -COURT_BET_AMOUNT, "court_bet",
                            f"Ставка в народном суде #{trial.trial_id} ({side})",
                        )
                        trial.bet_sides[uid] = side
                        trial.bet_counts[uid] = curr_cnt + 1
                        try:
                            await _persist_trial_escrow(db, trial)
                        except Exception:
                            if curr_cnt == 0:
                                trial.bet_sides.pop(uid, None)
                                trial.bet_counts.pop(uid, None)
                            else:
                                trial.bet_counts[uid] = curr_cnt
                            raise
                if not deduct_ok:
                    toast_text = (
                        f"❌ Недостаточно шекелей! Нужно {COURT_BET_AMOUNT} ₪ (баланс: {int(new_bal)} ₪). "
                        "Жми бесплатный голос — он тоже решает!"
                    )
                    toast_alert = True
                else:
                    side_lbl = "Виновен" if side == "guilty" else "База"
                    toast_text = (
                        f"💸 Ставка {COURT_BET_AMOUNT} ₪ на «{side_lbl}» принята! "
                        f"({trial.bet_counts[uid]}/{max_bets})"
                    )
                    should_sync = True

        if should_sync:
            card_text = _format_trial_card(trial)
            kb = _build_trial_keyboard(trial)
            cards_snapshot = list(trial.cards)

    await safe_callback_answer(callback, toast_text, show_alert=toast_alert)
    if not should_sync:
        return

    origin_pair: Optional[Tuple[int, int]] = None
    if callback.message and getattr(callback.message, "chat", None) and getattr(callback.message, "message_id", None):
        origin_pair = (callback.message.chat.id, callback.message.message_id)
        try:
            await callback.message.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        except Exception as exc:
            logger.debug("court: origin card edit failed: %s", exc)

    if callback.bot and cards_snapshot:
        spawn_task(
            _edit_trial_cards(callback.bot, cards_snapshot, card_text, kb, skip_pair=origin_pair),
            name=f"court_sync_{trial.trial_id}",
        )
