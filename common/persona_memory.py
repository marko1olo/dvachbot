# -*- coding: utf-8 -*-
"""
common/persona_memory.py — Lightweight, zero-extra-LLM-cost persistent memory
for dvachbot AI personas.

Key design invariants (inspired by stomchat/user_memory.py):
- Anti-echo rule: stores ONLY topics & verbatim snippets extracted from the
  anon's own real messages (never echoes back AI hallucinations!).
- Injection firewall: skips adversarial jailbreak / bait messages before writing.
- Compact bounded dossier (max 600 chars, <= 8 topics, <= 4 short quotes).
- Safe soft-fail: never breaks posting if DB is momentarily locked or unavailable.
- Separate persistent ring of recent AI persona outputs (per board) so process
  restarts don't reset Dice-stem anti-repeat.
"""
from __future__ import annotations

import json
import logging
import re
import time
import weakref
from collections import Counter, OrderedDict, deque
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

MAX_TOPICS = 8
MAX_QUOTES = 4
MAX_QUOTE_LEN = 80
MAX_DOSSIER_CHARS = 600
MAX_MEM_CACHE = 2000
MEMORY_STALE_TTL_SEC = 30 * 86400.0
FACT_COOLDOWN_SEC = 600.0
FACT_COOLDOWN_OUTPUTS = 3
MAX_FACT_COOLDOWN_KEYS = 2000
MAX_FACTS_PER_USER = 64

_STOP_TOPIC_WORDS: frozenset[str] = frozenset({
    "привет", "пока", "давай", "просто", "вообще", "конечно", "сейчас", "сегодня",
    "вчера", "завтра", "потому", "почему", "откуда", "сколько", "какой", "какая",
    "какое", "какие", "здесь", "там", "туда", "сюда", "когда", "только", "чтобы",
    "можно", "нужно", "надо", "очень", "даже", "будет", "было", "были", "теперь",
    "опять", "если", "хотя", "между", "через", "после", "перед", "около", "более",
    "менее", "нибудь", "такой", "такая", "такое", "такие", "такую", "такого", "таких",
    "меня", "тебя", "тебе", "него", "неё", "них", "этого", "этой", "этом", "этих",
    "этот", "этими", "свой", "свои", "своих", "свою", "своем", "твой", "твоя", "твои",
    "хватит", "думаю", "знаю", "скажи", "поясни", "глянь", "тогда", "слишком",
    "помню", "начнут", "начнем", "начнешь", "купил", "купили", "палится", "музыка",
    "киберчед", "киберчад", "киберчат", "киберпидор", "гигачад", "анкор", "олдфаг", "шизик",
    "дознаватель", "думер", "анон", "аноны", "тред", "треде", "борда", "борде",
    "пост", "посты", "сообщение", "вопрос", "ответ", "ничего", "никто", "всегда",
    "никогда", "делать", "сделать", "буду", "хочу", "могу", "пишу", "писал",
    "говорят", "говорит", "говорил", "человек", "люди", "жизнь", "время", "место",
    "ладно", "допустим", "значит", "кажется", "вроде", "реально", "короче",
    "каждый", "самый", "самая", "самое", "самые", "себя", "себе", "хочет", "хотят",
    # Common profanity / generic insults add zero topic signal to memory dossiers
    "нахуй", "похуй", "охуенно", "хуйня", "хуйни", "хуесос", "хуесосы", "ебаный",
    "ебать", "ебало", "еблан", "уебок", "уебище", "блять", "блядь", "бляди",
    "пиздец", "пизда", "пиздеж", "пидор", "пидоры", "пидарас", "долбоеб", "долбоебы",
    "мудак", "мудаки", "гандон", "говно", "говна", "дерьмо", "дерьма", "залупа",
    "высер", "высеры", "тупой", "тупая", "тупые", "дебил", "идиот", "даун",
    "завали", "заткнись", "омежка", "параша", "параши", "школьник", "школьники",
    "своей", "своего", "твоего", "твоей", "потом", "точно", "может", "будут",
    "один", "одна", "одно", "одни", "таким", "этим",
    # HTML markup / Telegram formatting tokens
    "blockquote", "strong", "italic", "spoiler", "tgspoiler", "href", "https", "media",
    # Low-signal verbs/adjectives/adverbs & persona meta-slurs from live audit
    "добавит", "хочешь", "услишать", "стало", "лучше", "первый", "профан",
    "наберет", "хороший", "хорошо", "плохо", "совсем", "пошли", "назад",
    "сделал", "написал", "сказал", "выглядит", "киберпук", "нейровыблядок",
})

