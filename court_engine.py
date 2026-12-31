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
import logging
import random
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
COURT_BURN_RATE: float = 0.15
COURT_MIN_VOTES: int = 3
COURT_USER_COOLDOWN_SEC: float = 600.0
COURT_MAX_PUSH_RECIPIENTS: int = 60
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
    votes: Dict[int, str] = field(default_factory=dict)
    bet_sides: Dict[int, str] = field(default_factory=dict)
    bet_counts: Dict[int, int] = field(default_factory=dict)
    cards: List[Tuple[int, int]] = field(default_factory=list)
    timer_task: Optional[asyncio.Task[Any]] = None
    resolved: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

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
_state_lock = LazyLock()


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
    ])


def _format_trial_card(trial: CourtTrial) -> str:
    rem_sec = max(0, int(trial.expires_at - time.time()))
    rem_min, rem_s = divmod(rem_sec, 60)
    safe_excerpt = html.escape(trial.excerpt)
    max_stake = COURT_BET_AMOUNT * COURT_MAX_BETS_PER_USER
    return (
        f"⚖️ <b>НАРОДНЫЙ СУД /{html.escape(trial.board_id)}/</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Подсудимый:</b> Анон (пост <code>#{trial.post_num}</code>)\n"
        f"📝 <b>Материалы дела:</b> «{safe_excerpt}»\n\n"
        f"📊 <b>Голоса (кворум {COURT_MIN_VOTES}+):</b>\n"
        f"  🔨 Виновен: <b>{trial.guilty_votes}</b> | 👑 База: <b>{trial.innocent_votes}</b>\n"
        f"💰 <b>Тотализатор (банк {_fmt_shekels(trial.total_pot)}):</b>\n"
        f"  🔨 {_fmt_shekels(trial.guilty_pot)} | 👑 {_fmt_shekels(trial.innocent_pot)}\n\n"
        f"⏳ <b>До вердикта:</b> {rem_min:02d}:{rem_s:02d}\n"
        f"<i>Фиксированная ставка {COURT_BET_AMOUNT} ₪ (до {COURT_MAX_BETS_PER_USER} ставок / "
        f"{_fmt_shekels(max_stake)} на одну сторону). Комиссия при розыгрыше: "
        f"{int(COURT_BURN_RATE * 100)}% в Фонд Абу. Виновен → мут на 10 мин.</i>"
    )


