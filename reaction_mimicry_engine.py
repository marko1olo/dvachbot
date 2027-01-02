# -*- coding: utf-8 -*-
"""
reaction_mimicry_engine.py — Reaction Mimicry Core Engine & Persona Logic

Implements an automated, human-like reaction system mimicking genuine 2ch/Telegram users.
Personas:
  1. horny_weeb  — Anime, waifus, hentai, ecchi, 1girl, 2D art -> ['❤'], ['🔥']
  2. toxic_oldfag — Normie whining, cringe, gay/fag themes, spam, disgust -> ['💩'], ['🤮'], ['👎']
  3. clown_troll — Mockery, clown takes, epic fails, absurdity, shitposts -> ['🤡'], ['🤣'], ['😁']
  4. based_chad  — Baza, chad moves, good memes, greentexts, win/respect -> ['👍'], ['🔥'], ['😁']
  5. deep_sych   — Night doomer, sadness, existential despair, philosophy -> ['😢'], ['❤']

Features:
  - Dynamic Mood Cycle: 'chill', 'toxic', 'horny', 'troll', 'based' shifting with diurnal rhythm or time.
  - Hybrid Classifier: Instant heuristic matching + LLM analysis (Groq/Gemini) with strict 4.0s timeout & graceful fallback.
  - Virtual Anon Pool: Deterministic user IDs (770100001..770100050) preventing duplicate self-reactions.
  - Persistent State: Stored in data/reaction_mimicry_state.json (capped at 5000 processed posts).
"""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("reaction_mimicry")

# =============================================================================
# CONSTANTS & CONFIGURATION
# =============================================================================

STATE_FILE_PATH = os.path.join("data", "reaction_mimicry_state.json")
MAX_PROCESSED_POSTS_HISTORY = 5000

VIRTUAL_ANON_BASE_ID = 770100001
VIRTUAL_ANON_POOL_SIZE = 50

# Available Personas and their Reaction Palettes
PERSONAS: Dict[str, Dict[str, Any]] = {
    "horny_weeb": {
        "name": "Horny Weeb",
        "desc": "Любитель аниме, вайфу, красивых тянок и хентая. Ставит сердечки и огоньки.",
        "reaction_options": [
            ["❤"],
            ["❤"],
            ["🔥"],
        ],
        "tags": {
            "anime", "hentai", "1girl", "2girls", "ecchi", "breasts", "cosplay", "nsfw",
            "blue_archive", "blue archive", "art", "waifu", "manga", "oppai", "cleavage", "bikini",
            "swimsuit", "maid", "genshin", "honkai", "vtuber", "catgirl", "foxgirl",
            "bunnygirl", "illustration", "femdom", "yuri", "succubus", "nude", "erotic",
            "lewd", "thighhighs", "panties", "lingerie", "swimwear", "navel", "skirt",
            "school_uniform", "school uniform"
        },
        "keywords": [
            "хентай", "аниме", "вайфу", "тян", "тяночк", "сиськи", "кун", "неко",
            "манга", "этти", "косплей", "артик", "пикча с тян", "милашка", "няшка",
            "ня", "кавай", "эротика", "эро", "hentai", "anime", "waifu", "ecchi"
        ],
        "boards": {"sex", "d", "media"}
    },
    "toxic_oldfag": {
        "name": "Toxic Oldfag",
        "desc": "Желчный олдфаг, ненавидит позорище, нытье, соевых нормисов и гомосятину.",
        "reaction_options": [
            ["💩"],
            ["🤮"],
            ["👎"],
        ],
        "tags": {
            "cringe", "gross", "ugly", "spam", "shitpost", "normie", "fail", "whining",
            "gay", "fag", "homo", "crying", "trash"
        },
        "keywords": [
            "кринж", "нытье", "ныть", "плак", "помогите", "нормис", "зумер", "тикток",
            "пидор", "гей", "гомо", "лгбт", "куколд", "омега", "нытик", "говно",
            "параша", "сопля", "фу", "блевот", "соя", "соевый", "мамк", "школота",
            "школьник", "отписка", "удали", "позор", "мерзость", "мразь", "cringe",
            "gay", "tiktok", "normie", "soy", "zoomer"
        ],
        "boards": set()
    },
    "clown_troll": {
        "name": "Clown Troll",
        "desc": "Угарает над эпичными фейлами, нелепыми тейками, абсурдом и шизой.",
        "reaction_options": [
            ["🤡"],
            ["🤣"],
            ["😁"],
        ],
        "tags": {
            "meme", "funny", "humor", "joke", "clown", "fail", "comedy"
        },
        "keywords": [
            "лол", "кек", "клоун", "цирк", "ахах", "орнул", "ор выше гор", "шизик",
            "шиза", "обосрался", "кринжанул", "тролль", "байт", "фейл", "жидкий",
            "обосратушки", "цирк уехал", "лололо", "азаза", "пародия", "смех", "ржу",
            "ржомба", "пранк", "kek", "lol", "lmao", "rofl", "clown", "circus", "fail"
        ],
        "boards": set()
    },
    "based_chad": {
        "name": "Based Chad",
        "desc": "Базированный гигачад, одобряет факты, победы, крутые пасты и годный контент.",
        "reaction_options": [
            ["👍"],
            ["🔥"],
            ["😁"],
        ],
        "tags": {
            "based", "chad", "gigachad", "fitness", "win", "cool", "sigma", "greentext"
        },
        "keywords": [
            "база", "базирован", "чад", "гигачад", "сигма", "красава", "годно",
            "годнота", "мем", "паста", "гринтекст", "уважение", "респект", "мужчина",
            "молодец", "топ", "факты", "правда", "сильно", "мощь", "одобряю", "красиво",
            "заслуженно", "победа", "based", "chad", "gigachad", "sigma", "greentext",
            "respect", "win", "legend"
        ],
        "boards": {"b"}
    },
    "deep_sych": {
        "name": "Deep Sych",
        "desc": "Ночной сыч и думмер, размышляет о бытии, пустоте, экзистенциальной тоске.",
        "reaction_options": [
            ["😢"],
            ["😢"],
            ["❤"],
        ],
        "tags": {
            "night", "dark", "sad", "alone", "philosophy", "doomer", "lonely"
        },
        "keywords": [
            "грустно", "одиноко", "ночь", "сыч", "сычевать", "тоска", "депрессия",
            "жизнь", "смысл", "философия", "бессмысленно", "пустота", "темнота",
            "почему", "зачем", "душа", "мысли", "бессонница", "одиночество", "боль",
            "грусть", "печаль", "все тлен", "устал", "безысходность", "бытие",
            "домер", "думер", "doomer", "sad", "alone", "night", "philosophy",
            "depressed", "empty", "void"
        ],
        "boards": set()
    }
}

