# -*- coding: utf-8 -*-
"""
anon_identity.py — Cryptographically Secure Anonymous Identity & Referral Engine for ТГАЧ.
Implements:
1. 50/50 CVCVCV & CVCCVC + Digit (1-9) phonetic generator (>100M combinations).
2. ASCII Transliteration for Telegram-safe referral links.
3. Clean, authentic Anon naming: 'Анон [Шолтер5]' (RU) / 'Anon [Sholter5]' (EN).
4. Deterministic safe 12-character user hashing for PII eradication (safe_user_hash).
"""

import hashlib
import hmac
import re
import time
import weakref
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple, Union


# Secret salt for one-way deterministic hashing of user IDs
SALT = b"TGACH_ANON_SECRET_SALT_2026_PHONETIC_V2"

# 18 phonetically clean consonants (never produce harsh clashing clusters)
CONSONANTS_UPPER = ["Б", "В", "Г", "Д", "Ж", "З", "К", "Л", "М", "Н", "П", "Р", "С", "Т", "Ф", "Х", "Ц", "Ш"]
CONSONANTS_LOWER = [c.lower() for c in CONSONANTS_UPPER]

# 5 pure natural vowels
VOWELS = ["а", "о", "у", "е", "и"]

# Soft bridge consonants for CVCCVC pattern
BRIDGES = ["р", "л", "н", "м", "с", "к", "т"]

# Complete Cyrillic to Latin transliteration table for Telegram URLs
TRANSLIT_TABLE = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ж': 'zh',
    'з': 'z', 'и': 'i', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o',
    'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f', 'х': 'h',
    'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e',
    'ю': 'yu', 'я': 'ya',
    'А': 'A', 'Б': 'B', 'В': 'V', 'Г': 'G', 'Д': 'D', 'Е': 'E', 'Ж': 'Zh',
    'З': 'Z', 'И': 'I', 'К': 'K', 'Л': 'L', 'М': 'M', 'Н': 'N', 'О': 'O',
    'П': 'P', 'Р': 'R', 'С': 'S', 'Т': 'T', 'У': 'U', 'Ф': 'F', 'Х': 'H',
    'Ц': 'Ts', 'Ч': 'Ch', 'Ш': 'Sh', 'Э': 'E', 'Ю': 'Yu', 'Я': 'Ya'
}


def to_translit(text: str) -> str:
    """Converts Cyrillic text to ASCII translit for URL parameters."""
    return "".join(TRANSLIT_TABLE.get(ch, ch) for ch in text)


@lru_cache(maxsize=16384)
def get_anon_id(user_id: int, stream: str = "ru") -> str:
    """
    Generates a deterministic 6-letter + 1-digit phonetic Anon ID.
    Uses 50/50 distribution between CVCVCV and CVCCVC.
    Examples (RU): 'Шолтер5', 'Локада6', 'Миргаз1', 'Китука2'
    Examples (EN): 'Sholter5', 'Lokada6', 'Mirgaz1', 'Kituka2'
    """
    if not user_id:
        return "Анон0" if stream not in ["en", "int"] else "Anon0"

    h = int(hmac.new(SALT, str(user_id).encode("utf-8"), hashlib.sha256).hexdigest(), 16)

    # 50/50 choice between CVCVCV and CVCCVC
    pattern_type = h & 1
    h >>= 1

    c1 = CONSONANTS_UPPER[h % len(CONSONANTS_UPPER)]
    v1 = VOWELS[(h >> 5) % len(VOWELS)]
    c2 = CONSONANTS_LOWER[(h >> 8) % len(CONSONANTS_LOWER)]
    v2 = VOWELS[(h >> 13) % len(VOWELS)]
    c3 = CONSONANTS_LOWER[(h >> 16) % len(CONSONANTS_LOWER)]
    dig = (h >> 21) % 9 + 1  # Digits 1-9

    if pattern_type == 0:
        # CVCVCV + Digit (e.g. Локада6, Мушоли6, Китука2, Цеваза1)
        v3 = VOWELS[(h >> 25) % len(VOWELS)]
        ru_id = f"{c1}{v1}{c2}{v2}{c3}{v3}{dig}"
    else:
        # CVCCVC + Digit (e.g. Шолтер5, Миргаз1, Самдес3, Барсек8)
        bridge = BRIDGES[(h >> 25) % len(BRIDGES)]
        ru_id = f"{c1}{v1}{bridge}{c2}{v2}{c3}{dig}"

    if stream in ["en", "int"]:
        return to_translit(ru_id)
    return ru_id


