# -*- coding: utf-8 -*-
"""
common/cyberchad_coordinator.py — Unified budget, target quality filter,
smart silence gate, sniper length trimmer, and canonical AI-author detector
shared across Cyberchad, 5-persona cast, Anchor, passive replies, and auto-roast.
"""
from __future__ import annotations

import json
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from common.persona_sanitizer import compute_stem_set

# Canonical AI / system author IDs
AI_AUTHOR_IDS: frozenset[int] = frozenset({0, 777, 1488148800})
MIMICRY_UID_MIN: int = 770100001
MIMICRY_UID_MAX: int = 770199999

# Shared per-board spontaneous pacing budget (direct summons are exempt)
SPONTANEOUS_BOARD_COOLDOWN_SEC: float = 2400.0      # >= 40 min active daytime
SPONTANEOUS_QUIET_HOURS_COOLDOWN_SEC: float = 4500.0  # >= 75 min 03:00-09:00 MSK
SPONTANEOUS_MAX_PER_HOUR_PER_BOARD: int = 2
SPONTANEOUS_SAME_ANON_COOLDOWN_SEC: float = 7200.0  # >= 2h before poking same anon uninvited
VOICE_ROAST_BURST_MAX_PER_10M: int = 3
VOICE_ROAST_BURST_WINDOW_SEC: float = 600.0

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
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")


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


def check_specificity_gate(
    output_text: str | None,
    target_text: str | None,
    context_text: str | None = None,
) -> bool:
    """
    Returns True if an uninvited roast references at least 1 concrete stem from the
    target/context (or when target/context itself has < 2 meaningful stems).
    Blocks generic abstract insult soup on uninvited shots.
    """
    if not output_text or len(output_text.strip()) < 10:
        return False
    target_stems = compute_stem_set(target_text)
    if len(target_stems) < 2 and context_text:
        target_stems = target_stems | compute_stem_set(context_text)
    if len(target_stems) < 2:
        return True
    out_stems = compute_stem_set(output_text)
    if not out_stems:
        return False
    # Exact 6-char stem overlap OR shared 4-char root prefix for Russian inflections
    if out_stems & target_stems:
        return True
    out_roots = {s[:4] for s in out_stems if len(s) >= 4}
    tgt_roots = {s[:4] for s in target_stems if len(s) >= 4}
    return bool(out_roots & tgt_roots)


def trim_sniper_voice_text(
    text: str | None,
    *,
    max_words: int = 28,
    max_chars: int = 220,
) -> str:
    """
    Trims persona voice lines cleanly at sentence boundaries so TTS lands as a
    punchy 4-9s sniper shot (13-28 words) instead of a 35s monologue.
    """
    if not text:
        return ""
    s = re.sub(r"\s+", " ", text.strip())
    if len(s.split()) <= max_words and len(s) <= max_chars:
        return s

    sentences = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(s) if seg.strip()]
    acc: list[str] = []
    for sent in sentences:
        candidate = " ".join(acc + [sent]).strip()
        if not acc:
            # Always keep at least the first sentence (word-trim if single sentence is massive)
            if len(candidate.split()) > max_words + 6 or len(candidate) > max_chars + 40:
                words: list[str] = []
                for w in sent.split()[:max_words]:
                    nxt = " ".join(words + [w])
                    if words and len(nxt) > max_chars - 1:
                        break
                    words.append(w)
                clipped = " ".join(words).rstrip(",;:-—")
                if len(clipped) > max_chars:
                    clipped = clipped[: max_chars - 1].rsplit(" ", 1)[0].rstrip(",;:-—")
                if clipped and clipped[-1] not in ".!?…":
                    clipped += "."
                return clipped
            acc.append(sent)
            if len(candidate.split()) >= 14 or len(candidate) >= int(max_chars * 0.65):
                break
        elif len(candidate.split()) <= max_words and len(candidate) <= max_chars:
            acc.append(sent)
        else:
            break

    result = " ".join(acc).strip()
    if result and result[-1] not in ".!?…":
        result += "."
    return result


def clear_coordinator_state() -> None:
    _BOARD_SPONTANEOUS_TS.clear()
    _BOARD_ANON_LAST_TS.clear()
    _BOARD_VOICE_ROAST_TS.clear()