VALID_MOODS = ["chill", "toxic", "horny", "troll", "based"]

# Strict allowlist aligned with live /b/ human reaction glyphs (no AI giveaway emojis)
ALLOWED_MIMICRY_EMOJIS: frozenset[str] = frozenset({
    "❤", "🤣", "🤡", "👍", "🤮", "💩", "🔥", "👎", "😁", "😢",
})
_EMOJI_NORMALIZE_MAP: Dict[str, str] = {
    "❤️": "❤",
    "♥️": "❤",
    "😂": "🤣",
}
MSK_TZ = timezone(timedelta(hours=3))
MOOD_LABELS_RU: Dict[str, str] = {
    "chill": "ночной спокойный, чуть меланхоличный",
    "toxic": "раздражённый и желчный, без сюсюканья",
    "horny": "вечерний игривый, с акцентом на арты и тянок",
    "troll": "ехидный и стёбный, ловит иронию и абсурд",
    "based": "деловой и одобрительный к годным мыслям",
}


def is_msk_low_activity_hours(now_dt: Optional[datetime] = None) -> bool:
    """Returns True during 02:00-08:59 MSK when organic board activity is minimal."""
    dt = now_dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    msk_hour = dt.astimezone(MSK_TZ).hour
    return 2 <= msk_hour < 9


def compute_batch_reaction_cap(batch_len: int, now_dt: Optional[datetime] = None) -> int:
    """
    Computes target maximum reactions for a batch:
      - Full batch (>=20 posts): 2..5 by day, sharply slashed to 0..2 during 02:00-09:00 MSK.
      - Medium batch (4..19 posts): scaled conservatively.
      - Tiny batch (<=3 posts): up to batch_len.
    """
    if batch_len <= 0:
        return 0
    if batch_len <= 3:
        return batch_len
    night = is_msk_low_activity_hours(now_dt)
    if batch_len >= 20:
        return random.randint(0, 2) if night else random.randint(2, 5)
    ratio = 0.06 if night else 0.14
    max_cap = 2 if night else 5
    return max(1, min(batch_len, max_cap, int(round(batch_len * ratio))))


def normalize_mimicry_emoji(raw: Any) -> Optional[str]:
    """Returns canonical emoji if strictly in ALLOWED_MIMICRY_EMOJIS, else None."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    s = _EMOJI_NORMALIZE_MAP.get(s, s)
    return s if s in ALLOWED_MIMICRY_EMOJIS else None


def filter_allowed_mimicry_emojis(raw_emojis: Any, max_count: int = 1) -> List[str]:
    """Filters arbitrary emoji inputs against ALLOWED_MIMICRY_EMOJIS and caps count."""
    if isinstance(raw_emojis, str):
        items: List[Any] = [raw_emojis]
    elif isinstance(raw_emojis, (list, tuple, set)):
        items = list(raw_emojis)
    else:
        return []
    out: List[str] = []
    for item in items:
        norm = normalize_mimicry_emoji(item)
        if norm and norm not in out:
            out.append(norm)
            if len(out) >= max_count:
                break
    return out

# Mood to Persona Bias Mapping
MOOD_PERSONA_AFFINITY: Dict[str, str] = {
    "chill": "deep_sych",
    "toxic": "toxic_oldfag",
    "horny": "horny_weeb",
    "troll": "clown_troll",
    "based": "based_chad",
}

# In-memory cached state
_ACTIVE_STATE: Optional[Dict[str, Any]] = None
_STATE_LOCK = asyncio.Lock()
_STATE_FILE_THREAD_LOCK = threading.RLock()


# =============================================================================
# PERSISTENCE & STATE MANAGEMENT
# =============================================================================

def get_default_state() -> Dict[str, Any]:
    """Returns a clean initial state dictionary."""
    return {
        "last_run_timestamp": 0.0,
        "current_mood": "chill",
        "last_mood_update": 0.0,
        "processed_post_nums": [],
        "last_batch_max_post_num": 0,
        "persona_stats": {k: 0 for k in PERSONAS.keys()},
        "total_reactions_placed": 0
    }


def load_mimicry_state(file_path: Optional[str] = None) -> Dict[str, Any]:
    """Loads state synchronously with error fallback."""
    global _ACTIVE_STATE
    resolved_path = file_path or STATE_FILE_PATH
    with _STATE_FILE_THREAD_LOCK:
        if not os.path.exists(resolved_path):
            _ACTIVE_STATE = get_default_state()
            return _ACTIVE_STATE

        try:
            with open(resolved_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                # Ensure all required keys exist
                defaults = get_default_state()
                for key, val in defaults.items():
                    if key not in data:
                        data[key] = val
                for p in PERSONAS.keys():
                    if p not in data.get("persona_stats", {}):
                        data.setdefault("persona_stats", {})[p] = 0
                _ACTIVE_STATE = data
                return data
        except Exception as e:
            logger.warning(f"Failed to load reaction mimicry state from {resolved_path}: {e}")
            _ACTIVE_STATE = get_default_state()
            return _ACTIVE_STATE


def save_mimicry_state(state: Dict[str, Any], file_path: Optional[str] = None) -> bool:
    """Saves state atomically using a unique temporary file and thread lock."""
    global _ACTIVE_STATE
    resolved_path = file_path or STATE_FILE_PATH
    _ACTIVE_STATE = state
    tmp_path: Optional[str] = None
    with _STATE_FILE_THREAD_LOCK:
        try:
            parent_dir = os.path.dirname(resolved_path) or "."
            os.makedirs(parent_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=parent_dir, prefix=".mimicry_", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(state, f, ensure_ascii=False, indent=2)
                    f.flush()
            except Exception:
                raise
            os.replace(tmp_path, resolved_path)
            tmp_path = None
            return True
        except Exception as e:
            logger.error(f"Failed to save reaction mimicry state to {resolved_path}: {e}")
            return False
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


# =============================================================================
# DYNAMIC MOOD CYCLE
# =============================================================================

def calculate_diurnal_mood(now_dt: Optional[datetime] = None) -> str:
    """
    Computes natural mood based on hour of day (UTC):
      00:00 - 05:59 -> Night: deep_sych / horny (chill/horny)
      06:00 - 11:59 -> Morning: based_chad (based)
      12:00 - 17:59 -> Afternoon: toxic_oldfag (toxic)
      18:00 - 23:59 -> Evening: clown_troll (troll)
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    hour = now_dt.hour

    if 0 <= hour < 6:
        return "chill" if (hour % 2 == 0) else "horny"
    elif 6 <= hour < 12:
        return "based"
    elif 12 <= hour < 18:
        return "toxic"
    else:
        return "troll"


