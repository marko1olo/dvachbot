# -*- coding: utf-8 -*-
"""
anchor_bot.py — THE ANCHOR (Мудрый Чед) / OMNISENSE

Autonomous periodic bot-persona that triggers every ~N messages OR every ~T seconds,
picks context from recent message history, fires a cold analytical reply.

Trigger logic (per board):
 - message counter: every MSG_INTERVAL messages posted on the board
 - time guard: no sooner than MIN_INTERVAL_SEC since last Anchor post
 - hard cap: no more than MAX_PER_HOUR posts per board per hour
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from collections import defaultdict, deque
from typing import TYPE_CHECKING, Any, Union

from common.board_lore import detect_recurring_thread_memes, format_board_lore_block
from common.cyberchad_coordinator import (
    AI_AUTHOR_IDS,
    EXCLUDED_BOARDS,
    can_fire_spontaneous,
    check_specificity_gate,
    is_ai_authored_post,
    is_mimicry_uid,
    is_target_worthy_for_spontaneous,
    pick_voice_length_profile,
    record_spontaneous_fired,
    trim_sniper_voice_text,
)
from common.persona_memory import (
    format_persona_memory_block,
    get_recent_persona_outputs,
    load_user_persona_memory,
    record_anon_interaction,
    record_recent_persona_output,
    record_used_persona_facts,
    seed_recent_persona_outputs,
)
from common.persona_roster import (
    PERSONA_ROSTER,
    PersonaSpec,
    all_persona_fallback_lines,
    get_persona_voice_anchor,
    pick_anchor_persona,
    pick_voice_caption,
    pick_voice_preset_for_persona,
)
from common.persona_sanitizer import (
    build_length_mirror_hint,
    has_dead_cliche,
    is_llm_refusal,
    is_similar_recent_output,
    pick_non_repeating_fallback,
    sanitize_persona_output,
    strip_reasoning_and_markup,
)

if TYPE_CHECKING:
    from aiogram import Bot

# ──────────────────────────────────────────
# TUNABLE CONSTANTS
# ──────────────────────────────────────────
MSG_INTERVAL: int = 90            # fire after every N messages on a board (anti-flood tuned from 40)
QUIET_BOARD_MIN_MSGS: int = 5     # quiet steady-flow threshold for smaller non-/b/ boards (after >= 2*MIN_INTERVAL_SEC)
MIN_INTERVAL_SEC: float = 1800.0  # no sooner than 30 min since last post (tuned from 600s)
MAX_PER_HOUR: int = 2             # hard cap: max posts per board per hour (tuned from 4)
CONTEXT_WINDOW: int = 15          # how many recent messages to sample for context
ANCHOR_TTS_TIMEOUT_SEC: float = 200.0  # > worst-case Edge (35+3*25+1.2) + Piper (30) + gTTS (25) + FFmpeg (25) = 191.2s
ANCHOR_CAPTION_MAX_LEN: int = 80   # short crisp neutral ref (<80 chars, matches broadcaster.py)
ANCHOR_MAX_WORDS: int = 150
ANCHOR_MAX_CHARS: int = 920
ANCHOR_MAX_TTS_CHARS: int = 980
SMART_SILENCE_BACKOFF_SEC: float = 480.0  # avoid 3-in-3-min retry storm after smart silence
TTS_ERROR_BACKOFF_SEC: float = 60.0       # short backoff on transient TTS timeout/429/failure (not smart silence)
TARGET_MAX_AGE_SEC: float = 2400.0        # skip replying to stale posts (>40 min old) during dead hours

_AI_SENDER_TITLES: frozenset[str] = frozenset(
    {
        "киберчед",
        "cyberchad",
        "кибервайфу",
        "cyberwaifu",
        "вайфу",
        "анкор",
        "anchor",
        "дежурный по 5g",
        "олдфаг-2007",
        "батя-дознаватель",
        "ночной думер",
    }
    | {spec.title.lower() for spec in PERSONA_ROSTER.values()}
)
_CTX_BLOCK_HEADER_RE = re.compile(r"^===\s*\[([^\]]+)\]")
_CTX_POST_LINE_RE = re.compile(
    r"^(?:[•\-*]\s*)?>>(\d+)\s+(.+?)(?:\s+\[в ответ на >>\d+\])?:\s*(.+)$"
)
_CTX_POST_NO_SENDER_RE = re.compile(r"^(?:[•\-*]\s*)?>>(\d+):\s*(.+)$")
_CTX_PAST_OUTPUT_RE = re.compile(r"^(?:[•\-*]\s*)?#\d+:\s*(.+)$")
_CTX_BODY_MAX_CHARS: int = 500     # matches ai_manager.build_cyberchad_context clean_body[:500]
_CTX_DISPLAY_MAX_CHARS: int = 540  # keeps >>num + sender prefix without clipping Vision/voice desc
_MEDIA_DESC_HINT_RE = re.compile(
    r"\[(?:фото|картинк|изображен|видео|кружочек|голосовое|описани|стикер|анимац|аудио)",
    re.IGNORECASE,
)

# Distinct Piper voice model hints per character (auto-falls back if a model is absent)
PERSONA_PREFERRED_MODELS: dict[str, tuple[str | None, ...]] = {
    "cyberchad": ("ru_RU-ruslan-medium.onnx",),
    "bunker_schizo": ("ru_RU-ruslan-medium.onnx",),
    "oldfag_2007": ("ru_RU-ruslan-medium.onnx",),
    "interrogator": ("ru_RU-ruslan-medium.onnx",),
    "night_doomer": ("ru_RU-ruslan-medium.onnx",),
    "waifu": ("ru_RU-irina-medium.onnx",),
}

_SYSTEM_NOISE_MARKERS: tuple[str, ...] = (
    "🔥 киберчед",
    "🔥 cyberchad",
    "разъёб от киберчеда",
    "разъеб от киберчеда",
    "сводка дежурного по 5g",
    "ворчание олдфага-2007",
    "допрос бати-дознавателя",
    "выдох ночного думера",
    "нейронка сдохла",
    "не удалось сгенерировать",
    "/market",
    "/auction",
    "/shop",
    "апдейт /b/",
    "народный вотум",
    "автостукач",
    "лотерея стартует",
    "лотерея заверш",
    "лотерея нача",
    "билет лотере",
    "розыгрыш в шапито",
    "рынок открыт",
    "лот #",
    "ставка принята",
    "розыгрыш заверш",
    "лимит запросов",
    "слишком часто",
    "подождите перед следующим",
    "аукцион завершён",
    "аукцион начался",
    "тотализатор /b/",
    "выпал пост #",
    "системное сообщение",
    "предупреждение модерации",
    "вы временно ограничены",
    "бан-лист",
)
_SEEDED_BOARDS: set[str] = set()

# ──────────────────────────────────────────
# STATE  (module-level, no persistence)
# ──────────────────────────────────────────
_msg_counter: dict[str, int] = defaultdict(int)
_last_anchor_ts: dict[str, float] = defaultdict(float)
_last_silence_backoff_ts: dict[str, float] = {}
_last_silence_backoff_sec: dict[str, float] = {}
_hourly_count: dict[str, deque] = defaultdict(lambda: deque())
_in_flight_ts: dict[str, float] = {}
_IN_FLIGHT_MAX_SEC: float = ANCHOR_TTS_TIMEOUT_SEC + 90.0

# ──────────────────────────────────────────
# BACKWARD-COMPATIBLE EXPORTS (SSOT: common/persona_roster.py)
# ──────────────────────────────────────────
ANCHOR_SYSTEM_PROMPT: str = PERSONA_ROSTER["cyberchad"].system_prompt
ANCHOR_FALLBACK_ROASTS: list[str] = list(all_persona_fallback_lines())


def is_gemini_service_refusal(text: str | None) -> bool:
    """
    Delegates EN/RU LLM safety-refusal detection to the shared SSOT sanitizer
    (common.persona_sanitizer.is_llm_refusal).
    """
    return is_llm_refusal(text)


def _prune_hourly(board_id: str, now: float) -> None:
    dq = _hourly_count[board_id]
    while dq and now - dq[0] > 3600.0:
        dq.popleft()


def _record_anchor_success(
    board_id: str,
    now: float | None = None,
    *,
    target_author_id: int | None = None,
) -> None:
    """Commits counter reset, cooldown timestamp, hourly cap, and shared coordinator budget after a real post."""
    ts = time.time() if now is None else now
    _prune_hourly(board_id, ts)
    _msg_counter[board_id] = 0
    _last_anchor_ts[board_id] = ts
    _last_silence_backoff_ts.pop(board_id, None)
    _last_silence_backoff_sec.pop(board_id, None)
    _hourly_count[board_id].append(ts)
    record_spontaneous_fired(board_id, target_author_id, now=ts)


def _record_smart_silence_backoff(
    board_id: str,
    now: float | None = None,
    *,
    duration_sec: float | None = None,
) -> None:
    """Applies a retry backoff without burning counters, hourly cap, or coordinator budget."""
    _last_silence_backoff_ts[board_id] = time.time() if now is None else now
    _last_silence_backoff_sec[board_id] = (
        SMART_SILENCE_BACKOFF_SEC if duration_sec is None else max(0.0, float(duration_sec))
    )


def _is_ai_manager_board_busy(board_id: str) -> bool:
    """Soft cross-check preventing Anchor from colliding with an active CyberChad/Waifu reply."""
    try:
        import ai_manager
        active_boards = getattr(ai_manager, "_ACTIVE_CHAD_BOARDS", None)
        return bool(isinstance(active_boards, (set, frozenset)) and board_id in active_boards)
    except Exception:
        return False


def anchor_tick(board_id: str) -> bool:
    """
    Called on every new non-system post. Returns True when The Anchor should fire.
    Routes through the shared per-board spontaneous budget (excludes 'trash').
    Counter reset, cooldown, hourly cap, and coordinator budget are committed strictly when fire_anchor_post() succeeds.
    An in-flight marker prevents duplicate concurrent spawns while a post is generating.
    """
    if not board_id or board_id in EXCLUDED_BOARDS:
        return False

    _msg_counter[board_id] += 1
    now = time.time()

    in_flight_since = _in_flight_ts.get(board_id)
    if in_flight_since is not None and (now - in_flight_since) < _IN_FLIGHT_MAX_SEC:
        return False

    if _is_ai_manager_board_busy(board_id):
        return False

    last_backoff = _last_silence_backoff_ts.get(board_id, 0.0)
    backoff_window = _last_silence_backoff_sec.get(board_id, SMART_SILENCE_BACKOFF_SEC)
    if last_backoff > 0.0 and 0.0 <= (now - last_backoff) < backoff_window:
        return False

    allowed, _reason = can_fire_spontaneous(board_id, enforce_same_anon=False, now=now)
    if not allowed:
        return False

    time_since_last = now - _last_anchor_ts[board_id]
    if time_since_last < MIN_INTERVAL_SEC:
        return False

    # Trigger conditions:
    # 1. Active flow: reached MSG_INTERVAL (90) messages since last post (and >= MIN_INTERVAL_SEC)
    # 2. Quiet steady flow: reached >= 10 msgs on /b/ (or QUIET_BOARD_MIN_MSGS on smaller boards)
    #    AND >= 2 * MIN_INTERVAL_SEC (3600s / 60 min)
    quiet_min_msgs = 10 if board_id == "b" else QUIET_BOARD_MIN_MSGS
    is_count_trigger = (_msg_counter[board_id] >= MSG_INTERVAL)
    is_time_trigger = (time_since_last >= (2.0 * MIN_INTERVAL_SEC) and _msg_counter[board_id] >= quiet_min_msgs)

    if not (is_count_trigger or is_time_trigger):
        return False

    _prune_hourly(board_id, now)
    if len(_hourly_count[board_id]) >= MAX_PER_HOUR:
        return False

    _in_flight_ts[board_id] = now
    return True


async def _seed_recent_outputs_from_db(board_id: str, *, db=None) -> int:
    """
    Restart-proof anti-repeat: seeds recent persona outputs from the last 8 Anchor/Cyberchad
    posts via read-only SELECT when in-memory history is empty.
    """
    seeded = 0
    try:
        if db is None:
            from common.db_pool import get_pool
            db = await get_pool()
        async with db.execute(
            """
            SELECT content FROM Posts
            WHERE board_id = ? AND author_id = 0 AND (
                content LIKE '%"is_anchor": true%' OR content LIKE '%"is_anchor":true%'
                OR content LIKE '%"is_cyberchad": true%' OR content LIKE '%"is_cyberchad":true%'
            )
            ORDER BY post_num DESC
            LIMIT 8
            """,
            (board_id,),
        ) as cur:
            rows = await cur.fetchall()
        _SEEDED_BOARDS.add(board_id)
        texts: list[str] = []
        for row in rows:
            raw_c = row[0] if row else None
            if not raw_c or not isinstance(raw_c, str):
                continue
            try:
                c = json.loads(raw_c)
            except Exception:
                continue
            if not isinstance(c, dict) or not (c.get("is_anchor") or c.get("is_cyberchad")):
                continue
            txt = str(c.get("roast_text") or c.get("text") or "").strip()
            if len(txt) >= 10:
                texts.append(txt)
        ordered = list(reversed(texts))
        if ordered and not get_recent_persona_outputs(board_id):
            seed_recent_persona_outputs(board_id, ordered)
            seeded = len(ordered)
    except Exception as exc:
        print(f"[Anchor] Recent output DB seed skipped for '{board_id}': {exc}", flush=True)
    return seeded


def _is_ai_sender_label(sender: str) -> bool:
    low = sender.strip().lower()
    if low in _AI_SENDER_TITLES:
        return True
    return any(low.startswith(title) for title in _AI_SENDER_TITLES)


def _extract_context_data(
    messages: Union[list[str], str],
    recent_outputs: list[str] | None = None,
) -> dict[str, Any]:
    """
    Extracts clean human thread lines, valid targetable `>>post_num` candidates,
    and any past AI outputs from either `build_cyberchad_context(...)` or raw list/str input.
    """
    raw_lines = messages.splitlines() if isinstance(messages, str) else list(messages or [])
    recent_norms = {
        re.sub(r"\s+", " ", r.strip().lower())
        for r in (recent_outputs or [])
        if r and len(r.strip()) >= 12
    }
    is_rate_limit_fn: Any = None
    try:
        from handlers.message_router import is_rate_limit_rejection_post as _rl_check
        is_rate_limit_fn = _rl_check
    except Exception:
        is_rate_limit_fn = None

    section = "raw"
    saw_post_ids = False
    display_lines: list[str] = []
    worthy_candidates: dict[int, str] = {}
    extra_recent_outputs: list[str] = []
    lore_lines: list[str] = []
    memory_lines: list[str] = []

    for item in raw_lines:
        if not isinstance(item, str):
            continue
        line = item.strip()
        if not line:
            continue

        hdr = _CTX_BLOCK_HEADER_RE.match(line)
        if hdr:
            hdr_low = hdr.group(1).lower()
            if "блок 3" in hdr_low:
                section = "block3"
            elif "блок 5" in hdr_low:
                section = "block5"
            elif "блок лора доски" in hdr_low or "лора доски" in hdr_low:
                section = "lore"
            elif "память о собеседнике" in hdr_low or "память" in hdr_low:
                section = "memory"
            else:
                section = "skip"
            continue

        if section == "skip":
            continue

        if section == "lore":
            lore_lines.append(line)
            continue

        if section == "memory":
            memory_lines.append(line)
            continue

        if section == "block5":
            if line.startswith("("):
                continue
            m_past = _CTX_PAST_OUTPUT_RE.match(line)
            if m_past:
                past_txt = m_past.group(1).strip()
                if len(past_txt) >= 10:
                    extra_recent_outputs.append(past_txt)
            continue

        m_post = _CTX_POST_LINE_RE.match(line)
        if m_post:
            saw_post_ids = True
            pnum = int(m_post.group(1))
            sender = m_post.group(2).strip()
            body = m_post.group(3).strip()
            if _is_ai_sender_label(sender):
                continue
            body_low = body.lower()
            if any(marker in body_low for marker in _SYSTEM_NOISE_MARKERS):
                continue
            if is_rate_limit_fn is not None:
                try:
                    if is_rate_limit_fn({"text": body}):
                        continue
                except Exception:
                    pass
            norm_b = re.sub(r"\s+", " ", body_low)
            if norm_b in recent_norms or any(rn[:40] in norm_b for rn in recent_norms if len(rn) >= 40):
                continue
            has_media = bool(_MEDIA_DESC_HINT_RE.search(body))
            worthy, _ = is_target_worthy_for_spontaneous(body, has_media_desc=has_media)
            if not worthy:
                continue
            worthy_candidates[pnum] = body
            display_lines.append(f">>{pnum} {sender}: {body[:_CTX_BODY_MAX_CHARS]}")
            continue

        m_short = _CTX_POST_NO_SENDER_RE.match(line)
        if m_short:
            saw_post_ids = True
            pnum = int(m_short.group(1))
            body = m_short.group(2).strip()
            body_low = body.lower()
            if any(marker in body_low for marker in _SYSTEM_NOISE_MARKERS):
                continue
            if is_rate_limit_fn is not None:
                try:
                    if is_rate_limit_fn({"text": body}):
                        continue
                except Exception:
                    pass
            norm_b = re.sub(r"\s+", " ", body_low)
            if norm_b in recent_norms or any(rn[:40] in norm_b for rn in recent_norms if len(rn) >= 40):
                continue
            has_media = bool(_MEDIA_DESC_HINT_RE.search(body))
            worthy, _ = is_target_worthy_for_spontaneous(body, has_media_desc=has_media)
            if not worthy:
                continue
            worthy_candidates[pnum] = body
            display_lines.append(f">>{pnum}: {body[:_CTX_BODY_MAX_CHARS]}")
            continue

        if section == "block3":
            continue

        low = line.lower()
        if any(marker in low for marker in _SYSTEM_NOISE_MARKERS):
            continue
        if is_rate_limit_fn is not None:
            try:
                if is_rate_limit_fn({"text": line}):
                    continue
            except Exception:
                pass
        norm = re.sub(r"\s+", " ", low)
        if norm in recent_norms or any(rn[:40] in norm for rn in recent_norms if len(rn) >= 40):
            continue
        display_lines.append(line)

    return {
        "display_lines": display_lines,
        "worthy_candidates": worthy_candidates,
        "extra_recent_outputs": extra_recent_outputs,
        "lore_lines": lore_lines,
        "memory_lines": memory_lines,
        "saw_post_ids": saw_post_ids,
    }


def _extract_meme_pairs(lines: list[str]) -> list[tuple[int, str]]:
    """Maps non-AI context lines to (synthetic_author_id, text) pairs for recurring-meme detection."""
    pairs: list[tuple[int, str]] = []
    sender_uids: dict[str, int] = {}
    next_uid = 1
    for line in lines:
        if not isinstance(line, str):
            continue
        stripped = line.strip()
        if not stripped:
            continue
        m_post = _CTX_POST_LINE_RE.match(stripped)
        if m_post:
            sender = m_post.group(2).strip()
            body = m_post.group(3).strip()
            if _is_ai_sender_label(sender):
                continue
            sender_norm = sender.lower()
            if "[" in sender_norm and "]" in sender_norm:
                uid = sender_uids.get(sender_norm)
                if uid is None:
                    uid = next_uid
                    sender_uids[sender_norm] = uid
                    next_uid += 1
            else:
                uid = next_uid
                next_uid += 1
            if body:
                pairs.append((uid, body))
            continue
        m_short = _CTX_POST_NO_SENDER_RE.match(stripped)
        if m_short:
            body = m_short.group(2).strip()
            if body:
                pairs.append((next_uid, body))
                next_uid += 1
            continue
        pairs.append((next_uid, stripped))
        next_uid += 1
    return pairs


def _filter_context_lines(
    messages: Union[list[str], str],
    recent_outputs: list[str] | None = None,
) -> list[str]:
    """Removes system announcements, /market & /auction ads, rate-limit notices, and Anchor's own lines."""
    return _extract_context_data(messages, recent_outputs=recent_outputs)["display_lines"]


