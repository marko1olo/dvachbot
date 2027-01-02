# -*- coding: utf-8 -*-
"""
battle_engine.py — «Голосовой баттл /b/» (/battle, /баттл, /версус, /дуэль_гс).

Anonymous 1v1 roast duel between two board users with optional shekel stakes,
10% Abu Yacht Fund burn, random AI judge persona (cyberchad / bunker_schizo /
oldfag_2007), voice or text punch submissions (90s), and a best-effort voice verdict.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command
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

logger = logging.getLogger("battle_engine")

battle_router = Router(name="battle_router")

# Canonical duel parameters
BATTLE_DEFAULT_STAKE: int = 250
BATTLE_MIN_STAKE: int = 100
BATTLE_MAX_STAKE: int = 5000
BATTLE_ACCEPT_SEC: float = 180.0
BATTLE_SUBMIT_SEC: float = 90.0
BATTLE_USER_COOLDOWN_SEC: float = 300.0
BATTLE_BURN_RATE: float = 0.10
BATTLE_MAX_TEXT_CHARS: int = 400
BATTLE_MAX_VOICE_DURATION_SEC: int = 90
BATTLE_MAX_VOICE_BYTES: int = 8 * 1024 * 1024
BATTLE_EXCERPT_MAX_CHARS: int = 220
BATTLE_STT_TIMEOUT_SEC: float = 12.0
BATTLE_STT_WALL_CLOCK_SEC: float = 25.0
BATTLE_JUDGE_TIMEOUT_SEC: float = 25.0
BATTLE_SPECTATOR_WINDOW_SEC: float = 1800.0
BATTLE_SPECTATOR_MAX_RECIPIENTS: int = 25
BATTLE_VOICE_FALLBACK_MARKER: str = "[Голосовое сообщение — не удалось расшифровать]"

BATTLE_JUDGES: Tuple[str, ...] = ("cyberchad", "bunker_schizo", "oldfag_2007")
JUDGE_LABELS: Dict[str, str] = {
    "cyberchad": "Киберчед",
    "bunker_schizo": "Дежурный по 5G",
    "oldfag_2007": "Олдфаг-2007",
}
JUDGE_FALLBACK_VERDICTS: Dict[str, Tuple[str, ...]] = {
    "cyberchad": (
        "Оба пытались обосрать друг друга, но победитель хотя бы попал по клавиатуре и не захлебнулся в собственных соплях. Забирай банк, проигравший идёт умываться.",
        "Один высрал живой наезд с зубами, второй промямлил хуйню уровня школьного чата. Результат очевиден, заносите шекели победителю.",
    ),
    "bunker_schizo": (
        "Приём, эфир разобран. Второй кандидат выдал чистую методичку из соседнего отдела, а победитель хотя бы сбил сигнал вышки 5G. Протокол закрыт, банк уходит по назначению.",
        "Спектральный анализ панчей завершён. У одного помехи и палёная конспирация, у другого внятный удар по частоте. Забирай выигрыш, пока санитары не постучали.",
    ),
    "oldfag_2007": (
        "Двадцать лет смотрю на срачи, но сегодня один хотя бы не скатился в тухлую копипасту. Забирай банк, второй пусть полистает старые архивы и не позорится.",
        "Оба далеки от золотой эпохи, но победитель хотя бы выдал злость без вымученного пафоса. Приговор подписан, расходимся по веткам.",
    ),
}

_WHISPER_HALLUCINATIONS: Tuple[str, ...] = (
    "дима торжок",
    "dimatorzhok",
    "dima torzhok",
    "субтитры сделал",
    "редактор субтитров",
    "синецкая",
)
_TAG_RE = re.compile(r"<[^>]+>")
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class BattleDuel:
    battle_id: str
    board_id: str
    post_num: int
    challenger_id: int
    opponent_id: int
    stake: int
    excerpt: str
    created_at: float
    accept_expires_at: float
    submit_expires_at: float = 0.0
    stream: str = "ru"
    challenger_label: str = "Анон №1"
    opponent_label: str = "Анон №2"
    status: str = "pending"  # "pending" | "active" | "resolved"
    challenger_paid: int = 0
    opponent_paid: int = 0
    challenger_line: Optional[str] = None
    opponent_line: Optional[str] = None
    challenger_input_type: str = ""
    opponent_input_type: str = ""
    prompt_message_ids: set[Tuple[int, int]] = field(default_factory=set)
    cards: List[Tuple[int, int]] = field(default_factory=list)
    timer_task: Optional[asyncio.Task[Any]] = None
    resolved: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_active_battles: Dict[str, BattleDuel] = {}
_board_active_battle: Dict[str, str] = {}
_user_active_battle: Dict[int, str] = {}
_user_battle_cooldowns: Dict[int, float] = {}
_in_flight_battle_callers: Set[int] = set()
_state_lock = LazyLock()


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


async def _persist_battle_escrow(db: Any, battle: BattleDuel) -> None:
    stakes: Dict[str, int] = {}
    if battle.challenger_paid > 0:
        stakes[str(battle.challenger_id)] = int(battle.challenger_paid)
    if battle.opponent_paid > 0:
        stakes[str(battle.opponent_id)] = int(battle.opponent_paid)
    if not stakes:
        return
    now = time.time()
    payload = json.dumps({
        "battle_id": battle.battle_id,
        "board_id": battle.board_id,
        "post_num": battle.post_num,
        "stakes": stakes,
    }, ensure_ascii=False)
    await ensure_escrow_tables(db)
    await db.execute(
        """
        INSERT INTO ChaosEscrowState (engine, item_id, board_id, payload_json, created_at, updated_at)
        VALUES ('battle', ?, ?, ?, ?, ?)
        ON CONFLICT(engine, item_id) DO UPDATE SET
            payload_json = excluded.payload_json,
            updated_at = excluded.updated_at
        """,
        (battle.battle_id, battle.board_id, payload, battle.created_at, now),
    )


async def _delete_battle_escrow(db: Any, battle_id: str) -> None:
    try:
        await ensure_escrow_tables(db)
        await db.execute(
            "DELETE FROM ChaosEscrowState WHERE engine = 'battle' AND item_id = ?",
            (battle_id,),
        )
    except Exception as exc:
        logger.debug("battle: escrow delete skipped for %s: %s", battle_id, exc)


async def reconcile_stale_escrows(db: Any = None) -> int:
    """Refunds orphaned active battle stakes stored in ChaosEscrowState after crash/restart."""
    conn = db or await get_pool()
    async with db_transaction(conn):
        await ensure_escrow_tables(conn)
        async with conn.execute(
            "SELECT item_id, board_id, payload_json FROM ChaosEscrowState WHERE engine = 'battle'"
        ) as cur:
            rows = await cur.fetchall()
    if not rows:
        return 0

    async with _state_lock:
        live_ids = set(_active_battles.keys())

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
                "DELETE FROM ChaosEscrowState WHERE engine = 'battle' AND item_id = ?",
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
                        conn, uid, amt, "battle_refund",
                        f"Автовозврат ставки баттла #{item_id} после перезапуска",
                    )
                    refunded_entries += 1
    return refunded_entries


def _fmt_shekels(amount: int) -> str:
    return f"{int(amount):,}".replace(",", " ") + " ₪"


def _clean_text(raw: Any, max_chars: int = BATTLE_MAX_TEXT_CHARS) -> str:
    if not isinstance(raw, str):
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _strip_excerpt(raw: Any) -> str:
    text = ""
    if isinstance(raw, dict):
        text = str(raw.get("text") or raw.get("caption") or "")
    elif isinstance(raw, str):
        text = raw
    cleaned = _clean_text(text, max_chars=BATTLE_EXCERPT_MAX_CHARS)
    return cleaned or "(пост без текста)"


def _parse_stake_arg(raw_text: Optional[str]) -> Tuple[Optional[int], Optional[str]]:
    """Parses optional stake from '/battle [stake]'. Returns (stake, error_msg)."""
    if not isinstance(raw_text, str):
        return BATTLE_DEFAULT_STAKE, None
    parts = raw_text.strip().split()
    if len(parts) < 2:
        return BATTLE_DEFAULT_STAKE, None
    arg = parts[1].strip()
    if not re.fullmatch(r"\d+", arg):
        return None, (
            f"❌ Укажи целую ставку: <code>0</code> (товарищеский) или "
            f"от <code>{BATTLE_MIN_STAKE}</code> до <code>{BATTLE_MAX_STAKE}</code> ₪."
        )
    stake = int(arg)
    if stake != 0 and not (BATTLE_MIN_STAKE <= stake <= BATTLE_MAX_STAKE):
        return None, (
            f"❌ Ставка должна быть <code>0</code> (товарищеский) или "
            f"<code>{BATTLE_MIN_STAKE}–{BATTLE_MAX_STAKE}</code> ₪."
        )
    return stake, None


def _build_hub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Обновить статус", callback_data="battle:hub")],
        [
            InlineKeyboardButton(text="🎲 Тотализатор (/bet)", callback_data="bet:hub"),
            InlineKeyboardButton(text="⚖️ Суд (/court)", callback_data="court:info"),
        ],
    ])


def _build_challenge_keyboard(battle: BattleDuel) -> InlineKeyboardMarkup:
    bid = battle.battle_id
    accept_lbl = f"✅ Принять ({_fmt_shekels(battle.stake)})" if battle.stake > 0 else "✅ Принять (0 ₪)"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=accept_lbl, callback_data=f"battle:accept:{bid}"),
            InlineKeyboardButton(text="❌ Слиться", callback_data=f"battle:decline:{bid}"),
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
    cmd_hint: str = "/battle",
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


def _format_hub_text(board_id: str) -> str:
    now = time.time()
    bid = _board_active_battle.get(board_id)
    active = _active_battles.get(bid) if bid else None
    if active is not None and not active.resolved:
        phase = "ожидание принятия" if active.status == "pending" else "раунд панчей"
        deadline = active.accept_expires_at if active.status == "pending" else active.submit_expires_at
        rem_sec = max(0, int(deadline - now))
        status_line = (
            f"🔥 <b>Сейчас на арене:</b> пост <code>#{active.post_num}</code> · "
            f"ставка <b>{_fmt_shekels(active.stake)}</b> · {phase} ({rem_sec} сек.)"
        )
    else:
        status_line = "Арена свободна: на доске нет активных баттлов."

    return (
        f"🎤 <b>ГОЛОСОВОЙ БАТТЛ /{html.escape(board_id)}/ — ПРОЖАРКА 1 НА 1</b>\n\n"
        "Анонимная дуэль на панчах: записываешь <b>голосовое (ГС)</b> или кидаешь жёсткий текст "
        "(если микрофон сдох) — а <b>ИИ-судья</b> (Киберчед, Дежурный по 5G или Олдфаг-2007) слушает, "
        "ржёт, отдаёт банк победителю и <b>выкатывает голосовой вердикт в ленту!</b>\n\n"
        f"{status_line}\n\n"
        "<b>Как зарубиться (3 шага):</b>\n"
        f"1️⃣ Ответь <b>реплаем</b> на пост анона → <code>/battle {BATTLE_DEFAULT_STAKE}</code> "
        "(или <code>/battle 0</code> — чисто за респект)\n"
        f"2️⃣ Оппонент жмёт «✅ Принять» ({int(BATTLE_ACCEPT_SEC)} сек, если сольётся — возврат 100%)\n"
        f"3️⃣ У каждого <b>{int(BATTLE_SUBMIT_SEC)} сек</b> на 1 панч: ГС (расшифруем сами) или текст ≤{BATTLE_MAX_TEXT_CHARS} симв.\n\n"
        f"<i>Алиасы: <code>/баттл</code>, <code>/версус</code>, <code>/дуэль_гс</code> · "
        f"Ставка: <code>0</code> или <code>{BATTLE_MIN_STAKE}–{BATTLE_MAX_STAKE}</code> ₪ · "
        f"{int(BATTLE_BURN_RATE * 100)}% в Фонд Абу · оберег не спасает, решает только база!</i>"
    )


def _format_challenge_card(battle: BattleDuel) -> str:
    rem_sec = max(0, int(battle.accept_expires_at - time.time()))
    stake_line = (
        f"💰 <b>Ставка:</b> {_fmt_shekels(battle.stake)} с каждого "
        f"(банк {_fmt_shekels(battle.stake * 2)}, комиссия {int(BATTLE_BURN_RATE * 100)}% в Фонд Абу)"
        if battle.stake > 0
        else "🤝 <b>Формат:</b> товарищеский баттл (0 ₪ — чисто за респект)"
    )
    return (
        f"🎤 <b>ВЫЗОВ НА ГОЛОСОВОЙ БАТТЛ /{html.escape(battle.board_id)}/</b>\n"
        f"Дуэлянты: Анон №1 vs Анон №2 (пост <code>#{battle.post_num}</code>)\n"
        f"Повод: «{html.escape(battle.excerpt)}»\n"
        f"{stake_line}\n"
        f"На принятие: <b>{rem_sec // 60:02d}:{rem_sec % 60:02d}</b>\n\n"
        f"<i>Как это работает: жми «Принять» → кинь 1 панч ГС или текстом за {int(BATTLE_SUBMIT_SEC)} сек → "
        "ИИ-судья вынесет голосовой вердикт в тред! При отмене или таймауте — возврат 100%.</i>"
    )


def _format_closed_card(battle: BattleDuel, summary: Dict[str, Any]) -> str:
    outcome = summary.get("outcome", "expired")
    c_lbl = html.escape(battle.challenger_label or "Анон")
    o_lbl = html.escape(battle.opponent_label or "Анон")
    labels = {
        "challenger": f"🏆 Победил {c_lbl}",
        "opponent": f"🏆 Победил {o_lbl}",
        "declined": "❌ Вызов отклонён (возврат 100%)",
        "expired": "⏳ Время принятия истекло (возврат 100%)",
        "no_submissions": "🤷 Никто не сдал панч (возврат 100%)",
        "shutdown": "🛑 Баттл прерван (возврат 100%)",
    }
    status_label = labels.get(outcome, "🏁 Баттл завершён")
    return (
        f"🎤 <b>БАТТЛ #{battle.post_num} ЗАКРЫТ</b>\n"
        f"Итог: <b>{status_label}</b> · Ставка: {_fmt_shekels(battle.stake)}"
    )


def _format_result_card(battle: BattleDuel, summary: Dict[str, Any]) -> str:
    outcome = summary["outcome"]
    safe_board = html.escape(battle.board_id)
    judge_id = summary.get("judge_id") or "cyberchad"
    judge_label = JUDGE_LABELS.get(judge_id, "Киберчед")
    c_lbl = html.escape(battle.challenger_label or "Анон")
    o_lbl = html.escape(battle.opponent_label or "Анон")
    c_line = html.escape(battle.challenger_line or "(не сдано)")
    o_line = html.escape(battle.opponent_line or "(не сдано)")
    total_pot = int(summary.get("total_pot", 0))
    payout = int(summary.get("payout", 0))
    abu_burn = int(summary.get("abu_burn", 0))
    verdict = html.escape(summary.get("verdict") or "")

    if outcome == "no_submissions":
        header = f"🤷 <b>БАТТЛ /{safe_board}/: НЕЯВКА ОБЕИХ СТОРОН</b>"
        money_line = (
            f"↩️ <b>Возврат 100%:</b> {_fmt_shekels(total_pot)} возвращены обоим участникам."
            if total_pot > 0
            else "🤝 Товарищеский баттл (0 ₪) закрыт без победителя."
        )
        verdict_block = f"\n💬 <b>Судья ({judge_label}):</b> {verdict}" if verdict else ""
    else:
        winner_tag = c_lbl if outcome == "challenger" else o_lbl
        reason_tag = " (техническая победа)" if summary.get("forfeit") else ""
        header = f"🏆 <b>БАТТЛ /{safe_board}/: ПОБЕДИЛ {winner_tag}{reason_tag}!</b>"
        if total_pot > 0:
            money_line = (
                f"💰 <b>Банк:</b> {_fmt_shekels(total_pot)} → "
                f"выплата <b>{_fmt_shekels(payout)}</b> · "
                f"🔥 <b>{_fmt_shekels(abu_burn)}</b> в Фонд Абу."
            )
        else:
            money_line = "🤝 Товарищеский баттл (0 ₪) — победа за респект!"
        verdict_block = f"\n\n🎙 <b>Вердикт ({judge_label}):</b> «{verdict}»" if verdict else ""

    amulet_note = ""
    if summary.get("loser_had_amulet"):
        amulet_note = "\n🧿 <i>У проигравшего был Оберег от Киберчеда, но в баттле решает только панч!</i>"

    return (
        f"{header}\n"
        f"Пост-повод: <code>#{battle.post_num}</code>\n"
        f"<b>{c_lbl}:</b> «{c_line}»\n"
        f"<b>{o_lbl}:</b> «{o_line}»\n"
        f"{money_line}{verdict_block}{amulet_note}\n"
        f"<i>Есть чё ответить? Реплай на пост → <code>/battle {BATTLE_DEFAULT_STAKE}</code> (или <code>/battle 0</code> за респект).</i>"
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
        logger.debug("battle: failed to read is_isolated for %s: %s", user_id, exc)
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
        logger.debug("battle: batch is_isolated lookup failed: %s", exc)
    return isolated


async def _resolve_post_by_num(post_num: int, board_id: Optional[str] = None) -> Tuple[Optional[int], Optional[int], Optional[Dict[str, Any]]]:
    """Resolves (post_num, author_id, post_data) directly by post_num for 1-tap battle:quick."""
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
        logger.debug("battle: memory post_num lookup failed for #%s: %s", post_num, exc)

    if post_data is None or author_id is None:
        try:
            db_post = await get_post_by_num(int(post_num))
            if isinstance(db_post, dict):
                if board_id is None or db_post.get("board_id") == board_id:
                    post_data = db_post
                    if db_post.get("author_id") is not None:
                        author_id = int(db_post["author_id"])
        except Exception as exc:
            logger.debug("battle: DB post_num lookup failed for #%s: %s", post_num, exc)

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
            logger.debug("battle: shadow post check skipped for #%s: %s", post_num, exc)
    return int(post_num), author_id, post_data


async def _broadcast_battle_start_notice(bot: Any, battle: BattleDuel) -> None:
    """Compact silent spectator ping to hottest 30m non-isolated posters when a battle goes live."""
    if not bot:
        return
    try:
        db = await get_pool()
        cutoff = time.time() - BATTLE_SPECTATOR_WINDOW_SEC
        exclude_ids = {battle.challenger_id, battle.opponent_id} | set(AI_AUTHOR_IDS)
        recent_uids: List[int] = []
        async with db.execute(
            "SELECT author_id, MAX(timestamp) AS last_ts FROM Posts "
            "WHERE board_id = ? AND timestamp >= ? AND author_id > 0 AND IFNULL(is_shadow, 0) = 0 "
            "GROUP BY author_id ORDER BY last_ts DESC",
            (battle.board_id, cutoff),
        ) as cur:
            for row in await cur.fetchall():
                if row and row[0] is not None:
                    uid = int(row[0])
                    if uid > 0 and uid not in exclude_ids and not is_mimicry_uid(uid):
                        recent_uids.append(uid)
        if not recent_uids:
            return
        isolated_ids = await _get_isolated_user_ids_db(db, recent_uids)
        recipients = [uid for uid in recent_uids if uid not in isolated_ids][:BATTLE_SPECTATOR_MAX_RECIPIENTS]
        pot_str = _fmt_shekels(battle.challenger_paid + battle.opponent_paid)
        text = (
            f"🎤 <b>В /{html.escape(battle.board_id)}/ начался баттл #{battle.post_num}!</b>\n"
            f"На кону: <b>{pot_str}</b> · Раунд панчей: {int(BATTLE_SUBMIT_SEC)} сек."
        )
        for uid in recipients:
            if battle.resolved:
                break
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=text,
                    parse_mode="HTML",
                    disable_notification=True,
                )
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(float(exc.retry_after), 2.0))
            except (TelegramForbiddenError, TelegramBadRequest):
                pass
            except Exception as exc:
                logger.debug("battle: spectator push failed for %s: %s", uid, exc)
            await asyncio.sleep(0.05)
    except Exception as exc:
        logger.debug("battle: spectator notice error for %s: %s", battle.battle_id, exc)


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
        logger.debug("battle: memory reply lookup failed: %s", exc)

    if not post_num or author_id is None:
        try:
            info = await get_post_info_by_copy(chat_id, reply_mid)
            if info:
                post_num, raw_author = info
                author_id = int(raw_author) if raw_author is not None else None
        except Exception as exc:
            logger.debug("battle: DB copy reply lookup failed: %s", exc)

    if post_num and (post_data is None or author_id is None):
        try:
            db_post = await get_post_by_num(post_num)
            if isinstance(db_post, dict):
                post_data = db_post
                if author_id is None and db_post.get("author_id") is not None:
                    author_id = int(db_post["author_id"])
        except Exception as exc:
            logger.debug("battle: DB post lookup failed for #%s: %s", post_num, exc)

    return post_num, author_id, post_data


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
        logger.debug("battle: GLOBAL_BOTS lookup failed: %s", exc)
    try:
        from common.bot_pool import global_bot_pool

        if global_bot_pool is not None:
            return global_bot_pool.get_main_bot()
    except Exception as exc:
        logger.debug("battle: global_bot_pool lookup failed: %s", exc)
    return None


async def _edit_battle_cards(
    bot: Any,
    cards: List[Tuple[int, int]],
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup],
) -> None:
    if not bot or not cards:
        return
    seen: set[Tuple[int, int]] = set()
    for chat_id, msg_id in cards:
        pair = (int(chat_id), int(msg_id))
        if pair in seen:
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
            logger.debug("battle: rate limit editing card %s: %ss", pair, exc.retry_after)
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        except Exception as exc:
            logger.debug("battle: failed to edit card %s: %s", pair, exc)


async def _pop_battle_registries(battle: BattleDuel) -> None:
    async with _state_lock:
        _active_battles.pop(battle.battle_id, None)
        if _board_active_battle.get(battle.board_id) == battle.battle_id:
            _board_active_battle.pop(battle.board_id, None)
        for uid in (battle.challenger_id, battle.opponent_id):
            if _user_active_battle.get(uid) == battle.battle_id:
                _user_active_battle.pop(uid, None)


def _heuristic_pick_winner(battle: BattleDuel) -> str:
    """Deterministic fallback scoring by unique words and substantive length."""
    def _score(line: str) -> Tuple[int, int]:
        if not line or line == BATTLE_VOICE_FALLBACK_MARKER:
            return (0, 0)
        words = re.findall(r"[а-яёa-z0-9]{2,}", line.lower())
        return (len(set(words)) * 3 + min(len(line), 260) // 10, len(line))

    sc_c = _score(battle.challenger_line or "")
    sc_o = _score(battle.opponent_line or "")
    if sc_c > sc_o:
        return "challenger"
    if sc_o > sc_c:
        return "opponent"
    digest = hashlib.sha256(
        f"{battle.battle_id}:{battle.challenger_line}:{battle.opponent_line}".encode("utf-8")
    ).digest()
    return "challenger" if (digest[0] % 2 == 0) else "opponent"


def _swap_anon_numbers_in_verdict(verdict: str) -> str:
    return re.sub(
        r"(?i)(анон(?:а|у|е|ом)?)\s*№\s*([12])",
        lambda m: f"{m.group(1)} №{'2' if m.group(2) == '1' else '1'}",
        verdict,
    )


async def _judge_duel_with_llm(battle: BattleDuel, judge_id: str) -> Tuple[str, str]:
    """Asks judge persona for strict JSON verdict with randomized blind order; falls back deterministically."""
    judge_label = JUDGE_LABELS.get(judge_id, "Киберчед")
    swapped = bool(secrets.randbelow(2))
    first_line = battle.opponent_line if swapped else battle.challenger_line
    second_line = battle.challenger_line if swapped else battle.opponent_line
    prompt = (
        f"Ты — судья голосового баттла /b/ ({judge_label}). Оцени два анонимных панча по жёсткости, "
        f"оригинальности и чёрному юмору. Ответь СТРОГО валидным JSON без markdown-обёрток: "
        f'{{"winner": "challenger" или "opponent", "verdict": "<жёсткий дерзкий вердикт на русском до 400 симв.>"}}. '
        f"Без HTML, без реальных имён и ID — только 'Анон №1' и 'Анон №2'."
    )
    payload = (
        f"Повод (пост #{battle.post_num}): {battle.excerpt}\n"
        f"Анон №1 (challenger): {first_line}\n"
        f"Анон №2 (opponent): {second_line}"
    )
    try:
        from summarize import summarize_text_with_hf

        raw = await asyncio.wait_for(
            summarize_text_with_hf(prompt, payload, model_preference="persona", output_format="text"),
            timeout=BATTLE_JUDGE_TIMEOUT_SEC,
        )
        if isinstance(raw, str) and raw.strip() and "Нейронка сдохла" not in raw:
            match = _JSON_OBJ_RE.search(raw)
            if match:
                parsed = json.loads(match.group(0))
                winner = str(parsed.get("winner") or "").strip().lower()
                verdict = _clean_text(parsed.get("verdict") or "", max_chars=420)
                if winner in ("challenger", "opponent") and len(verdict) >= 12:
                    if swapped:
                        winner = "opponent" if winner == "challenger" else "challenger"
                        verdict = _swap_anon_numbers_in_verdict(verdict)
                    return winner, verdict
    except Exception as exc:
        logger.warning("battle: LLM judge failed for %s: %s", battle.battle_id, exc)

    winner = _heuristic_pick_winner(battle)
    fallback_pool = JUDGE_FALLBACK_VERDICTS.get(judge_id, JUDGE_FALLBACK_VERDICTS["cyberchad"])
    return winner, random.choice(fallback_pool)


async def _transcribe_voice_for_battle(bot: Any, message: types.Message) -> str:
    """Downloads a voice message and transcribes via Groq Whisper with safe fallback marker."""
    voice = getattr(message, "voice", None)
    if not bot or not voice:
        return BATTLE_VOICE_FALLBACK_MARKER
    file_id = getattr(voice, "file_id", None)
    duration = int(getattr(voice, "duration", 0) or 0)
    file_size = int(getattr(voice, "file_size", 0) or 0)
    if not file_id or duration <= 0 or duration > BATTLE_MAX_VOICE_DURATION_SEC:
        return BATTLE_VOICE_FALLBACK_MARKER
    if file_size > BATTLE_MAX_VOICE_BYTES:
        return BATTLE_VOICE_FALLBACK_MARKER

    audio_bytes = b""
    try:
        file_info = await asyncio.wait_for(bot.get_file(file_id), timeout=BATTLE_STT_TIMEOUT_SEC)
        if file_info and getattr(file_info, "file_path", None):
            stream_io = await asyncio.wait_for(
                bot.download_file(file_info.file_path),
                timeout=BATTLE_STT_TIMEOUT_SEC,
            )
            raw = stream_io.read() if hasattr(stream_io, "read") else stream_io.getvalue()
            if isinstance(raw, (bytes, bytearray)):
                audio_bytes = bytes(raw)
    except asyncio.TimeoutError:
        logger.warning("battle: voice download timed out (%s) after %.1fs", file_id, BATTLE_STT_TIMEOUT_SEC)
        return BATTLE_VOICE_FALLBACK_MARKER
    except Exception as exc:
        logger.warning("battle: voice download failed (%s): %s", file_id, exc)
        return BATTLE_VOICE_FALLBACK_MARKER

    if len(audio_bytes) < 32 or len(audio_bytes) > BATTLE_MAX_VOICE_BYTES:
        return BATTLE_VOICE_FALLBACK_MARKER

    try:
        from common.token_pool import groq_pool
        from summarize import get_shared_http_client

        tokens = (groq_pool.get_all_active_tokens() if hasattr(groq_pool, "get_all_active_tokens") else []) or []
        if not tokens and os.getenv("GROQ_API_KEY"):
            tokens = [os.getenv("GROQ_API_KEY") or ""]

        client = get_shared_http_client()
        deadline = time.monotonic() + BATTLE_STT_WALL_CLOCK_SEC
        for token in tokens:
            if not token:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                logger.warning("battle: STT wall-clock budget (%.1fs) exhausted", BATTLE_STT_WALL_CLOCK_SEC)
                break
            per_req_timeout = min(BATTLE_STT_TIMEOUT_SEC, remaining)
            try:
                resp = await asyncio.wait_for(
                    client.post(
                        "https://api.groq.com/openai/v1/audio/transcriptions",
                        headers={"Authorization": f"Bearer {token}"},
                        files={"file": ("speech.ogg", audio_bytes, "audio/ogg")},
                        data={
                            "model": "whisper-large-v3-turbo",
                            "response_format": "json",
                            "prompt": "Разговорная речь на русском языке, без субтитров и титров.",
                        },
                        timeout=per_req_timeout,
                    ),
                    timeout=per_req_timeout,
                )
                if resp.status_code == 200:
                    cand = _clean_text((resp.json() or {}).get("text") or "", max_chars=BATTLE_MAX_TEXT_CHARS)
                    if cand and not any(h in cand.lower() for h in _WHISPER_HALLUCINATIONS):
                        return cand
                    return BATTLE_VOICE_FALLBACK_MARKER
                if resp.status_code == 429 and hasattr(groq_pool, "penalize_token"):
                    groq_pool.penalize_token(token, 90.0, model="whisper-large-v3-turbo")
                elif resp.status_code in (401, 403) and hasattr(groq_pool, "ban_token"):
                    groq_pool.ban_token(token)
            except asyncio.TimeoutError:
                logger.warning("battle: Groq STT timed out after %.1fs", per_req_timeout)
            except Exception as exc:
                logger.warning("battle: Groq STT attempt failed: %s", exc)
    except Exception as exc:
        logger.warning("battle: STT pipeline error: %s", exc)

    return BATTLE_VOICE_FALLBACK_MARKER


async def _post_battle_result_to_board(bot: Any, battle: BattleDuel, summary: Dict[str, Any]) -> None:
    """Posts anonymized battle result card and best-effort judge voice verdict."""
    if not bot:
        return
    from post_processor import process_new_post
    from shared_state import NewPostParams

    judge_id = summary.get("judge_id") or "cyberchad"
    card_text = _format_result_card(battle, summary)
    try:
        await process_new_post(NewPostParams(
            bot_instance=bot,
            board_id=battle.board_id,
            user_id=0,
            content={
                "type": "text",
                "text": card_text,
                "is_system_message": True,
                "is_ai": True,
                "persona_id": judge_id,
                "archive_allowed": True,
            },
            reply_to_post=battle.post_num,
            is_shadow_muted=False,
            stream=battle.stream,
        ))
    except Exception as exc:
        logger.error("battle: failed to post result card for %s: %s", battle.battle_id, exc, exc_info=True)

    verdict = str(summary.get("verdict") or "").strip()
    if not verdict or summary.get("outcome") in ("expired", "declined", "shutdown"):
        return
    try:
        from common.tts_engine import synthesize_cyberchad_voice_with_meta

        voice_res = await synthesize_cyberchad_voice_with_meta(
            verdict,
            persona_id=judge_id,
            allow_female_fallback=False,
            max_tts_chars=450,
        )
        voice_bytes = voice_res[0] if isinstance(voice_res, tuple) else voice_res
        if voice_bytes:
            judge_label = JUDGE_LABELS.get(judge_id, "Киберчед")
            await process_new_post(NewPostParams(
                bot_instance=bot,
                board_id=battle.board_id,
                user_id=0,
                content={
                    "type": "voice",
                    "voice_bytes": voice_bytes,
                    "caption": f"🎙 <b>Вердикт баттла ({judge_label}, пост #{battle.post_num})</b>",
                    "text": verdict,
                    "transcription": verdict,
                    "roast_text": verdict,
                    "is_system_message": True,
                    "is_ai": True,
                    "persona_id": judge_id,
                    "archive_allowed": True,
                },
                reply_to_post=battle.post_num,
                is_shadow_muted=False,
                stream=battle.stream,
            ))
    except Exception as exc:
        logger.warning("battle: judge voice verdict failed for %s: %s", battle.battle_id, exc)


async def resolve_battle(battle_id: str, bots: Any = None) -> Optional[Dict[str, Any]]:
    """
    Idempotently resolves a battle duel (pending expiry, forfeit, double no-show,
    or full AI judge verdict), settles stakes atomically, edits cards, and posts results.
    """
    async with _state_lock:
        battle = _active_battles.get(battle_id)
    if battle is None:
        return None

    timer_to_cancel: Optional[asyncio.Task[Any]] = None
    cards_snapshot: List[Tuple[int, int]] = []
    async with battle.lock:
        if battle.resolved:
            return None
        prev_status = battle.status
        timer_to_cancel = battle.timer_task
        cards_snapshot = list(battle.cards)
        c_line = battle.challenger_line
        o_line = battle.opponent_line
        c_paid = battle.challenger_paid
        o_paid = battle.opponent_paid

        total_pot = c_paid + o_paid
        summary: Dict[str, Any] = {
            "battle_id": battle.battle_id,
            "board_id": battle.board_id,
            "post_num": battle.post_num,
            "outcome": "expired",
            "winner_id": None,
            "loser_id": None,
            "judge_id": None,
            "verdict": "",
            "forfeit": False,
            "loser_had_amulet": False,
            "total_pot": total_pot,
            "payout": 0,
            "abu_burn": 0,
            "refunds": {},
        }

        if prev_status == "pending":
            summary["outcome"] = "expired"
            refunds: Dict[int, int] = {}
            if c_paid > 0:
                refunds[battle.challenger_id] = c_paid
            if o_paid > 0:
                refunds[battle.opponent_id] = o_paid
            summary["refunds"] = refunds
        elif c_line is None and o_line is None:
            summary["outcome"] = "no_submissions"
            summary["judge_id"] = random.choice(BATTLE_JUDGES)
            summary["verdict"] = "Никто не явился на сцену. Касса возвращает шекели полностью."
            refunds = {}
            if c_paid > 0:
                refunds[battle.challenger_id] = c_paid
            if o_paid > 0:
                refunds[battle.opponent_id] = o_paid
            summary["refunds"] = refunds
        elif c_line == BATTLE_VOICE_FALLBACK_MARKER and o_line == BATTLE_VOICE_FALLBACK_MARKER:
            summary["outcome"] = "no_submissions"
            summary["judge_id"] = random.choice(BATTLE_JUDGES)
            summary["verdict"] = "Оба голосовых не расшифровались — расходимся, ставки вернули полностью."
            refunds = {}
            if c_paid > 0:
                refunds[battle.challenger_id] = c_paid
            if o_paid > 0:
                refunds[battle.opponent_id] = o_paid
            summary["refunds"] = refunds
        elif c_line is not None and o_line is None:
            summary["outcome"] = "challenger"
            summary["winner_id"] = battle.challenger_id
            summary["loser_id"] = battle.opponent_id
            summary["forfeit"] = True
            summary["judge_id"] = random.choice(BATTLE_JUDGES)
            summary["verdict"] = "Анон №2 слился и не сдал панч вовремя. Техническая победа уходит Анону №1!"
        elif o_line is not None and c_line is None:
            summary["outcome"] = "opponent"
            summary["winner_id"] = battle.opponent_id
            summary["loser_id"] = battle.challenger_id
            summary["forfeit"] = True
            summary["judge_id"] = random.choice(BATTLE_JUDGES)
            summary["verdict"] = "Анон №1 сам бросил вызов и зассал сдать панч. Техническая победа уходит Анону №2!"
        else:
            judge_id = random.choice(BATTLE_JUDGES)
            winner_side, verdict = await _judge_duel_with_llm(battle, judge_id)
            summary["outcome"] = winner_side
            summary["judge_id"] = judge_id
            summary["verdict"] = verdict
            summary["winner_id"] = battle.challenger_id if winner_side == "challenger" else battle.opponent_id
            summary["loser_id"] = battle.opponent_id if winner_side == "challenger" else battle.challenger_id

        loser_id = summary.get("loser_id")
        if loser_id:
            try:
                from ai_manager import check_user_has_cyberchad_amulet

                summary["loser_had_amulet"] = bool(await check_user_has_cyberchad_amulet(loser_id, battle.board_id))
            except Exception as exc:
                logger.debug("battle: amulet flavor check failed for %s: %s", loser_id, exc)

        db = await get_pool()
        if summary["refunds"]:
            async with db_transaction(db):
                for uid, amt in summary["refunds"].items():
                    if amt > 0:
                        await add_user_global_balance(db, uid, battle.board_id, amt)
                        await record_user_transaction(
                            db, uid, amt, "battle_refund",
                            f"Возврат ставки баттла #{battle.battle_id} ({summary['outcome']})",
                        )
                await _delete_battle_escrow(db, battle.battle_id)
        elif summary["winner_id"] is not None and total_pot > 0:
            burn = int(total_pot * BATTLE_BURN_RATE)
            payout = total_pot - burn
            abu_burn = burn + (total_pot - payout - burn)
            summary["payout"] = payout
            summary["abu_burn"] = abu_burn
            async with db_transaction(db):
                if payout > 0:
                    await add_user_global_balance(db, int(summary["winner_id"]), battle.board_id, payout)
                    await record_user_transaction(
                        db, int(summary["winner_id"]), payout, "battle_win",
                        f"Победа в баттле #{battle.battle_id}",
                    )
                if abu_burn > 0:
                    await add_to_abu_fund(db, abu_burn, donor_id=0, reason=f"battle_burn:{battle.battle_id}")
                await _delete_battle_escrow(db, battle.battle_id)
        else:
            await _delete_battle_escrow(db, battle.battle_id)

        battle.resolved = True
        battle.status = "resolved"
        battle.timer_task = None
        c_iso = await _is_user_isolated_db(db, battle.challenger_id)
        o_iso = await _is_user_isolated_db(db, battle.opponent_id)
        battle.challenger_label = _format_public_label(battle.challenger_id, is_isolated=c_iso)
        battle.opponent_label = _format_public_label(battle.opponent_id, is_isolated=o_iso)

    await _pop_battle_registries(battle)
    if timer_to_cancel is not None and timer_to_cancel is not asyncio.current_task() and not timer_to_cancel.done():
        timer_to_cancel.cancel()

    bot = _resolve_bot_for_board(battle.board_id, bots=bots)
    if bot is not None:
        await _edit_battle_cards(bot, cards_snapshot, _format_closed_card(battle, summary), reply_markup=None)
        if prev_status == "active":
            await _post_battle_result_to_board(bot, battle, summary)

    return summary


async def _run_battle_timer(battle_id: str, duration_sec: float, bots: Any = None) -> None:
    try:
        await asyncio.sleep(max(0.0, float(duration_sec)))
        await resolve_battle(battle_id, bots=bots)
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.error("battle: timer failed for %s: %s", battle_id, exc, exc_info=True)


async def refund_all_active_battles() -> int:
    """
    Cancels all active battle timers, clears registries, and refunds every
    deducted stake atomically during graceful shutdown. Returns refunded stake count.
    """
    async with _state_lock:
        battles = list(_active_battles.values())
        _active_battles.clear()
        _board_active_battle.clear()
        _user_active_battle.clear()

    if not battles:
        return 0

    db = await get_pool()
    refunded_count = 0
    for battle in battles:
        timer_to_cancel: Optional[asyncio.Task[Any]] = None
        async with battle.lock:
            if battle.resolved:
                continue
            battle.resolved = True
            battle.status = "resolved"
            timer_to_cancel = battle.timer_task
            battle.timer_task = None
            stakes = [
                (battle.challenger_id, battle.challenger_paid),
                (battle.opponent_id, battle.opponent_paid),
            ]
            to_refund = [(uid, amt) for uid, amt in stakes if amt > 0]
            if to_refund:
                try:
                    async with db_transaction(db):
                        for uid, amt in to_refund:
                            await add_user_global_balance(db, uid, battle.board_id, amt)
                            await record_user_transaction(
                                db, uid, amt, "battle_refund",
                                f"Возврат ставки баттла #{battle.battle_id}: остановка бота",
                            )
                            refunded_count += 1
                        await _delete_battle_escrow(db, battle.battle_id)
                except Exception as exc:
                    logger.error("battle: shutdown refund failed for %s: %s", battle.battle_id, exc, exc_info=True)

        if timer_to_cancel is not None and timer_to_cancel is not asyncio.current_task() and not timer_to_cancel.done():
            timer_to_cancel.cancel()

    return refunded_count


def _has_real_photo(message: Any) -> bool:
    raw_photo = getattr(message, "photo", None)
    return isinstance(raw_photo, (list, tuple)) and len(raw_photo) > 0


def _has_real_sticker(message: Any) -> bool:
    sticker = getattr(message, "sticker", None)
    return sticker is not None and isinstance(getattr(sticker, "file_id", None), str)


def _has_real_file_media(message: Any, attr_name: str) -> bool:
    obj = getattr(message, attr_name, None)
    return obj is not None and isinstance(getattr(obj, "file_id", None), str)


class IsActiveBattleReplyFilter(BaseFilter):
    """Matches ONLY non-command replies by an active battler to a stored battle prompt message."""

    async def __call__(self, message: types.Message) -> bool:
        user = getattr(message, "from_user", None)
        reply = getattr(message, "reply_to_message", None)
        if not user or not reply:
            return False
        raw_text = getattr(message, "text", None)
        if isinstance(raw_text, str) and raw_text.strip().startswith("/"):
            return False
        raw_caption = getattr(message, "caption", None)
        if isinstance(raw_caption, str) and raw_caption.strip().startswith("/"):
            return False
        has_voice = getattr(message, "voice", None) is not None
        has_video_note = getattr(message, "video_note", None) is not None
        has_audio = getattr(message, "audio", None) is not None
        has_photo = _has_real_photo(message)
        has_sticker = _has_real_sticker(message)
        has_animation = _has_real_file_media(message, "animation")
        has_document = _has_real_file_media(message, "document")
        has_text = isinstance(raw_text, str) and bool(raw_text.strip())
        has_caption = isinstance(raw_caption, str) and bool(raw_caption.strip())
        if not (has_voice or has_video_note or has_audio or has_photo or has_sticker or has_animation or has_document or has_text or has_caption):
            return False
        uid = user.id
        reply_chat = getattr(reply, "chat", None)
        reply_mid = getattr(reply, "message_id", None)
        if not reply_chat or reply_mid is None:
            return False
        async with _state_lock:
            bid = _user_active_battle.get(uid)
            battle = _active_battles.get(bid) if bid else None
        if battle is None or battle.resolved or battle.status != "active":
            return False
        if time.time() >= battle.submit_expires_at:
            return False
        if (reply_chat.id, reply_mid) not in battle.prompt_message_ids:
            return False
        if uid == battle.challenger_id:
            return battle.challenger_line is None
        if uid == battle.opponent_id:
            return battle.opponent_line is None
        return False


async def _record_battle_submission(
    message: types.Message,
    battle: BattleDuel,
    uid: int,
    text: str,
    input_type: str,
) -> None:
    cleaned = _clean_text(text, max_chars=BATTLE_MAX_TEXT_CHARS)
    if not cleaned:
        await message.reply("❌ Пустой панч не принимается. Отправь текст или голосовое сообщение.")
        return

    both_ready = False
    already_submitted = False
    closed = False
    async with battle.lock:
        if battle.resolved or battle.status != "active" or time.time() >= battle.submit_expires_at:
            closed = True
        elif uid == battle.challenger_id:
            if battle.challenger_line is not None:
                already_submitted = True
            else:
                battle.challenger_line = cleaned
                battle.challenger_input_type = input_type
                both_ready = battle.opponent_line is not None
        elif uid == battle.opponent_id:
            if battle.opponent_line is not None:
                already_submitted = True
            else:
                battle.opponent_line = cleaned
                battle.opponent_input_type = input_type
                both_ready = battle.challenger_line is not None
        else:
            return

    if closed:
        await message.reply("⏳ Время подачи панчей уже вышло.")
        return
    if already_submitted:
        await message.reply("⛔ Твой панч уже принят — жди вердикта судьи!")
        return

    if both_ready:
        await message.reply("🔥 Оба панча приняты! Судья уже слушает и выносит вердикт…")
        await resolve_battle(battle.battle_id, bots=message.bot)
    else:
        await message.reply("✅ Панч принят! Ждём ответ оппонента…")


async def _create_battle_challenge(
    *,
    bot: Any,
    db: Any,
    b_id: str,
    caller_id: int,
    post_num: int,
    opponent_id: int,
    post_data: Optional[Dict[str, Any]],
    stake: int,
    fallback_text: str = "",
    stream: str = "ru",
) -> Tuple[Optional[BattleDuel], Optional[str]]:
    """Validates gates, deducts stake FIRST, then registers BattleDuel (no dangling state)."""
    if opponent_id == caller_id:
        return None, "❌ Нельзя вызывать на баттл самого себя."

    if (
        opponent_id in AI_AUTHOR_IDS
        or opponent_id <= 0
        or is_mimicry_uid(opponent_id)
        or (bot is not None and opponent_id == getattr(bot, "id", None))
        or is_ai_authored_post(post_data)
    ):
        return None, "❌ Нельзя вызывать на баттл ИИ или системные посты."

    if await _is_user_isolated_db(db, opponent_id):
        return None, "❌ Этот анон сейчас недоступен для вызова на баттл."

    opp_pub_muted, opp_shadow_muted = await _check_mute_state(db, opponent_id, b_id)
    if opp_pub_muted:
        return None, "🔇 Этот анон сейчас в муте и не может принять вызов на баттл."
    if opp_shadow_muted:
        return None, "❌ Этот анон сейчас недоступен для вызова на баттл."

    challenger_label = _format_public_label(caller_id, is_isolated=False)
    opponent_label = _format_public_label(opponent_id, is_isolated=False)
    now = time.time()
    async with _state_lock:
        if caller_id in _in_flight_battle_callers:
            return None, "⏳ Вызов уже оформляется — не жми дважды."
        existing_bid = _board_active_battle.get(b_id)
        existing = _active_battles.get(existing_bid) if existing_bid else None
        if existing is not None and not existing.resolved:
            return None, f"🎤 На /{html.escape(b_id)}/ уже идёт баттл по посту <code>#{existing.post_num}</code>. Дождись финала!"
        if caller_id in _user_active_battle or opponent_id in _user_active_battle:
            return None, "⏳ Один из участников уже занят в другом баттле."
        last_cd = _user_battle_cooldowns.get(caller_id, 0.0)
        if now - last_cd < BATTLE_USER_COOLDOWN_SEC:
            rem = int(BATTLE_USER_COOLDOWN_SEC - (now - last_cd))
            return None, f"⏳ Кулдаун на вызов: подожди ещё {rem // 60} мин. {rem % 60} сек."

        battle_id = secrets.token_hex(4)
        while battle_id in _active_battles:
            battle_id = secrets.token_hex(4)
        _in_flight_battle_callers.add(caller_id)

    try:
        excerpt = _strip_excerpt(post_data.get("content") if isinstance(post_data, dict) else None)
        if excerpt == "(пост без текста)" and fallback_text:
            excerpt = _strip_excerpt(fallback_text)

        battle = BattleDuel(
            battle_id=battle_id,
            board_id=b_id,
            post_num=int(post_num),
            challenger_id=int(caller_id),
            opponent_id=int(opponent_id),
            stake=int(stake),
            excerpt=excerpt,
            created_at=now,
            accept_expires_at=now + BATTLE_ACCEPT_SEC,
            stream=stream or "ru",
            challenger_label=challenger_label,
            opponent_label=opponent_label,
        )

        if stake > 0:
            deduct_ok = False
            new_bal = 0.0
            async with db_transaction(db):
                deduct_ok, new_bal = await deduct_user_global_balance(db, caller_id, b_id, stake)
                if deduct_ok:
                    await record_user_transaction(
                        db, caller_id, -stake, "battle_bet",
                        f"Ставка вызова в баттле #{battle_id}",
                    )
                    battle.challenger_paid = stake
                    try:
                        await _persist_battle_escrow(db, battle)
                    except Exception:
                        battle.challenger_paid = 0
                        raise
            if not deduct_ok:
                return None, f"❌ Недостаточно шекелей! Нужно {_fmt_shekels(stake)} (баланс: {int(new_bal)} ₪)."

        conflict_err: Optional[str] = None
        async with _state_lock:
            existing_bid = _board_active_battle.get(b_id)
            existing = _active_battles.get(existing_bid) if existing_bid else None
            if existing is not None and not existing.resolved:
                conflict_err = f"🎤 На /{html.escape(b_id)}/ уже идёт баттл по посту <code>#{existing.post_num}</code>. Дождись финала!"
            elif caller_id in _user_active_battle or opponent_id in _user_active_battle:
                conflict_err = "⏳ Один из участников уже занят в другом баттле."
            else:
                _active_battles[battle_id] = battle
                _board_active_battle[b_id] = battle_id
                _user_active_battle[caller_id] = battle_id
                _user_active_battle[opponent_id] = battle_id
                _user_battle_cooldowns[caller_id] = now

        if conflict_err is not None:
            if battle.challenger_paid > 0:
                async with db_transaction(db):
                    await add_user_global_balance(db, caller_id, b_id, battle.challenger_paid)
                    await record_user_transaction(
                        db, caller_id, battle.challenger_paid, "battle_refund",
                        f"Отмена дубля баттла #{battle_id}",
                    )
                    await _delete_battle_escrow(db, battle_id)
            return None, conflict_err

        return battle, None
    finally:
        async with _state_lock:
            _in_flight_battle_callers.discard(caller_id)


@battle_router.message(Command("battle", "баттл", "версус", "дуэль_гс", ignore_case=True, ignore_mention=True))
async def cmd_battle(message: types.Message, board_id: Optional[str] = None, stream: str = "ru") -> None:
    """Shows the /battle hub or initiates an anonymous 1v1 roast duel as a reply."""
    b_id = board_id or "b"
    caller = message.from_user
    if not caller:
        return
    caller_id = caller.id

    db = await get_pool()
    if await _is_user_isolated_db(db, caller_id):
        await message.reply("🧘 В режиме самоизоляции баттлы недоступны.")
        return

    is_public_muted, is_shadow_muted = await _check_mute_state(db, caller_id, b_id)
    if is_public_muted:
        await message.reply("🔇 Замученным нельзя вызывать на баттл.")
        return

    stake, stake_err = _parse_stake_arg(message.text)
    if stake_err is not None or stake is None:
        await message.reply(stake_err or "❌ Неверная ставка.", parse_mode="HTML")
        return

    if not message.reply_to_message:
        await message.reply(_format_hub_text(b_id), reply_markup=_build_hub_keyboard(), parse_mode="HTML")
        return

    if is_shadow_muted:
        await message.reply("🎤 Вызов зарегистрирован. Ожидай ответа оппонента.")
        return

    post_num, opponent_id, post_data = await _resolve_reply_target(message)
    if not post_num or opponent_id is None:
        warn = (
            "⚠️ <i>Не нашёл этот пост в ленте — отвечай реплаем именно на пост другого анона (не на меню/канал/удалённый пост).</i>\n\n"
        )
        await message.reply(warn + _format_hub_text(b_id), reply_markup=_build_hub_keyboard(), parse_mode="HTML")
        return

    fallback_txt = ""
    if message.reply_to_message:
        fallback_txt = getattr(message.reply_to_message, "text", None) or getattr(message.reply_to_message, "caption", None) or ""
    battle, err = await _create_battle_challenge(
        bot=message.bot,
        db=db,
        b_id=b_id,
        caller_id=caller_id,
        post_num=post_num,
        opponent_id=opponent_id,
        post_data=post_data,
        stake=stake,
        fallback_text=fallback_txt,
        stream=stream,
    )
    if err or battle is None:
        await message.reply(err or "❌ Не удалось создать баттл.", parse_mode="HTML")
        return

    card_text = _format_challenge_card(battle)
    kb = _build_challenge_keyboard(battle)
    reply_mid = message.reply_to_message.message_id if message.reply_to_message else None
    sent = await message.answer(card_text, reply_markup=kb, parse_mode="HTML", reply_to_message_id=reply_mid)
    if sent and getattr(sent, "chat", None) and getattr(sent, "message_id", None):
        async with battle.lock:
            battle.cards.append((sent.chat.id, sent.message_id))

    if message.bot is not None:
        try:
            dm_sent = await message.bot.send_message(
                chat_id=opponent_id,
                text=(
                    f"🎤 <b>Тебя вызвали на анонимный баттл /{html.escape(b_id)}/!</b>\n"
                    f"Пост: <code>#{battle.post_num}</code> · Ставка: <b>{_fmt_shekels(stake)}</b>\n\n"
                    f"«{html.escape(battle.excerpt)}»\n\n"
                    f"У тебя <b>{int(BATTLE_ACCEPT_SEC)} сек.</b>, чтобы принять или отклонить."
                ),
                reply_markup=kb,
                parse_mode="HTML",
            )
            if dm_sent and getattr(dm_sent, "chat", None) and getattr(dm_sent, "message_id", None):
                async with battle.lock:
                    battle.cards.append((dm_sent.chat.id, dm_sent.message_id))
        except (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter):
            pass
        except Exception as exc:
            logger.debug("battle: DM challenge failed for %s: %s", opponent_id, exc)

    async with battle.lock:
        if not battle.resolved and battle.status == "pending":
            battle.timer_task = spawn_task(
                _run_battle_timer(battle.battle_id, BATTLE_ACCEPT_SEC, bots=message.bot),
                name=f"battle_accept_{battle.battle_id}",
            )


@battle_router.callback_query(F.data.startswith("battle:quick:"))
async def cb_battle_quick(callback: types.CallbackQuery, board_id: Optional[str] = None, stream: str = "ru") -> None:
    """1-tap viral battle launcher: callback_data='battle:quick:{post_num}:{stake}'."""
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or not (parts[2].isascii() and parts[2].isdecimal()) or not (parts[3].isascii() and parts[3].isdecimal()):
        await safe_callback_answer(callback, "⚠️ Неверная кнопка баттла.", show_alert=True)
        return
    post_num = int(parts[2])
    stake = int(parts[3])
    if stake != 0 and not (BATTLE_MIN_STAKE <= stake <= BATTLE_MAX_STAKE):
        await safe_callback_answer(callback, "⚠️ Недопустимая ставка.", show_alert=True)
        return

    b_id = board_id or "b"
    caller_id = callback.from_user.id
    db = await get_pool()
    if await _is_user_isolated_db(db, caller_id):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции баттлы недоступны.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, caller_id, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным нельзя вызывать на баттл.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "🎤 Вызов зарегистрирован.")
        return

    resolved_num, opponent_id, post_data = await _resolve_post_by_num(post_num, board_id=b_id)
    if not resolved_num or opponent_id is None:
        await safe_callback_answer(callback, "⚠️ Пост не найден.", show_alert=True)
        return

    battle, err = await _create_battle_challenge(
        bot=callback.bot,
        db=db,
        b_id=b_id,
        caller_id=caller_id,
        post_num=resolved_num,
        opponent_id=opponent_id,
        post_data=post_data,
        stake=stake,
        stream=stream,
    )
    if err or battle is None:
        await safe_callback_answer(callback, _TAG_RE.sub("", err or "Не удалось создать баттл."), show_alert=True)
        return

    card_text = _format_challenge_card(battle)
    kb = _build_challenge_keyboard(battle)
    challenger_dm_ok = False
    if _is_non_private_chat(callback.message):
        dm_card = await _send_dm_panel(callback, card_text, kb, cmd_hint="/battle")
        if dm_card is not None:
            challenger_dm_ok = True
            if getattr(dm_card, "chat", None) and getattr(dm_card, "message_id", None):
                async with battle.lock:
                    battle.cards.append((dm_card.chat.id, dm_card.message_id))
    else:
        await safe_callback_answer(callback, f"🎤 Вызов #{battle.post_num} отправлен!")
        challenger_dm_ok = True
        if callback.message:
            try:
                sent = await callback.message.answer(card_text, reply_markup=kb, parse_mode="HTML")
                if sent and getattr(sent, "chat", None) and getattr(sent, "message_id", None):
                    async with battle.lock:
                        battle.cards.append((sent.chat.id, sent.message_id))
            except (TelegramBadRequest, TelegramForbiddenError):
                pass

    opp_dm_ok = False
    if callback.bot is not None:
        try:
            dm_sent = await callback.bot.send_message(
                chat_id=opponent_id,
                text=(
                    f"🎤 <b>Тебя вызвали на анонимный баттл /{html.escape(b_id)}/!</b>\n"
                    f"Пост: <code>#{battle.post_num}</code> · Ставка: <b>{_fmt_shekels(stake)}</b>\n\n"
                    f"«{html.escape(battle.excerpt)}»\n\n"
                    f"У тебя <b>{int(BATTLE_ACCEPT_SEC)} сек.</b>, чтобы принять или отклонить."
                ),
                reply_markup=kb,
                parse_mode="HTML",
            )
            opp_dm_ok = True
            if dm_sent and getattr(dm_sent, "chat", None) and getattr(dm_sent, "message_id", None):
                async with battle.lock:
                    battle.cards.append((dm_sent.chat.id, dm_sent.message_id))
        except (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter):
            pass
        except Exception as exc:
            logger.debug("battle: quick DM challenge failed for %s: %s", opponent_id, exc)

    if not challenger_dm_ok and not opp_dm_ok:
        if battle.challenger_paid > 0:
            async with db_transaction(db):
                await add_user_global_balance(db, caller_id, b_id, battle.challenger_paid)
                await record_user_transaction(
                    db, caller_id, battle.challenger_paid, "battle_refund",
                    f"Отмена баттла #{battle.battle_id}: ЛС недоступны",
                )
                await _delete_battle_escrow(db, battle.battle_id)
        battle.resolved = True
        battle.status = "resolved"
        await _pop_battle_registries(battle)
        async with _state_lock:
            _user_battle_cooldowns.pop(caller_id, None)
        return

    async with battle.lock:
        if not battle.resolved and battle.status == "pending":
            battle.timer_task = spawn_task(
                _run_battle_timer(battle.battle_id, BATTLE_ACCEPT_SEC, bots=callback.bot),
                name=f"battle_accept_{battle.battle_id}",
            )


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
            logger.debug("battle: hub photo fallback answer failed: %s", exc)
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
                    logger.debug("battle: hub answer fallback failed: %s", send_exc)
        except TelegramForbiddenError as exc:
            logger.debug("battle: hub edit forbidden: %s", exc)
        except Exception as exc:
            logger.debug("battle: hub edit failed: %s", exc)
    elif hasattr(message, "answer"):
        try:
            return await message.answer(text, reply_markup=reply_markup, parse_mode="HTML")
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.debug("battle: hub direct answer failed: %s", exc)
    return None


@battle_router.callback_query(F.data == "battle:hub")
async def cb_battle_hub(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    """Shows or refreshes the interactive /battle hub card."""
    b_id = board_id or "b"
    text = _format_hub_text(b_id)
    kb = _build_hub_keyboard()
    if _is_non_private_chat(callback.message):
        await _send_dm_panel(callback, text, kb, cmd_hint="/battle")
        return
    await safe_callback_answer(callback)
    if callback.message:
        await _edit_or_send_text_message(callback.message, text, kb)


@battle_router.callback_query(F.data.startswith("battle:"))
async def cb_battle_action(callback: types.CallbackQuery, board_id: Optional[str] = None) -> None:
    """Handles accept/decline actions on pending battles."""
    if not callback.from_user or not callback.data:
        await safe_callback_answer(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] not in ("accept", "decline"):
        await safe_callback_answer(callback, "⚠️ Неверная кнопка баттла.", show_alert=True)
        return
    _, action, battle_id = parts
    uid = callback.from_user.id

    async with _state_lock:
        battle = _active_battles.get(battle_id)
    if battle is None or battle.resolved:
        await safe_callback_answer(callback, "⏳ Этот баттл уже завершён.", show_alert=True)
        return

    b_id = battle.board_id or board_id or "b"
    if action == "decline":
        if uid not in (battle.challenger_id, battle.opponent_id):
            await safe_callback_answer(callback, "⛔ Отклонить могут только участники дуэли.", show_alert=True)
            return
        # Decline: keep safe_callback_answer outside battle.lock & pop registry AFTER commit
        decline_toast = ""
        decline_alert = False
        decline_ok = False
        timer_to_cancel: Optional[asyncio.Task[Any]] = None
        cards_snapshot: List[Tuple[int, int]] = []
        refund_items: List[Tuple[int, int]] = []
        async with battle.lock:
            if battle.resolved or battle.status != "pending":
                decline_toast = "⏳ Дуэль уже началась или закрыта."
                decline_alert = True
            else:
                timer_to_cancel = battle.timer_task
                cards_snapshot = list(battle.cards)
                if battle.challenger_paid > 0:
                    refund_items.append((battle.challenger_id, battle.challenger_paid))
                if battle.opponent_paid > 0:
                    refund_items.append((battle.opponent_id, battle.opponent_paid))
                if refund_items:
                    db = await get_pool()
                    async with db_transaction(db):
                        for r_uid, amt in refund_items:
                            await add_user_global_balance(db, r_uid, b_id, amt)
                            await record_user_transaction(
                                db, r_uid, amt, "battle_refund",
                                f"Отмена баттла #{battle.battle_id}",
                            )
                        await _delete_battle_escrow(db, battle.battle_id)
                battle.resolved = True
                battle.status = "resolved"
                battle.timer_task = None
                decline_ok = True

        if not decline_ok:
            await safe_callback_answer(callback, decline_toast, show_alert=decline_alert)
            return

        await _pop_battle_registries(battle)
        if timer_to_cancel is not None and timer_to_cancel is not asyncio.current_task() and not timer_to_cancel.done():
            timer_to_cancel.cancel()
        await safe_callback_answer(callback, "❌ Баттл отменён, ставки возвращены.")
        if callback.bot and cards_snapshot:
            closed = _format_closed_card(battle, {"outcome": "declined"})
            await _edit_battle_cards(callback.bot, cards_snapshot, closed, reply_markup=None)
        return

    # Accept flow: strictly opponent only
    if uid != battle.opponent_id:
        await safe_callback_answer(callback, "⛔ Принять вызов может только вызванный анон!", show_alert=True)
        return

    db = await get_pool()
    if await _is_user_isolated_db(db, uid):
        await safe_callback_answer(callback, "🧘 В режиме самоизоляции баттл недоступен.", show_alert=True)
        return
    is_public_muted, is_shadow_muted = await _check_mute_state(db, uid, b_id)
    if is_public_muted:
        await safe_callback_answer(callback, "🔇 Замученным нельзя участвовать в баттле.", show_alert=True)
        return
    if is_shadow_muted:
        await safe_callback_answer(callback, "⏳ Вызов временно недоступен.", show_alert=True)
        return

    old_timer: Optional[asyncio.Task[Any]] = None
    cards_snapshot = []
    insufficient_bal: Optional[float] = None
    not_pending = False
    async with battle.lock:
        if battle.resolved or battle.status != "pending" or time.time() >= battle.accept_expires_at:
            not_pending = True
        else:
            if battle.stake > 0:
                async with db_transaction(db):
                    ok, new_bal = await deduct_user_global_balance(db, uid, b_id, battle.stake)
                    if ok:
                        await record_user_transaction(
                            db, uid, -battle.stake, "battle_bet",
                            f"Ставка принятия баттла #{battle.battle_id}",
                        )
                        battle.opponent_paid = battle.stake
                        try:
                            await _persist_battle_escrow(db, battle)
                        except Exception:
                            battle.opponent_paid = 0
                            raise
                    else:
                        insufficient_bal = new_bal
            if insufficient_bal is None:
                battle.opponent_paid = battle.stake
                battle.status = "active"
                battle.submit_expires_at = time.time() + BATTLE_SUBMIT_SEC
                old_timer = battle.timer_task
                battle.timer_task = None
                cards_snapshot = list(battle.cards)

    if not_pending:
        await safe_callback_answer(callback, "⏳ Вызов уже истёк или принят.", show_alert=True)
        return
    if insufficient_bal is not None:
        await safe_callback_answer(
            callback,
            f"❌ Недостаточно шекелей! Нужно {_fmt_shekels(battle.stake)} (баланс: {int(insufficient_bal)} ₪).",
            show_alert=True,
        )
        return

    if old_timer is not None and old_timer is not asyncio.current_task() and not old_timer.done():
        old_timer.cancel()

    await safe_callback_answer(callback, "🔥 Вызов принят! Сдай панч за 90 сек.!")
    bot = callback.bot
    if bot is not None:
        await _edit_battle_cards(
            bot,
            cards_snapshot,
            (
                f"🔥 <b>БАТТЛ #{battle.post_num} НАЧАЛСЯ!</b>\n"
                f"Анон №1 vs Анон №2 · Банк: <b>{_fmt_shekels(battle.challenger_paid + battle.opponent_paid)}</b>\n"
                f"⏳ На подачу панча: <b>{int(BATTLE_SUBMIT_SEC)} сек.</b>"
            ),
            reply_markup=None,
        )
        failed_dm_users: List[int] = []
        for p_uid, label in ((battle.challenger_id, "Анон №1"), (battle.opponent_id, "Анон №2")):
            try:
                p_msg = await bot.send_message(
                    chat_id=p_uid,
                    text=(
                        f"🎤 <b>ПРОЖАРКА 1v1 НАЧАЛАСЬ! Твоя роль: {label}</b>\n"
                        f"Ответь <b>реплаем НА ЭТО СООБЩЕНИЕ</b> (голосовым до {BATTLE_MAX_VOICE_DURATION_SEC}с или текстом ≤{BATTLE_MAX_TEXT_CHARS} симв.) "
                        f"либо отправь <code>/battle_say &lt;панч&gt;</code>.\n"
                        f"ИИ-судья вынесет голосовой вердикт в тред!\n"
                        f"⏳ Осталось: <b>{int(BATTLE_SUBMIT_SEC)} сек.</b>"
                    ),
                    parse_mode="HTML",
                )
                if p_msg and getattr(p_msg, "chat", None) and getattr(p_msg, "message_id", None):
                    async with battle.lock:
                        battle.prompt_message_ids.add((p_msg.chat.id, p_msg.message_id))
            except (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter):
                failed_dm_users.append(p_uid)
            except Exception as exc:
                failed_dm_users.append(p_uid)
                logger.debug("battle: prompt DM failed for %s: %s", p_uid, exc)

        if failed_dm_users and callback.message and hasattr(callback.message, "answer"):
            try:
                fallback_msg = await callback.message.answer(
                    f"⚠️ <b>ЛС одного из дуэлянтов закрыто</b> — сдайте панч командой "
                    f"<code>/battle_say &lt;панч&gt;</code> (осталось {int(BATTLE_SUBMIT_SEC)} сек.)!",
                    parse_mode="HTML",
                )
                if fallback_msg and getattr(fallback_msg, "chat", None) and getattr(fallback_msg, "message_id", None):
                    async with battle.lock:
                        battle.prompt_message_ids.add((fallback_msg.chat.id, fallback_msg.message_id))
            except (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter):
                pass
            except Exception as exc:
                logger.debug("battle: group fallback prompt failed: %s", exc)

        spawn_task(_broadcast_battle_start_notice(bot, battle), name=f"battle_spectate_{battle.battle_id}")

    async with battle.lock:
        if not battle.resolved and battle.status == "active":
            battle.timer_task = spawn_task(
                _run_battle_timer(battle.battle_id, BATTLE_SUBMIT_SEC, bots=bot),
                name=f"battle_submit_{battle.battle_id}",
            )


@battle_router.message(Command("battle_say", "баттл_текст", ignore_case=True, ignore_mention=True))
async def cmd_battle_say(message: types.Message) -> None:
    """Submits a text roast line for the caller's active battle."""
    caller = message.from_user
    if not caller:
        return
    uid = caller.id
    async with _state_lock:
        bid = _user_active_battle.get(uid)
        battle = _active_battles.get(bid) if bid else None
    if battle is None or battle.resolved or battle.status != "active":
        await message.reply("ℹ️ Сейчас у тебя нет активного баттла в фазе подачи панчей.")
        return

    db = await get_pool()
    is_public_muted, is_shadow_muted = await _check_mute_state(db, uid, battle.board_id)
    if is_public_muted:
        await message.reply("🔇 Замученным нельзя участвовать в баттле.")
        return
    if is_shadow_muted:
        await message.reply("✅ Панч принят! Ждём ответ оппонента…")
        return

    raw_text = message.text if isinstance(message.text, str) else ""
    parts = raw_text.split(maxsplit=1)
    punch = parts[1].strip() if len(parts) > 1 else ""
    if not punch:
        await message.reply("ℹ️ Формат: <code>/battle_say &lt;твой панч&gt;</code>", parse_mode="HTML")
        return
    if _is_non_private_chat(message):
        try:
            await message.delete()
        except Exception:
            pass
    await _record_battle_submission(message, battle, uid, punch, input_type="text")