def get_current_mood(state: Optional[Dict[str, Any]] = None) -> str:
    """Returns the current active mood, recalculating if expired (>3 hours)."""
    if state is None:
        state = _ACTIVE_STATE or load_mimicry_state()

    now = time.time()
    raw_last_update = state.get("last_mood_update", 0.0)
    try:
        last_update = float(raw_last_update) if raw_last_update else 0.0
    except (ValueError, TypeError):
        last_update = 0.0
    current_mood = state.get("current_mood", "chill")

    # Shift mood periodically if 3+ hours have passed
    if (now - last_update) >= 10800.0 or current_mood not in VALID_MOODS:
        current_mood = calculate_diurnal_mood()
        state["current_mood"] = current_mood
        state["last_mood_update"] = now
        save_mimicry_state(state)

    return current_mood


def set_current_mood(mood: str, state: Optional[Dict[str, Any]] = None) -> str:
    """Explicitly sets system mood."""
    if mood not in VALID_MOODS:
        mood = "chill"
    if state is None:
        state = _ACTIVE_STATE or load_mimicry_state()

    state["current_mood"] = mood
    state["last_mood_update"] = time.time()
    save_mimicry_state(state)
    return mood


def cycle_mood(forced_mood: Optional[str] = None, state: Optional[Dict[str, Any]] = None) -> str:
    """Cycles to the next mood in the cycle or to a forced mood."""
    if state is None:
        state = _ACTIVE_STATE or load_mimicry_state()

    if forced_mood and forced_mood in VALID_MOODS:
        new_mood = forced_mood
    else:
        curr = state.get("current_mood", "chill")
        idx = (VALID_MOODS.index(curr) + 1) % len(VALID_MOODS) if curr in VALID_MOODS else 0
        new_mood = VALID_MOODS[idx]

    return set_current_mood(new_mood, state)


# =============================================================================
# VIRTUAL ANON POOL & DEDUPLICATION
# =============================================================================

def get_or_assign_virtual_reactor(post_num: int, persona: str) -> int:
    """
    Returns a deterministic virtual anon user_id in the range [770100001..770100050].
    
    Invariants:
    1. For the same (post_num, persona), the returned user_id is 100% deterministic.
    2. Different personas on the same post get different user_ids (via persona salt).
    3. Guarantees the same virtual anon will never re-react to the same post with the same persona.
    """
    key = f"{post_num}:{persona}"
    h = int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16)
    offset = h % VIRTUAL_ANON_POOL_SIZE
    return VIRTUAL_ANON_BASE_ID + offset


# =============================================================================
# HYBRID CLASSIFIER: HEURISTICS
# =============================================================================