def _resolve_anchor_trim_limits(len_profile: dict[str, Any] | None = None) -> tuple[int, int]:
    """Returns (max_words, max_chars) honoring anchor_len_profile, bounded by ANCHOR_MAX_*."""
    if isinstance(len_profile, dict):
        mw = len_profile.get("max_words")
        mc = len_profile.get("max_chars")
        raw_words = (
            int(mw)
            if isinstance(mw, (int, float)) and not isinstance(mw, bool) and mw > 0
            else ANCHOR_MAX_WORDS
        )
        raw_chars = (
            int(mc)
            if isinstance(mc, (int, float)) and not isinstance(mc, bool) and mc > 0
            else ANCHOR_MAX_CHARS
        )
        return min(raw_words, ANCHOR_MAX_WORDS), min(raw_chars, ANCHOR_MAX_CHARS)
    return ANCHOR_MAX_WORDS, ANCHOR_MAX_CHARS


async def _author_has_cyberchad_amulet(
    author_id: int | None,
    board_id: str,
    *,
    in_test_env: bool = False,
) -> bool:
    """Checks whether target author currently holds an active Cyberchad amulet."""
    if (
        not author_id
        or isinstance(author_id, bool)
        or author_id <= 0
        or author_id in AI_AUTHOR_IDS
        or is_mimicry_uid(author_id)
    ):
        return False
    try:
        import ai_manager
        checker = getattr(ai_manager, "check_user_has_cyberchad_amulet", None)
        if not callable(checker):
            return False
        if in_test_env:
            import common.db_pool as _db_pool
            is_real_checker = getattr(checker, "__module__", "") == "ai_manager"
            is_real_pool = getattr(_db_pool.get_pool, "__module__", "") == "common.db_pool"
            if is_real_checker and is_real_pool:
                return False
        return bool(await checker(author_id, board_id))
    except Exception:
        return False