def _format_closed_card_summary(trial: CourtTrial, summary: Dict[str, Any]) -> str:
    outcome = summary.get("outcome", "mistrial_quorum")
    if outcome == "guilty":
        verdict_label = "🔨 ВИНОВЕН (оберег отразил мут)" if summary.get("amulet_deflected") else "🔨 ВИНОВЕН (мут 10 мин)"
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

    if outcome == "guilty":
        header = "🔨 <b>ПРИГОВОР НАРОДНОГО СУДА: ВИНОВЕН!</b>"
        if summary.get("amulet_deflected"):
            penalty_line = "🧿 <b>Наказание:</b> Оберег от Киберчеда отклонил дубинку — мут отменён!"
        else:
            penalty_line = f"🔇 <b>Наказание:</b> Анон (пост <code>#{trial.post_num}</code>) получил мут на <b>10 минут</b>."
    elif outcome == "innocent":
        header = "👑 <b>ПРИГОВОР НАРОДНОГО СУДА: БАЗА (ОПРАВДАН)!</b>"
        penalty_line = f"🕊️ Анон (пост <code>#{trial.post_num}</code>) полностью оправдан."
    elif outcome == "mistrial_tie":
        header = "⚖️ <b>НАРОДНЫЙ СУД: НИЧЬЯ!</b>"
        penalty_line = "Мнения палаты разделились поровну — приговора нет."
    else:
        header = "⚖️ <b>НАРОДНЫЙ СУД: НЕТ КВОРУМА!</b>"
        penalty_line = f"Не набрано минимальных {COURT_MIN_VOTES} голосов — дело закрыто."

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
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Подсудимый:</b> Анон (пост <code>#{trial.post_num}</code>)\n"
        f"📊 <b>Итоги:</b> 🔨 Виновен <b>{g_votes}</b> | 👑 База <b>{i_votes}</b>\n"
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
            "SELECT MAX(expires_at) FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute'",
            (defendant_id, board_id),
        ) as cur:
            row = await cur.fetchone()
            if row and row[0] is not None:
                existing_exp = float(row[0])
        target_exp = max(existing_exp, new_exp)
        await db.execute(
            "DELETE FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute'",
            (defendant_id, board_id),
        )
        await db.execute(
            "INSERT INTO Mutes (user_id, board_id, mute_type, expires_at) VALUES (?, ?, 'mute', ?)",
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
    """Delivers lightweight interactive trial cards to recent active board users."""
    if not bot:
        return
    try:
        import event_push_engine
        import shared_state

        b_data = shared_state.board_data.get(trial.board_id, {})
        active_users = list(b_data.get("users", {}).get("active", []))
        banned_users = set(b_data.get("users", {}).get("banned", []))
        exclude_ids = {exclude_uid, trial.defendant_id, trial.initiator_id} | banned_users
        raw_recipients = [uid for uid in active_users if uid not in exclude_ids and isinstance(uid, int) and uid > 0]
        if not raw_recipients:
            return
        db = await get_pool()
        recipients = await event_push_engine._prioritize_active_recipients(raw_recipients, trial.board_id, db=db)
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
        trial.resolved = True
        timer_to_cancel = trial.timer_task
        trial.timer_task = None
        cards_snapshot = list(trial.cards)

        async with _state_lock:
            _active_trials.pop(trial_id, None)
            if _board_active_trial.get(trial.board_id) == trial_id:
                _board_active_trial.pop(trial.board_id, None)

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

    if timer_to_cancel is not None and timer_to_cancel is not asyncio.current_task() and not timer_to_cancel.done():
        timer_to_cancel.cancel()

    if summary["outcome"] == "guilty":
        db = await get_pool()
        muted = await _apply_court_mute(db, trial.defendant_id, trial.board_id)
        summary["muted"] = muted
        summary["amulet_deflected"] = not muted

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
                except Exception as exc:
                    logger.error("court: shutdown refund failed for %s: %s", trial.trial_id, exc, exc_info=True)

        if timer_to_cancel is not None and timer_to_cancel is not asyncio.current_task() and not timer_to_cancel.done():
            timer_to_cancel.cancel()

    return refunded_count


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
        await message.reply(
            "⚖️ <b>Народный суд /b/</b>\n\n"
            "Ответь реплаем на пост другого анона и напиши <code>/court</code> "
            "(или <code>/суд</code>, <code>/трибунал</code>).\n"
            f"⏳ Длительность: <b>5 мин</b> · Кворум: <b>{COURT_MIN_VOTES}</b> · "
            f"Ставки: <b>{COURT_BET_AMOUNT} ₪</b> (до {COURT_MAX_BETS_PER_USER} шт.)",
            parse_mode="HTML",
        )
        return

    if defendant_id == caller_id:
        await message.reply("❌ Нельзя подавать в суд на самого себя.")
        return

    if (
        defendant_id in AI_AUTHOR_IDS
        or defendant_id <= 0
        or is_mimicry_uid(defendant_id)
        or (message.bot is not None and defendant_id == getattr(message.bot, "id", None))
        or is_ai_authored_post(post_data)
    ):
        await message.reply("❌ Системные и ИИ-посты не подсудны народному суду.")
        return

    now = time.time()
    async with _state_lock:
        existing_tid = _board_active_trial.get(b_id)
        existing = _active_trials.get(existing_tid) if existing_tid else None
        if existing is not None and not existing.resolved and now < existing.expires_at:
            rem_sec = max(1, int(existing.expires_at - now))
            await message.reply(
                f"⚖️ На /{html.escape(b_id)}/ уже идёт заседание по посту <code>#{existing.post_num}</code> "
                f"(осталось {rem_sec // 60}:{rem_sec % 60:02d}). Дождись вердикта!",
                parse_mode="HTML",
            )
            return

        last_cd = _user_court_cooldowns.get(caller_id, 0.0)
        if now - last_cd < COURT_USER_COOLDOWN_SEC:
            rem = int(COURT_USER_COOLDOWN_SEC - (now - last_cd))
            await message.reply(f"⏳ Кулдаун на созыв суда: подожди ещё {max(1, rem // 60)} мин. {rem % 60} сек.")
            return

        trial_id = secrets.token_hex(4)
        while trial_id in _active_trials:
            trial_id = secrets.token_hex(4)

        excerpt = _strip_excerpt(post_data.get("content") if isinstance(post_data, dict) else None)
        if excerpt == "(пост без текста)" and message.reply_to_message:
            excerpt = _strip_excerpt(
                getattr(message.reply_to_message, "text", None) or getattr(message.reply_to_message, "caption", None)
            )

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
        )
        _active_trials[trial_id] = trial
        _board_active_trial[b_id] = trial_id
        _user_court_cooldowns[caller_id] = now

    card_text = _format_trial_card(trial)
    kb = _build_trial_keyboard(trial)
    reply_mid = message.reply_to_message.message_id if message.reply_to_message else None
    sent = await message.answer(
        card_text,
        reply_markup=kb,
        parse_mode="HTML",
        reply_to_message_id=reply_mid,
    )
    if sent and getattr(sent, "chat", None) and getattr(sent, "message_id", None):
        async with trial.lock:
            trial.cards.append((sent.chat.id, sent.message_id))

    trial.timer_task = spawn_task(
        _run_trial_timer(trial_id, COURT_DURATION_SEC, bots=message.bot),
        name=f"court_timer_{trial_id}",
    )
    spawn_task(_broadcast_trial_card(message.bot, trial, exclude_uid=caller_id), name=f"court_push_{trial_id}")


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
            "Чтобы открыть суд, ответь <b>реплаем</b> на пост другого анона командой "
            "<code>/court</code> (или <code>/суд</code>, <code>/трибунал</code>).\n\n"
            f"⏳ Длительность: <b>5 мин</b> · Кворум: <b>{COURT_MIN_VOTES}+</b>\n"
            f"💸 Ставка: <b>{COURT_BET_AMOUNT} ₪</b> (до {COURT_MAX_BETS_PER_USER} ставок, "
            f"{int(COURT_BURN_RATE * 100)}% в Фонд Абу)\n"
            "🔨 Виновен → мут на <b>10 мин</b> (отклоняется <code>/amulet</code>)."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 В меню", callback_data="menu_main")],
        ])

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
        await safe_callback_answer(callback, "⏳ Это заседание уже завершено.", show_alert=True)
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

    toast_text = ""
    card_text = ""
    kb: Optional[InlineKeyboardMarkup] = None
    cards_snapshot: List[Tuple[int, int]] = []

    async with trial.lock:
        if trial.resolved or time.time() >= trial.expires_at:
            await safe_callback_answer(callback, "⏳ Заседание уже закрыто.", show_alert=True)
            return

        if action == "vote":
            if uid in trial.votes:
                await safe_callback_answer(callback, "⛔ Ты уже проголосовал — менять нельзя!", show_alert=True)
                return
            locked_bet_side = trial.bet_sides.get(uid)
            if locked_bet_side and locked_bet_side != side:
                await safe_callback_answer(callback, "⛔ Нельзя голосовать против своей ставки!", show_alert=True)
                return
            trial.votes[uid] = side
            toast_text = "🔨 Голос «Виновен» учтён!" if side == "guilty" else "👑 Голос «База» учтён!"
        else:
            locked_vote_side = trial.votes.get(uid)
            locked_bet_side = trial.bet_sides.get(uid)
            if (locked_bet_side and locked_bet_side != side) or (locked_vote_side and locked_vote_side != side):
                await safe_callback_answer(callback, "⛔ Можно ставить только на одну сторону!", show_alert=True)
                return
            curr_cnt = trial.bet_counts.get(uid, 0)
            if curr_cnt >= COURT_MAX_BETS_PER_USER:
                await safe_callback_answer(
                    callback,
                    f"⛔ Лимит: макс. {COURT_MAX_BETS_PER_USER} ставок ({_fmt_shekels(COURT_MAX_BETS_PER_USER * COURT_BET_AMOUNT)}).",
                    show_alert=True,
                )
                return

            async with db_transaction(db):
                ok, new_bal = await deduct_user_global_balance(db, uid, trial.board_id, COURT_BET_AMOUNT)
                if not ok:
                    await safe_callback_answer(
                        callback,
                        f"❌ Недостаточно шекелей! Нужно {COURT_BET_AMOUNT} ₪ (баланс: {int(new_bal)} ₪).",
                        show_alert=True,
                    )
                    return
                await record_user_transaction(
                    db, uid, -COURT_BET_AMOUNT, "court_bet",
                    f"Ставка в народном суде #{trial.trial_id} ({side})",
                )
            trial.bet_sides[uid] = side
            trial.bet_counts[uid] = curr_cnt + 1
            side_lbl = "Виновен" if side == "guilty" else "База"
            toast_text = (
                f"💸 Ставка {COURT_BET_AMOUNT} ₪ на «{side_lbl}» принята! "
                f"({trial.bet_counts[uid]}/{COURT_MAX_BETS_PER_USER})"
            )

        card_text = _format_trial_card(trial)
        kb = _build_trial_keyboard(trial)
        cards_snapshot = list(trial.cards)

    await safe_callback_answer(callback, toast_text)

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