def _extract_post_features(post_data: Dict[str, Any]) -> Tuple[str, List[str], str, str]:
    """Safely extracts text, tags, board_id, and media_type from heterogeneous post representations."""
    if not isinstance(post_data, dict):
        return "", [], "b", "text"

    # 1. Text extraction
    text = ""
    for candidate in [
        post_data.get("text"),
        post_data.get("text_content"),
        post_data.get("content", {}).get("text") if isinstance(post_data.get("content"), dict) else None,
        post_data.get("caption"),
        post_data.get("content", {}).get("caption") if isinstance(post_data.get("content"), dict) else None,
        post_data.get("media", {}).get("caption") if isinstance(post_data.get("media"), dict) else None,
    ]:
        if candidate and isinstance(candidate, str):
            text = candidate
            break

    # 2. File IDs collection (for _MEDIA_DESC_CACHE lookup)
    file_ids: List[str] = []
    for fid_candidate in [
        post_data.get("file_id"),
        post_data.get("media_id"),
        post_data.get("content", {}).get("file_id") if isinstance(post_data.get("content"), dict) else None,
        post_data.get("content", {}).get("media_id") if isinstance(post_data.get("content"), dict) else None,
        post_data.get("media", {}).get("file_id") if isinstance(post_data.get("media"), dict) else None,
    ]:
        if fid_candidate and isinstance(fid_candidate, str) and fid_candidate not in file_ids:
            file_ids.append(fid_candidate)

    # Check files / media_files lists
    for flist_key in ("files", "media_files"):
        for source_dict in (post_data, post_data.get("content")):
            if isinstance(source_dict, dict) and isinstance(source_dict.get(flist_key), (list, tuple, set)):
                for fitem in source_dict[flist_key]:
                    if isinstance(fitem, str) and fitem not in file_ids:
                        file_ids.append(fitem)
                    elif isinstance(fitem, dict):
                        f_id = fitem.get("file_id") or fitem.get("id")
                        if f_id and isinstance(f_id, str) and f_id not in file_ids:
                            file_ids.append(f_id)

    # 3. Tags extraction
    raw_tag_inputs: List[Any] = []

    def _collect_tag_source(src: Any):
        if not src:
            return
        if isinstance(src, (list, set, tuple)):
            raw_tag_inputs.extend(src)
        elif isinstance(src, str):
            raw_tag_inputs.append(src)

    _collect_tag_source(post_data.get("tags"))
    _collect_tag_source(post_data.get("vision_tags"))
    _collect_tag_source(post_data.get("media_tags"))

    if isinstance(post_data.get("content"), dict):
        cnt = post_data["content"]
        _collect_tag_source(cnt.get("tags"))
        _collect_tag_source(cnt.get("vision_tags"))
        _collect_tag_source(cnt.get("media_tags"))

    if isinstance(post_data.get("media"), dict):
        m = post_data["media"]
        _collect_tag_source(m.get("tags"))
        _collect_tag_source(m.get("vision_tags"))
        _collect_tag_source(m.get("media_tags"))

    # Check files / media_files list item dicts
    for flist_key in ("files", "media_files"):
        for source_dict in (post_data, post_data.get("content")):
            if isinstance(source_dict, dict) and isinstance(source_dict.get(flist_key), (list, tuple, set)):
                for fitem in source_dict[flist_key]:
                    if isinstance(fitem, dict):
                        _collect_tag_source(fitem.get("tags"))
                        _collect_tag_source(fitem.get("vision_tags"))
                        _collect_tag_source(fitem.get("media_tags"))

    # Resolve from _MEDIA_DESC_CACHE
    try:
        from post_helpers import _MEDIA_DESC_CACHE
        for fid in file_ids:
            if fid in _MEDIA_DESC_CACHE:
                cached_meta = _MEDIA_DESC_CACHE[fid]
                if isinstance(cached_meta, dict):
                    _collect_tag_source(cached_meta.get("tags"))
                    _collect_tag_source(cached_meta.get("vision_tags"))
                    if not text:
                        desc = cached_meta.get("description")
                        if desc and isinstance(desc, str):
                            text = desc
    except ImportError:
        pass

    # Clean & normalize tags
    cleaned_tags: List[str] = []
    error_tags = frozenset({
        'error', 'download_failed', 'dead', 'no_tags', 'format_unsupported',
        'error_no_tags', 'error_too_large', 'unknown', 'none', 'null'
    })

    for item in raw_tag_inputs:
        if isinstance(item, str):
            parts = re.split(r'[,;\n\r/]+', item)
            for part in parts:
                p = part.strip().lower()
                if p and p not in error_tags:
                    if p not in cleaned_tags:
                        cleaned_tags.append(p)
                    if "_" in p:
                        space_p = p.replace("_", " ")
                        if space_p not in cleaned_tags:
                            cleaned_tags.append(space_p)
        elif item:
            p = str(item).strip().lower()
            if p and p not in error_tags and p not in cleaned_tags:
                cleaned_tags.append(p)

    # 4. Board ID
    board_id = str(post_data.get("board_id") or "b").lower()

    # 5. Media type
    media_type = "text"
    if isinstance(post_data.get("content"), dict):
        media_type = str(post_data["content"].get("type", "text")).lower()
    elif "type" in post_data:
        media_type = str(post_data["type"]).lower()

    return text.lower(), cleaned_tags, board_id, media_type


def evaluate_post_heuristics(
    post_data: Dict[str, Any],
    current_mood: Optional[str] = None
) -> Tuple[str, List[str]]:
    """
    Instant rule-based & heuristic classifier for post reactions.
    
    Evaluates:
      - Tag matching (e.g. hentai, anime -> horny_weeb)
      - Keyword matching in post text
      - Board affinity (/sex/ -> horny_weeb, greentext in /b/ -> based_chad)
      - Greentext pattern (lines starting with '>')
      - Current mood bias
    
    Returns:
      (persona_name, [emoji_reactions])
    """
    text, tags, board_id, media_type = _extract_post_features(post_data)
    mood = current_mood or get_current_mood()

    scores: Dict[str, float] = {p: 0.0 for p in PERSONAS.keys()}

    # 1. Tag Scoring (high weight: +3.0 per matching tag)
    tag_set = set(tags)
    for persona, p_conf in PERSONAS.items():
        matching_tags = tag_set.intersection(p_conf["tags"])
        scores[persona] += len(matching_tags) * 3.0

    # 2. Keyword Scoring (+1.5 per keyword match in text)
    for persona, p_conf in PERSONAS.items():
        for kw in p_conf["keywords"]:
            if kw in text:
                scores[persona] += 1.5

    # 3. Board & Content Affinity
    if board_id == "sex":
        scores["horny_weeb"] += 4.0
    elif board_id == "d":
        scores["toxic_oldfag"] += 1.5

    # Greentext detection (lines starting with '>')
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    greentext_lines = [l for l in lines if l.startswith("&gt;") or l.startswith(">")]
    if len(greentext_lines) >= 2:
        scores["based_chad"] += 3.5

    # Anime media with tags / captions
    if any(t in tag_set for t in ["anime", "hentai", "1girl", "2girls", "ecchi", "waifu", "oppai", "cleavage", "bikini", "cosplay", "maid", "vtuber"]):
        scores["horny_weeb"] += 5.0

    # Strong hate/cringe signals
    if any(w in text for w in ["кринж", "соя", "пидор", "говно", "параша", "удали нахуй"]) or any(t in tag_set for t in ["cringe", "ugly", "gross", "spam", "whining", "gay", "fag"]):
        scores["toxic_oldfag"] += 4.0

    # Strong troll/clown signals
    if any(w in text for w in ["клоун", "цирк", "обосрался", "орнул", "кек"]) or any(t in tag_set for t in ["clown", "meme", "joke", "funny"]):
        scores["clown_troll"] += 3.5

    # Strong sadness/doomer signals
    if any(w in text for w in ["одиноко", "тоска", "пустота", "смысла нет", "безысходность"]) or any(t in tag_set for t in ["doomer", "lonely", "sad", "alone"]):
        scores["deep_sych"] += 3.5

    # 4. Mood Bias (+1.2 bonus to persona matching current mood)
    mood_persona = MOOD_PERSONA_AFFINITY.get(mood)
    if mood_persona and mood_persona in scores:
        scores[mood_persona] += 1.2

    # Select winning persona (highest score)
    best_persona = max(scores.keys(), key=lambda k: scores[k])

    # If all scores are 0 (purely neutral / empty post), default to mood affinity or based_chad
    if scores[best_persona] <= 0.0:
        best_persona = mood_persona or "based_chad"

    # Select reaction palette for chosen persona
    p_options = PERSONAS[best_persona]["reaction_options"]
    
    # Use deterministic post_num seed if present, else pseudo-random
    post_num = post_data.get("post_num") or post_data.get("num") or 0
    if isinstance(post_num, int) and post_num > 0:
        idx = post_num % len(p_options)
    else:
        idx = random.randint(0, len(p_options) - 1)

    reactions = list(p_options[idx])
    return best_persona, reactions