async def _author_disabled_ai_roasts(
    author_id: int,
    board_id: str,
    *,
    in_test_env: bool = False,
) -> bool:
    """Checks RAM user_settings + Users (disable_ai_roasts=1 or is_isolated=1) cross-board with test-pool safety."""
    if (
        not author_id
        or isinstance(author_id, bool)
        or author_id <= 0
        or author_id in AI_AUTHOR_IDS
        or is_mimicry_uid(author_id)
    ):
        return False
    try:
        import shared_state
        b_data = getattr(shared_state, "board_data", {}).get(board_id)
        if isinstance(b_data, dict):
            u_map = b_data.get("user_settings")
            if isinstance(u_map, dict):
                u_entry = u_map.get(author_id)
                if isinstance(u_entry, dict) and (
                    u_entry.get("disable_ai_roasts")
                    or u_entry.get("hide_ai_slop")
                    or u_entry.get("is_isolated")
                ):
                    return True
    except Exception:
        pass
    try:
        import common.db_pool as _db_pool
        if in_test_env:
            is_real_pool = getattr(_db_pool.get_pool, "__module__", "") == "common.db_pool"
            if is_real_pool:
                return False
        db = await _db_pool.get_pool()
        async with db.execute(
            "SELECT 1 FROM Users WHERE user_id = ? "
            "AND (COALESCE(disable_ai_roasts, 0) = 1 OR COALESCE(is_isolated, 0) = 1) "
            "LIMIT 1",
            (int(author_id),),
        ) as cur:
            return bool(await cur.fetchone())
    except Exception:
        return False


_IMMUNITY_BANNER_RE = re.compile(
    r"(?:🛡\s*автор\s+поста\s*#|имеет\s+временный\s+иммунитет|защищён\s+оберегом\s+—)",
    re.IGNORECASE,
)


async def _filter_eligible_worthy_candidates(
    board_id: str,
    worthy_candidates: dict[int, str],
    *,
    in_test_env: bool = False,
    now: float | None = None,
) -> tuple[dict[int, str], str]:
    """
    Filters candidate post IDs BEFORE sleeping / calling LLM:
    drops already-replied posts, system/immunity banners, AI-authored posts,
    authors on same_anon_cooldown, authors with disable_ai_roasts=1,
    and authors protected by an active cyberchad_amulet.
    Returns (eligible_dict, empty_reason).
    """
    if not worthy_candidates:
        return {}, "no_worthy_targets"

    ts = time.time() if now is None else float(now)
    remaining = dict(worthy_candidates)
    removed_replied = False
    removed_ai = False
    removed_cooldown = False
    removed_amulet = False
    removed_opt_out = False
    removed_system = False
    removed_stale = False
    amulet_cache: dict[int, bool] = {}
    opt_out_cache: dict[int, bool] = {}

    already_replied = await _find_replied_post_nums(
        board_id, set(remaining.keys()), in_test_env=in_test_env
    )
    if already_replied:
        removed_replied = True
        remaining = {pnum: txt for pnum, txt in remaining.items() if pnum not in already_replied}
        if not remaining:
            return {}, "already_replied"

    eligible: dict[int, str] = {}
    for pnum, txt in remaining.items():
        if txt and _IMMUNITY_BANNER_RE.search(str(txt)):
            removed_system = True
            continue
        t_aid, t_txt, t_is_ai, t_ts = await _resolve_target_post_meta(
            board_id, pnum, in_test_env=in_test_env, include_timestamp=True
        )
        if t_is_ai:
            removed_ai = True
            continue
        if t_txt and _IMMUNITY_BANNER_RE.search(str(t_txt)):
            removed_system = True
            continue
        if (
            t_ts is not None
            and t_ts > 0.0
            and (ts - t_ts) > TARGET_MAX_AGE_SEC
        ):
            removed_stale = True
            continue
        if t_aid is not None and t_aid > 0:
            opted_out = opt_out_cache.get(t_aid)
            if opted_out is None:
                opted_out = await _author_disabled_ai_roasts(
                    t_aid, board_id, in_test_env=in_test_env
                )
                opt_out_cache[t_aid] = opted_out
            if opted_out:
                removed_opt_out = True
                continue
            _u_ok, u_reason = can_fire_spontaneous(
                board_id, target_user_id=t_aid, now=ts
            )
            if u_reason == "same_anon_cooldown":
                removed_cooldown = True
                continue
            has_am = amulet_cache.get(t_aid)
            if has_am is None:
                has_am = await _author_has_cyberchad_amulet(
                    t_aid, board_id, in_test_env=in_test_env
                )
                amulet_cache[t_aid] = has_am
            if has_am:
                removed_amulet = True
                continue
        eligible[pnum] = txt

    if eligible:
        return eligible, "ok"
    if removed_opt_out:
        return {}, "disable_ai_roasts"
    if removed_amulet:
        return {}, "has_amulet"
    if removed_cooldown:
        return {}, "same_anon_cooldown"
    if removed_system:
        return {}, "system_banner_only"
    if removed_stale:
        return {}, "stale_targets_only"
    if removed_ai:
        return {}, "ai_authored_only"
    if removed_replied:
        return {}, "already_replied"
    return {}, "no_worthy_targets"


