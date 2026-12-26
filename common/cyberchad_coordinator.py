# -*- coding: utf-8 -*-
"""
common/cyberchad_coordinator.py — Unified budget, target quality filter,
smart silence gate, sniper length trimmer, and canonical AI-author detector
shared across Cyberchad, 5-persona cast, Anchor, passive replies, and auto-roast.
"""
from __future__ import annotations

import json
import random
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

# Canonical AI / system author IDs
AI_AUTHOR_IDS: frozenset[int] = frozenset({0, 777, 1488148800})
MIMICRY_UID_MIN: int = 770100001
MIMICRY_UID_MAX: int = 770199999

# Shared per-board spontaneous pacing budget (direct summons are exempt)
SPONTANEOUS_BOARD_COOLDOWN_SEC: float = 1200.0      # >= 20 min active daytime
SPONTANEOUS_QUIET_HOURS_COOLDOWN_SEC: float = 2400.0  # >= 40 min 03:00-09:00 MSK
SPONTANEOUS_MAX_PER_HOUR_PER_BOARD: int = 3
SPONTANEOUS_SAME_ANON_COOLDOWN_SEC: float = 2700.0  # >= 45m before poking same anon uninvited
VOICE_ROAST_BURST_MAX_PER_10M: int = 3
VOICE_ROAST_BURST_WINDOW_SEC: float = 600.0

# Variable voice duration profiles (10s quick punch -> 50s epic breakdown)
VOICE_LENGTH_PROFILES: dict[str, dict[str, Any]] = {
    "short_10s": {
        "tier": "short_10s",
        "label": "10–15с",
        "max_words": 40,
        "max_chars": 260,
        "target_words": "18-36",
        "prompt_hint": "Короткий убойный удар на 10-15 секунд (1-2 плотных предложения, до 36 слов).",
    },
    "medium_22s": {
        "tier": "medium_22s",
        "label": "18–26с",
        "max_words": 78,
        "max_chars": 490,
        "target_words": "45-72",
        "prompt_hint": "Плотный классический разнос на 18-26 секунд (2-4 предложения, 45-72 слова).",
    },
    "rant_35s": {
        "tier": "rant_35s",
        "label": "30–38с",
        "max_words": 118,
        "max_chars": 740,
        "target_words": "80-110",
        "prompt_hint": "Развёрнутый гневный разбор на 30-38 секунд (4-6 предложений, 80-110 слов).",
    },
    "epic_50s": {
        "tier": "epic_50s",
        "label": "40–50с",
        "max_words": 155,
        "max_chars": 950,
        "target_words": "115-150",
        "prompt_hint": "Полный разгром на 40-50 секунд с разбором всех косяков (5-8 предложений, 115-150 слов).",
    },
}


def pick_voice_length_profile(
    duration_tier: str | None = None,
    *,
    target_mode: str = "caller",
    source_text: str = "",
    is_spontaneous: bool = False,
) -> dict[str, Any]:
    """
    Combines semantic duration_tier, situation cues (target_mode='both', long source text),
    and weighted randomness so Cyberchad alternates organically across 10s–50s voice notes.
    """
    tiers = ("short_10s", "medium_22s", "rant_35s", "epic_50s")
    raw_len = len(str(source_text or "").strip())

    # Base weights: organic variety
    weights = {
        "short_10s": 22.0,
        "medium_22s": 40.0,
        "rant_35s": 26.0,
        "epic_50s": 12.0,
    }

    if is_spontaneous:
        weights = {
            "short_10s": 34.0,
            "medium_22s": 42.0,
            "rant_35s": 18.0,
            "epic_50s": 6.0,
        }

    # Shift strongly toward longer tiers when judging both sides or answering a long post
    if target_mode == "both" or raw_len >= 320:
        weights["short_10s"] *= 0.25
        weights["medium_22s"] *= 0.70
        weights["rant_35s"] *= 2.0
        weights["epic_50s"] *= 2.6
    elif raw_len <= 25 and target_mode == "caller":
        weights["short_10s"] *= 1.9
        weights["epic_50s"] *= 0.35

    tier_alias = {
        "short_10s": "short_10s",
        "medium_22s": "medium_22s",
        "medium_25s": "medium_22s",
        "rant_35s": "rant_35s",
        "long_45s": "epic_50s",
        "epic_50s": "epic_50s",
    }
    norm_tier = tier_alias.get(str(duration_tier or "").strip())
    if norm_tier in weights:
        weights[norm_tier] *= 3.5

    chosen = random.choices(tiers, weights=[weights[t] for t in tiers], k=1)[0]
    return dict(VOICE_LENGTH_PROFILES[chosen])