# =============================================================================
# HYBRID CLASSIFIER: LLM WITH TIMEOUT & INSTANT FALLBACK
# =============================================================================

def _build_llm_classification_prompt(text: str, tags: List[str], board_id: str) -> str:
    """Builds an efficient, concise classification prompt for Groq/Gemini."""
    tags_str = ", ".join(tags[:10]) if tags else "none"
    clean_text = text[:600].replace("\n", " ").strip() if text else "none"
    return (
        "You are an anonymous 2ch imageboard reader classifying posts to select emotional reactions.\n"
        "Choose EXACTLY ONE persona matching this post:\n"
        "1. horny_weeb: anime, waifus, hentai, ecchi, cute girls, 2D art -> reactions: ❤, 🔥\n"
        "2. toxic_oldfag: cringe, normie whining, gay/fag themes, spam, disgust -> reactions: 💩, 🤮, 👎\n"
        "3. clown_troll: mockery, absurd takes, clown logic, epic fails, irony -> reactions: 🤡, 🤣, 😁\n"
        "4. based_chad: baza, gigachad moves, good memes, greentext, respect -> reactions: 👍, 🔥, 😁\n"
        "5. deep_sych: night doomer, melancholy, loneliness, existential thoughts -> reactions: 😢, ❤\n\n"
        f"Post Board: /{board_id}/\n"
        f"Image Tags: {tags_str}\n"
        f"Post Text: {clean_text}\n\n"
        "Respond ONLY in valid JSON format:\n"
        '{"persona": "<persona_name>", "reactions": ["<emoji>"]}'
    )


async def _invoke_llm_completion_safe(prompt: str) -> Optional[str]:
    """Invokes LLM via existing summarize dispatcher or returns None."""
    try:
        from summarize import dispatch_llm_completion
        result = await dispatch_llm_completion(prompt=prompt, text_dump=prompt, model_preference="fast")
        return result
    except ImportError:
        logger.debug("summarize module not available for direct import.")
        return None
    except Exception as e:
        logger.debug(f"LLM completion call failed: {e}")
        return None


def _strip_llm_thinking_and_fences(raw_resp: str) -> str:
    """Strips closed/unclosed thinking tags and extracts fenced JSON body when present."""
    if not raw_resp or not isinstance(raw_resp, str):
        return ""
    try:
        from common.text_utils import _strip_raw_thinking_tags
        cleaned = _strip_raw_thinking_tags(raw_resp)
    except Exception:
        cleaned = re.sub(
            r"<(?:think|reasoning|thought|reflection)\b[^>]*>.*?</(?:think|reasoning|thought|reflection)>",
            "",
            raw_resp,
            flags=re.DOTALL | re.IGNORECASE,
        )
        cleaned = re.sub(
            r"<(?:think|reasoning|thought|reflection)\b[^>]*>.*$",
            "",
            cleaned,
            flags=re.DOTALL | re.IGNORECASE,
        ).strip()
    return cleaned


def _decode_first_json_dict(text: str) -> Optional[Dict[str, Any]]:
    """Finds and decodes the first valid JSON object inside arbitrary text."""
    if not text:
        return None
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        brace_pos = text.find("{", idx)
        if brace_pos == -1:
            return None
        try:
            obj, _ = decoder.raw_decode(text, brace_pos)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = brace_pos + 1


def _parse_llm_json_response(raw_resp: str) -> Optional[Tuple[str, List[str]]]:
    """Parses JSON output from LLM, validating persona and emoji."""
    if not raw_resp or not isinstance(raw_resp, str):
        return None
    cleaned = _strip_llm_thinking_and_fences(raw_resp)
    if not cleaned:
        return None
    try:
        code_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
        candidate = code_match.group(1).strip() if code_match else cleaned
        payload = _decode_first_json_dict(candidate) or _decode_first_json_dict(cleaned)
        if not payload:
            return None
        persona = str(payload.get("persona", "")).strip().lower()
        reactions = payload.get("reactions")

        if persona in PERSONAS and isinstance(reactions, list) and len(reactions) > 0:
            cleaned_reactions = filter_allowed_mimicry_emojis(reactions, max_count=1)
            if cleaned_reactions:
                return persona, cleaned_reactions
    except Exception:
        pass
    return None