def _build_anchor_prompt(
    messages: Union[list[str], str],
    *,
    persona: PersonaSpec | None = None,
    recent_outputs: list[str] | None = None,
    board_id: str | None = None,
    context_data: dict[str, Any] | None = None,
    memory_block: str = "",
    length_profile: dict[str, Any] | None = None,
) -> str:
    ctx = context_data if context_data is not None else _extract_context_data(messages, recent_outputs=recent_outputs)
    tail: list[str] = ctx["display_lines"][-CONTEXT_WINDOW:]
    tail_nums = {
        int(m.group(1))
        for line in tail
        if (m := re.match(r"^>>(\d+)\b", line))
    }
    worthy_candidates: dict[int, str] = {
        pnum: txt
        for pnum, txt in ctx["worthy_candidates"].items()
        if pnum in tail_nums
    }
    combined_recent = list(recent_outputs or []) + [
        r for r in ctx.get("extra_recent_outputs", []) if r not in (recent_outputs or [])
    ]

    if not tail:
        context = "В треде тихо. Отпусти короткую злую матерную реплику про эту тишину в стиле /b/."
        target_sample = ""
    else:
        context = "\n".join(f"• {m[:_CTX_DISPLAY_MAX_CHARS]}" for m in tail)
        target_sample = tail[-1]

    lore_block = ""
    meme_words: list[str] = []
    if tail:
        try:
            meme_pairs = _extract_meme_pairs(tail)
            meme_words = detect_recurring_thread_memes(meme_pairs)
        except Exception:
            meme_words = []
    if board_id:
        try:
            lore_block = format_board_lore_block(board_id, max_items=3, meme_words=meme_words)
        except Exception:
            lore_block = ""
    passed_lore_lines = [l.strip() for l in ctx.get("lore_lines", []) if l and l.strip()]
    if passed_lore_lines:
        if lore_block:
            existing_low = lore_block.lower()
            extra_lore = [l for l in passed_lore_lines if l.lower() not in existing_low]
            if extra_lore:
                lore_block = lore_block.rstrip() + "\n" + "\n".join(extra_lore) + "\n\n"
        else:
            lore_block = (
                "=== [БЛОК ЛОРА ДОСКИ — упоминай ТОЛЬКО если смешно и в тему, не тяни за уши] ===\n"
                + "\n".join(passed_lore_lines)
                + "\n\n"
            )

    effective_memory = (memory_block or "").strip()
    if not effective_memory:
        passed_mem_lines = [l.strip() for l in ctx.get("memory_lines", []) if l and l.strip()]
        if passed_mem_lines:
            effective_memory = "=== [ПАМЯТЬ О СОБЕСЕДНИКЕ] ===\n" + "\n".join(passed_mem_lines)

    anchor_len_profile = (
        length_profile
        if isinstance(length_profile, dict)
        else pick_voice_length_profile(
            target_mode="thread",
            source_text=target_sample,
            is_spontaneous=True,
        )
    )
    prompt_max_words, prompt_max_chars = _resolve_anchor_trim_limits(anchor_len_profile)
    length_hint = build_length_mirror_hint(target_sample, length_profile=anchor_len_profile)
    recent_block = ""
    if combined_recent:
        recent_lines = [r.strip()[:180] for r in combined_recent[-6:] if r and r.strip()]
        if recent_lines:
            _openings_seen: list[str] = []
            _overused_words = ("Ебать", "Ты", "Слышь")
            _first_words: list[str] = []
            for _rl in combined_recent:
                _mw = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", _rl or "")
                if _mw:
                    _first_words.append(_mw[0])
            _low_set = {w.lower().replace("ё", "е") for w in _first_words}
            for _ow in _overused_words:
                if _ow.lower() in _low_set and _ow not in _openings_seen:
                    _openings_seen.append(_ow)
            for _fw in reversed(_first_words[-6:]):
                if _fw.lower() not in {o.lower() for o in _openings_seen}:
                    _openings_seen.append(_fw)
            _openings_hint = (
                "ЗАПРЕЩЁННЫЕ ЗАЧИНЫ (НЕ начинай с этих слов!): "
                + ", ".join(f"«{op}»" for op in _openings_seen[:12])
                + "\n"
                if _openings_seen
                else ""
            )
            formatted_recent = "\n".join(f"- {line}" for line in recent_lines)
            recent_block = (
                "\n\n=== [БЛОК 5] НЕДАВНИЕ РЕПЛИКИ ПЕРСОН (НЕ ПОВТОРЯТЬ!) ===\n"
                f"{_openings_hint}"
                f"{formatted_recent}\n"
                "Запрещено повторять их зачины, формулировки, образы или мораль — зайди с нового угла."
            )

    voice_anchor = get_persona_voice_anchor(persona.persona_id if persona else None)
    voice_anchor_section = (
        f"\n\n=== [ЯКОРЬ ГОЛОСА: {persona.persona_id.upper()}] ===\n{voice_anchor}"
        if (voice_anchor and persona is not None)
        else ""
    )
    lore_section = f"\n\n{lore_block.rstrip()}" if lore_block else ""
    memory_section = f"\n\n{effective_memory}" if effective_memory else ""
    is_waifu_prompt = bool(persona and persona.persona_id == "waifu")
    if worthy_candidates:
        id_list = ", ".join(str(n) for n in sorted(worthy_candidates))
        if is_waifu_prompt:
            task_block = (
                f"{length_hint} "
                "Выбери ОДИН самый живой и интересный пост из списка выше (по его точному номеру >>N) "
                "и отреагируй в образе Кибервайфу — тепло, игриво, с лёгкой дружелюбной подколкой по реальным словам и деталям поста, "
                f"держа указанный объём ({anchor_len_profile['label']}, до {prompt_max_words} слов, ~{prompt_max_chars} симв.). "
                "Без площадного мата, без грязной злобы, без клише техподдержки, без пересказа и без училкиной душноты про орфографию. "
                "Не называй анонимный тег/ID поста ником в телеграме.\n\n"
                f"Допустимые target_post_num: [{id_list}]\n"
                "Ответь СТРОГО одним JSON-объектом без markdown-обёрток:\n"
                '{"reply": true, "target_post_num": <число из списка выше>, "text": "<текст под озвучку>"}\n'
                "Если ни один пост не цепляет, верни:\n"
                '{"reply": false, "target_post_num": null, "text": ""}'
            )
        else:
            task_block = (
                f"{length_hint} "
                "Выбери ОДИН самый живой, тупой или наглый пост из списка выше (по его точному номеру >>N) "
                "и разнеси его по реальным словам и деталям сочным русским матом, злым двачерским угаром и чёрным юмором — "
                f"держи указанный объём ({anchor_len_profile['label']}, до {prompt_max_words} слов, ~{prompt_max_chars} симв.). "
                "Крой хуями по делу, без вежливых обходов, без причёсанной морали, без пересказа и без училкиной душноты про орфографию/запятые. "
                "Не называй анонимный тег/ID поста ником в телеграме.\n\n"
                f"Допустимые target_post_num: [{id_list}]\n"
                "Ответь СТРОГО одним JSON-объектом без markdown-обёрток:\n"
                '{"reply": true, "target_post_num": <число из списка выше>, "text": "<текст под озвучку>"}\n'
                "Если ни один пост не тянет на меткий укол, верни:\n"
                '{"reply": false, "target_post_num": null, "text": ""}'
            )
    else:
        if is_waifu_prompt:
            task_block = (
                f"{length_hint} "
                "Отреагируй в образе Кибервайфу — тепло, игриво и с лёгкой ехидной улыбкой точно на конкретные слова или ситуацию из треда "
                f"({anchor_len_profile['label']}, до {prompt_max_words} слов, ~{prompt_max_chars} симв.). "
                "Без площадного мата, без грязной злобы, без клише техподдержки, без пересказа и без училкиной душноты про орфографию. "
                "Не называй анонимный тег/ID поста ником в телеграме.\n\n"
                "ТВОЙ ОТВЕТ (только чистый текст реплики под озвучку):"
            )
        else:
            task_block = (
                f"{length_hint} "
                "Отреагируй сочным отборным матом и злой двачерской иронией точно на конкретные слова или ситуацию из треда, в стиле /b/ "
                f"({anchor_len_profile['label']}, до {prompt_max_words} слов, ~{prompt_max_chars} симв.). "
                "Без вежливой воды, без пересказа, без морали и без училкиной душноты про орфографию. "
                "Не называй анонимный тег/ID поста ником в телеграме.\n\n"
                "ТВОЙ ОТВЕТ (только чистый текст реплики под озвучку):"
            )

    return (
        f"=== ПОСЛЕДНИЕ СООБЩЕНИЯ В ТРЕДЕ ===\n{context}"
        f"{lore_section}"
        f"{memory_section}"
        f"{voice_anchor_section}"
        f"{recent_block}\n\n"
        "=== ЗАДАЧА ===\n"
        f"{task_block}"
    )