def resolve_reply_anchors(
    target_mode: str,
    caller_post_num: int | None,
    parent_post_num: int | None,
) -> tuple[int | None, str]:
    """
    Maps target_mode -> (reply_to_post, caption_extra_ref) with ZERO duplicate >>num anchors.
    - caller: replies to caller, empty caption
    - target: replies to parent (or caller fallback), empty caption
    - both:   replies to caller, caption carries >>parent (only if distinct from caller!)
    - thread: replies to parent or caller, empty caption
    """
    mode = str(target_mode or "caller").strip().lower()
    if mode == "target":
        return (parent_post_num or caller_post_num, "")
    if mode == "both":
        extra = (
            f">>{parent_post_num}"
            if (parent_post_num and parent_post_num != caller_post_num)
            else ""
        )
        return (caller_post_num or parent_post_num, extra)
    if mode == "thread":
        return (parent_post_num or caller_post_num, "")
    return (caller_post_num, "")

EXCLUDED_BOARDS: frozenset[str] = frozenset({"trash"})

_BOARD_SPONTANEOUS_TS: dict[str, deque[float]] = {}
_BOARD_ANON_LAST_TS: dict[tuple[str, int], float] = {}
_BOARD_VOICE_ROAST_TS: dict[str, deque[float]] = {}

_URL_ONLY_RE = re.compile(r"^\s*(?:https?://\S+\s*)+$", re.IGNORECASE)
_NOISE_PLACEHOLDER_RE = re.compile(
    r"^\s*\[(?:тишина|голос|видео|voice|video_note|audio|аудио|фото|photo|sticker|"
    r"стикер|animation|гифка|альбом(?:\s+изображений)?|contenttype\.[a-z_]+|медиа)\]\s*$",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bт\.д\.)(?<!\bт\.е\.)(?<!\bт\.п\.)(?<!\bт\. д\.)(?<!\bт\. е\.)(?<!\bт\. п\.)"
    r"(?<!\bсм\.)(?<!\bдр\.)(?<!\bпр\.)(?<!\bул\.)(?<!\bг\.)"
    r"(?:"
    r"(?<=\.\.\.)\s+(?![а-яёa-z])"
    r"|(?<=…)\s+(?![а-яёa-z])"
    r"|(?<=[.!?][»\"')\]}])\s+(?![а-яёa-z])"
    r"|(?<=\bт\.)\s+(?![деп]\.)"
    r"|(?<!\bт\.)(?<=[.!?])(?<!\.\.)\s+"
    r")"
)


_DEGENERATE_GENERIC_RE = re.compile(
    r"^\s*(?:ок|окей|ok|okay|понятно|ясно|ага|угу|да|нет|хз|лол|кек|база|плюс|\++|\.+)\s*[.!?…)]*\s*$",
    re.IGNORECASE,
)


def _has_terminal_punct(text: str) -> bool:
    stripped = text.rstrip('»"\')]}')
    return bool(stripped and stripped[-1] in ".!?…")


def is_mimicry_uid(user_id: Any) -> bool:
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        return False
    return MIMICRY_UID_MIN <= user_id <= MIMICRY_UID_MAX


def is_ai_authored_post(
    post_data: dict[str, Any] | None,
    content_dict: dict[str, Any] | None = None,
) -> bool:
    """
    Canonical SSOT check for whether a post was authored by Cyberchad / Anchor / AI persona.
    NEVER scans raw message text (fixes '"киберчед" in str(c_dict)' false positives!).
    """
    if not isinstance(post_data, dict):
        return False
    c = content_dict
    if c is None:
        raw_c = post_data.get("content")
        if isinstance(raw_c, dict):
            c = raw_c
        elif isinstance(raw_c, str):
            try:
                parsed = json.loads(raw_c)
                c = parsed if isinstance(parsed, dict) else {}
            except Exception:
                c = {}
        else:
            c = {}

    if isinstance(c, dict):
        if (
            c.get("is_cyberchad")
            or c.get("is_anchor")
            or c.get("is_ai_roast")
            or c.get("is_ai_persona")
            or c.get("is_ai")
            or bool(c.get("persona_id"))
        ):
            return True
        if c.get("is_system_message") or c.get("is_newspaper") or c.get("is_game"):
            return False

    if (
        post_data.get("is_cyberchad")
        or post_data.get("is_anchor")
        or post_data.get("is_ai_roast")
        or post_data.get("is_ai_persona")
        or post_data.get("is_ai")
        or bool(post_data.get("persona_id"))
    ):
        return True

    author_id = post_data.get("author_id")
    if author_id is None:
        author_id = post_data.get("user_id")
    if author_id is None:
        author_id = post_data.get("author")
    if isinstance(author_id, bool):
        return False
    if author_id in AI_AUTHOR_IDS:
        # Exclude plain system/newspaper/game posts authored by uid=0
        if isinstance(c, dict) and (c.get("is_system_message") or c.get("is_newspaper") or c.get("is_game")):
            return False
        return True
    return False