async def evaluate_post_llm(
    post_data: Dict[str, Any],
    timeout_sec: float = 4.0,
    current_mood: Optional[str] = None
) -> Tuple[str, List[str]]:
    """
    Evaluates post using LLM with a strict 4.0s timeout and automatic fallback.
    
    Guarantees:
      - Strict timeout: default 4.0s.
      - Upon any failure (timeout, 429, 403, network, malformed JSON),
        INSTANTLY returns fallback from evaluate_post_heuristics().
      - Never throws an unhandled exception.
    """
    text, tags, board_id, _ = _extract_post_features(post_data)

    # If post has zero text and zero tags, heuristics is instant and accurate
    if not text and not tags:
        return evaluate_post_heuristics(post_data, current_mood=current_mood)

    prompt = _build_llm_classification_prompt(text, tags, board_id)

    try:
        raw_output = await asyncio.wait_for(
            _invoke_llm_completion_safe(prompt),
            timeout=timeout_sec
        )
        parsed = _parse_llm_json_response(raw_output or "")
        if parsed:
            return parsed
    except (asyncio.TimeoutError, Exception) as e:
        logger.debug(f"evaluate_post_llm falling back to heuristics: {e}")

    # Seamless fallback
    return evaluate_post_heuristics(post_data, current_mood=current_mood)


async def decide_post_reactions(
    post_data: Dict[str, Any],
    use_llm: bool = False,
    current_mood: Optional[str] = None
) -> Tuple[str, List[str]]:
    """Unified entry point to decide post reactions either via heuristics or LLM cascade."""
    if use_llm:
        return await evaluate_post_llm(post_data, current_mood=current_mood)
    return evaluate_post_heuristics(post_data, current_mood=current_mood)


# =============================================================================
# COLLECTIVE ANON BATCH LLM ARCHITECTURE (50 POSTS / BATCH)
# =============================================================================

COLLECTIVE_ANON_SYSTEM_PROMPT = (
    "Ты — коллективный анон борды (2ch / ТГАЧ). Архетипы:\n"
    "1. Анимешник (аниме, вайфу, 2D-арт, годнота) -> ❤, 🔥\n"
    "2. Хейтер/желчный олдфаг (позорище, сопли, нытье, тупость, слабый вброс) -> 💩, 🤮, 👎\n"
    "3. Философ (годные пасты, глубокие мысли, ночная тоска, база) -> ❤, 👍, 😢\n"
    "4. Нормис/нейтрал (удачные мемы, нелепые провалы, стёб, абсурд) -> 🤣, 🤡, 😁, 👍\n\n"
    "Оцени список постов ниже (текст + контекст ответа + описание/теги изображений).\n"
    "ЖЁСТКОЕ ОГРАНИЧЕНИЕ: из всей пачки (до 50 постов) выбери ТОЛЬКО 2–5 (МАКСИМУМ 5!) самых выразительных, "
    "смешных, позорных, базированных или цепляющих постов и поставь им ровно 1 эмодзи-реакцию СТРОГО из списка: "
    "❤, 🤣, 🤡, 👍, 🤮, 💩, 🔥, 👎, 😁, 😢.\n"
    "Обычные, односложные и проходные посты (~45+) ОБЯЗАТЕЛЬНО пропусти (не включай в JSON).\n"
    "Читай сарказм, иронию, подколы и строку 'Ответ на #...' — короткая реплика без родительского поста может быть шуткой или подколом.\n"
    "Не ставь одинаковые реакции подряд и не пытайся отреагировать на медиа без текста и тегов.\n\n"
    "Верни СТРОГО JSON-объект без пояснений и без markdown:\n"
    '{\n  "<post_num>": ["<emoji>"]\n}'
)