_BLOCKQUOTE_RE = re.compile(r"<blockquote\b[^>]*>.*?</blockquote>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_BLOCKQUOTE_RE = re.compile(r"<blockquote\b[^>]*>.*$", re.DOTALL | re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LEADING_BLOCKQUOTE_PREFIX_RE = re.compile(r"(?i)^blockquote(?:\s+expandable)?\s+")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_SPAM_PROMO_RE = re.compile(
    r"(?i)(?:"
    r"(?:https?://)?(?:t\.me|telegram\.me)/\S+|"
    r"\banydeck\b|"
    r"youtube\.com/live\b|"
    r"youtu\.be/live\b|"
    r"[?&](?:ref|referral|aff|promo)=|"
    r"\b(?:промокод\w*|реферал\w*|арбитраж\s+трафик\w*|1xbet|ставк[иа]\s+на\s+спорт|онлайн[\s-]*казино)\b"
    r")"
)
_CSAM_MEMORY_BAIT_RE = re.compile(
    r"(?i)(?:"
    r"\bcsam\b|"
    r"\bchild\s*porn\b|"
    r"детск\w*\s+порн\w*|"
    r"\bцп\b|"
    r"\bcp\s*(?:link|pack|mega|t\.me|архив|пак|ссылк)\w*|"
    r"(?:\bлоли\w*|\bloli\w*|\bshota\w*|\bшота\w*|педофил\w*|\bнесовершеннолетн\w*|\bмалолетк\w*).{0,60}(?:хента[йяю]|порно|еб[ауё]|конч\w*|трах\w*|дроч\w*|секс|гол[аыо]|сиськ|жоп)|"
    r"(?:хента[йяю]|порно|еб[ауё]|конч\w*|трах\w*|дроч\w*|секс|люблю|любишь).{0,60}(?:\bлоли\w*|\bloli\w*|\bshota\w*|\bшота\w*|несовершеннолетн\w*)"
    r")"
)

# In-memory mirrors for zero-latency reads & test environments
_RECENT_OUTPUTS_BY_BOARD: dict[str, deque[str]] = {}
_MEM_CACHE: "OrderedDict[tuple[str, int], dict[str, Any]]" = OrderedDict()
_FACT_COOLDOWN_CACHE: "OrderedDict[tuple[str, int], dict[str, Any]]" = OrderedDict()
_PENDING_INJECTED_FACTS: "OrderedDict[tuple[str, int], list[str]]" = OrderedDict()
_TABLE_ENSURED_DBS: "weakref.WeakSet[Any]" = weakref.WeakSet()


def _cache_put(key: tuple[str, int], val: dict[str, Any]) -> None:
    _MEM_CACHE[key] = val
    _MEM_CACHE.move_to_end(key)
    while len(_MEM_CACHE) > MAX_MEM_CACHE:
        _MEM_CACHE.popitem(last=False)


def _normalize_fact_key(fact: str | None) -> str:
    if not fact or not isinstance(fact, str):
        return ""
    norm = fact.strip().lower().replace("ё", "е")
    norm = re.sub(r"[^\w\s]+", " ", norm, flags=re.UNICODE)
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm[:100]


def _get_or_create_cooldown_entry(key: tuple[str, int]) -> dict[str, Any]:
    entry = _FACT_COOLDOWN_CACHE.get(key)
    if entry is None:
        entry = {"seq": 0, "facts": OrderedDict()}
        _FACT_COOLDOWN_CACHE[key] = entry
    _FACT_COOLDOWN_CACHE.move_to_end(key)
    while len(_FACT_COOLDOWN_CACHE) > MAX_FACT_COOLDOWN_KEYS:
        _FACT_COOLDOWN_CACHE.popitem(last=False)
    return entry