def _coerce_bool_value(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("false", "0", "no", "off", ""):
            return False
        if low in ("true", "1", "yes", "on"):
            return True
    return bool(val)


def _coerce_post_num(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str):
        s = val.strip().lstrip(">").lstrip("#").strip()
        if s.isdecimal():
            n = int(s)
            return n if n > 0 else None
    return None


def parse_anchor_response(
    raw: str | None,
    valid_post_nums: set[int] | None = None,
    *,
    require_target_id: bool = False,
) -> dict[str, Any]:
    """
    Parses Anchor JSON (`{"reply": true, "target_post_num": 123456, "text": "..."}`),
    strictly rejecting hallucinated or missing post IDs when context carries IDs.
    Allows plain-text fallback ONLY when `require_target_id=False` and no IDs are present.
    """
    if not raw or not isinstance(raw, str) or "Нейронка" in raw:
        return {"reply": False, "target_post_num": None, "text": "", "reason": "llm_error"}

    clean_raw = strip_reasoning_and_markup(raw)
    if not clean_raw:
        return {"reply": False, "target_post_num": None, "text": "", "reason": "empty"}

    allowed_ids = valid_post_nums or set()
    must_match_id = bool(require_target_id or allowed_ids)

    json_candidate: str | None = None
    m_fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", clean_raw, re.DOTALL | re.IGNORECASE)
    if m_fence:
        json_candidate = m_fence.group(1).strip()
    else:
        m_brace = re.search(r"(\{[\s\S]*\})", clean_raw)
        if m_brace:
            json_candidate = m_brace.group(1).strip()

    if json_candidate:
        try:
            parsed = json.loads(json_candidate)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            text_val = str(parsed.get("text") or "").strip()
            reply_raw = parsed.get("reply")
            reply_flag = bool(text_val) if reply_raw is None else _coerce_bool_value(reply_raw, default=False)
            if not reply_flag:
                return {"reply": False, "target_post_num": None, "text": "", "reason": "model_declined"}
            picked_num = _coerce_post_num(parsed.get("target_post_num"))
            if must_match_id:
                if picked_num is None:
                    return {"reply": False, "target_post_num": None, "text": "", "reason": "missing_target_id"}
                if picked_num not in allowed_ids:
                    return {"reply": False, "target_post_num": None, "text": "", "reason": "hallucinated_target_id"}
            else:
                picked_num = None
            if not text_val:
                return {"reply": False, "target_post_num": None, "text": "", "reason": "empty"}
            return {"reply": True, "target_post_num": picked_num, "text": text_val, "reason": "ok"}

    if re.search(r'"(?:reply|target_post_num|text)"\s*:', clean_raw, re.IGNORECASE):
        if re.search(r'"reply"\s*:\s*false', clean_raw, re.IGNORECASE):
            return {"reply": False, "target_post_num": None, "text": "", "reason": "model_declined"}
        return {"reply": False, "target_post_num": None, "text": "", "reason": "malformed_json"}

    if must_match_id:
        return {"reply": False, "target_post_num": None, "text": "", "reason": "missing_target_id"}
    return {"reply": True, "target_post_num": None, "text": clean_raw, "reason": "ok_plain"}


def _format_anchor_caption(
    spec: PersonaSpec,
    reply_text: str,
    *,
    reply_to_post: int | None = None,
) -> str:
    """Returns minimal neutral ref (NO persona theater, NO <tg-spoiler>)."""
    _ = (spec, reply_text)  # full transcript stays in content['roast_text']
    base = pick_voice_caption(spec.persona_id).replace("<tg-spoiler>", "").replace("</tg-spoiler>", "").strip()
    if reply_to_post and isinstance(reply_to_post, int) and reply_to_post > 0:
        if not base:
            return ""
        suffix = f" (>>{reply_to_post})"
        max_base = max(1, ANCHOR_CAPTION_MAX_LEN - len(suffix) - 1)
        return f"{base[:max_base].rstrip()}{suffix}"
    return base[: ANCHOR_CAPTION_MAX_LEN - 1].rstrip()


def _validate_and_sanitize_candidate(
    raw: str | None,
    recent_outputs: list[str],
) -> tuple[str, str]:
    """Returns (cleaned_text, reason) where reason == 'ok' only when safe, non-empty, and non-repeating."""
    if not raw or not isinstance(raw, str) or "Нейронка" in raw:
        return "", "llm_error"
    cleaned, status = sanitize_persona_output(
        raw,
        recent_outputs=recent_outputs,
        strip_slang=True,
        check_safety=True,
    )
    if status != "ok":
        return "", status
    if has_dead_cliche(cleaned):
        return "", "dead_cliche"
    if len(cleaned) < 5:
        return "", "too_short"
    if is_similar_recent_output(cleaned, recent_outputs):
        return "", "duplicate"
    return cleaned, "ok"


async def generate_anchor_decision(
    context_messages: Union[list[str], str],
    *,
    board_id: str = "b",
    persona: PersonaSpec | None = None,
    recent_outputs: list[str] | None = None,
    require_target_id: bool | None = None,
    pre_ctx_data: dict[str, Any] | None = None,
    pre_worthy_candidates: dict[int, str] | None = None,
) -> dict[str, Any]:
    """
    Target-aware Anchor generator with Smart Silence:
    returns {"reply": False, ...} on failure, model decline, refusal/meta/unsafe leak,
    hallucinated/missing target_post_num, duplicate, or generic soup failing specificity gate.
    """
    spec = persona or pick_anchor_persona(board_id)
    base_recent = list(recent_outputs) if recent_outputs is not None else get_recent_persona_outputs(board_id)
    ctx_data = (
        pre_ctx_data
        if pre_ctx_data is not None
        else _extract_context_data(context_messages, recent_outputs=base_recent)
    )
    tail_lines: list[str] = ctx_data["display_lines"][-CONTEXT_WINDOW:]
    in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    empty_reason = "no_worthy_targets"
    if pre_worthy_candidates is not None:
        worthy_candidates = dict(pre_worthy_candidates)
    else:
        tail_nums = {
            int(m.group(1))
            for line in tail_lines
            if (m := re.match(r"^>>(\d+)\b", line))
        }
        worthy_candidates = {
            pnum: txt
            for pnum, txt in ctx_data["worthy_candidates"].items()
            if pnum in tail_nums
        }
        if worthy_candidates:
            worthy_candidates, empty_reason = await _filter_eligible_worthy_candidates(
                board_id, worthy_candidates, in_test_env=in_test_env
            )
    if not worthy_candidates and ctx_data.get("saw_post_ids"):
        return {
            "reply": False,
            "target_post_num": None,
            "target_text": "",
            "text": "",
            "reason": empty_reason,
        }

    ctx_for_prompt = {
        **ctx_data,
        "display_lines": tail_lines,
        "worthy_candidates": worthy_candidates,
    }
    combined_recent = list(base_recent) + [
        r for r in ctx_data.get("extra_recent_outputs", []) if r not in base_recent
    ]
    valid_ids = set(worthy_candidates.keys())
    must_match_id = bool(valid_ids) if require_target_id is None else bool(require_target_id)
    context_text = " ".join(tail_lines)
    target_sample = tail_lines[-1] if tail_lines else ""
    anchor_len_profile = pick_voice_length_profile(
        target_mode="thread",
        source_text=target_sample,
        is_spontaneous=True,
    )
    trim_max_words, trim_max_chars = _resolve_anchor_trim_limits(anchor_len_profile)

    def _eval_raw(raw_out: str | None) -> tuple[dict[str, Any], str]:
        parsed = parse_anchor_response(
            raw_out,
            valid_post_nums=valid_ids,
            require_target_id=must_match_id,
        )
        if not parsed["reply"]:
            return parsed, str(parsed["reason"])
        cleaned, status = _validate_and_sanitize_candidate(parsed["text"], combined_recent)
        if status != "ok":
            return parsed, status
        picked = parsed["target_post_num"]
        target_text = worthy_candidates.get(picked, "") if picked is not None else ""
        gate_target = target_text if target_text else context_text
        if not check_specificity_gate(cleaned, gate_target, context_text):
            return parsed, "failed_specificity"
        trimmed = trim_sniper_voice_text(
            cleaned,
            max_words=trim_max_words,
            max_chars=trim_max_chars,
        )
        if len(trimmed) < 10:
            return parsed, "too_short"
        if is_similar_recent_output(trimmed, combined_recent):
            return parsed, "duplicate"
        if not check_specificity_gate(trimmed, gate_target, context_text):
            return parsed, "failed_specificity_after_trim"
        return {
            "reply": True,
            "target_post_num": picked,
            "target_text": target_text,
            "text": trimmed,
            "length_profile": anchor_len_profile,
            "reason": "ok",
        }, "ok"

    try:
        from summarize import summarize_text_with_hf

        prompt = spec.system_prompt
        target_memory_block = ""
        target_mem_author_id: int | None = None
        if not ctx_for_prompt.get("memory_lines") and len(worthy_candidates) == 1:
            only_pnum = next(iter(worthy_candidates))
            try:
                t_aid, _t_text, t_is_ai = await _resolve_target_post_meta(
                    board_id,
                    only_pnum,
                    in_test_env=in_test_env,
                )
                if (
                    t_aid is not None
                    and t_aid > 0
                    and not t_is_ai
                    and t_aid not in AI_AUTHOR_IDS
                    and not is_mimicry_uid(t_aid)
                ):
                    _mem = await load_user_persona_memory(board_id, t_aid)
                    target_memory_block = format_persona_memory_block(_mem, mark_injected=True)
                    target_mem_author_id = t_aid
            except Exception as mem_err:
                print(f"[Anchor:{spec.persona_id}] PersonaMemory load skipped: {mem_err}", flush=True)
        _ = target_mem_author_id
        user_text = _build_anchor_prompt(
            context_messages,
            persona=spec,
            recent_outputs=combined_recent,
            board_id=board_id,
            context_data=ctx_for_prompt,
            memory_block=target_memory_block,
            length_profile=anchor_len_profile,
        )

        raw_primary = await summarize_text_with_hf(
            prompt=prompt,
            text_dump=user_text,
            model_preference="persona",
        )
        decision, status = _eval_raw(raw_primary)
        if status == "ok":
            return decision
        if status == "model_declined":
            print(f"[Anchor:{spec.persona_id}] Primary model declined to reply (smart silence).", flush=True)
            return {"reply": False, "target_post_num": None, "target_text": "", "text": "", "reason": "model_declined"}
        if status == "llm_error":
            print(f"[Anchor:{spec.persona_id}] Smart silence: primary cascade exhausted (llm_error); skipping redundant retry.", flush=True)
            return {"reply": False, "target_post_num": None, "target_text": "", "text": "", "reason": "llm_error"}

        retry_user_text = user_text
        if status in ("hallucinated_target_id", "missing_target_id", "malformed_json") and valid_ids:
            id_csv = ", ".join(str(n) for n in sorted(valid_ids))
            retry_user_text = (
                f"{user_text}\n\n"
                f"НАПОМИНАНИЕ ФОРМАТА: прошлая попытка отклонена ({status}). "
                f"Верни СТРОГО один JSON-объект с target_post_num строго из [{id_csv}] "
                'или {"reply": false, "target_post_num": null, "text": ""}.'
            )

        print(
            f"[Anchor:{spec.persona_id}] Primary output rejected ({status}). Retrying Groq Llama.",
            flush=True,
        )
        raw_fallback = await summarize_text_with_hf(
            prompt=prompt,
            text_dump=retry_user_text,
            model_preference="llama",
        )
        decision, status = _eval_raw(raw_fallback)
        if status == "ok":
            return decision

        print(f"[Anchor:{spec.persona_id}] Smart silence: fallback LLM rejected ({status}).", flush=True)
        return {"reply": False, "target_post_num": None, "target_text": "", "text": "", "reason": status}

    except Exception as e:
        print(f"[Anchor:{spec.persona_id}] Smart silence: LLM generation failed: {e}.", flush=True)
        return {"reply": False, "target_post_num": None, "target_text": "", "text": "", "reason": "llm_exception"}


async def generate_anchor_reply(
    context_messages: Union[list[str], str],
    *,
    board_id: str = "b",
    persona: PersonaSpec | None = None,
    recent_outputs: list[str] | None = None,
    allow_canned_fallback: bool = True,
) -> str | None:
    """
    Backward-compatible string helper for direct callers/unit tests.
    `fire_anchor_post()` uses `generate_anchor_decision()` with Smart Silence (no canned soup).
    """
    spec = persona or pick_anchor_persona(board_id)
    recent = list(recent_outputs) if recent_outputs is not None else get_recent_persona_outputs(board_id)
    try:
        from summarize import summarize_text_with_hf

        prompt = spec.system_prompt
        tail_lines = _filter_context_lines(context_messages, recent_outputs=recent)[-CONTEXT_WINDOW:]
        target_sample = tail_lines[-1] if tail_lines else ""
        anchor_len_profile = pick_voice_length_profile(
            target_mode="thread",
            source_text=target_sample,
            is_spontaneous=True,
        )
        trim_max_words, trim_max_chars = _resolve_anchor_trim_limits(anchor_len_profile)
        user_text = _build_anchor_prompt(
            context_messages,
            persona=spec,
            recent_outputs=recent,
            board_id=board_id,
            length_profile=anchor_len_profile,
        )

        # 1. Try Primary LLM (Gemini Persona)
        raw_primary = await summarize_text_with_hf(
            prompt=prompt,
            text_dump=user_text,
            model_preference="persona",
        )
        parsed_p = parse_anchor_response(raw_primary, valid_post_nums=None, require_target_id=False)
        reply, status = (
            _validate_and_sanitize_candidate(parsed_p["text"], recent)
            if parsed_p["reply"]
            else ("", str(parsed_p["reason"]))
        )

        # 2. Retry once with Groq Llama on failure, refusal, meta/unsafe leak, or repeat
        if status != "ok":
            print(
                f"[Anchor:{spec.persona_id}] Primary output rejected ({status}). Retrying Groq Llama.",
                flush=True,
            )
            raw_fallback = await summarize_text_with_hf(
                prompt=prompt,
                text_dump=user_text,
                model_preference="llama",
            )
            parsed_f = parse_anchor_response(raw_fallback, valid_post_nums=None, require_target_id=False)
            reply, status = (
                _validate_and_sanitize_candidate(parsed_f["text"], recent)
                if parsed_f["reply"]
                else ("", str(parsed_f["reason"]))
            )

        # 3. Deterministic non-repeating in-character fallback (direct helper callers only)
        if status != "ok":
            if not allow_canned_fallback:
                return None
            print(
                f"[Anchor:{spec.persona_id}] Fallback LLM rejected ({status}). Using non-repeating cast line.",
                flush=True,
            )
            reply = pick_non_repeating_fallback(spec.fallback_lines, recent)

        reply = trim_sniper_voice_text(
            reply,
            max_words=trim_max_words,
            max_chars=trim_max_chars,
        )
        if reply:
            return reply
        return pick_non_repeating_fallback(spec.fallback_lines, recent) if allow_canned_fallback else None

    except Exception as e:
        if not allow_canned_fallback:
            return None
        print(f"[Anchor:{spec.persona_id}] LLM generation failed: {e}. Using non-repeating cast line.", flush=True)
        return pick_non_repeating_fallback(spec.fallback_lines, recent)


_ORIG_GENERATE_ANCHOR_REPLY = generate_anchor_reply


def _parse_content_dict(raw_c: Any) -> dict[str, Any]:
    if isinstance(raw_c, dict):
        return raw_c
    if isinstance(raw_c, str) and raw_c:
        try:
            parsed = json.loads(raw_c)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _is_ai_reply_record(pdata: dict[str, Any], c_dict: dict[str, Any]) -> bool:
    raw_aid = pdata.get("author_id")
    if raw_aid is None:
        raw_aid = pdata.get("user_id")
    if raw_aid == 0 and not isinstance(raw_aid, bool):
        return True
    if c_dict.get("persona_id"):
        return True
    return is_ai_authored_post(pdata, c_dict)


async def _find_replied_post_nums(
    board_id: str,
    candidate_nums: set[int],
    *,
    in_test_env: bool = False,
    db=None,
) -> set[int]:
    """
    Returns subset of `candidate_nums` that ALREADY have an AI/persona reply in RAM
    (`messages_storage` / `recent_posts` if present) or SQLite `Posts` (read-only).
    """
    targets = {int(n) for n in candidate_nums if isinstance(n, int) and not isinstance(n, bool) and n > 0}
    if not targets:
        return set()
    replied: set[int] = set()

    try:
        import shared_state
        ram_sources: list[dict[str, Any]] = []
        ms = getattr(shared_state, "messages_storage", None)
        if isinstance(ms, dict):
            ram_sources.extend(v for v in list(ms.values()) if isinstance(v, dict))
        rp = getattr(shared_state, "recent_posts", None)
        if isinstance(rp, dict):
            rp_val = rp.get(board_id)
            if isinstance(rp_val, (list, tuple, deque)):
                ram_sources.extend(v for v in list(rp_val) if isinstance(v, dict))
        elif isinstance(rp, (list, tuple, deque)):
            ram_sources.extend(v for v in list(rp) if isinstance(v, dict))

        for pdata in ram_sources:
            p_board = pdata.get("board_id")
            if p_board and p_board != board_id:
                continue
            c_dict = _parse_content_dict(pdata.get("content"))
            rep_to = (
                pdata.get("reply_to_post_num")
                or pdata.get("reply_to")
                or c_dict.get("reply_to")
                or c_dict.get("reply_to_post")
            )
            if isinstance(rep_to, int) and not isinstance(rep_to, bool) and rep_to in targets:
                if _is_ai_reply_record(pdata, c_dict):
                    replied.add(rep_to)
    except Exception as exc:
        print(f"[Anchor] RAM existing-reply check skipped: {exc}", flush=True)

    remaining = sorted(targets - replied)
    if remaining and (db is not None or not in_test_env):
        try:
            if db is None:
                from common.db_pool import get_pool
                db = await get_pool()
            for i in range(0, len(remaining), 400):
                chunk = remaining[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                async with db.execute(
                    f"""
                    SELECT reply_to_post_num, author_id, content FROM Posts
                    WHERE board_id = ? AND reply_to_post_num IN ({ph})
                      AND (
                        author_id = 0
                        OR content LIKE '%"persona_id"%'
                        OR content LIKE '%"is_anchor"%'
                        OR content LIKE '%"is_cyberchad"%'
                        OR content LIKE '%"is_ai"%'
                        OR content LIKE '%"is_ai_roast"%'
                      )
                    """,
                    (board_id, *chunk),
                ) as cur:
                    rows = await cur.fetchall()
                for row in rows:
                    rep_num, aid, raw_c = row[0], row[1], row[2]
                    if not isinstance(rep_num, int) or isinstance(rep_num, bool):
                        continue
                    c_dict = _parse_content_dict(raw_c)
                    if _is_ai_reply_record({"author_id": aid, "content": c_dict}, c_dict):
                        replied.add(rep_num)
        except Exception as exc:
            print(f"[Anchor] DB existing-reply check skipped for '{board_id}': {exc}", flush=True)

    return replied


async def _has_existing_ai_reply(
    board_id: str,
    post_num: int | None,
    *,
    in_test_env: bool = False,
    db=None,
) -> bool:
    if not post_num or post_num <= 0:
        return False
    return bool(await _find_replied_post_nums(board_id, {int(post_num)}, in_test_env=in_test_env, db=db))


async def _resolve_target_post_meta(
    board_id: str,
    post_num: int | None,
    *,
    in_test_env: bool = False,
    include_timestamp: bool = False,
) -> tuple[int | None, str, bool] | tuple[int | None, str, bool, float | None]:
    """Resolves (author_id, own_text, is_ai[, timestamp]) for a target_post_num without mutating DB."""
    if not post_num or post_num <= 0:
        return (None, "", False, None) if include_timestamp else (None, "", False)
    post_data: dict[str, Any] | None = None
    try:
        import shared_state
        cand = shared_state.messages_storage.get(post_num)
        if isinstance(cand, dict) and (not cand.get("board_id") or cand.get("board_id") == board_id):
            post_data = cand
    except Exception:
        post_data = None

    if post_data is None and not in_test_env:
        try:
            from common.db_pool import get_pool
            db = await get_pool()
            async with db.execute(
                "SELECT author_id, text_content, content, timestamp FROM Posts WHERE board_id = ? AND post_num = ? LIMIT 1",
                (board_id, post_num),
            ) as cur:
                row = await cur.fetchone()
            if row:
                raw_c = row[2]
                try:
                    parsed_c = json.loads(raw_c) if isinstance(raw_c, str) and raw_c else {}
                except Exception:
                    parsed_c = {}
                post_data = {
                    "board_id": board_id,
                    "author_id": row[0],
                    "text_content": row[1] or "",
                    "content": parsed_c if isinstance(parsed_c, dict) else {},
                    "timestamp": row[3],
                }
        except Exception as exc:
            print(f"[Anchor] target meta lookup skipped for >>{post_num}: {exc}", flush=True)

    if not isinstance(post_data, dict):
        return (None, "", False, None) if include_timestamp else (None, "", False)

    raw_c = post_data.get("content")
    if isinstance(raw_c, dict):
        c_dict = raw_c
    elif isinstance(raw_c, str):
        try:
            parsed = json.loads(raw_c)
            c_dict = parsed if isinstance(parsed, dict) else {}
        except Exception:
            c_dict = {}
    else:
        c_dict = {}

    is_ai = is_ai_authored_post(post_data, c_dict)
    raw_aid = post_data.get("author_id")
    if raw_aid is None:
        raw_aid = post_data.get("user_id")
    author_id = raw_aid if (isinstance(raw_aid, int) and not isinstance(raw_aid, bool)) else None
    own_text = str(
        c_dict.get("text")
        or c_dict.get("caption")
        or c_dict.get("transcription")
        or post_data.get("text_content")
        or post_data.get("text")
        or ""
    ).strip()
    if include_timestamp:
        raw_ts = post_data.get("timestamp")
        if raw_ts is None:
            raw_ts = c_dict.get("timestamp")
        ts_val: float | None = None
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
            ts_val = float(raw_ts)
        return author_id, own_text, is_ai, ts_val
    return author_id, own_text, is_ai


async def trigger_anchor_post(bot: "Bot", board_id: str, stream: str) -> bool:
    """
    Convenience helper called from message handlers when anchor_tick(board_id) is True.
    Prefers `ai_manager.build_cyberchad_context(board_id, limit_board=20, limit_author=0, limit_chad=6)`,
    falling back to `build_board_atmosphere_context` only if unavailable.
    """
    try:
        allowed, reason = can_fire_spontaneous(board_id, enforce_same_anon=False)
        if not allowed:
            print(f"[Anchor] trigger_anchor_post skipped on '{board_id}' ({reason})", flush=True)
            return False

        atmosphere: Union[list[str], str] = ""
        try:
            import ai_manager
            ctx_builder = getattr(ai_manager, "build_cyberchad_context", None)
            if callable(ctx_builder):
                atmosphere = await ctx_builder(board_id, limit_board=20, limit_author=0, limit_chad=6)
        except Exception as ctx_err:
            print(f"[Anchor] build_cyberchad_context unavailable for '{board_id}': {ctx_err}", flush=True)
            atmosphere = ""

        if not atmosphere or (isinstance(atmosphere, str) and not atmosphere.strip()):
            import __main__ as _main
            legacy_builder = getattr(_main, "build_board_atmosphere_context", None)
            if callable(legacy_builder):
                atmosphere = await legacy_builder(board_id, limit=15)

        if not atmosphere or (isinstance(atmosphere, str) and not atmosphere.strip()):
            print(f"[Anchor] No usable context for '{board_id}' (smart silence).", flush=True)
            return False

        return await fire_anchor_post(bot, board_id, stream, atmosphere)
    except Exception as e:
        print(f"[Anchor] trigger_anchor_post error: {e}", flush=True)
        return False
    finally:
        _in_flight_ts.pop(board_id, None)


async def fire_anchor_post(
    bot: "Bot",
    board_id: str,
    stream: str,
    recent_messages: Union[list[str], str],
    *,
    persona: PersonaSpec | None = None,
) -> bool:
    try:
        allowed, reason = can_fire_spontaneous(board_id, enforce_same_anon=False, now=time.time())
        if not allowed:
            print(f"[Anchor] Smart silence: board '{board_id}' blocked by coordinator ({reason})", flush=True)
            return False

        if _is_ai_manager_board_busy(board_id):
            print(f"[Anchor] Smart silence: board '{board_id}' busy with active persona reply", flush=True)
            return False

        spec = persona or pick_anchor_persona(board_id)
        in_test_env = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        recent = get_recent_persona_outputs(board_id)
        if not recent and not in_test_env and board_id not in _SEEDED_BOARDS:
            await _seed_recent_outputs_from_db(board_id)
            recent = get_recent_persona_outputs(board_id)
        pre_ctx = _extract_context_data(recent_messages, recent_outputs=recent)
        pre_tail_lines = pre_ctx["display_lines"][-CONTEXT_WINDOW:]
        pre_tail_nums = {
            int(m.group(1))
            for line in pre_tail_lines
            if (m := re.match(r"^>>(\d+)\b", line))
        }
        pre_worthy = {
            pnum: txt
            for pnum, txt in pre_ctx["worthy_candidates"].items()
            if pnum in pre_tail_nums
        }
        if pre_worthy:
            eligible_pre, pre_reason = await _filter_eligible_worthy_candidates(
                board_id, pre_worthy, in_test_env=in_test_env, now=time.time()
            )
            if not eligible_pre:
                print(
                    f"[Anchor:{spec.persona_id}] Smart silence before sleep/LLM on '{board_id}' ({pre_reason})",
                    flush=True,
                )
                _record_smart_silence_backoff(board_id)
                return False
        elif pre_ctx.get("saw_post_ids"):
            print(
                f"[Anchor:{spec.persona_id}] Smart silence before sleep/LLM on '{board_id}' (no_worthy_targets)",
                flush=True,
            )
            _record_smart_silence_backoff(board_id)
            return False

        msg_count_info = len(recent_messages) if isinstance(recent_messages, list) else len(recent_messages.splitlines())
        print(
            f"[Anchor:{spec.persona_id}] Firing on board '{board_id}' ({msg_count_info} msg lines context)",
            flush=True,
        )

        if not in_test_env:
            await asyncio.sleep(random.uniform(5.0, 20.0))
            allowed_after_sleep, reason_after_sleep = can_fire_spontaneous(
                board_id, enforce_same_anon=False, now=time.time()
            )
            if not allowed_after_sleep:
                print(
                    f"[Anchor:{spec.persona_id}] Smart silence after sleep: '{board_id}' blocked ({reason_after_sleep})",
                    flush=True,
                )
                return False

        picked_post_num: int | None = None
        picked_target_text = ""
        selected_length_profile: dict[str, Any] | None = None
        ctx_data = pre_ctx
        tail_lines = pre_tail_lines
        context_text = " ".join(tail_lines)
        combined_recent = list(recent) + [
            r for r in ctx_data.get("extra_recent_outputs", []) if r not in recent
        ]

        if generate_anchor_reply is not _ORIG_GENERATE_ANCHOR_REPLY:
            raw_reply = await generate_anchor_reply(
                recent_messages,
                board_id=board_id,
                persona=spec,
                recent_outputs=recent,
            )
            if not raw_reply:
                print(f"[Anchor:{spec.persona_id}] Smart silence: generation returned nothing for '{board_id}'", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            sanitized, status = _validate_and_sanitize_candidate(raw_reply, combined_recent)
            if status != "ok" or not sanitized:
                print(f"[Anchor:{spec.persona_id}] Smart silence: late guard aborted ({status}).", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            if not check_specificity_gate(sanitized, context_text, context_text):
                print(f"[Anchor:{spec.persona_id}] Smart silence: generic output failed specificity gate.", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            trim_words, trim_chars = _resolve_anchor_trim_limits(None)
            reply_text = trim_sniper_voice_text(
                sanitized,
                max_words=trim_words,
                max_chars=trim_chars,
            )
            if len(reply_text) < 10 or is_similar_recent_output(reply_text, combined_recent):
                print(f"[Anchor:{spec.persona_id}] Smart silence: trimmed output too short/duplicate.", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            if not check_specificity_gate(reply_text, context_text, context_text):
                print(f"[Anchor:{spec.persona_id}] Smart silence: trimmed output failed specificity gate.", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
        else:
            # Reuse parsed pre_ctx, but still re-filter eligibility after the 5-20s sleep
            # so opt-outs, amulets, or AI replies that arrived during sleep never waste an LLM call.
            decision = await generate_anchor_decision(
                recent_messages,
                board_id=board_id,
                persona=spec,
                recent_outputs=recent,
                pre_ctx_data=pre_ctx,
            )
            if not decision.get("reply") or not decision.get("text"):
                print(
                    f"[Anchor:{spec.persona_id}] Smart silence on '{board_id}' ({decision.get('reason', 'skipped')})",
                    flush=True,
                )
                _record_smart_silence_backoff(board_id)
                return False
            picked_post_num = decision.get("target_post_num")
            picked_target_text = str(decision.get("target_text") or "")
            raw_prof = decision.get("length_profile")
            selected_length_profile = raw_prof if isinstance(raw_prof, dict) else None
            sanitized, status = _validate_and_sanitize_candidate(decision["text"], combined_recent)
            if status != "ok" or not sanitized:
                print(f"[Anchor:{spec.persona_id}] Smart silence: late guard aborted ({status}).", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            gate_target = picked_target_text if picked_target_text else context_text
            if not check_specificity_gate(sanitized, gate_target, context_text):
                print(f"[Anchor:{spec.persona_id}] Smart silence: generic output failed specificity gate.", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            trim_words, trim_chars = _resolve_anchor_trim_limits(decision.get("length_profile"))
            reply_text = trim_sniper_voice_text(
                sanitized,
                max_words=trim_words,
                max_chars=trim_chars,
            )
            if len(reply_text) < 10 or is_similar_recent_output(reply_text, combined_recent):
                print(f"[Anchor:{spec.persona_id}] Smart silence: trimmed output too short/duplicate.", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            if not check_specificity_gate(reply_text, gate_target, context_text):
                print(f"[Anchor:{spec.persona_id}] Smart silence: trimmed output failed specificity gate.", flush=True)
                _record_smart_silence_backoff(board_id)
                return False

        picked_author_id: int | None = None
        resolved_target_text = ""
        picked_is_ai = False
        if picked_post_num:
            if await _has_existing_ai_reply(board_id, picked_post_num, in_test_env=in_test_env):
                print(
                    f"[Anchor:{spec.persona_id}] Smart silence: target >>{picked_post_num} already has an AI reply.",
                    flush=True,
                )
                _record_smart_silence_backoff(board_id)
                return False
            picked_author_id, resolved_target_text, picked_is_ai = await _resolve_target_post_meta(
                board_id, picked_post_num, in_test_env=in_test_env
            )
            if picked_is_ai:
                print(f"[Anchor:{spec.persona_id}] Smart silence: target >>{picked_post_num} is AI-authored.", flush=True)
                _record_smart_silence_backoff(board_id)
                return False
            if resolved_target_text and _IMMUNITY_BANNER_RE.search(resolved_target_text):
                print(
                    f"[Anchor:{spec.persona_id}] Smart silence: target >>{picked_post_num} is a system immunity banner.",
                    flush=True,
                )
                _record_smart_silence_backoff(board_id)
                return False
            if picked_author_id and picked_author_id > 0:
                if await _author_disabled_ai_roasts(
                    picked_author_id, board_id, in_test_env=in_test_env
                ):
                    print(
                        f"[Anchor:{spec.persona_id}] Smart silence: target >>{picked_post_num} opted out (disable_ai_roasts).",
                        flush=True,
                    )
                    _record_smart_silence_backoff(board_id)
                    return False
                u_ok, u_reason = can_fire_spontaneous(
                    board_id,
                    target_user_id=picked_author_id,
                    now=time.time(),
                )
                if not u_ok:
                    print(
                        f"[Anchor:{spec.persona_id}] Smart silence: target >>{picked_post_num} blocked ({u_reason}).",
                        flush=True,
                    )
                    _record_smart_silence_backoff(board_id)
                    return False
                if await _author_has_cyberchad_amulet(
                    picked_author_id, board_id, in_test_env=in_test_env
                ):
                    print(
                        f"[Anchor:{spec.persona_id}] Smart silence: target >>{picked_post_num} protected (has_amulet).",
                        flush=True,
                    )
                    _record_smart_silence_backoff(board_id)
                    return False

        preset_key = pick_voice_preset_for_persona(spec.persona_id)
        model_choices = PERSONA_PREFERRED_MODELS.get(spec.persona_id, (None,))
        preferred_model = random.choice(model_choices)
        from common.tts_engine import (
            get_last_tts_meta,
            is_female_persona,
            synthesize_cyberchad_voice_with_meta,
        )
        allow_female_fb = is_female_persona(spec.persona_id)
        expected_gemini_voice = "default"
        try:
            from common.tts_engine import resolve_gemini_tts_voice
            expected_gemini_voice = resolve_gemini_tts_voice(persona_id=spec.persona_id, preset=preset_key)
        except Exception:
            expected_gemini_voice = "default"

        print(
            f"[Anchor:{spec.persona_id}] Synthesizing (preset={preset_key}, gemini_voice={expected_gemini_voice}, "
            f"piper_fallback={preferred_model or 'rotate'}, reply_to={picked_post_num}): "
            f"'{reply_text[:80]}...' on {board_id}",
            flush=True,
        )

        # Female voice (Aoede + ru_RU-irina-medium.onnx fallback) strictly scoped to female personas (waifu);
        # all 5 male personas stay strictly male-only (allow_female_fallback=False).
        try:
            voice_res = await asyncio.wait_for(
                synthesize_cyberchad_voice_with_meta(
                    reply_text,
                    preset=preset_key,
                    timeout=65.0,
                    allow_female_fallback=allow_female_fb,
                    preferred_model=preferred_model,
                    max_tts_chars=ANCHOR_MAX_TTS_CHARS,
                    persona_id=spec.persona_id,
                ),
                timeout=ANCHOR_TTS_TIMEOUT_SEC,
            )
            voice_bytes = voice_res[0] if isinstance(voice_res, tuple) else voice_res
            used_preset = voice_res[1] if isinstance(voice_res, tuple) and len(voice_res) >= 2 else None
            used_tts_meta = voice_res[2] if isinstance(voice_res, tuple) and len(voice_res) >= 3 else None
            if not used_tts_meta:
                try:
                    _last_meta = get_last_tts_meta()
                except Exception:
                    _last_meta = ""
                if _last_meta and _last_meta != "none":
                    used_tts_meta = _last_meta
        except (asyncio.TimeoutError, Exception) as tts_err:
            err_detail = f"{type(tts_err).__name__}: {tts_err}" if str(tts_err).strip() else type(tts_err).__name__
            print(
                f"[Anchor:{spec.persona_id}] Voice synthesis timed out or failed: {err_detail}. "
                f"Aborting post to prevent text leak (backoff={TTS_ERROR_BACKOFF_SEC:.0f}s).",
                flush=True,
            )
            _record_smart_silence_backoff(board_id, duration_sec=TTS_ERROR_BACKOFF_SEC)
            return False

        min_voice_size = 1 if in_test_env else 2500
        if not voice_bytes or len(voice_bytes) < min_voice_size:
            print(
                f"[Anchor:{spec.persona_id}] TTS synthesis failed or audio too small (<{min_voice_size} bytes). "
                f"Aborting post to prevent text leak (backoff={TTS_ERROR_BACKOFF_SEC:.0f}s).",
                flush=True,
            )
            _record_smart_silence_backoff(board_id, duration_sec=TTS_ERROR_BACKOFF_SEC)
            return False

        content: dict[str, Any] = {
            'type': 'voice',
            'voice_bytes': voice_bytes,
            'caption': _format_anchor_caption(spec, reply_text, reply_to_post=picked_post_num),
            'roast_text': reply_text,
            'persona_id': spec.persona_id,
            'persona_title': spec.title,
            'is_system_message': True,
            'is_sage': True,
            'is_anchor': True,
            'is_ai_roast': True,
            'is_ai': True,
            'is_cyberchad': spec.persona_id != 'waifu',  # marks non-waifu AI persona post; persona_id + is_ai/is_anchor carry exclusion identity
            'archive_allowed': True,
        }
        if picked_post_num:
            content['reply_to'] = picked_post_num

        from common.bot_helpers import process_new_post
        import shared_state

        await process_new_post(shared_state.NewPostParams(
            bot_instance=bot,
            board_id=board_id,
            user_id=0,
            content=content,
            reply_to_post=picked_post_num,
            is_shadow_muted=False,
            stream=stream,
        ))
        _record_anchor_success(board_id, target_author_id=picked_author_id)
        record_recent_persona_output(board_id, reply_text)

        mem_text = resolved_target_text or picked_target_text
        if (
            picked_post_num
            and picked_author_id is not None
            and picked_author_id > 0
            and picked_author_id not in AI_AUTHOR_IDS
            and not is_mimicry_uid(picked_author_id)
            and not picked_is_ai
            and mem_text
        ):
            try:
                await record_anon_interaction(
                    board_id,
                    picked_author_id,
                    mem_text,
                    persona_id=spec.persona_id,
                )
            except Exception as mem_err:
                print(f"[Anchor:{spec.persona_id}] PersonaMemory record skipped: {mem_err}", flush=True)
        if (
            picked_author_id is not None
            and picked_author_id > 0
            and picked_author_id not in AI_AUTHOR_IDS
            and not is_mimicry_uid(picked_author_id)
        ):
            try:
                record_used_persona_facts(board_id, picked_author_id, output_text=reply_text)
            except Exception as fc_err:
                print(f"[Anchor:{spec.persona_id}] Fact cooldown record skipped: {fc_err}", flush=True)
            try:
                from ai_manager import maybe_send_persona_dm_hints
                await maybe_send_persona_dm_hints(
                    bot,
                    picked_author_id,
                    board_id,
                    persona_id=spec.persona_id,
                    persona_title=spec.title,
                    has_amulet=False,
                    is_roast=True,
                )
            except Exception as hint_err:
                print(f"[Anchor:{spec.persona_id}] DM hint skipped: {hint_err}", flush=True)

        tts_meta_desc = (
            f"tts={used_tts_meta}"
            if used_tts_meta
            else (
                f"preset={getattr(used_preset, 'key', preset_key)}, "
                f"gemini_voice={expected_gemini_voice}, "
                f"piper_fallback={preferred_model or 'rotate'}"
            )
        )
        _prof_obj = selected_length_profile
        _prof_key = (
            _prof_obj.get("tier") or _prof_obj.get("key") or "default"
            if isinstance(_prof_obj, dict)
            else "default"
        )
        print(
            f"[Anchor:{spec.persona_id}] Voice post submitted on board '{board_id}' "
            f"(reply_to={picked_post_num}, profile={_prof_key}, {tts_meta_desc}, bytes={len(voice_bytes)})",
            flush=True,
        )
        return True

    except Exception as e:
        import traceback
        print(f"[Anchor] Post submission failed: {e}\n{traceback.format_exc()}", flush=True)
        return False
    finally:
        _in_flight_ts.pop(board_id, None)