@battle_router.message(IsActiveBattleReplyFilter())
async def handle_active_battle_reply(message: types.Message) -> None:
    """Captures a voice/text/caption punch or cleanly intercepts unsupported media so private lines never leak."""
    caller = message.from_user
    if not caller:
        return
    uid = caller.id
    async with _state_lock:
        bid = _user_active_battle.get(uid)
        battle = _active_battles.get(bid) if bid else None
    if battle is None or battle.resolved or battle.status != "active":
        return

    if getattr(message, "voice", None) is not None:
        text = await _transcribe_voice_for_battle(message.bot, message)
        await _record_battle_submission(message, battle, uid, text, input_type="voice")
        return

    raw_caption = getattr(message, "caption", None)
    if isinstance(raw_caption, str) and raw_caption.strip():
        await _record_battle_submission(message, battle, uid, raw_caption, input_type="caption")
        return

    if (
        getattr(message, "video_note", None) is not None
        or getattr(message, "audio", None) is not None
        or _has_real_file_media(message, "animation")
        or _has_real_file_media(message, "document")
        or _has_real_photo(message)
        or _has_real_sticker(message)
    ):
        await message.reply(
            "⚠️ Для баттла отправь <b>голосовое сообщение</b> (ГС) или текст "
            "(либо <code>/battle_say &lt;панч&gt;</code>). Фото, стикеры, кружки и аудиофайлы не улетели в общую ленту.",
            parse_mode="HTML",
        )
        return

    raw_text = message.text if isinstance(message.text, str) else ""
    await _record_battle_submission(message, battle, uid, raw_text, input_type="text")