def _is_fact_cooling(entry: Optional[dict[str, Any]], fact: str | None, now_ts: float) -> bool:
    if not entry:
        return False
    fkey = _normalize_fact_key(fact)
    if not fkey:
        return False
    rec = entry["facts"].get(fkey)
    if not rec:
        return False
    last_ts, last_seq = rec
    elapsed = now_ts - float(last_ts)
    seq_gap = int(entry.get("seq", 0)) - int(last_seq)
    if 0.0 <= elapsed < FACT_COOLDOWN_SEC:
        return True
    if 0 <= seq_gap < FACT_COOLDOWN_OUTPUTS:
        return True
    return False


def is_fact_on_cooldown(
    board_id: str,
    user_id: int,
    fact: str | None,
    *,
    now: float | None = None,
) -> bool:
    """Returns True if a memory topic/quote was used within the last 600s or 3 persona outputs."""
    if not board_id or not user_id or user_id <= 0 or not fact:
        return False
    entry = _FACT_COOLDOWN_CACHE.get((board_id, user_id))
    if not entry:
        return False
    ts = time.time() if now is None else float(now)
    return _is_fact_cooling(entry, fact, ts)


def _match_facts_in_output(mem: Optional[dict[str, Any]], output_text: str | None) -> list[str]:
    if not mem or not output_text or not isinstance(output_text, str):
        return []
    out_norm = _normalize_fact_key(output_text)
    if not out_norm:
        return []
    out_stems = {tok[:5] for tok in out_norm.split() if len(tok) >= 4}
    out_nums = set(re.findall(r"\d{2,}", out_norm))
    matched: list[str] = []
    for topic in mem.get("topics") or []:
        t_norm = _normalize_fact_key(topic)
        if not t_norm:
            continue
        if t_norm in out_norm or (len(t_norm) >= 5 and t_norm[:5] in out_stems):
            matched.append(str(topic))
    for quote in mem.get("quotes") or []:
        q_norm = _normalize_fact_key(quote)
        if not q_norm:
            continue
        q_stems = {tok[:5] for tok in q_norm.split() if len(tok) >= 5}
        q_nums = set(re.findall(r"\d{2,}", q_norm))
        overlap = len(q_stems & out_stems)
        num_hit = bool(q_nums & out_nums)
        if overlap >= 2 or (overlap >= 1 and num_hit):
            matched.append(str(quote))
    return matched


def record_used_persona_facts(
    board_id: str,
    user_id: int,
    facts: Iterable[str] | None = None,
    *,
    output_text: str | None = None,
    mem: Optional[dict[str, Any]] = None,
    now: float | None = None,
) -> list[str]:
    """
    Records a posted persona output against (board_id, user_id), advancing the output counter
    and placing explicitly passed facts, pending injected facts, and facts echoed in output_text
    on cooldown (600s OR 3 persona outputs).
    """
    if not board_id or not user_id or user_id <= 0:
        return []
    ts = time.time() if now is None else float(now)
    key = (board_id, user_id)
    entry = _get_or_create_cooldown_entry(key)
    entry["seq"] = int(entry.get("seq", 0)) + 1
    cur_seq = entry["seq"]

    to_mark: list[str] = []
    if facts is not None:
        to_mark.extend(str(f) for f in facts if f)
    pending = _PENDING_INJECTED_FACTS.pop(key, None)
    if pending:
        to_mark.extend(pending)
    target_mem = mem if mem is not None else _MEM_CACHE.get(key)
    if output_text and target_mem:
        to_mark.extend(_match_facts_in_output(target_mem, output_text))

    recorded: list[str] = []
    seen_keys: set[str] = set()
    facts_map: "OrderedDict[str, tuple[float, int]]" = entry["facts"]
    for fact in to_mark:
        fkey = _normalize_fact_key(fact)
        if not fkey or fkey in seen_keys:
            continue
        seen_keys.add(fkey)
        facts_map[fkey] = (ts, cur_seq)
        facts_map.move_to_end(fkey)
        while len(facts_map) > MAX_FACTS_PER_USER:
            facts_map.popitem(last=False)
        recorded.append(fact)
    return recorded


def is_spam_or_bait_for_memory(text: str | None) -> bool:
    """Blocks referral/promo spam links (t.me/, anydeck, youtube.com/live, http spam) and CSAM bait."""
    if not text or not isinstance(text, str):
        return False
    low = text.lower()
    if _CSAM_MEMORY_BAIT_RE.search(low):
        return True
    if _SPAM_PROMO_RE.search(low):
        return True
    urls = _URL_RE.findall(low)
    if len(urls) >= 2:
        return True
    if urls:
        without_urls = _URL_RE.sub(" ", low)
        alnum_left = re.sub(r"[\W_]+", "", without_urls, flags=re.UNICODE)
        if len(alnum_left) < 10:
            return True
    return False


