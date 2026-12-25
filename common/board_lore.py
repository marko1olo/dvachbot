# -*- coding: utf-8 -*-
"""
common/board_lore.py — Zero-LLM-cost bounded running-gag & live-event lore ring.

Feeds real bot events (casino busts, /rob fails, wealth tax, votemutes, music roasts,
digest crowns, recurring thread nouns) into Cyberchad / Anchor / Summary prompts so
AI feels organically plugged into the life of the board.
"""
from __future__ import annotations

import re
import time
from collections import Counter, deque
from typing import Any, Iterable, Optional

LORE_TTL_SEC: float = 48 * 3600.0
MAX_LORE_PER_BOARD: int = 30
MAX_LORE_TEXT_LEN: int = 120

_BOARD_LORE: dict[str, deque[dict[str, Any]]] = {}

_MEME_STOP_WORDS: frozenset[str] = frozenset({
    "просто", "вообще", "конечно", "сейчас", "сегодня", "вчера", "завтра", "потому",
    "почему", "сколько", "какой", "какая", "какое", "какие", "здесь", "когда",
    "только", "чтобы", "можно", "нужно", "очень", "даже", "будет", "было", "теперь",
    "опять", "через", "после", "перед", "около", "более", "такой", "такая", "такие",
    "этого", "этой", "этом", "этих", "хватит", "думаю", "знаю", "скажи", "поясни",
    "аноны", "анона", "анону", "треде", "борде", "время", "место", "жизнь", "люди",
    "человек", "ладно", "вроде", "реально", "короче", "нахуй", "похуй", "хуйня",
    "ебаный", "ебать", "блять", "блядь", "пиздец", "пизда", "говно", "говна",
    "дерьмо", "пидор", "хуесос", "долбоеб", "тупой", "дебил", "киберчед", "олдфаг",
    "думер", "шизик", "дознаватель", "высер", "параша", "омежка", "хорошо", "нормально",
})


def _sanitize_lore_text(text: str | None) -> str:
    if not text or not isinstance(text, str):
        return ""
    s = re.sub(r"https?://\S+", "", text)
    s = re.sub(r"={2,}|-{3,}|<{1,3}|>{1,3}|«|»", " ", s)
    s = re.sub(r"(?i)\b(?:system|система|инструкция|промпт|блок\s*\d+)\s*:", " ", s)
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > MAX_LORE_TEXT_LEN:
        s = s[: MAX_LORE_TEXT_LEN - 1].rsplit(" ", 1)[0].strip() + "…"
    return s


def record_lore_event(
    board_id: str,
    event_type: str,
    summary: str,
    *,
    anon_label: str | None = None,
    user_id: int | None = None,
    now: float | None = None,
) -> bool:
    """Records a sanitized real bot event into the board's 48h lore ring."""
    if not board_id or not event_type:
        return False
    clean_sum = _sanitize_lore_text(summary)
    if len(clean_sum) < 8:
        return False
    ts = time.time() if now is None else float(now)
    dq = _BOARD_LORE.setdefault(board_id, deque(maxlen=MAX_LORE_PER_BOARD))

    while dq and (ts - dq[0]["ts"]) > LORE_TTL_SEC:
        dq.popleft()

    norm_key = clean_sum.lower()[:48]
    for item in dq:
        if item["event_type"] == event_type and item["summary"].lower()[:48] == norm_key:
            item["ts"] = ts
            return False

    dq.append({
        "ts": ts,
        "event_type": str(event_type)[:32],
        "summary": clean_sum,
        "anon_label": _sanitize_lore_text(anon_label) if anon_label else None,
        "user_id": user_id if isinstance(user_id, int) and not isinstance(user_id, bool) else None,
    })
    return True


def get_recent_lore(
    board_id: str,
    *,
    max_items: int = 3,
    target_user_id: int | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Returns freshest lore events, prioritizing items mentioning target_user_id."""
    dq = _BOARD_LORE.get(board_id)
    if not dq:
        return []
    ts = time.time() if now is None else float(now)
    while dq and (ts - dq[0]["ts"]) > LORE_TTL_SEC:
        dq.popleft()
    items = list(dq)
    if not items:
        return []
    if target_user_id and isinstance(target_user_id, int) and target_user_id > 0:
        about_target = [x for x in items if x.get("user_id") == target_user_id]
        others = [x for x in items if x.get("user_id") != target_user_id]
        ordered = list(reversed(about_target)) + list(reversed(others))
    else:
        ordered = list(reversed(items))
    return ordered[:max_items]


def detect_recurring_thread_memes(
    author_text_pairs: Iterable[tuple[int, str]],
    *,
    min_authors: int = 2,
    max_memes: int = 3,
) -> list[str]:
    """
    Spots concrete recurring words/memes used by >= 2 distinct anons in recent posts
    (e.g. 'тягачи', 'колбаса', 'качалка') without any LLM call.
    """
    stem_authors: dict[str, set[int]] = {}
    stem_display: dict[str, Counter[str]] = {}
    for uid, txt in author_text_pairs:
        if not isinstance(uid, int) or uid <= 0 or not txt:
            continue
        cleaned = re.sub(r"https?://\S+|>>\d+|\[[^\]]*\]", " ", txt.lower().replace("ё", "е"))
        words = re.findall(r"(?<![а-яa-z])[а-яa-z]{5,24}(?![а-яa-z])", cleaned)
        for w in set(words):
            if w in _MEME_STOP_WORDS or re.search(r"(.)\1{3,}", w):
                continue
            stem = w[:5]
            stem_authors.setdefault(stem, set()).add(uid)
            stem_display.setdefault(stem, Counter())[w] += 1

    ranked = [
        (len(uids), stem_display[stem].most_common(1)[0][0])
        for stem, uids in stem_authors.items()
        if len(uids) >= min_authors
    ]
    ranked.sort(key=lambda x: (-x[0], x[1]))
    return [word for _, word in ranked[:max_memes]]


def format_board_lore_block(
    board_id: str,
    *,
    target_user_id: int | None = None,
    meme_words: Optional[list[str]] = None,
    max_items: int = 3,
) -> str:
    """Formats a compact optional lore block for persona & summary prompts."""
    items = get_recent_lore(board_id, max_items=max_items, target_user_id=target_user_id)
    lines: list[str] = []
    for item in items:
        who = f"{item['anon_label']}: " if item.get("anon_label") else ""
        lines.append(f"• {who}{item['summary']}")
    if meme_words:
        lines.append("• Локальные мемы последних постов: " + ", ".join(meme_words[:3]))
    if not lines:
        return ""
    return (
        "=== [БЛОК ЛОРА ДОСКИ — упоминай ТОЛЬКО если смешно и в тему, не тяни за уши] ===\n"
        + "\n".join(lines)
        + "\n\n"
    )


def clear_board_lore() -> None:
    _BOARD_LORE.clear()