def build_collective_anon_batch_prompt(
    posts: List[Dict[str, Any]],
    current_mood: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Builds system prompt (with active mood context) and structured corpus text
    for collective anon batch analysis (including reply context and vision tags).
    """
    formatted_posts = []
    for p in posts:
        p_num = p.get("post_num") or p.get("num") or 0
        b_id = str(p.get("board_id") or "b")
        text, tags, _, _ = _extract_post_features(p)
        clean_text = text[:400].replace("\n", " ").strip() if text else "нет текста"

        media_desc = ""
        if tags:
            media_desc = f"теги изображения: {', '.join(tags[:8])}"

        cnt = p.get("content") if isinstance(p.get("content"), dict) else {}
        desc = cnt.get("description") or p.get("description")
        if desc and isinstance(desc, str):
            clean_desc = desc[:200].replace("\n", " ").strip()
            media_desc = f"{media_desc} ({clean_desc})" if media_desc else clean_desc

        if not media_desc:
            media_desc = "медиа нет"

        reply_line = ""
        reply_to_num = p.get("reply_to_post_num") or p.get("reply_to_post") or cnt.get("reply_to_post")
        reply_snippet = p.get("reply_to_snippet")
        if isinstance(reply_snippet, str) and reply_snippet.strip():
            clean_snip = re.sub(r"\s+", " ", reply_snippet).strip()[:160]
            prefix = f"Ответ на #{reply_to_num}" if reply_to_num else "Ответ на пост"
            reply_line = f"\n  {prefix}: {clean_snip}"

        formatted_posts.append(
            f"Пост #{p_num} [/{b_id}/]:{reply_line}\n  Текст: {clean_text}\n  Медиа: {media_desc}"
        )

    mood_key = current_mood if current_mood in VALID_MOODS else get_current_mood()
    mood_desc = MOOD_LABELS_RU.get(mood_key, MOOD_LABELS_RU["chill"])
    sys_prompt = f"{COLLECTIVE_ANON_SYSTEM_PROMPT}\n\nТекущий настрой борды: {mood_desc}."
    corpus_text = "\n\n".join(formatted_posts)
    return sys_prompt, corpus_text


def parse_collective_anon_batch_response(raw_resp: str) -> Dict[int, List[str]]:
    """
    Parses LLM batch response into {post_num: [emojis]}.
    Handles raw JSON, markdown-wrapped JSON (```json ... ```), thinking-tag leaks,
    truncated JSON blocks, mixed key types, and strips unwanted emojis or malformed items.
    """
    if not raw_resp or not isinstance(raw_resp, str):
        return {}

    cleaned = _strip_llm_thinking_and_fences(raw_resp)
    if not cleaned:
        return {}

    # Strip markdown code blocks if present (including unclosed trailing fence)
    code_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if code_match:
        candidate = code_match.group(1).strip()
    else:
        candidate = re.sub(r"^\s*```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE).strip()

    data = _decode_first_json_dict(candidate) or _decode_first_json_dict(cleaned)

    # Recovery for truncated JSON responses (e.g., max_tokens cut off mid-object)
    if data is None and "{" in candidate:
        recovered: Dict[str, Any] = {}
        for m in re.finditer(r'"(\d+)"\s*:\s*(\[[^\]\[]*\]|"[^"]*")', candidate):
            try:
                recovered[m.group(1)] = json.loads(m.group(2))
            except Exception:
                continue
        if recovered:
            data = recovered

    if not isinstance(data, dict):
        return {}

    results: Dict[int, List[str]] = {}
    for k, val in data.items():
        try:
            post_num = int(k)
        except (ValueError, TypeError):
            continue

        if post_num <= 0:
            continue

        raw_emojis = []
        if isinstance(val, list):
            raw_emojis = val
        elif isinstance(val, str):
            raw_emojis = [val]
        elif isinstance(val, dict) and "reactions" in val:
            rx = val["reactions"]
            raw_emojis = rx if isinstance(rx, list) else [str(rx)]

        cleaned_emojis = filter_allowed_mimicry_emojis(raw_emojis, max_count=1)
        if cleaned_emojis:
            results[post_num] = cleaned_emojis

    return results


def infer_persona_from_reactions(emojis: List[str]) -> str:
    """
    Maps normalized /b/ emoji reactions to one of the canonical board personas:
    - horny_weeb: ❤, 🔥
    - toxic_oldfag: 💩, 🤮, 👎
    - clown_troll: 🤡, 🤣, 😁
    - deep_sych: 😢
    - based_chad: 👍
    """
    if not emojis:
        return "based_chad"

    for em in emojis:
        norm = _EMOJI_NORMALIZE_MAP.get(em.strip(), em.strip()) if isinstance(em, str) else ""
        if norm in ("❤", "🔥"):
            return "horny_weeb"
        if norm in ("💩", "🤮", "👎"):
            return "toxic_oldfag"
        if norm in ("🤡", "🤣", "😁"):
            return "clown_troll"
        if norm == "😢":
            return "deep_sych"
        if norm == "👍":
            return "based_chad"

    return "based_chad"


async def evaluate_batch_llm(
    posts: List[Dict[str, Any]],
    timeout_sec: float = 20.0,
    current_mood: Optional[str] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[int, List[str]]:
    """
    Evaluates up to 50 posts simultaneously using LLM with collective anon prompt.
    Logs LLM vs heuristic fallback source explicitly at INFO level.
    If LLM times out or fails, falls back gracefully to evaluate_post_heuristics.
    Guarantees no unhandled exceptions.
    """
    if not posts:
        return {}

    active_mood = current_mood if current_mood in VALID_MOODS else get_current_mood()
    system_prompt, corpus_text = build_collective_anon_batch_prompt(posts, current_mood=active_mood)
    valid_post_nums = {
        p.get("post_num") or p.get("num")
        for p in posts
        if (p.get("post_num") or p.get("num"))
    }
    cap = compute_batch_reaction_cap(len(posts), now_dt=now_dt)
    t0 = time.monotonic()
    fallback_reason = "empty_response"

    try:
        from summarize import dispatch_llm_completion
        raw_output = await asyncio.wait_for(
            dispatch_llm_completion(
                prompt=system_prompt,
                text_dump=corpus_text,
                model_preference="fast"
            ),
            timeout=timeout_sec
        )
        raw_str = raw_output or ""
        cleaned_raw = _strip_llm_thinking_and_fences(raw_str)
        decoded_obj = _decode_first_json_dict(cleaned_raw) if cleaned_raw else None
        parsed = parse_collective_anon_batch_response(raw_str)
        if parsed and valid_post_nums:
            parsed = {k: v for k, v in parsed.items() if k in valid_post_nums}
        if isinstance(decoded_obj, dict) and (parsed or len(decoded_obj) == 0):
            raw_count = len(parsed)
            max_allowed = (2 if is_msk_low_activity_hours(now_dt) else 5) if len(posts) >= 20 else cap
            if max_allowed == 0:
                parsed = {}
            elif len(parsed) > max_allowed:
                trim_cap = compute_batch_reaction_cap(len(posts), now_dt=now_dt)
                if trim_cap == 0:
                    parsed = {}
                elif len(parsed) > trim_cap:
                    selected_keys = set(random.sample(list(parsed.keys()), trim_cap))
                    parsed = {k: v for k, v in parsed.items() if k in selected_keys}
            logger.info(
                "🎭 [reaction_mimicry] Batch eval source=llm posts=%d raw_picks=%d final=%d max_allowed=%d mood=%s ms=%.0f",
                len(posts), raw_count, len(parsed), max_allowed, active_mood, (time.monotonic() - t0) * 1000.0,
            )
            return parsed
        fallback_reason = "unparseable_or_filtered"
    except asyncio.TimeoutError:
        fallback_reason = f"timeout_{timeout_sec:.1f}s"
    except Exception as e:
        fallback_reason = type(e).__name__
        logger.debug(f"evaluate_batch_llm falling back to heuristics: {e}")

    # Fallback to heuristics respecting conservative day/night caps
    fallback_results: Dict[int, List[str]] = {}
    if cap == 0:
        logger.info(
            "🎭 [reaction_mimicry] Batch eval source=heuristic_fallback reason=%s posts=%d final=0 cap=0 mood=%s ms=%.0f",
            fallback_reason, len(posts), active_mood, (time.monotonic() - t0) * 1000.0,
        )
        return fallback_results

    if len(posts) <= 3:
        candidates_to_eval = posts
    else:
        scored_posts = sorted(
            posts,
            key=lambda p: (
                len(p.get("tags") or []) * 3
                + len(p.get("vision_tags") or []) * 3
                + (len(str(p.get("text") or "")) // 50)
                + random.uniform(0, 2)
            ),
            reverse=True
        )
        candidates_to_eval = scored_posts[:cap]

    for p in candidates_to_eval:
        p_num = p.get("post_num") or p.get("num")
        if not p_num:
            continue
        _, reactions = evaluate_post_heuristics(p, current_mood=active_mood)
        cleaned = filter_allowed_mimicry_emojis(reactions, max_count=1)
        if cleaned:
            fallback_results[p_num] = cleaned

    logger.info(
        "🎭 [reaction_mimicry] Batch eval source=heuristic_fallback reason=%s posts=%d final=%d cap=%d mood=%s ms=%.0f",
        fallback_reason, len(posts), len(fallback_results), cap, active_mood, (time.monotonic() - t0) * 1000.0,
    )
    return fallback_results


# =============================================================================
# REACTION APPLICATION & QUEUEING
# =============================================================================

async def apply_mimicry_reaction(
    post_num: int,
    board_id: str = "b",
    use_llm: bool = False,
    post_data: Optional[Dict[str, Any]] = None,
    state: Optional[Dict[str, Any]] = None,
    save_after: bool = True
) -> Optional[Dict[str, Any]]:
    """
    Applies a mimicry reaction to a post:
      1. Determines persona and reactions via hybrid classifier.
      2. Assigns virtual anon user_id via get_or_assign_virtual_reactor.
      3. Dispatches reactions to ReactionQueue in database.
      4. Updates persistent state (processed_post_nums, stats).
    """
    if post_num <= 0:
        return None

    if state is None:
        state = _ACTIVE_STATE or load_mimicry_state()

    # Check deduplication
    processed = set(state.get("processed_post_nums", []))
    if post_num in processed:
        logger.debug(f"Post {post_num} already processed by mimicry engine. Skipping.")
        return None

    # Resolve post data if not passed
    effective_data = dict(post_data) if isinstance(post_data, dict) else {}
    effective_data.setdefault("post_num", post_num)
    effective_data.setdefault("board_id", board_id)

    # Classify
    persona, reactions = await decide_post_reactions(effective_data, use_llm=use_llm)
    reactions = filter_allowed_mimicry_emojis(reactions, max_count=1)
    if not reactions:
        logger.debug(f"No valid allowlisted mimicry reaction for post {post_num}. Skipping.")
        return None
    user_id = get_or_assign_virtual_reactor(post_num, persona)

    # Dispatch to ReactionQueue in DB
    try:
        from common.database import add_reaction_to_queue
        for emoji in reactions:
            await add_reaction_to_queue(user_id=user_id, post_num=post_num, emoji=emoji)
    except Exception as db_err:
        logger.warning(f"Could not enqueue reaction to DB for post {post_num}: {db_err}")

    # Update state
    proc_list = state.setdefault("processed_post_nums", [])
    proc_list.append(post_num)
    if len(proc_list) > MAX_PROCESSED_POSTS_HISTORY:
        state["processed_post_nums"] = proc_list[-MAX_PROCESSED_POSTS_HISTORY:]

    stats = state.setdefault("persona_stats", {p: 0 for p in PERSONAS.keys()})
    stats[persona] = stats.get(persona, 0) + len(reactions)
    state["total_reactions_placed"] = state.get("total_reactions_placed", 0) + len(reactions)
    state["last_run_timestamp"] = time.time()

    if save_after:
        save_mimicry_state(state)

    return {
        "post_num": post_num,
        "board_id": board_id,
        "persona": persona,
        "user_id": user_id,
        "reactions": reactions
    }


async def run_mimicry_batch(
    board_id: str = "b",
    candidate_posts: Optional[List[Dict[str, Any]]] = None,
    sample_ratio: float = 0.25,
    max_posts: int = 5,
    use_llm: bool = False,
    state: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """
    Runs periodic batch reaction mimicry on candidate posts.
    Samples approximately `sample_ratio` (e.g. 20-30%) of candidate posts up to `max_posts`.
    """
    if state is None:
        state = _ACTIVE_STATE or load_mimicry_state()

    candidates = candidate_posts or []
    if not candidates:
        # Try loading latest posts from messages_storage or DB
        try:
            from shared_state import messages_storage, storage_lock
            async with storage_lock:
                for p_num, p_data in messages_storage.items():
                    if isinstance(p_data, dict) and p_data.get("board_id") == board_id:
                        d = dict(p_data)
                        d["post_num"] = p_num
                        candidates.append(d)
        except Exception:
            pass

    processed = set(state.get("processed_post_nums", []))
    unprocessed = [p for p in candidates if (p.get("post_num") or p.get("num")) not in processed]

    if not unprocessed:
        return []

    # Calculate sample size
    target_count = max(1, min(len(unprocessed), max_posts, int(len(unprocessed) * sample_ratio) or 1))
    selected = random.sample(unprocessed, min(target_count, len(unprocessed)))

    results = []
    for post in selected:
        p_num = post.get("post_num") or post.get("num")
        if not p_num:
            continue
        res = await apply_mimicry_reaction(
            post_num=p_num,
            board_id=board_id,
            use_llm=use_llm,
            post_data=post,
            state=state,
            save_after=False
        )
        if res:
            results.append(res)

    if results:
        save_mimicry_state(state)

    return results