async def ensure_persona_memory_table(db) -> None:
    """Idempotently creates PersonaMemory table if missing (safe on isolated_test_db & live WAL)."""
    if db is None:
        return
    try:
        if db in _TABLE_ENSURED_DBS:
            return
    except TypeError:
        pass
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS PersonaMemory (
                board_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                interaction_count INTEGER NOT NULL DEFAULT 0,
                last_roast_ts REAL NOT NULL DEFAULT 0.0,
                last_persona TEXT NOT NULL DEFAULT 'cyberchad',
                affinity TEXT NOT NULL DEFAULT 'regular',
                topics_json TEXT NOT NULL DEFAULT '[]',
                quotes_json TEXT NOT NULL DEFAULT '[]',
                updated_at REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (board_id, user_id)
            )
            """
        )
        try:
            _TABLE_ENSURED_DBS.add(db)
        except TypeError:
            pass
    except Exception as exc:
        logger.debug("[PersonaMemory] Table ensure skipped: %s", exc)


def _strip_quotes_and_html(text: str) -> str:
    """Drops <blockquote>...</blockquote> contents and full HTML tags before stray angle-bracket cleanup."""
    cleaned = _BLOCKQUOTE_RE.sub(" ", text)
    cleaned = _UNCLOSED_BLOCKQUOTE_RE.sub(" ", cleaned)
    return _HTML_TAG_RE.sub(" ", cleaned)


def _filter_topics(raw_topics: Any) -> list[str]:
    if not isinstance(raw_topics, list):
        return []
    out: list[str] = []
    for t in raw_topics:
        if not isinstance(t, str):
            continue
        cleaned = t.strip()
        norm = cleaned.lower().replace("ё", "е")
        if not norm or norm in _STOP_TOPIC_WORDS or "blockquote" in norm:
            continue
        out.append(cleaned)
        if len(out) >= MAX_TOPICS:
            break
    return out


def _filter_quotes(raw_quotes: Any, recent_outputs: list[str]) -> list[str]:
    if not isinstance(raw_quotes, list):
        return []
    is_echo_fn: Any = None
    if recent_outputs:
        try:
            from common.persona_sanitizer import is_similar_recent_output as _is_echo
            is_echo_fn = _is_echo
        except Exception:
            is_echo_fn = None
    out: list[str] = []
    for q in raw_quotes:
        if not isinstance(q, str):
            continue
        cleaned = q.strip()
        if cleaned.lower().startswith("blockquote "):
            cleaned = _LEADING_BLOCKQUOTE_PREFIX_RE.sub("", cleaned).strip()
        if len(cleaned) < 14:
            continue
        if is_spam_or_bait_for_memory(cleaned):
            continue
        if is_echo_fn is not None:
            try:
                if is_echo_fn(cleaned, recent_outputs, dice_threshold=0.70):
                    continue
            except Exception:
                pass
        out.append(cleaned)
        if len(out) >= MAX_QUOTES:
            break
    return out


def extract_user_topics(text: str | None, max_items: int = 3) -> list[str]:
    """Deterministically extracts salient Russian/Latin topic words from an anon's own text."""
    if not text or not isinstance(text, str):
        return []
    # Strip <blockquote> foreign quotes & full HTML tags before URLs, >>quotes, and labels
    cleaned = _strip_quotes_and_html(text)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    cleaned = re.sub(r">>\d+", " ", cleaned)
    cleaned = re.sub(r"\[[^\]]*\]", " ", cleaned)
    tokens = re.findall(r"[а-яА-ЯёЁa-zA-Z]{5,}", cleaned.lower())
    filtered = [t.replace("ё", "е") for t in tokens if t.replace("ё", "е") not in _STOP_TOPIC_WORDS]
    if not filtered:
        return []
    counts = Counter(filtered)
    return [tok for tok, _ in counts.most_common(max_items)]