def is_spontaneous_quiet_hours_msk(now: float | None = None) -> bool:
    ts = time.time() if now is None else float(now)
    msk_dt = datetime.fromtimestamp(ts, tz=timezone.utc) + timedelta(hours=3)
    return 3 <= msk_dt.hour < 9


def effective_spontaneous_cooldown(now: float | None = None) -> float:
    if is_spontaneous_quiet_hours_msk(now):
        return SPONTANEOUS_QUIET_HOURS_COOLDOWN_SEC
    return SPONTANEOUS_BOARD_COOLDOWN_SEC


def is_target_worthy_for_spontaneous(
    text: str | None,
    *,
    has_media_desc: bool = False,
    min_chars: int = 8,
    min_words: int = 2,
    max_paste_chars: int = 650,
) -> tuple[bool, str]:
    """
    Filters out junk spontaneous targets (empty media without Vision description,
    '+', 'ок', bare URLs, copypasta walls, system stubs) BEFORE burning LLM quota.
    """
    raw = (text or "").strip()
    if has_media_desc and len(raw) >= 12:
        return True, "ok_media"
    if not raw:
        return False, "empty"
    if _NOISE_PLACEHOLDER_RE.match(raw):
        return False, "placeholder"
    if _URL_ONLY_RE.match(raw):
        return False, "url_only"
    # Strip quotes/URLs/media tags before measuring human substance
    cleaned = re.sub(r"https?://\S+", " ", raw)
    cleaned = re.sub(r">>\d+", " ", cleaned)
    cleaned = re.sub(r"\[[^\]]*\]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_paste_chars:
        return False, "wall_or_paste"
    letters = re.findall(r"[а-яА-ЯёЁa-zA-Z]{2,}", cleaned)
    if len(cleaned) < min_chars or len(letters) < min_words:
        return False, "too_short"
    # Filter laughter/punctuation-only spam like "+++++" or "ахахахаха"
    unique_chars = len(set(re.sub(r"\s+", "", cleaned.lower())))
    if unique_chars <= 3:
        return False, "low_entropy"
    return True, "ok"


def can_fire_spontaneous(
    board_id: str,
    target_user_id: int | None = None,
    *,
    now: float | None = None,
    min_cooldown_sec: float | None = None,
    enforce_same_anon: bool = True,
) -> tuple[bool, str]:
    """Checks shared per-board spontaneous budget without recording."""
    if not board_id or board_id in EXCLUDED_BOARDS:
        return False, "excluded_board"
    ts = time.time() if now is None else float(now)
    cd = effective_spontaneous_cooldown(ts) if min_cooldown_sec is None else float(min_cooldown_sec)

    dq = _BOARD_SPONTANEOUS_TS.get(board_id)
    if dq:
        while dq and (ts - dq[0]) > 3600.0:
            dq.popleft()
        if dq and 0.0 <= (ts - dq[-1]) < cd:
            return False, f"board_cooldown_{int(cd - (ts - dq[-1]))}s"
        if len(dq) >= SPONTANEOUS_MAX_PER_HOUR_PER_BOARD:
            return False, "board_hourly_cap"

    if enforce_same_anon and isinstance(target_user_id, int) and not isinstance(target_user_id, bool) and target_user_id > 0:
        last_u = _BOARD_ANON_LAST_TS.get((board_id, target_user_id), 0.0)
        if last_u > 0.0 and 0.0 <= (ts - last_u) < SPONTANEOUS_SAME_ANON_COOLDOWN_SEC:
            return False, "same_anon_cooldown"

    return True, "ok"


def record_spontaneous_fired(
    board_id: str,
    target_user_id: int | None = None,
    *,
    now: float | None = None,
) -> None:
    """Commits a spontaneous shot into the shared board & per-anon cooldown budget."""
    if not board_id:
        return
    ts = time.time() if now is None else float(now)
    dq = _BOARD_SPONTANEOUS_TS.setdefault(board_id, deque(maxlen=16))
    while dq and (ts - dq[0]) > 3600.0:
        dq.popleft()
    dq.append(ts)

    if isinstance(target_user_id, int) and not isinstance(target_user_id, bool) and target_user_id > 0:
        _BOARD_ANON_LAST_TS[(board_id, target_user_id)] = ts
        if len(_BOARD_ANON_LAST_TS) > 2000:
            cutoff = ts - SPONTANEOUS_SAME_ANON_COOLDOWN_SEC
            for k, v in list(_BOARD_ANON_LAST_TS.items()):
                if v < cutoff:
                    _BOARD_ANON_LAST_TS.pop(k, None)


def can_fire_voice_roast(board_id: str, *, now: float | None = None) -> bool:
    """Caps voice-note/video-note roasts per board (<= 3 per 10 min) to avoid 47-post floods."""
    if not board_id or board_id in EXCLUDED_BOARDS:
        return False
    ts = time.time() if now is None else float(now)
    dq = _BOARD_VOICE_ROAST_TS.get(board_id)
    if not dq:
        return True
    while dq and (ts - dq[0]) > VOICE_ROAST_BURST_WINDOW_SEC:
        dq.popleft()
    return len(dq) < VOICE_ROAST_BURST_MAX_PER_10M


def record_voice_roast_fired(board_id: str, *, now: float | None = None) -> None:
    if not board_id:
        return
    ts = time.time() if now is None else float(now)
    dq = _BOARD_VOICE_ROAST_TS.setdefault(board_id, deque(maxlen=20))
    while dq and (ts - dq[0]) > VOICE_ROAST_BURST_WINDOW_SEC:
        dq.popleft()
    dq.append(ts)


def try_reserve_voice_roast(board_id: str, *, now: float | None = None) -> bool:
    """Atomically checks and reserves a board voice-roast burst slot before async LLM/TTS."""
    ts = time.time() if now is None else float(now)
    if not can_fire_voice_roast(board_id, now=ts):
        return False
    record_voice_roast_fired(board_id, now=ts)
    return True


def check_specificity_gate(
    output_text: str | None,
    target_text: str | None,
    context_text: str | None = None,
) -> bool:
    """
    Allows contextual/synonym roasts without requiring exact 4-char prefix overlap
    with the source post, while still rejecting empty, tiny, or pure generic
    1-word garbage (e.g. 'ок', 'понятно', '+++').
    """
    _ = (target_text, context_text)
    if not output_text or not isinstance(output_text, str):
        return False
    cleaned = output_text.strip()
    if len(cleaned) < 10:
        return False
    if _DEGENERATE_GENERIC_RE.match(cleaned):
        return False
    words = re.findall(r"[а-яА-ЯёЁa-zA-Z0-9]{2,}", cleaned)
    return len(words) >= 2


def trim_sniper_voice_text(
    text: str | None,
    *,
    max_words: int = 155,
    max_chars: int = 950,
) -> str:
    """
    Trims persona voice lines greedily at whole-sentence boundaries while they fit
    within max_words and max_chars. Hard-truncates on a word boundary only if the
    very first sentence alone exceeds max_words or max_chars.
    """
    if not text:
        return ""
    s = re.sub(r"\s+", " ", text.strip())
    if not s:
        return ""
    if len(s.split()) <= max_words and len(s) <= max_chars:
        return s

    sentences = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(s) if seg.strip()]
    acc: list[str] = []
    for sent in sentences:
        candidate = " ".join(acc + [sent]).strip()
        if len(candidate.split()) <= max_words and len(candidate) <= max_chars:
            acc.append(sent)
            continue
        if not acc:
            # First sentence alone exceeds max_words or max_chars -> hard-truncate on word boundary
            words: list[str] = []
            for w in sent.split()[:max_words]:
                nxt = " ".join(words + [w])
                if words and len(nxt) > max_chars - 1:
                    break
                words.append(w)
            clipped = " ".join(words).rstrip(",;:-—")
            if len(clipped) > max_chars - 1:
                cut = clipped[: max_chars - 1]
                clipped = cut.rsplit(" ", 1)[0].rstrip(",;:-—") if " " in cut else cut.rstrip(",;:-—")
            if clipped and not _has_terminal_punct(clipped):
                clipped += "."
            return clipped
        break

    result = " ".join(acc).strip()
    if result and not _has_terminal_punct(result):
        result += "."
    return result


def clear_coordinator_state() -> None:
    _BOARD_SPONTANEOUS_TS.clear()
    _BOARD_ANON_LAST_TS.clear()
    _BOARD_VOICE_ROAST_TS.clear()