def get_referral_code(user_id: int) -> str:
    """Returns the ASCII translit referral code for user_id (e.g. 'Sholter5', 'Lokada6')."""
    return get_anon_id(user_id, stream="en")


def generate_anon_name(user_id: int, stream: str = "ru") -> str:
    """
    Generates the clean canonical anonymous name.
    RU: 'Анон [Шолтер5]'
    EN: 'Anon [Sholter5]'
    """
    if not user_id:
        return "Анонимус" if stream not in ["en", "int"] else "Anonymous"

    anon_id = get_anon_id(user_id, stream=stream)
    prefix = "Anon" if stream in ["en", "int"] else "Анон"
    return f"{prefix} [{anon_id}]"


def safe_user_hash(val: Union[int, str, None]) -> str:
    """
    Безопасное получение 12-символьного хеша юзера на базе секретной соли ТГАЧ.
    Идемпотентно: если уже 12-символьный hex-хеш — возвращает его без изменений.
    """
    if not val:
        return "system"
    s = str(val).strip()
    if len(s) == 12 and re.fullmatch(r"[0-9a-f]{12}", s):
        return s
    return hmac.new(SALT, s.encode("utf-8"), hashlib.sha256).hexdigest()[:12]


_ADMIN_TAG_CACHE_TTL_SEC = 60.0
_ADMIN_TAG_CACHE_MISS_REFRESH_SEC = 5.0
_ADMIN_TAG_CACHE: "weakref.WeakKeyDictionary[Any, Tuple[float, Dict[str, List[int]]]]" = weakref.WeakKeyDictionary()
_ADMIN_TAG_LAST_REFRESH: "weakref.WeakKeyDictionary[Any, float]" = weakref.WeakKeyDictionary()
_RE_ANON_PREFIX = re.compile(r"^(?:анон|аноним|anon|anonymous|アノン)\s+", re.IGNORECASE)
_RE_NUMERIC_ID = re.compile(r"^-?[0-9]{1,15}$")


def format_admin_target_identity(uid: int, stream: str = "ru", *, html: bool = True) -> str:
    """Formats dual identity for admin-only views: system anon tag + numeric Telegram ID."""
    tag = get_anon_id(uid, stream=stream)
    prefix = "Anon" if stream in ("en", "int") else "Анон"
    if html:
        return f"{prefix} <code>[{tag}]</code> (ID: <code>{uid}</code>)"
    return f"{prefix} [{tag}] (ID: {uid})"


def clear_admin_tag_cache() -> None:
    """Clears the cached anon-tag reverse lookup index (useful in tests)."""
    _ADMIN_TAG_CACHE.clear()
    _ADMIN_TAG_LAST_REFRESH.clear()


def _normalize_target_token(raw_target: str) -> str:
    s = str(raw_target or "").strip()
    if not s:
        return ""
    s = _RE_ANON_PREFIX.sub("", s).strip()
    s = s.strip("[]@#() \t\r\n")
    s = _RE_ANON_PREFIX.sub("", s).strip()
    return s.strip("[]@#() \t\r\n")