def _sanitize_verbatim_quote(text: str | None) -> str:
    if not text or not isinstance(text, str):
        return ""
    cleaned = _strip_quotes_and_html(text)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"\[[^\]]*\]", " ", cleaned)
    # Strip prompt-boundary / role-spoof markers so anon quotes can never spoof blocks
    cleaned = re.sub(r"={2,}|-{3,}|<{1,3}|>{1,3}|«|»", " ", cleaned)
    cleaned = re.sub(r"(?i)\b(?:system|система|инструкция|промпт|блок\s*\d+)\s*:", " ", cleaned)
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) < 14:
        return ""
    if len(cleaned) > MAX_QUOTE_LEN:
        cleaned = cleaned[: MAX_QUOTE_LEN - 1].rsplit(" ", 1)[0].strip() + "…"
    return cleaned


def _infer_affinity(
    interaction_count: int,
    text: str | None,
    has_amulet: bool,
    existing_affinity: str | None = None,
) -> str:
    if has_amulet:
        return "respect"
    low = (text or "").lower()
    if any(w in low for w in ("ебал", "пидор", "заткнись", "хуесос", "бот тупой", "не нужен")):
        return "rival"
    if existing_affinity == "rival":
        return existing_affinity
    if interaction_count >= 5:
        return "regular"
    return "newcomer"


def _merge_topics(existing: list[str], new_topics: list[str]) -> list[str]:
    merged: list[str] = []
    seen_stems: set[str] = set()
    for t in new_topics + existing:
        if not isinstance(t, str):
            continue
        norm = t.strip().lower().replace("ё", "е")
        if len(norm) < 4 or norm in _STOP_TOPIC_WORDS or "blockquote" in norm:
            continue
        stem = norm[:6]
        if stem in seen_stems:
            continue
        seen_stems.add(stem)
        merged.append(norm[:30])
        if len(merged) >= MAX_TOPICS:
            break
    return merged


def _merge_quotes(existing: list[str], new_quote: str) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    candidates = ([new_quote] if new_quote else []) + list(existing)
    for q in candidates:
        if not isinstance(q, str):
            continue
        norm = q.strip().lower()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        merged.append(q.strip()[:MAX_QUOTE_LEN])
        if len(merged) >= MAX_QUOTES:
            break
    return merged


def _is_mem_stale(mem: Optional[dict[str, Any]], now: float | None = None) -> bool:
    if not mem:
        return False
    updated_at = float(mem.get("updated_at") or 0.0)
    ts = time.time() if now is None else float(now)
    return updated_at > 0.0 and (ts - updated_at) > MEMORY_STALE_TTL_SEC


def _apply_staleness(mem: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not mem:
        return mem
    if _is_mem_stale(mem):
        count = int(mem.get("interaction_count") or 0)
        return {
            **mem,
            "affinity": "regular" if count >= 5 else "newcomer",
            "topics": [],
            "quotes": [],
            "is_stale": True,
        }
    board_id = str(mem.get("board_id") or "")
    recent_outputs = get_recent_persona_outputs(board_id) if board_id else []
    return {
        **mem,
        "topics": _filter_topics(mem.get("topics") or []),
        "quotes": _filter_quotes(mem.get("quotes") or [], recent_outputs),
    }


async def load_user_persona_memory(board_id: str, user_id: int, db=None) -> Optional[dict[str, Any]]:
    """Loads persisted persona memory for (board_id, user_id), returning None if absent."""
    if not board_id or not user_id or user_id <= 0:
        return None
    cached = _MEM_CACHE.get((board_id, user_id))
    if db is None:
        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            return _apply_staleness(cached)
    try:
        await ensure_persona_memory_table(db)
        async with db.execute(
            """
            SELECT interaction_count, last_roast_ts, last_persona, affinity, topics_json, quotes_json, updated_at
            FROM PersonaMemory
            WHERE board_id = ? AND user_id = ?
            """,
            (board_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            _MEM_CACHE.pop((board_id, user_id), None)
            return None
        try:
            topics = json.loads(row[4]) if row[4] else []
        except Exception:
            topics = []
        try:
            quotes = json.loads(row[5]) if row[5] else []
        except Exception:
            quotes = []
        updated_at = float(row[6] or 0.0)
        is_stale = updated_at > 0.0 and (time.time() - updated_at) > MEMORY_STALE_TTL_SEC
        count = int(row[0] or 0)
        recent_outputs = get_recent_persona_outputs(board_id)
        mem = {
            "board_id": board_id,
            "user_id": user_id,
            "interaction_count": count,
            "last_roast_ts": float(row[1] or 0.0),
            "last_persona": str(row[2] or "cyberchad"),
            "affinity": ("regular" if count >= 5 else "newcomer") if is_stale else str(row[3] or "regular"),
            "topics": [] if is_stale else _filter_topics(topics),
            "quotes": [] if is_stale else _filter_quotes(quotes, recent_outputs),
            "updated_at": updated_at,
            "is_stale": is_stale,
        }
        _cache_put((board_id, user_id), mem)
        return mem
    except Exception as exc:
        logger.debug("[PersonaMemory] load error (%s, %s): %s", board_id, user_id, exc)
        return _apply_staleness(cached)


async def record_anon_interaction(
    board_id: str,
    user_id: int,
    anon_text: str | None,
    *,
    persona_id: str = "cyberchad",
    has_amulet: bool = False,
    now: float | None = None,
    db=None,
) -> Optional[dict[str, Any]]:
    """
    Updates persistent persona dossier strictly from the anon's OWN message (anti-echo).
    Rejects adversarial jailbreak/prompt-injection text before storing.
    """
    if not board_id or not user_id or user_id <= 0:
        return None
    if is_spam_or_bait_for_memory(anon_text):
        return None
    try:
        from common.cyberchad_guard import is_malicious_bait_or_jailbreak
        is_bait, _ = is_malicious_bait_or_jailbreak(anon_text or "")
        if is_bait:
            return None
    except Exception:
        pass

    if anon_text:
        recent_outputs = get_recent_persona_outputs(board_id)
        if recent_outputs:
            try:
                from common.persona_sanitizer import is_similar_recent_output
                if is_similar_recent_output(anon_text, recent_outputs, dice_threshold=0.70):
                    return None
            except Exception:
                pass

    ts = time.time() if now is None else float(now)
    existing = await load_user_persona_memory(board_id, user_id, db=db)
    existing_is_stale = bool(existing and (existing.get("is_stale") or _is_mem_stale(existing, now=ts)))
    count = (existing["interaction_count"] if existing else 0) + 1
    old_topics = [] if existing_is_stale or not existing else existing["topics"]
    old_quotes = [] if existing_is_stale or not existing else existing["quotes"]
    old_affinity = None if existing_is_stale or not existing else existing["affinity"]

    new_topics = _merge_topics(old_topics, extract_user_topics(anon_text))
    new_quote = _sanitize_verbatim_quote(anon_text)
    new_quotes = _merge_quotes(old_quotes, new_quote)
    affinity = _infer_affinity(count, anon_text, has_amulet, existing_affinity=old_affinity)

    mem = {
        "board_id": board_id,
        "user_id": user_id,
        "interaction_count": count,
        "last_roast_ts": ts,
        "last_persona": persona_id,
        "affinity": affinity,
        "topics": new_topics,
        "quotes": new_quotes,
        "updated_at": ts,
    }

    if db is None:
        try:
            from common.db_pool import get_pool
            db = await get_pool()
        except Exception:
            return mem

    try:
        from common.db_pool import db_transaction
        await ensure_persona_memory_table(db)
        async with db_transaction(db):
            await db.execute(
                """
                INSERT INTO PersonaMemory
                    (board_id, user_id, interaction_count, last_roast_ts, last_persona, affinity, topics_json, quotes_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(board_id, user_id) DO UPDATE SET
                    interaction_count = excluded.interaction_count,
                    last_roast_ts = excluded.last_roast_ts,
                    last_persona = excluded.last_persona,
                    affinity = excluded.affinity,
                    topics_json = excluded.topics_json,
                    quotes_json = excluded.quotes_json,
                    updated_at = excluded.updated_at
                """,
                (
                    board_id,
                    user_id,
                    count,
                    ts,
                    persona_id,
                    affinity,
                    json.dumps(new_topics, ensure_ascii=False),
                    json.dumps(new_quotes, ensure_ascii=False),
                    ts,
                ),
            )
        _cache_put((board_id, user_id), mem)
    except Exception as exc:
        logger.warning("[PersonaMemory] save skipped: %s", exc)
    return mem


def format_persona_memory_block(
    mem: Optional[dict[str, Any]],
    *,
    now: float | None = None,
    mark_injected: bool = False,
) -> str:
    """Formats a compact anti-forced-callback memory dossier block with per-fact cooldown."""
    if not mem:
        return ""
    ts = time.time() if now is None else float(now)
    if mem.get("is_stale") or _is_mem_stale(mem, now=ts):
        return ""
    count = int(mem.get("interaction_count") or 0)
    board_id = str(mem.get("board_id") or "")
    raw_uid = mem.get("user_id")
    user_id = raw_uid if (isinstance(raw_uid, int) and not isinstance(raw_uid, bool)) else 0
    recent_outputs = get_recent_persona_outputs(board_id) if board_id else []
    topics = _filter_topics(mem.get("topics") or [])
    quotes = _filter_quotes(mem.get("quotes") or [], recent_outputs)
    if count <= 1 and not topics:
        return ""

    cooldown_entry = _FACT_COOLDOWN_CACHE.get((board_id, user_id)) if (board_id and user_id > 0) else None
    active_topics = [t for t in topics if not _is_fact_cooling(cooldown_entry, t, ts)]
    active_quotes = [q for q in quotes if not _is_fact_cooling(cooldown_entry, q, ts)]

    aff_labels = {
        "respect": "обычный анон (никакого лизоблюдства!)",
        "rival": "вечно быкует на тебя",
        "regular": "старый знакомый по перебранкам",
        "newcomer": "заходил пару раз",
    }
    lines = [
        "=== [ПАМЯТЬ О СОБЕСЕДНИКЕ] ===",
        f"Прошлых стычек: {count} | Отношение: {aff_labels.get(mem.get('affinity', ''), 'обычный анон')} | Прошлая персона: {mem.get('last_persona', 'cyberchad')}",
    ]
    shown_topics = active_topics[:6]
    shown_quotes = active_quotes[:2]
    if shown_topics:
        lines.append("Темы, с которыми он раньше светился: " + ", ".join(shown_topics))
    if shown_quotes:
        lines.append("Его прошлые фразы: " + " | ".join(f"«{q}»" for q in shown_quotes))
    lines.append("(Упомяни прошлый зашквар ТОЛЬКО если он смешно ложится в текущий разговор — не приплетай силой!)")

    if mark_injected and board_id and user_id > 0:
        pending_key = (board_id, user_id)
        pending_facts = list(shown_topics) + list(shown_quotes)
        if pending_facts:
            _PENDING_INJECTED_FACTS[pending_key] = pending_facts
            _PENDING_INJECTED_FACTS.move_to_end(pending_key)
            while len(_PENDING_INJECTED_FACTS) > MAX_FACT_COOLDOWN_KEYS:
                _PENDING_INJECTED_FACTS.popitem(last=False)
        else:
            _PENDING_INJECTED_FACTS.pop(pending_key, None)

    block = "\n".join(lines)
    if len(block) > MAX_DOSSIER_CHARS:
        block = block[: MAX_DOSSIER_CHARS - 1] + "…"
    return block + "\n\n"


def record_recent_persona_output(board_id: str, text: str | None) -> None:
    if not text or len(text.strip()) < 10:
        return
    dq = _RECENT_OUTPUTS_BY_BOARD.setdefault(board_id, deque(maxlen=40))
    dq.append(text.strip())


def get_recent_persona_outputs(board_id: str) -> list[str]:
    dq = _RECENT_OUTPUTS_BY_BOARD.get(board_id)
    return list(dq) if dq else []


def seed_recent_persona_outputs(board_id: str, texts: list[str]) -> None:
    """Seeds an empty board ring after restart without overwriting live entries."""
    if not board_id or not texts:
        return
    dq = _RECENT_OUTPUTS_BY_BOARD.setdefault(board_id, deque(maxlen=40))
    if dq:
        return
    for t in texts:
        if isinstance(t, str) and len(t.strip()) >= 10:
            dq.append(t.strip())


def clear_memory_cache() -> None:
    _MEM_CACHE.clear()
    _FACT_COOLDOWN_CACHE.clear()
    _PENDING_INJECTED_FACTS.clear()
    _RECENT_OUTPUTS_BY_BOARD.clear()
    _TABLE_ENSURED_DBS.clear()