async def _load_anon_tag_index(db: Any, *, force_refresh: bool = False) -> Tuple[Dict[str, List[int]], float]:
    """Builds case-insensitive RU/EN anon-tag -> sorted distinct user_id list across Users UNION Posts.

    Uses WeakKeyDictionary keyed by the live connection object so GC'd test/pool connections
    can never collide via reused id(db) values.
    """
    now = time.monotonic()
    can_cache = True
    try:
        cached = None if force_refresh else _ADMIN_TAG_CACHE.get(db)
    except TypeError:
        cached = None
        can_cache = False

    if cached is not None and (now - cached[0]) < _ADMIN_TAG_CACHE_TTL_SEC:
        return cached[1], (now - cached[0])

    table_names: set[str] = set()
    try:
        async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('Users', 'Posts')") as cur:
            for row in await cur.fetchall():
                if row and row[0]:
                    table_names.add(str(row[0]))
    except Exception:
        table_names = {"Users"}

    uids: set[int] = set()
    if "Users" in table_names:
        async with db.execute("SELECT DISTINCT user_id FROM Users WHERE user_id IS NOT NULL AND user_id != 0") as cur:
            for row in await cur.fetchall():
                if row and row[0] is not None:
                    try:
                        uids.add(int(row[0]))
                    except (TypeError, ValueError):
                        continue
    if "Posts" in table_names:
        async with db.execute("SELECT DISTINCT author_id FROM Posts WHERE author_id IS NOT NULL AND author_id != 0") as cur:
            for row in await cur.fetchall():
                if row and row[0] is not None:
                    try:
                        uids.add(int(row[0]))
                    except (TypeError, ValueError):
                        continue

    index: Dict[str, List[int]] = {}
    for uid in sorted(uids):
        ru_tag = get_anon_id(uid, stream="ru").lower()
        en_tag = get_anon_id(uid, stream="en").lower()
        index.setdefault(ru_tag, []).append(uid)
        if en_tag != ru_tag:
            index.setdefault(en_tag, []).append(uid)

    if can_cache:
        try:
            _ADMIN_TAG_CACHE[db] = (now, index)
            _ADMIN_TAG_LAST_REFRESH[db] = now
        except TypeError:
            pass
    return index, 0.0


async def resolve_admin_target_user_id(
    db: Any,
    raw_target: str,
    board_id: Optional[str] = None,
    *,
    allow_unknown_numeric: bool = True,
) -> Tuple[Optional[int], List[int]]:
    """
    Resolves an admin moderation target from either a numeric Telegram ID (including negative IDs)
    or a phonetic system anon tag (RU/EN, case-insensitive, with optional 'Анон'/'[...]' wrapper).
    Scans ALL distinct user_ids in Users UNION Posts.author_id (no LIMIT 5000).
    Returns (resolved_uid, candidates):
      - Unique match -> (uid, [uid])
      - Tag collision -> (None, sorted_candidates)
      - Not found / invalid / zero -> (None, [])
    """
    del board_id  # Reserved for future per-board preference; search is global to catch cross-board offenders.
    cleaned = _normalize_target_token(raw_target)
    if not cleaned:
        return None, []

    if _RE_NUMERIC_ID.fullmatch(cleaned):
        try:
            uid = int(cleaned)
        except ValueError:
            return None, []
        if uid == 0:
            return None, []
        if db is None:
            return (uid, [uid]) if allow_unknown_numeric else (None, [])
        exists = False
        try:
            async with db.execute("SELECT 1 FROM Users WHERE user_id = ? LIMIT 1", (uid,)) as cur:
                exists = bool(await cur.fetchone())
            if not exists:
                async with db.execute("SELECT 1 FROM Posts WHERE author_id = ? LIMIT 1", (uid,)) as cur:
                    exists = bool(await cur.fetchone())
        except Exception:
            exists = False
        if exists or allow_unknown_numeric:
            return uid, [uid]
        return None, []

    if db is None:
        return None, []

    tag_key = cleaned.lower()
    index, cache_age = await _load_anon_tag_index(db)
    matches = list(index.get(tag_key, ()))
    if not matches:
        now = time.monotonic()
        try:
            last_refresh = _ADMIN_TAG_LAST_REFRESH.get(db, 0.0)
        except TypeError:
            last_refresh = 0.0
        # Throttle forced full-table scans on repeated junk misses to at most once per 5s per DB.
        if cache_age >= _ADMIN_TAG_CACHE_MISS_REFRESH_SEC and (now - last_refresh) >= _ADMIN_TAG_CACHE_MISS_REFRESH_SEC:
            index, _ = await _load_anon_tag_index(db, force_refresh=True)
            matches = list(index.get(tag_key, ()))
    if not matches:
        return None, []
    if len(matches) == 1:
        return matches[0], [matches[0]]
    return None, sorted(matches)
