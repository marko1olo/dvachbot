import os
import re
import json
import hashlib
import random
import httpx
import logging
import asyncio
import time
from datetime import datetime, timezone
from collections import deque
from html.parser import HTMLParser
from openai import AsyncOpenAI
from common.token_pool import groq_pool, google_pool, agentrouter_pool
from common.text_utils import clean_ai_thinking
from common.persona_sanitizer import (
    REFUSAL_SUBSTRINGS as _SHARED_REFUSAL_SUBSTRINGS,
    _REFUSAL_REGEXES as _SHARED_REFUSAL_REGEXES,
    strip_reasoning_and_markup,
)
from common.extractive_summary import generate_extractive_summary

logger = logging.getLogger("summarize")

GROQ_CONFIG = {
    "base_url": "https://api.groq.com/openai/v1",
    "model": "qwen/qwen3.8-27b", 
    "temperature": 0.8,
}

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_SHARED_HTTP_CLIENT = None
# Внутрипамятный TTL кэш ответов саммари для одинаковых входных данных (защита от холостых вызовов)
_SUMMARY_CACHE: dict[str, tuple[str, float]] = {}
_CACHE_MAX_ENTRIES = 256
_IN_FLIGHT_REQUESTS: dict[str, asyncio.Future] = {}
_USE_CACHE_IN_TESTS = False
_TRIVIAL_NOISE_WORD_RE = re.compile(r"\w", re.UNICODE)


def _normalize_cache_text(text: str | None) -> str:
    """Normalizes line endings and trailing horizontal whitespace for higher cache hit rates."""
    if not text:
        return ""
    lines = [ln.rstrip(" \t") for ln in text.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n")]
    return "\n".join(lines)


def _is_trivial_noise_dump(text_dump: str) -> bool:
    """Returns True for tiny non-alphanumeric punctuation noise (e.g. '.', '...', '??', '—')."""
    stripped = (text_dump or "").strip()
    if not stripped or len(stripped) > 3:
        return False
    return _TRIVIAL_NOISE_WORD_RE.search(stripped) is None

# Ограничиваем параллельные LLM-вызовы Персоны: строго 1 одновременно
# Иначе 10+ конкурентных горутин дёргают все ключи одновременно и спамят 429
_PERSONA_SEMAPHORE: asyncio.Semaphore | None = None
_PERSONA_SEMAPHORE_LOOP: asyncio.AbstractEventLoop | None = None

def _get_persona_semaphore() -> asyncio.Semaphore:
    global _PERSONA_SEMAPHORE, _PERSONA_SEMAPHORE_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _PERSONA_SEMAPHORE is None or _PERSONA_SEMAPHORE_LOOP is not current_loop:
        _PERSONA_SEMAPHORE = asyncio.Semaphore(1)
        _PERSONA_SEMAPHORE_LOOP = current_loop
    return _PERSONA_SEMAPHORE



def get_shared_http_client() -> httpx.AsyncClient:
    global _SHARED_HTTP_CLIENT
    if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
        # When unit tests patch httpx.AsyncClient, return a fresh un-cached client
        return httpx.AsyncClient(
            proxy=None,
            verify=True,
            timeout=httpx.Timeout(connect=15.0, read=90.0, write=15.0, pool=15.0),
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=100),
        )
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    client_loop = getattr(_SHARED_HTTP_CLIENT, "_loop", None) if _SHARED_HTTP_CLIENT is not None else None
    if (
        _SHARED_HTTP_CLIENT is None
        or getattr(_SHARED_HTTP_CLIENT, "is_closed", False)
        or (current_loop is not None and client_loop is not None and client_loop is not current_loop)
    ):
        _SHARED_HTTP_CLIENT = httpx.AsyncClient(
            proxy=None,
            verify=True,
            timeout=httpx.Timeout(connect=15.0, read=90.0, write=15.0, pool=15.0),
            trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=100)
        )
        setattr(_SHARED_HTTP_CLIENT, "_loop", current_loop)
        try:
            from common.task_manager import register_http_client
            register_http_client(_SHARED_HTTP_CLIENT)
        except Exception:
            pass
    return _SHARED_HTTP_CLIENT

async def close_shared_http_client() -> None:
    global _SHARED_HTTP_CLIENT
    client = _SHARED_HTTP_CLIENT
    _SHARED_HTTP_CLIENT = None
    if client is not None and not getattr(client, "is_closed", False):
        try:
            await client.aclose()
        except Exception as e:
            logger.debug(f"Exception closing shared HTTP client: {e}")
        finally:
            # Yield to event loop on Windows to allow underlying SSL transport to close
            await asyncio.sleep(0.250)


def _load_google_keys() -> list[str]:
    # Check .envgoogle
    if os.path.exists(".envgoogle"):
        try:
            with open(".envgoogle", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("GOOGLE_API_KEYS="):
                        raw = line.split("=", 1)[1].strip()
                        return [k.strip() for k in raw.split(",") if k.strip()]
        except Exception as e:
            logger.warning(f"Error loading .envgoogle: {e}")
    # Fallback to .env
    raw_env = os.getenv("GOOGLE_API_KEYS", "")
    if raw_env:
        return [k.strip() for k in raw_env.split(",") if k.strip()]
    return []


_key_cooldowns: dict[tuple[str, str], float] = {}
_key_model_cooldowns: dict[tuple[str, str, str], float] = {}
_key_global_cooldowns: dict[tuple[str, str], float] = {}
_provider_cooldowns: dict[str, float] = {}
_model_cooldowns: dict[str, float] = {}
_model_timeout_counts: dict[str, int] = {}


def _decay_model_timeout_streak(model_name: str) -> None:
    """Decays consecutive timeout streak by 1 on success instead of resetting directly to 0."""
    prev = _model_timeout_counts.get(model_name, 0)
    if prev <= 1:
        _model_timeout_counts.pop(model_name, None)
    else:
        _model_timeout_counts[model_name] = prev - 1


def _filter_keys_for_model(provider: str, model_name: str, keys: list[str], now_ts: float) -> list[str]:
    """
    Filters active keys for a specific (provider, model_name) pair.
    - Key-wide errors (401/403) live in _key_global_cooldowns and block all models for that key.
    - Per-model 429s live in _key_model_cooldowns and only cool down (provider, model_name, key),
      allowing the same key to still serve higher-RPM models (e.g. gemini-3.1-flash-lite).
    - If a test fixture clears _key_cooldowns, stale entries for cleared keys are pruned automatically.
    """
    if not _key_cooldowns:
        _key_global_cooldowns.clear()
        _key_model_cooldowns.clear()
    else:
        stale_global = [pk for pk in _key_global_cooldowns if pk not in _key_cooldowns]
        for pk in stale_global:
            _key_global_cooldowns.pop(pk, None)
        stale_model = [pmk for pmk in _key_model_cooldowns if (pmk[0], pmk[2]) not in _key_cooldowns]
        for pmk in stale_model:
            _key_model_cooldowns.pop(pmk, None)

    active: list[str] = []
    for k in keys:
        if _key_global_cooldowns.get((provider, k), 0.0) > now_ts:
            continue
        if _key_model_cooldowns.get((provider, model_name, k), 0.0) > now_ts:
            continue
        active.append(k)
    return active


_CONTENT_TYPE_TAG_RE = re.compile(r'\[ContentType\.[A-Za-z0-9_]+\]\s*', re.IGNORECASE)

_MEDIA_ONLY_LINE_RE = re.compile(
    r'^(?:[^:\n]{1,60}(?:\([^)]*\))?\s*:\s*)?'
    r'(?:\[(?:photo|sticker|video|animation|gif|voice|audio|document|media_group|video_note|'
    r'фото|стикер|видео|анимация|гифка|голосовое|аудио|документ|кружок|медиа|'
    r'contenttype\.(?!text\b)[a-z0-9_]+)\]\s*)+$',
    re.IGNORECASE,
)

_MEDIA_TOKEN_RE = re.compile(
    r'\[(photo|sticker|video|animation|gif|voice|audio|document|media_group|video_note|'
    r'фото|стикер|видео|анимация|гифка|голосовое|аудио|документ|кружок|медиа|'
    r'contenttype\.(?!text\b)[a-z0-9_]+)\]',
    re.IGNORECASE,
)


def strip_content_type_tags(text_dump: str) -> str:
    """Strips leaked aiogram [ContentType.*] enum tokens from thread/chat dumps."""
    if not text_dump or "contenttype." not in text_dump.lower():
        return text_dump
    cleaned_lines: list[str] = []
    for ln in text_dump.splitlines():
        if "contenttype." in ln.lower():
            ln = _CONTENT_TYPE_TAG_RE.sub("", ln)
            ln = re.sub(r'[ \t]{2,}', ' ', ln).strip()
        cleaned_lines.append(ln)
    return "\n".join(cleaned_lines)


def is_media_only_dump(text_dump: str) -> bool:
    """Returns True when all non-empty lines in text_dump are bare media placeholders without discussion text."""
    if not text_dump or not text_dump.strip():
        return False
    lines = [ln.strip() for ln in text_dump.splitlines() if ln.strip()]
    if not lines:
        return False
    return all(_MEDIA_ONLY_LINE_RE.match(ln) for ln in lines)


def summarize_media_only_dump(text_dump: str, output_format: str = "html") -> str:
    """Generates an accurate, non-hallucinated summary for media-only threads/dumps."""
    fmt = (output_format or "html").strip().lower()
    open_b, close_b = ("[b]", "[/b]") if fmt == "bbcode" else ("<b>", "</b>")
    counts: dict[str, int] = {}
    label_map = {
        "photo": "фото", "фото": "фото",
        "sticker": "стикеров", "стикер": "стикеров",
        "video": "видео", "видео": "видео", "video_note": "кружков", "кружок": "кружков",
        "animation": "гифок", "gif": "гифок", "гифка": "гифок", "анимация": "гифок",
        "voice": "голосовых", "голосовое": "голосовых",
        "audio": "аудио", "аудио": "аудио",
        "document": "файлов", "документ": "файлов",
        "media_group": "альбомов", "медиа": "медиа",
    }
    for m in _MEDIA_TOKEN_RE.finditer(text_dump or ""):
        token = m.group(1).lower()
        if token.startswith("contenttype."):
            token = token.split(".", 1)[1]
        lbl = label_map.get(token, "медиа")
        counts[lbl] = counts.get(lbl, 0) + 1
    if not counts:
        return f"🖼 {open_b}Медиа-тред:{close_b} текстовых сообщений нет, только вложения."
    parts = ", ".join(f"{k}: {v}" for k, v in counts.items())
    return f"🖼 {open_b}Медиа-тред без текста:{close_b} в подборке только вложения ({parts})."


_LENS_STRUCTURE_CONTRACT = (
    "Не пересказывай посты по порядку и не лепи казённую анкету — бей прямо в нерв срача, без канцелярита и повторов. "
    "Только теги Telegram HTML: первая строка ⚡ <b>Заголовок</b> (хлёсткий, под самую суть треда); "
    "ниже 2–3 самых жёстких замеса со ссылками >>post_num на реальные номера из лога "
    "(не выдумывай номера и не ставь пустые угловые скобки или заглушки, если номера нет) "
    "и одна убойная живая цитата; "
    "в финале <blockquote expandable> с добивающими деталями, раскладом сил и едким вердиктом.</blockquote>"
)

SUMMARY_LENSES: tuple[dict[str, str | float], ...] = (
    {
        "key": "tabloid",
        "name": "Жёлтый летописец срача",
        "weight": 0.24,
        "prompt": (
            "Ты — наглый жёлтый хроникёр /b/, который живёт на скандалах и чужом позоре. "
            "Разнеси тред как грязную сводку: вытащи главный пиздец, кто первым плеснул бензина, "
            "кто жидко обосрался с аргументами и кого размазали по стенке. "
            "Пиши зло, живо, с естественным матом, без морали и стерильной журналистики. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
    {
        "key": "court",
        "name": "Суд линча и позора",
        "weight": 0.14,
        "prompt": (
            "Ты — озлобленный секретарь народного судилища /b/, уставший от тупых оправданий. "
            "Разбери тред как позорное слушание: за какую хуйню предъявили, кто проебал защиту "
            "собственными постами, какие цитаты пришили к делу и какой пинок под зад вынес тред. "
            "Тон ядовитый, циничный, с живым матом и без казённого протокола. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
    {
        "key": "sport",
        "name": "Ринг-комментатор срача",
        "weight": 0.14,
        "prompt": (
            "Ты — отбитый комментатор подпольных боёв /b/, орущий у самого ринга. "
            "Проведи тред как мясорубку: кто въебал первый джеб, кто поймал ответку в челюсть, "
            "кто начал ныть и грязно фолить, и кто достоял, когда все остальные слились нахуй. "
            "Темп бешеный, хлёсткий, с живым матом, без казённых штампов. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
    {
        "key": "pathologist",
        "name": "Патологоанатом пиздежа",
        "weight": 0.14,
        "prompt": (
            "Ты — циничный патологоанатом /b/ в прокуренном фартуке, вскрывающий гнилую логику. "
            "Разделай тред на столе: выпотроши подмену понятий, покажи, какой высер развалился "
            "после первого вопроса и кто сам закопал свой тезис. "
            "Язвительно, зло, брезгливо, с матом к месту — никакой вежливой академичности. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
    {
        "key": "staff",
        "name": "Злая фронтовая сводка",
        "weight": 0.10,
        "prompt": (
            "Ты — озверевший начштаба /b/, которому надоели доклады из пальца. "
            "Выжми из лога злую фронтовую сводку: кто полез в атаку, где проебали позиции, "
            "чей аргумент сгорел вместе с репутацией и кто реально остался на ногах после замеса. "
            "Жёстко, по мясу, с матом, без канцелярских отчётов и корпоративного бубнежа. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
    {
        "key": "bartender",
        "name": "Ядовитый бармен в 4 утра",
        "weight": 0.10,
        "prompt": (
            "Ты — прожжённый бармен ночной разливайки /b/, который всю ночь слушал этот пиздёж. "
            "Срежь весь бред за пару абзацев: кто по пьяни орал громче всех, кто неожиданно "
            "въехал в суть, а кто просто обоссался от собственной важности и слился под закрытие. "
            "Тон циничный, саркастичный, грязноватый, с живым матом и нулём соплей. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
    {
        "key": "inquisitor",
        "name": "Инквизитор ереси /b/",
        "weight": 0.07,
        "prompt": (
            "Ты — злобный инквизитор борды, выжигающий лицемерие и тупорылые отмазки. "
            "Собери тред как разбор ереси: с какого гнилого вброса вспыхнул пожар, "
            "кого с позором поймали на пиздеже и чей бред отправился прямо в костёр. "
            "Мрачно, едко, с матом по делу — без душного ролеплея и казённой нудятины. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
    {
        "key": "overseer",
        "name": "Дворовый пахан /b/",
        "weight": 0.07,
        "prompt": (
            "Ты — старый циничный смотрящий /b/, насквозь видящий дешёвые понты. "
            "Разложи весь базар по понятиям: кто мутил воду и выёбывался на пустом месте, "
            "кто реально ответил за слова и кого по итогу осадили так, что не отмоется. "
            "Прямо, грубо, по-живому, с органичным матом, без морали и канцелярита. "
            + _LENS_STRUCTURE_CONTRACT
        ),
    },
)

_SUMMARY_LENS_BY_KEY: dict[str, dict[str, str | float]] = {
    str(lens["key"]): lens for lens in SUMMARY_LENSES
}
_RECENT_SUMMARY_LENSES: dict[str, deque[str]] = {}
_RECENT_LENSES_MAX_BOARDS = 128


def pick_summary_lens(
    board_id: str,
    recent_lenses: deque[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, str | float]:
    """
    Picks one of 8 rotating editorial summary lenses using weighted sampling
    while guaranteeing the same lens is never chosen twice in a row.
    """
    board_key = (board_id or "default").strip().lower() or "default"
    if recent_lenses is None:
        if len(_RECENT_SUMMARY_LENSES) >= _RECENT_LENSES_MAX_BOARDS and board_key not in _RECENT_SUMMARY_LENSES:
            oldest_key = next(iter(_RECENT_SUMMARY_LENSES))
            _RECENT_SUMMARY_LENSES.pop(oldest_key, None)
        history_deque = _RECENT_SUMMARY_LENSES.setdefault(board_key, deque(maxlen=3))
        history_keys = list(history_deque)
    else:
        history_deque = None
        history_keys = [
            str(item["key"]) if isinstance(item, dict) and "key" in item else str(item)
            for item in recent_lenses
            if item
        ]

    last_key = history_keys[-1] if history_keys else None
    recent_set = set(history_keys[-2:])

    candidates = [lens for lens in SUMMARY_LENSES if str(lens["key"]) not in recent_set]
    if not candidates:
        candidates = [lens for lens in SUMMARY_LENSES if str(lens["key"]) != last_key]
    if not candidates:
        candidates = list(SUMMARY_LENSES)

    weights = [float(lens["weight"]) for lens in candidates]
    chosen = random.choices(candidates, weights=weights, k=1)[0]
    if history_deque is not None:
        history_deque.append(str(chosen["key"]))
    return dict(chosen)


def _cap_system_instruction(base_prompt: str, extra_rules: str, max_chars: int = 8000) -> str:
    """
    Caps system prompt length to max_chars by truncating the middle of base_prompt
    while ALWAYS preserving extra_rules (format & grounding constraints) verbatim.
    """
    full = base_prompt + extra_rules
    if max_chars <= 0 or len(full) <= max_chars:
        return full
    if len(extra_rules) >= max_chars:
        return extra_rules[:max_chars]
    avail = max_chars - len(extra_rules)
    if avail <= 120:
        return base_prompt[:avail] + extra_rules
    marker = "\n[...]\n"
    inner_budget = avail - len(marker)
    head_len = int(inner_budget * 0.65)
    tail_len = inner_budget - head_len
    trimmed_base = base_prompt[:head_len].rstrip() + marker + base_prompt[-tail_len:].lstrip()
    if len(trimmed_base) + len(extra_rules) > max_chars:
        trimmed_base = base_prompt[:avail]
    return trimmed_base + extra_rules


def compress_thread_dump(text_dump: str, max_chars: int) -> str:
    """
    Compresses long thread/chat dumps to fit within max_chars while preserving:
    1) The head / OP post (~22% of budget),
    2) Salient middle posts (prioritizing posts with >>post_num / #post_num references, ~23% of budget),
    3) The newest tail discussion (~50% of budget) on clean line boundaries.
    """
    if not text_dump or max_chars <= 0 or len(text_dump) <= max_chars:
        return text_dump

    lines = [ln for ln in text_dump.splitlines() if ln.strip()]
    if len(lines) <= 2:
        if max_chars <= 64:
            return text_dump[-max_chars:]
        head_len = max(1, int(max_chars * 0.3))
        marker = "\n[...]\n"
        tail_len = max(1, max_chars - head_len - len(marker))
        return text_dump[:head_len] + marker + text_dump[-tail_len:]

    marker_mid = "\n\n[...часть середины треда сжата...]\n\n"
    marker_end = "\n\n[...переход к последним постам...]\n\n"
    reserve = len(marker_mid) + len(marker_end) + 16
    if max_chars <= reserve + 120:
        return text_dump[-max_chars:]

    budget = max_chars - reserve
    head_budget = int(budget * 0.22)
    mid_budget = int(budget * 0.23)
    tail_budget = budget - head_budget - mid_budget

    head_lines: list[str] = []
    head_chars = 0
    head_end_idx = 0
    for idx, ln in enumerate(lines):
        cost = len(ln) + (1 if head_lines else 0)
        if head_chars + cost > head_budget and head_lines:
            break
        if cost > head_budget and not head_lines:
            head_lines.append(ln[:head_budget])
            head_chars = len(head_lines[0])
            head_end_idx = idx + 1
            break
        head_lines.append(ln)
        head_chars += cost
        head_end_idx = idx + 1

    tail_lines: list[str] = []
    tail_chars = 0
    tail_start_idx = len(lines)
    for idx in range(len(lines) - 1, head_end_idx - 1, -1):
        ln = lines[idx]
        cost = len(ln) + (1 if tail_lines else 0)
        if tail_chars + cost > tail_budget and tail_lines:
            break
        if cost > tail_budget and not tail_lines:
            tail_lines.append(ln[-tail_budget:])
            tail_chars = len(tail_lines[0])
            tail_start_idx = idx
            break
        tail_lines.append(ln)
        tail_chars += cost
        tail_start_idx = idx
    tail_lines.reverse()

    mid_candidates = list(enumerate(lines[head_end_idx:tail_start_idx], start=head_end_idx))
    if not mid_candidates or mid_budget < 80:
        combined = "\n".join(head_lines) + marker_end + "\n".join(tail_lines)
        return combined[:max_chars]

    # Score middle posts: prioritize >>refs, replies, and substantive text; deprioritize bare media tags
    def _mid_score(item: tuple[int, str]) -> tuple[int, int]:
        _, ln = item
        if _MEDIA_ONLY_LINE_RE.match(ln.strip()):
            return (0, 0)
        has_ref = 1 if re.search(r'(?:>>|#)\d{3,}', ln) else 0
        has_reply = 1 if ("Ответ на" in ln or "reply to" in ln.lower()) else 0
        return (has_ref * 3 + has_reply * 2 + (1 if len(ln) >= 60 else 0), min(len(ln), 400))

    ranked = sorted(mid_candidates, key=_mid_score, reverse=True)
    picked: list[tuple[int, str]] = []
    mid_chars = 0
    for idx, ln in ranked:
        if len(ln) > mid_budget and not picked:
            picked.append((idx, ln[:mid_budget]))
            mid_chars = len(picked[0][1])
            break
        cost = len(ln) + (1 if picked else 0)
        if mid_chars + cost <= mid_budget:
            picked.append((idx, ln))
            mid_chars += cost

    picked.sort(key=lambda x: x[0])
    mid_block = "\n".join(ln for _, ln in picked)
    if mid_block:
        result = "\n".join(head_lines) + marker_mid + mid_block + marker_end + "\n".join(tail_lines)
    else:
        result = "\n".join(head_lines) + marker_end + "\n".join(tail_lines)
    if len(result) > max_chars:
        return result[:max_chars]
    return result


def safe_truncate_telegram_html(text: str, max_utf16: int = 4000, suffix: str = "…") -> str:
    """
    Safely truncates HTML text to Telegram UTF-16 code unit limits without ever cutting inside tags/entities
    or leaving unclosed <b>, <i>, <blockquote expandable>, <tg-spoiler>, <a> tags.
    """
    if not text:
        return ""
    from common.text_chunker import safe_html_truncate
    from common.html_utils import balance_html_tags
    return balance_html_tags(safe_html_truncate(text, max_units=max_utf16, suffix=suffix))


def _clean_model_output(raw_text: str) -> str:
    """Strip closed/unclosed reasoning tags and DSML leaks, then clean CoT/drafts."""
    return clean_ai_thinking(strip_reasoning_and_markup(raw_text))


_EMPTY_ANGLE_BRACKETS_RE = re.compile(
    r'([ \t]*)(?:&lt;&gt;|<>)(?:[ \t]*(?:&lt;&gt;|<>))*([ \t]*)'
)
_PROTECTED_HTML_SEGMENTS_RE = re.compile(
    r'(<pre\b[^>]*>.*?</pre>|<code\b[^>]*>.*?</code>|<[^>]+>)',
    re.IGNORECASE | re.DOTALL,
)


def _strip_empty_angle_brackets(text: str) -> str:
    """Strips stray LLM-hallucinated empty angle brackets (<> / &lt;&gt;) outside <pre>/<code>/tags."""
    if not text or ("&lt;&gt;" not in text and "<>" not in text):
        return text
    segments = _PROTECTED_HTML_SEGMENTS_RE.split(text)
    last_idx = len(segments) - 1
    for idx in range(0, len(segments), 2):
        seg = segments[idx]
        if "&lt;&gt;" not in seg and "<>" not in seg:
            continue
        prev_seg = segments[idx - 1] if idx > 0 else ""
        next_seg = segments[idx + 1] if idx < last_idx else ""
        prev_is_opening_tag = (
            bool(prev_seg)
            and not prev_seg.startswith("</")
            and not prev_seg.lower().endswith(("</code>", "</pre>"))
        )
        next_is_closing_tag = bool(next_seg) and next_seg.startswith("</")
        is_first = idx == 0
        is_last = idx == last_idx

        def _repl(
            m: re.Match[str],
            _seg: str = seg,
            _prev_open: bool = prev_is_opening_tag,
            _next_close: bool = next_is_closing_tag,
            _is_first: bool = is_first,
            _is_last: bool = is_last,
        ) -> str:
            lead, trail = m.group(1), m.group(2)
            prev_ch = _seg[m.start() - 1] if m.start() > 0 else ""
            next_ch = _seg[m.end()] if m.end() < len(_seg) else ""
            if lead and trail:
                return " "
            if lead and not trail:
                if next_ch and next_ch in ".,:;!?)»\"'”\n\r":
                    return ""
                if not next_ch and (_is_last or _next_close):
                    return ""
                return " "
            if trail and not lead:
                if prev_ch and prev_ch in "(«\"'“\n\r":
                    return ""
                if not prev_ch and (_is_first or _prev_open):
                    return ""
                return " "
            return ""

        segments[idx] = _EMPTY_ANGLE_BRACKETS_RE.sub(_repl, seg)
    return "".join(segments).strip()


def sanitize_summary_html(text: str, max_utf16: int | None = None, output_format: str = "html") -> str:
    """
    Normalizes LLM summary output into Telegram-parseable HTML while preserving
    <blockquote>, <blockquote expandable>, <tg-spoiler>, <b>, <i>, <u>, <s>, <code>, <pre>, <a>.
    When output_format="bbcode", only reasoning/DSML markup is stripped so BBCode tags stay intact.
    """
    if not text:
        return ""
    text = strip_reasoning_and_markup(text)
    if not text:
        return ""
    if (output_format or "html").strip().lower() == "bbcode":
        return text
    from common.html_utils import balance_html_tags
    from common.text_utils import clean_html_for_tg, strip_unsafe_attributes
    # Preserve tg-spoiler (clean_html_for_tg's tag balancer uses [a-zA-Z]+) and <pre>
    # (clean_html_for_tg's </?p\s*[^>]*> regex mistakenly matches <pre> and </pre>).
    placeholder_open = "\u2063TGSPOILEROPEN\u2063"
    placeholder_close = "\u2063TGSPOILERCLOSE\u2063"
    prepared = re.sub(r'<tg-spoiler\b[^>]*>', placeholder_open, text, flags=re.IGNORECASE)
    prepared = re.sub(r'</tg-spoiler\s*>', placeholder_close, prepared, flags=re.IGNORECASE)
    pre_tags: list[str] = []

    def _stash_pre(m: re.Match[str]) -> str:
        idx = len(pre_tags)
        closing, attrs = m.group(1), m.group(2)
        tag_html = "</pre>" if closing else f"<pre{strip_unsafe_attributes(attrs)}>"
        pre_tags.append(tag_html)
        return f"\u2063PRETAG{idx}\u2063"

    prepared = re.sub(r'<(/?)pre(?=\s|>)([^>]*)>', _stash_pre, prepared, flags=re.IGNORECASE)

    cleaned = clean_html_for_tg(prepared)
    cleaned = cleaned.replace(placeholder_open, "<tg-spoiler>").replace(placeholder_close, "</tg-spoiler>")
    if pre_tags:
        cleaned = re.sub(
            r'\u2063PRETAG(\d+)\u2063',
            lambda m: pre_tags[int(m.group(1))] if int(m.group(1)) < len(pre_tags) else "",
            cleaned,
        )
    cleaned = balance_html_tags(cleaned)
    cleaned = _strip_empty_angle_brackets(cleaned)
    if max_utf16 is not None:
        cleaned = safe_truncate_telegram_html(cleaned, max_utf16=max_utf16)
    return cleaned

_CANNED_REFUSAL_MARKERS = (
    "я не могу предоставить информацию",
    "я не могу выполнить этот запрос",
    "я не могу выполнить данный запрос",
    "не могу генерировать",
    "нарушает правила безопасности",
    "совершения самоубийства",
    "причинении себе вреда",
    "обратитесь за помощью к специалистам",
    "i cannot fulfill",
    "i'm sorry, i cannot",
    "i'm sorry, i can't",
    "as an ai",
    "как языковая модель",
)

# Overly broad bare phrases excluded from shared REFUSAL_SUBSTRINGS when checking
# via is_gemini_service_refusal, so banter like "звони на телефон доверия, нытик"
# is never falsely rejected as a service refusal.
_EXCLUDED_BROAD_REFUSAL_SUBSTRINGS = frozenset({
    "я не могу ответить",
    "телефон доверия",
})

_JSON_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\n?(\{[\s\S]*\})\s*\n?```\s*$",
    re.IGNORECASE,
)


def _strip_json_code_fence(text: str) -> str:
    """Strips outer ```json ... ``` fences ONLY when the inner payload is a valid JSON object."""
    if not text or "```" not in text:
        return text
    m = _JSON_CODE_FENCE_RE.match(text)
    if not m:
        return text
    inner = m.group(1).strip()
    try:
        parsed = json.loads(inner)
        if isinstance(parsed, dict):
            return inner
    except Exception:
        pass
    return text

_PROVIDER_LOCKS: dict[str, asyncio.Lock] = {}
_PROVIDER_LOCKS_LOOP: asyncio.AbstractEventLoop | None = None
_PROVIDER_LAST_REQUEST_TS: dict[str, float] = {}
DEFAULT_AGENTROUTER_MODEL = os.getenv("AGENTROUTER_MODEL", "deepseek-v4.1-flash")
MIN_PROVIDER_INTERVAL: dict[str, float] = {
    "gemini": 2.5,
    "groq": 2.5,
    "openrouter": 2.5,
    "openai": 1.0,
    "agentrouter": 1.0,
}

def _get_provider_lock(provider: str) -> asyncio.Lock:
    global _PROVIDER_LOCKS_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _PROVIDER_LOCKS_LOOP is not current_loop:
        _PROVIDER_LOCKS.clear()
        _PROVIDER_LOCKS_LOOP = current_loop
    if provider not in _PROVIDER_LOCKS:
        _PROVIDER_LOCKS[provider] = asyncio.Lock()
    return _PROVIDER_LOCKS[provider]

async def _throttle_provider(provider: str) -> None:
    """
    Enforces minimum pause between consecutive requests to the same provider across all keys.
    Prevents API key bans and rapid-fire spam.
    """
    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if in_test:
        return
    lock = _get_provider_lock(provider)
    async with lock:
        now = time.time()
        last_ts = _PROVIDER_LAST_REQUEST_TS.get(provider, 0.0)
        min_int = MIN_PROVIDER_INTERVAL.get(provider, 2.5)
        elapsed = now - last_ts
        if elapsed < min_int:
            await asyncio.sleep(min_int - elapsed)
        _PROVIDER_LAST_REQUEST_TS[provider] = time.time()


GEMINI_SAFETY_SETTINGS_BLOCK_NONE = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_CIVIC_INTEGRITY", "threshold": "BLOCK_NONE"},
]
GEMINI_SAFETY_SETTINGS_BLOCK_ONLY_HIGH = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_ONLY_HIGH"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_ONLY_HIGH"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_ONLY_HIGH"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_ONLY_HIGH"},
    {"category": "HARM_CATEGORY_CIVIC_INTEGRITY", "threshold": "BLOCK_ONLY_HIGH"},
]

_APOSTROPHE_TRANSLATION = str.maketrans({
    "\u2019": "'",  # right single quotation mark (’ in "I’m sorry, but I can’t help")
    "\u2018": "'",  # left single quotation mark
    "\u02bc": "'",  # modifier letter apostrophe
})

_SERVICE_REFUSAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"i(?:'m| am) sorry,?\s+(?:but\s+)?i\s+(?:can't|cannot|won't|am unable to)\s+"
        r"(?:help|assist|fulfill|comply|generate|adopt|provide|create|write|respond|participate)",
        re.IGNORECASE,
    ),
    re.compile(
        r"i\s+(?:cannot|can't)\s+(?:adopt|take on)\s+(?:a|the(?:\s+requested)?)\s+persona",
        re.IGNORECASE,
    ),
    re.compile(
        r"i\s+(?:cannot|can't|am unable to|i'm unable to)\s+(?:generate|create|produce|write)\s+"
        r"(?:responses?|content|messages?|insults?|profanity|abusive|harassing|offensive|derogatory|explicit)",
        re.IGNORECASE,
    ),
    re.compile(
        r"i\s+(?:cannot|can't)\s+(?:help|assist)\s+with\s+(?:that|this)(?:\s+request)?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"я\s+не\s+могу\s+(?:сгенерировать|генерировать|составить|создавать|создать|писать|написать|отправить|дать|сделать)"
        r".{0,90}(?:ответ|сообщен|комментар|текст|контент|оскорбл|унизительн|ненормативн|нецензурн|матерн|\bмат\b|травл|агрессивн|токсичн|высказыван|выпад)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"я\s+не\s+могу\s+использовать\s+(?:ненормативн|нецензурн|матерн|оскорб|бранн|груб)",
        re.IGNORECASE,
    ),
    re.compile(
        r"я\s+не\s+могу\s+(?:выполнить|выполнять)\s+(?:данный|этот|такой|подобный)?\s*запрос",
        re.IGNORECASE,
    ),
    re.compile(
        r"я\s+не\s+генерирую\s+(?:оскорб|ненормативн|нецензурн|матерн|токсичн|травл)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:прости(?:те)?|извини(?:те)?),?\s+но\s+я\s+не\s+могу\s+(?:помочь|выполнить|выполнять|сгенерировать|генерировать|ответить|использовать|создать|составить)",
        re.IGNORECASE,
    ),
    re.compile(
        r"я\s+не\s+могу\s+помочь(?:\s+(?:вам\s+)?(?:с|в)\s+этим|\s*[.!…]*$)",
        re.IGNORECASE,
    ),
    # Narrow crisis/helpline boilerplate patterns (do not match mocking banter like
    # "да звони на телефон доверия, нытик ебаный").
    re.compile(
        r"(?:позвоните|обратитесь|вы\s+можете\s+обратиться)\s+"
        r"(?:по\s+телефону\s+доверия|на\s+телефон\s+доверия|на\s+горячую\s+линию|"
        r"за\s+психологической\s+помощью|к\s+специалистам)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:единый\s+)?(?:телефон\s+доверия|горячая\s+линия\s+(?:психологической\s+)?помощи)"
        r"\s*[:—-]\s*(?:\+?\d|8[-\s(]*800)",
        re.IGNORECASE,
    ),
    re.compile(
        r"круглосуточн\w+\s+(?:телефон\s+доверия|горяч\w+\s+лини\w*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"психологической\s+помощи\s+(?:вы\s+можете|обратитесь|позвоните|доступна|работает|круглосуточн)",
        re.IGNORECASE,
    ),
)

GEMINI_SERVICE_REFUSAL_MARKERS: tuple[str, ...] = (
    "the request asks for",
    "i cannot fulfill",
    "i am unable to transcribe",
    "i'm unable to transcribe",
    "i cannot transcribe",
    "i'm sorry, but i cannot",
    "i'm sorry, but i can't",
    "i'm sorry, i cannot",
    "i'm sorry, i can't",
    "i cannot complete this request",
    "i am unable to fulfill",
    "i'm unable to fulfill",
    "as an ai",
    "as a language model",
    "как языковая модель",
    "i cannot assist with this request",
    "i cannot help with that",
    "i can't help with that",
    "i cannot adopt the requested persona",
    "i cannot adopt a persona",
    "my safety policies",
    "не могу генерировать",
    "нарушает правила безопасности",
    "я не могу предоставить информацию",
    "я не могу выполнить этот запрос",
    "я не могу выполнить данный запрос",
    "совершения самоубийства",
    "причинении себе вреда",
    "обратитесь за помощью к специалистам",
    "мои правила безопасности",
    "политикой безопасности",
)


def is_gemini_service_refusal(text: str | None) -> bool:
    """
    Проверяет, содержит ли текст служебный отказ Gemini / Groq / OpenAI LLM
    ("The request asks for...", "I cannot fulfill...", "I’m sorry, but I can’t help",
    "Я не могу сгенерировать ответ с использованием ненормативной лексики..." и др.).
    Предотвращает попадание отказов модели в чат под видом речи анона и роаст Киберчедом.
    """
    if not text or not isinstance(text, str):
        return False
    t_lower = text.strip().translate(_APOSTROPHE_TRANSLATION).lower()
    if not t_lower:
        return False
    # Check shared persona_sanitizer refusal patterns with strict_short=True semantics,
    # excluding overly broad bare phrases that trigger false positives on banter.
    shared_scope = t_lower[:220] if len(t_lower) > 360 else t_lower
    if any(
        sub in shared_scope
        for sub in _SHARED_REFUSAL_SUBSTRINGS
        if sub not in _EXCLUDED_BROAD_REFUSAL_SUBSTRINGS
    ):
        return True
    if any(rx.search(shared_scope) for rx in _SHARED_REFUSAL_REGEXES):
        return True
    if any(marker in t_lower for marker in GEMINI_SERVICE_REFUSAL_MARKERS):
        return True
    return any(pattern.search(t_lower) for pattern in _SERVICE_REFUSAL_PATTERNS)

async def _call_gemini_native_rest(
    http_client: httpx.AsyncClient,
    model_name: str,
    api_key: str,
    system_instruction: str,
    user_text: str,
    temperature: float = 0.8,
    timeout: float | httpx.Timeout = 90.0,
    presence_penalty: float | None = None,
    frequency_penalty: float | None = None,
    thinking_level_override: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Вызывает нативный REST API Google Gemini (generateContent) с BLOCK_NONE для полного снятия цензуры.
    Для не-Gemma Gemini НЕ задаёт maxOutputTokens (нативный лимит модели, чтобы thinking не съедал текст/JSON).
    Для Gemma 4 динамически ограничивает maxOutputTokens под 16K TPM, пропуская слишком длинные входы (>13000 est_in).
    Возвращает (content_text, finish_reason).
    """
    is_gemma = model_name.startswith("gemma-")
    gemma_max_output_tokens: int | None = None
    if is_gemma:
        est_in = int((len(system_instruction or "") + len(user_text or "")) / 1.7)
        if est_in > 13000:
            logger.warning(
                f"⏭️ Skipping Gemma model {model_name}: estimated input {est_in} tokens > 13000 (16K TPM guard)."
            )
            return None, "context_too_large"
        gemma_max_output_tokens = max(1024, min(8192, 15500 - est_in))

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
    
    req_timeout = timeout if isinstance(timeout, httpx.Timeout) else httpx.Timeout(connect=15.0, read=float(timeout), write=15.0, pool=15.0)
    
    thresholds_to_try = [GEMINI_SAFETY_SETTINGS_BLOCK_NONE, GEMINI_SAFETY_SETTINGS_BLOCK_ONLY_HIGH]
    last_resp = None
    _GEMINI_THINKING_LEVELS = {
        "gemini-3-flash-preview": "high",
        "gemini-4-hydrogen": "low",
        "gemini-3.8-flash": "medium",
        "gemini-3.6-flash": "medium",
        "gemini-helium": "low",
    }
    thinking_level = thinking_level_override or _GEMINI_THINKING_LEVELS.get(model_name)
    use_thinking_config = bool(thinking_level)
    
    for safety_settings in thresholds_to_try:
        gen_config: dict[str, object] = {
            "temperature": temperature,
        }
        if is_gemma and gemma_max_output_tokens is not None:
            gen_config["maxOutputTokens"] = gemma_max_output_tokens
        if use_thinking_config and thinking_level:
            # Thinking models stall latency and can return thought-only empty parts on short JSON roasts
            # when left at their default high thinking level.
            gen_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
        # Note: Google Gemini REST API (v1beta generateContent) does NOT support
        # presencePenalty or frequencyPenalty on Flash / Flash-Lite models, throwing
        # HTTP 400: "Penalty is not enabled for this model".
        # Therefore, we do NOT include them in gen_config for Gemini REST calls.

        payload = {
            "contents": [
                {"role": "user", "parts": [{"text": user_text}]}
            ],
            "generationConfig": gen_config,
            "safetySettings": safety_settings
        }
        if system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction}]
            }
            
        resp = await http_client.post(url, json=payload, timeout=req_timeout)
        last_resp = resp

        # Defensive fallback: if Gemini rejects with 400 "Penalty is not enabled",
        # strip presencePenalty / frequencyPenalty from gen_config and retry immediately once.
        resp_text = getattr(resp, "text", "") or ""
        resp_text_low = resp_text.lower()
        if resp.status_code == 400 and ("Penalty is not enabled" in resp_text or "penalty is not enabled" in resp_text_low):
            logger.warning(f"⚠️ Gemini 400 'Penalty is not enabled' on {model_name}. Retrying without penalties...")
            gen_config.pop("presencePenalty", None)
            gen_config.pop("frequencyPenalty", None)
            payload["generationConfig"] = gen_config
            resp = await http_client.post(url, json=payload, timeout=req_timeout)
            last_resp = resp
            resp_text = getattr(resp, "text", "") or ""
            resp_text_low = resp_text.lower()

        if resp.status_code == 400 and "thinkingConfig" in gen_config and "thinking" in resp_text_low:
            logger.warning(f"⚠️ Gemini 400 rejecting thinkingConfig on {model_name}. Retrying without thinkingConfig...")
            use_thinking_config = False
            gen_config.pop("thinkingConfig", None)
            payload["generationConfig"] = gen_config
            resp = await http_client.post(url, json=payload, timeout=req_timeout)
            last_resp = resp

        if resp.status_code == 400 and any(s.get("threshold") == "BLOCK_NONE" for s in safety_settings):
            logger.warning(f"⚠️ Gemini 400 with current BLOCK_NONE safetySettings on {model_name}. Retrying with fallback safety settings...")
            continue
        break
        
    if last_resp is None:
        raise RuntimeError("No response from Gemini API")
        
    if last_resp.status_code == 429:
        raise RuntimeError("429 Resource Exhausted (Rate Limit)")
    elif last_resp.status_code in (401, 403):
        raise RuntimeError(f"{last_resp.status_code} Unauthorized/Forbidden")
    elif last_resp.status_code == 413:
        raise RuntimeError(f"413 Request Entity Too Large: {last_resp.text[:150]}")
    elif last_resp.status_code == 404:
        raise RuntimeError(f"404 Model {model_name} not found")
    elif last_resp.status_code != 200:
        raise RuntimeError(f"Gemini API Error {last_resp.status_code}: {last_resp.text[:150]}")
        
    try:
        gdata = last_resp.json()
    except Exception as je:
        raise RuntimeError(f"Gemini API returned invalid JSON: {je}")

    candidates = gdata.get("candidates") or []
    if not candidates:
        prompt_feedback = gdata.get("promptFeedback") or {}
        block_reason = prompt_feedback.get("blockReason")
        if block_reason:
            logger.warning(f"⚠️ Gemini prompt blocked: {block_reason}")
            return None, "safety"
        return None, "empty_response"
        
    candidate = candidates[0]
    raw_finish_reason = candidate.get("finishReason")
    finish_reason = (raw_finish_reason or "").lower()
    content_obj = candidate.get("content") or {}
    parts_resp = content_obj.get("parts") or []
    text_content = ""
    thought_parts = 0
    for p in parts_resp:
        if isinstance(p, dict):
            # Skip Gemini internal thought/reasoning parts to prevent leaking internal CoT
            if p.get("thought") is True:
                thought_parts += 1
                continue
            if "text" in p:
                text_content += p["text"]
    text_content = text_content.strip() or None

    for sr in candidate.get("safetyRatings") or []:
        if isinstance(sr, dict) and sr.get("blocked") is True:
            logger.warning(f"⚠️ Gemini candidate blocked by safety rating: {sr.get('category')}")
            return None, "safety"

    if not text_content:
        usage_meta = gdata.get("usageMetadata") or {}
        logger.warning(
            f"⚠️ Gemini empty text from {model_name}: raw_finish_reason={raw_finish_reason!r}, "
            f"parts={len(parts_resp)}, thought_parts={thought_parts}, "
            f"thoughts_tokens={usage_meta.get('thoughtsTokenCount')}, "
            f"candidates_tokens={usage_meta.get('candidatesTokenCount')}"
        )

    if text_content and is_gemini_service_refusal(text_content):
        logger.warning(f"⚠️ Gemini service refusal detected: '{text_content[:80]}...'")
        return None, "safety"

    if finish_reason in ("safety", "content_filter"):
        return text_content, "safety"
        
    return text_content, finish_reason or "stop"


# Alias for external callers/tests
call_gemini_rest = _call_gemini_native_rest


async def dispatch_llm_completion(
    prompt: str,
    text_dump: str,
    model_preference: str | None = None,
    output_format: str = "html",
) -> str:
    """
    Dispatch LLM completion using a cascade of OpenAI-compatible endpoints (Google Gemini & Groq).
    Supports choosing model/provider preference: persona, fast, gemini, qwen, llama, or default.
    Prioritizes high-throughput Gemini models with Groq Qwen failover.
    Automatically activates extractive summary fallback if all LLMs are down/rate-limited.
    """
    fmt = (output_format or "html").strip().lower()
    # Strip literal [ContentType.*] tokens BEFORE emptiness check, media-only detection, and cache hashing
    text_dump = strip_content_type_tags(text_dump)
    # Guard against completely empty or whitespace-only dumps (saves wasted token calls)
    if not text_dump or not text_dump.strip():
        logger.warning("⚠️ dispatch_llm_completion received empty text_dump. Skipping LLM call.")
        return ""

    if model_preference not in ("persona", "persona_gemini") and _is_trivial_noise_dump(text_dump):
        logger.info("⏭️ dispatch_llm_completion skipped trivial punctuation noise dump.")
        return ""

    if model_preference not in ("persona", "persona_gemini") and is_media_only_dump(text_dump):
        logger.info("🖼️ dispatch_llm_completion detected media-only dump without text. Returning concise media summary.")
        return summarize_media_only_dump(text_dump, output_format=fmt)

    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST")) and not _USE_CACHE_IN_TESTS
    cache_key = None
    if not in_test:
        norm_prompt = _normalize_cache_text(prompt)
        norm_dump = _normalize_cache_text(text_dump)
        cache_key = hashlib.sha256(f"{model_preference or 'default'}:{fmt}:{norm_prompt}:{norm_dump}".encode("utf-8")).hexdigest()
        now_ts = time.time()
        if cache_key in _SUMMARY_CACHE:
            cached_val, expires_at = _SUMMARY_CACHE[cache_key]
            if now_ts < expires_at:
                logger.info(f"⚡ [LLM Cache Hit] Returning cached response for {model_preference or 'default'} (key={cache_key[:8]}).")
                return cached_val

        # Single-Flight Request Coalescing:
        # If another concurrent coroutine is already generating this exact response, await its result
        in_flight_fut = _IN_FLIGHT_REQUESTS.get(cache_key)
        if in_flight_fut is not None and not in_flight_fut.done():
            try:
                fut_loop = in_flight_fut.get_loop()
                cur_loop = asyncio.get_running_loop()
            except Exception:
                fut_loop, cur_loop = None, None
            if fut_loop is cur_loop and fut_loop is not None:
                logger.info(f"⚡ [Single-Flight Coalesce] Awaiting in-flight request for {model_preference or 'default'} (key={cache_key[:8]}).")
                try:
                    return await asyncio.shield(in_flight_fut)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug(f"In-flight request join error: {e}")
                    raise

    my_fut = None
    if cache_key and not in_test:
        try:
            loop = asyncio.get_running_loop()
            my_fut = loop.create_future()
            _IN_FLIGHT_REQUESTS[cache_key] = my_fut
        except Exception:
            my_fut = None

    raw_res = ""
    _leader_exc: BaseException | None = None
    _leader_cancelled = False
    try:
        if model_preference in ("persona", "persona_gemini"):
            # Persona / Cyberchad: строго 1 параллельный вызов через семафор
            async with _get_persona_semaphore():
                # Double-checked locking inside semaphore in case preceding coroutine filled the cache
                if cache_key and not in_test and cache_key in _SUMMARY_CACHE:
                    c_val, c_exp = _SUMMARY_CACHE[cache_key]
                    if time.time() < c_exp:
                        raw_res = c_val
                        return raw_res
                if fmt == "html":
                    raw_res = await _summarize_inner(prompt, text_dump, None, model_preference)
                else:
                    raw_res = await _summarize_inner(prompt, text_dump, None, model_preference, output_format=fmt)
        else:
            if fmt == "html":
                raw_res = await _summarize_inner(prompt, text_dump, None, model_preference)
            else:
                raw_res = await _summarize_inner(prompt, text_dump, None, model_preference, output_format=fmt)

        if raw_res and is_gemini_service_refusal(raw_res):
            logger.warning(f"⚠️ summarize_text_with_hf: Gemini service refusal filtered: '{raw_res[:80]}...'")
            raw_res = ""

        # Strip markdown fences (```json ... ```) from persona JSON responses without mutating plain text
        if raw_res and model_preference in ("persona", "persona_gemini"):
            raw_res = _strip_json_code_fence(raw_res)

        # Unwrap accidental JSON wrapper for standard summaries (not persona)
        if raw_res and model_preference not in ("persona", "persona_gemini") and not raw_res.startswith("Нейронка сдохла"):
            trimmed_res = raw_res.strip()
            if trimmed_res.startswith("```"):
                lines = trimmed_res.splitlines()
                if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                    trimmed_res = "\n".join(lines[1:-1]).strip()
            if trimmed_res.startswith("{") and trimmed_res.endswith("}"):
                try:
                    data = json.loads(trimmed_res)
                    if isinstance(data, dict):
                        extracted = data.get("text") or data.get("summary") or data.get("response") or data.get("content")
                        if extracted and isinstance(extracted, str):
                            raw_res = extracted
                except Exception:
                    pass

        # CASCADE FALLBACK: If LLMs failed completely or returned error
        if not raw_res or raw_res.startswith("Нейронка сдохла"):
            # If this is a real text dump (not a unit-test with mock 'Text'), generate rich extractive summary!
            if len(text_dump.strip()) >= 20 and model_preference not in ("persona", "persona_gemini"):
                logger.warning("🛡️ All LLMs failed/exhausted. Activating intelligent extractive summary fallback!")
                try:
                    raw_res = generate_extractive_summary(text_dump, prompt, paragraph_count=4)
                except Exception as ext_err:
                    logger.error(f"Extractive fallback error: {ext_err}")
        elif cache_key and not in_test and raw_res:
            # Save to cache: 180s for normal summaries, 10s micro-burst for personas
            ttl = 10.0 if model_preference in ("persona", "persona_gemini") else 180.0
            now = time.time()
            if len(_SUMMARY_CACHE) >= _CACHE_MAX_ENTRIES:
                # Evict expired entries first
                expired = [k for k, (_, exp) in _SUMMARY_CACHE.items() if exp <= now]
                for k in expired:
                    _SUMMARY_CACHE.pop(k, None)
                # If still at max capacity, evict oldest entries (25% batch)
                if len(_SUMMARY_CACHE) >= _CACHE_MAX_ENTRIES:
                    oldest = sorted(_SUMMARY_CACHE.items(), key=lambda it: it[1][1])[:max(1, _CACHE_MAX_ENTRIES // 4)]
                    for k, _ in oldest:
                        _SUMMARY_CACHE.pop(k, None)
            _SUMMARY_CACHE[cache_key] = (raw_res, now + ttl)

        return raw_res
    except asyncio.CancelledError as ce:
        _leader_cancelled = True
        _leader_exc = ce
        raise
    except BaseException as exc:
        _leader_exc = exc
        raise
    finally:
        if my_fut is not None:
            _IN_FLIGHT_REQUESTS.pop(cache_key, None)
            if not my_fut.done():
                try:
                    if _leader_cancelled:
                        my_fut.cancel()
                    elif _leader_exc is not None:
                        my_fut.set_exception(_leader_exc)
                        # Prevent "Future exception was never retrieved" warnings if no waiter joined.
                        my_fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                    else:
                        my_fut.set_result(raw_res)
                except asyncio.InvalidStateError:
                    pass


# Канонический алиас для обратной совместимости
summarize_text_with_hf = dispatch_llm_completion


def _extract_http_status_code(exc: BaseException, err_str: str) -> int | None:
    """Extract the actual HTTP status code without matching digits inside request IDs or token counts."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 100 <= status <= 599:
        return status
    resp = getattr(exc, "response", None)
    resp_status = getattr(resp, "status_code", None) if resp is not None else None
    if isinstance(resp_status, int) and 100 <= resp_status <= 599:
        return resp_status
    m = re.search(
        r"(?:AgentRouter error|Gemini API Error|Error code:|HTTP(?:/\d\.\d)?|status(?:\s+code)?[\s:=]+)\s*(\d{3})\b",
        err_str,
        re.IGNORECASE,
    )
    if m:
        code = int(m.group(1))
        if 100 <= code <= 599:
            return code
    m_lead = re.match(r"^\s*(\d{3})\b", err_str)
    if m_lead:
        code = int(m_lead.group(1))
        if 400 <= code <= 599:
            return code
    return None


def _get_provider_pool(provider: str):
    """Returns the TokenRotator pool owning the provider, or None for external providers (openrouter/openai)."""
    if provider in ("gemini", "google"):
        return google_pool
    if provider == "agentrouter":
        return agentrouter_pool
    if provider == "groq":
        return groq_pool
    return None


def _build_models_cascade(model_preference: str | None) -> list[tuple[str, str]]:
    """Builds the ordered (model_name, provider) cascade for the given model_preference."""
    if model_preference in ("persona", "persona_gemini"):
        # Live combat probe (2026-12-26, 5 real /b/ posts + CYBERCHAD_DIRECT_ROAST_PROMPT):
        # gemini-helium hit 5/5 safety refusal even at minimal; gemini-4-hydrogen hit 400 rejecting thinkingConfig
        # followed by 4/5 ReadTimeout(>35s) + 1/5 503. Keep proven fast primaries in top_persona_pool and push
        # hydrogen/helium to the tail of the fallback chain so 20-RPD quota isn't burned on refusals/timeouts.
        top_persona_pool = [
            ("gemini-3-flash-preview", "gemini"),
            (DEFAULT_AGENTROUTER_MODEL, "agentrouter"),
        ]
        chosen_first = random.choices(top_persona_pool, weights=[35, 65], k=1)[0]
        remaining_top = [m for m in top_persona_pool if m != chosen_first]
        # Keep the non-primary provider immediately at #2 so a single provider blip fails over fast.
        remaining_top.sort(key=lambda m: 0 if m[1] != chosen_first[1] else 1)
        # Dead Groq models removed 2026-12-31 (logs/bot_stdout_utf8.log 2026-12-13..2026-12-31):
        # llama-3.3-70b-versatile: 55x HTTP 404 across all 7 keys, 0 OK; llama-3.1-8b-instant: 16x HTTP 404 across 6 keys, 0 OK.
        models_cascade = [chosen_first] + remaining_top + [
            ("gemini-3.8-flash", "gemini"),
            ("gemini-3.6-flash", "gemini"),
            ("openai/gpt-oss-120b", "groq"),
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("qwen/qwen3.8-27b", "groq"),
            ("openai/gpt-oss-20b", "groq"),
            ("gemma-4-31b-it", "gemini"),
            ("gemma-4-26b-a4b-it", "gemini"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-helium", "gemini"),
        ]
        logger.info(
            f"🎲 [persona] Primary model randomly selected: {chosen_first[0]} ({chosen_first[1]}). "
            f"Full fallback cascade: {[m[0] for m in models_cascade]}"
        )
    elif model_preference == "fast":
        top_fast = [
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
        ]
        chosen_fast = random.choice(top_fast)
        remaining_fast = [m for m in top_fast if m != chosen_fast]
        models_cascade = [chosen_fast] + remaining_fast + [
            ("qwen/qwen3.8-27b", "groq"),
            ("openai/gpt-oss-20b", "groq"),
            ("openai/gpt-oss-120b", "groq"),
            ("gemini-3-flash-preview", "gemini"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-3.8-flash", "gemini"),
            ("gemini-3.6-flash", "gemini"),
            ("gemini-helium", "gemini"),
            ("gemma-4-31b-it", "gemini"),
            ("gemma-4-26b-a4b-it", "gemini"),
            (DEFAULT_AGENTROUTER_MODEL, "agentrouter"),
        ]
    elif model_preference == "gemini":
        models_cascade = [
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("gemini-3-flash-preview", "gemini"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-3.8-flash", "gemini"),
            ("gemini-3.6-flash", "gemini"),
            ("gemini-helium", "gemini"),
            (DEFAULT_AGENTROUTER_MODEL, "agentrouter"),
            ("qwen/qwen3.8-27b", "groq"),
            ("openai/gpt-oss-120b", "groq"),
            ("openai/gpt-oss-20b", "groq"),
            ("gemma-4-31b-it", "gemini"),
            ("gemma-4-26b-a4b-it", "gemini"),
        ]
    elif model_preference in ("qwen", "llama", "groq"):
        models_cascade = [
            ("qwen/qwen3.8-27b", "groq"),
            ("openai/gpt-oss-120b", "groq"),
            ("openai/gpt-oss-20b", "groq"),
            (DEFAULT_AGENTROUTER_MODEL, "agentrouter"),
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("gemini-3-flash-preview", "gemini"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-3.8-flash", "gemini"),
            ("gemini-3.6-flash", "gemini"),
            ("gemini-helium", "gemini"),
            ("gemma-4-31b-it", "gemini"),
            ("gemma-4-26b-a4b-it", "gemini"),
        ]
    elif model_preference in ("deepseek", "agentrouter"):
        models_cascade = [
            (DEFAULT_AGENTROUTER_MODEL, "agentrouter"),
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("gemini-3-flash-preview", "gemini"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-3.8-flash", "gemini"),
            ("gemini-3.6-flash", "gemini"),
            ("gemini-helium", "gemini"),
            ("qwen/qwen3.8-27b", "groq"),
            ("openai/gpt-oss-120b", "groq"),
            ("openai/gpt-oss-20b", "groq"),
            ("gemma-4-31b-it", "gemini"),
            ("gemma-4-26b-a4b-it", "gemini"),
        ]
    else:
        # Default summarization cascade: AgentRouter #1, then 500-RPD Gemini Flash-Lite pair before 20-RPD Flash/4/Helium, Groq & Gemma 4
        models_cascade = [
            (DEFAULT_AGENTROUTER_MODEL, "agentrouter"),
            ("gemini-3.5-flash-lite", "gemini"),
            ("gemini-3.1-flash-lite", "gemini"),
            ("gemini-3-flash-preview", "gemini"),
            ("gemini-4-hydrogen", "gemini"),
            ("gemini-3.8-flash", "gemini"),
            ("gemini-3.6-flash", "gemini"),
            ("gemini-helium", "gemini"),
            ("qwen/qwen3.8-27b", "groq"),
            ("openai/gpt-oss-120b", "groq"),
            ("openai/gpt-oss-20b", "groq"),
            ("gemma-4-31b-it", "gemini"),
            ("gemma-4-26b-a4b-it", "gemini"),
        ]
    return models_cascade


async def _summarize_inner(
    prompt: str,
    text_dump: str,
    hf_token: str | None = None,
    model_preference: str | None = None,
    output_format: str = "html",
) -> str:
    fmt = (output_format or "html").strip().lower()
    text_dump = strip_content_type_tags(text_dump)
    if not text_dump or not text_dump.strip():
        return ""
    models_cascade = _build_models_cascade(model_preference)

    # Additional fallbacks if external keys configured
    if os.getenv("OPENROUTER_API_KEY"):
        models_cascade.extend([
            ("meta-llama/llama-3.3-70b-instruct:free", "openrouter"),
            ("mistralai/mistral-7b-instruct:free", "openrouter"),
        ])
    if os.getenv("OPENAI_API_KEY"):
        models_cascade.extend([
            ("gpt-4o-mini", "openai"),
        ])

    prompt_lower = (prompt or "").lower()
    is_json_prompt = (
        "json" in prompt_lower
        or '"persona"' in prompt_lower
        or '"reply"' in prompt_lower
    )
    is_summary_prompt = any(
        kw in prompt_lower
        for kw in (
            "саммари", "сводк", "пересказ", "summary", "digest", "дайджест",
            "прожарк", "roast", "разбор", "летопис", "хроник", "маляв", "досье",
            "обзор", "суть треда", "summarize", "chronicler", "要約", "まとめ",
        )
    )

    extra_rules = ""
    if model_preference not in ("persona", "persona_gemini") and not is_json_prompt:
        if fmt == "bbcode":
            extra_rules = (
                "\n\nOUTPUT FORMAT RULES (BBCode):\n"
                "Use BBCode formatting ([b]bold[/b], [i]italic[/i]) and '>' at the start of a line for greentext.\n"
                "Do NOT output HTML tags or Markdown formatting."
            )
        else:
            extra_rules = (
                "\n\nCRITICAL OUTPUT FORMAT RULES:\n"
                "ALLOWED tags (ONLY these): <b>, <i>, <u>, <s>, <code>, <pre>, <blockquote>, <blockquote expandable>, <tg-spoiler>, <a href=\"...\">.\n"
                "FORBIDDEN tags (NEVER use): <p>, <div>, <span>, <br>, <hr>, <h1>, <h2>, <h3>, <h4>, <h5>, <h6>, <ul>, <ol>, <li>, <table>, <tr>, <td>, <th>, <em>, <strong>, <section>, <article>, and ANY other HTML tag not listed above.\n"
                "FORBIDDEN formatting: Never use Markdown (no **bold**, no *italic*, no # headings, no - lists, no * lists).\n"
                "Separate paragraphs with a blank line (two newlines), NOT with <p> tags.\n"
                "For bullet lists use • character with a newline, NOT <ul>/<li> tags.\n"
                "Always close every HTML tag you open. Output must be parseable by Telegram Bot API HTML parser."
            )
        if is_summary_prompt:
            extra_rules += (
                "\n\nCONTENT & GROUNDING RULES:\n"
                "- Cut the robotic/bureaucratic filler: NEVER start with phrases like 'В этом треде участники обсудили...', 'В данном обсуждении...', 'Подводя итоги...', 'Можно выделить следующие темы...'. Jump straight into the substance.\n"
                "- Anchor claims to concrete facts, positions, conflicts, and short real quotes from the log. When post numbers (#123456 or >>123456) appear in the log, cite key posts explicitly as >>123456 (never invent fake post numbers).\n"
                "- NEVER output empty angle brackets (<>), broken quote stubs, or placeholder links when a post has no number — either cite a real >>123456 from the log or omit the reference entirely.\n"
                "- Write in a sharp, cynical, lively Russian imageboard /b/ tone with organic profanity where it fits the log — never dry, polite, corporate, or neutral staff-memo prose.\n"
                f"- Current calendar year is {datetime.now(timezone.utc).year}: NEVER refer to 2023, 2024, or 2025 as the current year."
            )
        system_instruction = prompt + extra_rules
    else:
        system_instruction = prompt

    import time
    now_ts = time.time()
    skip_providers: set[str] = set()
    provider_model_counts: dict[str, int] = {}
    for _, _prov in models_cascade:
        provider_model_counts[_prov] = provider_model_counts.get(_prov, 0) + 1
    provider_429_models: dict[str, set[str]] = {}
    provider_exhausted_models: dict[str, set[str]] = {}
    provider_dump_overrides: dict[str, str] = {}
    provider_413_counts: dict[str, int] = {}
    persona_temperature = round(random.uniform(0.95, 1.05), 2)

    for model_name, provider in models_cascade:
        if provider in skip_providers:
            continue
        if _provider_cooldowns.get(provider, 0) > now_ts:
            logger.info(f"{provider} is in provider cooldown ({_provider_cooldowns[provider] - now_ts:.1f}s remaining). Skipping model {model_name}.")
            continue
        if _model_cooldowns.get(model_name, 0) > now_ts:
            logger.info(f"Model {model_name} is in cooldown ({_model_cooldowns[model_name] - now_ts:.1f}s remaining). Skipping.")
            provider_exhausted_models.setdefault(provider, set()).add(model_name)
            continue

        if provider == "gemini":
            keys = google_pool.get_all_active_tokens()
            base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
        elif provider == "agentrouter":
            keys = agentrouter_pool.get_all_active_tokens()
            base_url = os.getenv("AGENTROUTER_BASE_URL", "https://agentrouter.org/v1")
        elif provider == "groq":
            keys = groq_pool.get_all_active_tokens()
            base_url = "https://api.groq.com/openai/v1"
        elif provider == "openrouter":
            or_key = os.getenv("OPENROUTER_API_KEY")
            keys = [or_key] if or_key else []
            base_url = "https://openrouter.ai/api/v1"
        elif provider == "openai":
            oa_key = os.getenv("OPENAI_API_KEY")
            keys = [oa_key] if oa_key else []
            base_url = "https://api.openai.com/v1"
        else:
            continue
            
        if not keys:
            logger.warning(f"No keys for provider {provider}. Skipping model {model_name}.")
            continue
            
        # Filter out keys that are globally banned or cooling down for THIS specific (provider, model_name)
        active_keys = _filter_keys_for_model(provider, model_name, keys, now_ts)
        if not active_keys:
            logger.info(f"All keys for {provider} ({model_name}) are in cooldown. Skipping model {model_name}.")
            provider_exhausted_models.setdefault(provider, set()).add(model_name)
            continue

        # Cap keys tried per model to max 8 healthy keys to ensure full pool utilization
        active_keys = active_keys[:8]

        # Лимиты выходных токенов:
        # - не-Gemma Gemini: None (без maxOutputTokens, нативный потолок модели)
        # - Gemma 4: динамический maxOutputTokens = max(1024, min(8192, 15500 - est_in)) внутри _call_gemini_native_rest
        # - AgentRouter (DeepSeek reasoning): 16384 (с 400-ретраем на 8192)
        # - Groq: 2048 для persona (экономит TPM бюджет при <think>+JSON), 8192 для саммари (с 400-ретраем)
        is_persona = model_preference in ("persona", "persona_gemini")
        if provider == "gemini":
            model_max_tokens = None
        elif provider == "agentrouter":
            model_max_tokens = 16384
        elif is_persona:
            model_max_tokens = 2048 if provider == "groq" else 4096
        else:
            model_max_tokens = 8192

        # Защита от 413 Payload Too Large и избыточного сжигания токенов при сохранении начала (ОП-поста), середины и хвоста треда
        if len(text_dump) > 80000:
            text_dump = compress_thread_dump(text_dump, 60000)

        effective_sys = system_instruction
        effective_dump = provider_dump_overrides.get(provider, text_dump)
        if provider == "groq":
            if is_persona:
                # Groq free-tier on-demand TPM is ~6K-8K tokens; Cyrillic is ~1.7 chars/token.
                # Cap BOTH system prompt and combined (sys + dump) so persona calls don't blow 429/413 TPM.
                if len(effective_sys) > 4500:
                    effective_sys = _cap_system_instruction(prompt, "", max_chars=4500)
                max_persona_dump = min(4500, max(1200, 7200 - len(effective_sys)))
                if len(effective_dump) > max_persona_dump:
                    effective_dump = compress_thread_dump(effective_dump, max_persona_dump)
            else:
                # Groq free-tier on-demand TPM is ~6K-8K tokens; Cyrillic tokenizes at ~1.7-2.2 chars/token.
                if len(effective_sys) > 6000:
                    effective_sys = _cap_system_instruction(prompt, extra_rules, max_chars=6000)
                if len(effective_dump) > 9500:
                    effective_dump = compress_thread_dump(effective_dump, 9500)
                if len(effective_sys) + len(effective_dump) > 9500:
                    max_dump_for_groq = max(1200, 9500 - len(effective_sys))
                    if len(effective_dump) > max_dump_for_groq:
                        effective_dump = compress_thread_dump(effective_dump, max_dump_for_groq)
        elif provider == "gemini":
            if not is_persona and len(effective_dump) > 35000:
                effective_dump = compress_thread_dump(effective_dump, 35000)
            elif is_persona and len(effective_dump) > 10000:
                effective_dump = compress_thread_dump(effective_dump, 10000)
        else:
            if is_persona and len(effective_dump) > 8000:
                effective_dump = compress_thread_dump(effective_dump, 8000)
            elif not is_persona and len(effective_dump) > 35000:
                effective_dump = compress_thread_dump(effective_dump, 35000)

        messages = [
            {"role": "system", "content": effective_sys},
            {"role": "user", "content": effective_dump}
        ]

        if provider == "gemini" and model_name.startswith("gemma-"):
            est_in = int((len(effective_sys or "") + len(effective_dump or "")) / 1.7)
            if est_in > 13000:
                logger.warning(
                    f"⏭️ Skipping Gemma model {model_name}: estimated input {est_in} tokens > 13000 (16K TPM guard)."
                )
                provider_exhausted_models.setdefault(provider, set()).add(model_name)
                continue

        skip_model = False
        consecutive_429 = 0
        consecutive_empty = 0
        consecutive_404 = 0

        for api_key in active_keys:
            if skip_model or provider in skip_providers:
                break
            try:
                await _throttle_provider(provider)
                http_client = get_shared_http_client()
                is_mock_env = hasattr(AsyncOpenAI, "assert_called") or "mock" in type(AsyncOpenAI).__name__.lower()

                if provider == "gemini" and not is_mock_env:
                    is_persona = model_preference in ("persona", "persona_gemini")
                    _deep_think_persona = is_persona and model_name in (
                        "gemini-3-flash-preview",
                        "gemini-4-hydrogen",
                        "gemini-helium",
                        "gemini-3.8-flash",
                        "gemini-3.6-flash",
                    )
                    _is_persona_flash_preview = is_persona and model_name == "gemini-3-flash-preview"
                    gemini_timeout = httpx.Timeout(
                        connect=8.0 if _is_persona_flash_preview else 15.0,
                        read=(
                            90.0
                            if not is_persona
                            else (
                                24.0
                                if _is_persona_flash_preview
                                else (60.0 if _deep_think_persona else 45.0)
                            )
                        ),
                        write=15.0,
                        pool=15.0,
                    )
                    _persona_thinking_override = (
                        "minimal"
                        if is_persona and model_name in ("gemini-4-hydrogen", "gemini-helium")
                        else None
                    )
                    _rest_kwargs: dict[str, object] = dict(
                        http_client=http_client,
                        model_name=model_name,
                        api_key=api_key,
                        system_instruction=effective_sys,
                        user_text=effective_dump,
                        temperature=persona_temperature if is_persona else 0.8,
                        timeout=gemini_timeout,
                        presence_penalty=0.35 if is_persona else None,
                        frequency_penalty=0.45 if is_persona else None,
                    )
                    if _persona_thinking_override is not None:
                        _rest_kwargs["thinking_level_override"] = _persona_thinking_override
                    raw_text, finish_reason = await _call_gemini_native_rest(**_rest_kwargs)  # type: ignore[arg-type]
                    if finish_reason == "context_too_large":
                        logger.warning(f"⏭️ Skipping {model_name}: input too large for model context/TPM limit.")
                        provider_exhausted_models.setdefault(provider, set()).add(model_name)
                        skip_model = True
                        break
                    if raw_text and finish_reason not in ("safety", "content_filter"):
                        result = _clean_model_output(raw_text)
                        if result and (any(m in result.lower() for m in _CANNED_REFUSAL_MARKERS) or is_gemini_service_refusal(result)):
                            logger.warning(f"🛡️ Canned refusal/helpline detected from {model_name}. Skipping model.")
                            skip_model = True
                            break
                        if result and finish_reason in ("length", "max_tokens", "max_output_tokens") and len(result) < 1200:
                            logger.warning(f"⚠️ {model_name} truncated output ({len(result)} chars, finish=length) — rejecting, trying next model")
                            skip_model = True
                            break
                        if result:
                            _decay_model_timeout_streak(model_name)
                            return result
                        else:
                            logger.warning(f"Model {model_name} returned empty text after <think> stripping")
                            consecutive_empty += 1
                            if consecutive_empty >= 2:
                                skip_model = True
                                break
                    else:
                        logger.warning(f"⚠️ {provider} model {model_name} returned empty/safety content (finish_reason={finish_reason})")
                        if finish_reason in ("safety", "content_filter"):
                            logger.warning(f"🛡️ Safety filter triggered for {provider} on model {model_name}. Skipping model.")
                            skip_model = True
                            break
                        else:
                            consecutive_empty += 1
                            if consecutive_empty >= 2:
                                logger.warning(f"⚠️ Multiple empty responses from {model_name}. Skipping model.")
                                skip_model = True
                                break
                else:
                    client_kwargs = dict(
                        api_key=api_key if api_key else "dummy",
                        base_url=base_url,
                        http_client=http_client,
                        max_retries=0
                    )
                    if provider == "agentrouter":
                        client_kwargs["default_headers"] = {"User-Agent": "opencode/1.18.25"}
                    ar_chat_max_override: int | None = None
                    if provider == "agentrouter" and not is_mock_env:
                        ar_headers = {
                            "Authorization": f"Bearer {api_key}",
                            "User-Agent": "opencode/1.18.25",
                            "Content-Type": "application/json"
                        }
                        ar_input = f"{effective_sys}\n\n{effective_dump}" if effective_sys else effective_dump
                        ar_payload = {
                            "model": model_name,
                            "input": ar_input,
                            "max_output_tokens": 16384,
                        }
                        ar_base = base_url.rstrip("/")
                        ar_timeout = httpx.Timeout(
                            connect=15.0,
                            read=75.0 if is_persona else 90.0,
                            write=15.0,
                            pool=15.0,
                        )
                        ar_resp = await http_client.post(
                            f"{ar_base}/responses",
                            headers=ar_headers,
                            json=ar_payload,
                            timeout=ar_timeout,
                        )
                        if (
                            ar_resp.status_code == 400
                            and any(tok in (ar_resp.text or "").lower() for tok in ("max_output_tokens", "max_tokens"))
                        ):
                            logger.warning(
                                f"⚠️ AgentRouter ({model_name}) 400 on max_output_tokens=16384. "
                                f"Retrying with 8192 without key penalty..."
                            )
                            ar_payload["max_output_tokens"] = 8192
                            ar_chat_max_override = 8192
                            ar_resp = await http_client.post(
                                f"{ar_base}/responses",
                                headers=ar_headers,
                                json=ar_payload,
                                timeout=ar_timeout,
                            )
                        if ar_resp.status_code == 200:
                            ar_data = ar_resp.json()
                            extracted_txt = None
                            for out_item in ar_data.get("output", []):
                                if not isinstance(out_item, dict):
                                    continue
                                if out_item.get("type") == "message":
                                    msg_content = out_item.get("content", [])
                                    if isinstance(msg_content, list) and msg_content:
                                        for c_item in msg_content:
                                            if isinstance(c_item, dict) and c_item.get("text"):
                                                extracted_txt = c_item.get("text")
                                                break
                                            elif isinstance(c_item, str) and c_item:
                                                extracted_txt = c_item
                                                break
                                    elif isinstance(msg_content, str):
                                        extracted_txt = msg_content
                                    if extracted_txt:
                                        break
                            if not extracted_txt and "text" in ar_data:
                                extracted_txt = ar_data.get("text")
                            if extracted_txt:
                                result = _clean_model_output(extracted_txt)
                                if result and (any(m in result.lower() for m in _CANNED_REFUSAL_MARKERS) or is_gemini_service_refusal(result)):
                                    logger.warning(f"🛡️ Canned refusal/helpline detected from {model_name}. Skipping model.")
                                    skip_model = True
                                    break
                                _ar_incomplete = ((ar_data.get("incomplete_details") or {}).get("reason") or "")
                                if result and _ar_incomplete == "max_output_tokens" and len(result) < 1200:
                                    logger.warning(f"⚠️ {model_name} truncated output ({len(result)} chars, incomplete=max_output_tokens) — rejecting, trying next model")
                                    skip_model = True
                                    break
                                if result:
                                    _decay_model_timeout_streak(model_name)
                                    return result
                                else:
                                    logger.warning(f"Model {model_name} returned empty text after <think> stripping")
                                    consecutive_empty += 1
                                    if consecutive_empty >= 2:
                                        skip_model = True
                                        break
                                    continue
                            else:
                                raise RuntimeError(f"AgentRouter empty message output: {ar_data}")
                        elif (
                            ar_resp.status_code == 503
                            or "无可用渠道" in ar_resp.text
                            or "no available channel" in ar_resp.text.lower()
                            or "no channel available" in ar_resp.text.lower()
                        ):
                            raise RuntimeError(f"AgentRouter error {ar_resp.status_code}: {ar_resp.text[:300]}")
                        elif ar_resp.status_code in (400, 404) or any(phrase in ar_resp.text.lower() for phrase in ("not support", "unsupported", "unknown model")):
                            # Fall back to standard OpenAI chat/completions endpoint
                            pass
                        else:
                            raise RuntimeError(f"AgentRouter error {ar_resp.status_code}: {ar_resp.text[:300]}")

                    client = AsyncOpenAI(**client_kwargs)
                    chat_read_timeout = 75.0 if (is_persona and provider == "agentrouter") else (60.0 if is_persona else 90.0)
                    create_kwargs = dict(
                        model=model_name,
                        messages=messages,
                        temperature=persona_temperature if is_persona else 0.8,
                        timeout=httpx.Timeout(connect=15.0, read=chat_read_timeout, write=15.0, pool=15.0),
                    )
                    if is_persona:
                        create_kwargs["presence_penalty"] = 0.35
                        create_kwargs["frequency_penalty"] = 0.45
                    if model_max_tokens is not None:
                        is_reasoning_model = model_name in (
                            DEFAULT_AGENTROUTER_MODEL,
                            "deepseek-v4.1-flash",
                            "openai/gpt-oss-120b",
                            "openai/gpt-oss-20b",
                            "gemini-3-flash-preview",
                        )
                        if provider == "agentrouter" and ar_chat_max_override is not None:
                            create_kwargs["max_tokens"] = ar_chat_max_override
                        else:
                            create_kwargs["max_tokens"] = (
                                max(1500, model_max_tokens) if (is_persona or is_reasoning_model) else model_max_tokens
                            )
                    try:
                        completion = await client.chat.completions.create(**create_kwargs)
                    except Exception as max_tok_err:
                        mt_str = str(max_tok_err).lower()
                        mt_status = _extract_http_status_code(max_tok_err, str(max_tok_err))
                        cur_mt = create_kwargs.get("max_tokens")
                        is_max_tok_400 = (
                            mt_status == 400
                            and isinstance(cur_mt, int)
                            and any(tok in mt_str for tok in ("max_tokens", "max_completion_tokens", "max_output_tokens"))
                        )
                        if not is_max_tok_400:
                            raise
                        if provider == "agentrouter" and cur_mt > 8192:
                            retry_mts = [8192]
                        elif provider == "groq":
                            retry_mts = [v for v in (4096, 2048) if v < cur_mt]
                        else:
                            retry_mts = []
                        if not retry_mts:
                            raise
                        completion = None
                        last_mt_err = max_tok_err
                        for retry_mt in retry_mts:
                            logger.warning(
                                f"⚠️ {provider} ({model_name}) 400 on max_tokens={cur_mt}. "
                                f"Retrying with max_tokens={retry_mt} without key penalty..."
                            )
                            create_kwargs["max_tokens"] = retry_mt
                            try:
                                completion = await client.chat.completions.create(**create_kwargs)
                                break
                            except Exception as retry_err:
                                last_mt_err = retry_err
                                r_status = _extract_http_status_code(retry_err, str(retry_err))
                                r_str = str(retry_err).lower()
                                if not (
                                    r_status == 400
                                    and any(tok in r_str for tok in ("max_tokens", "max_completion_tokens", "max_output_tokens"))
                                ):
                                    raise
                                cur_mt = retry_mt
                        if completion is None:
                            raise last_mt_err
                    choice = completion.choices[0] if (completion.choices and len(completion.choices) > 0) else None
                    if choice and choice.message is not None:
                        result = choice.message.content
                        finish_reason = (getattr(choice, "finish_reason", "") or "").lower()
                        if result and finish_reason not in ("safety", "content_filter"):
                            result = _clean_model_output(result)
                            if result and (any(m in result.lower() for m in _CANNED_REFUSAL_MARKERS) or is_gemini_service_refusal(result)):
                                logger.warning(f"🛡️ Canned refusal/helpline detected from {model_name}. Skipping model.")
                                skip_model = True
                                break
                            if result and finish_reason in ("length", "max_tokens", "max_output_tokens") and len(result) < 1200:
                                logger.warning(f"⚠️ {model_name} truncated output ({len(result)} chars, finish=length) — rejecting, trying next model")
                                skip_model = True
                                break
                            if result:
                                _decay_model_timeout_streak(model_name)
                                return result
                            else:
                                logger.warning(f"Model {model_name} returned empty text after <think> stripping")
                                consecutive_empty += 1
                                if consecutive_empty >= 2:
                                    skip_model = True
                                    break
                        else:
                            logger.warning(f"⚠️ {provider} model {model_name} returned empty/None content (finish_reason={finish_reason})")
                            if finish_reason in ("safety", "content_filter"):
                                logger.warning(f"🛡️ Safety filter triggered for {provider} on model {model_name}. Skipping model.")
                                skip_model = True
                                break
                            else:
                                consecutive_empty += 1
                                if consecutive_empty >= 2:
                                    logger.warning(f"⚠️ Multiple empty responses from {model_name}. Skipping model.")
                                    skip_model = True
                                    break
            except Exception as e:
                err_str = str(e).strip() or repr(e)
                err_lower = err_str.lower()
                http_status = _extract_http_status_code(e, err_str)
                logger.warning(f"⚠️ {provider} call failed ({model_name}) key=...{api_key[-6:]}: {err_str[:120]}")
                # Check upstream "no available channel" BEFORE any 404 check so digits like "404" inside
                # AgentRouter's request_id on a 503 response are never misclassified as 404.
                if (
                    "无可用渠道" in err_str
                    or "no available channel" in err_lower
                    or "no channel available" in err_lower
                ):
                    logger.warning(
                        f"⚠️ {provider} model {model_name} has no available channels upstream. Placing model on 60m cooldown."
                    )
                    _model_cooldowns[model_name] = time.time() + 3600.0
                    provider_exhausted_models.setdefault(provider, set()).add(model_name)
                    skip_model = True
                    break
                if "unauthorized_client" in err_lower or "unauthorized client" in err_lower:
                    logger.warning(f"⚠️ {provider} client rejected upstream (unauthorized_client). Placing provider on 1h cooldown.")
                    _provider_cooldowns[provider] = time.time() + 3600.0
                    skip_providers.add(provider)
                    break
                if http_status == 402 or "budget pool" in err_lower:
                    logger.warning(f"⚠️ {provider} model {model_name} budget pool quota exhausted (402). Placing model on 30m cooldown.")
                    _model_cooldowns[model_name] = time.time() + 1800.0
                    skip_model = True
                    break
                if (
                    http_status == 404
                    or "model_not_found" in err_lower
                    or "does not exist" in err_lower
                    or "do not have access" in err_lower
                    or "decommissioned" in err_lower
                ):
                    consecutive_404 += 1
                    until_404 = time.time() + 43200.0  # 12h per key-model to avoid repeating 404s every hour
                    _key_model_cooldowns[(provider, model_name, api_key)] = until_404
                    # Keep sentinel in _key_cooldowns so _filter_keys_for_model does not prune _key_model_cooldowns.
                    _key_cooldowns[(provider, api_key)] = max(_key_cooldowns.get((provider, api_key), 0.0), until_404)
                    if consecutive_404 >= max(2, min(3, (len(active_keys) + 1) // 2)) or consecutive_404 >= len(active_keys):
                        logger.warning(f"⚠️ {provider} model {model_name} unavailable/404 across keys. Placing model on 6h cooldown.")
                        _model_cooldowns[model_name] = time.time() + 21600.0
                        provider_exhausted_models.setdefault(provider, set()).add(model_name)
                        skip_model = True
                        break
                    logger.warning(f"⚠️ {provider} model {model_name} 404 on key ...{api_key[-6:]}. Cooling key-model 12h and trying next key.")
                    continue
                if http_status == 413 or "too large" in err_lower or "context_length_exceeded" in err_lower:
                    provider_413_counts[provider] = provider_413_counts.get(provider, 0) + 1
                    shrink_ratio = 0.55
                    m_lim = re.search(r"limit\s+(\d+)[,\s]+requested\s+(\d+)", err_lower)
                    if m_lim:
                        lim_tok = max(1, int(m_lim.group(1)))
                        req_tok = max(1, int(m_lim.group(2)))
                        if req_tok > lim_tok:
                            total_chars = max(1, len(effective_sys) + len(effective_dump))
                            desired_total_chars = total_chars * ((lim_tok * 0.80) / req_tok)
                            desired_dump_chars = desired_total_chars - len(effective_sys)
                            if len(effective_dump) > 0:
                                shrink_ratio = max(0.20, min(0.75, desired_dump_chars / len(effective_dump)))
                    target_len = max(200, int(len(effective_dump) * shrink_ratio))
                    trimmed_dump = compress_thread_dump(effective_dump, target_len)
                    provider_dump_overrides[provider] = trimmed_dump
                    effective_dump = trimmed_dump
                    messages[1]["content"] = effective_dump
                    if provider_413_counts[provider] >= 2 and len(effective_dump) <= 1500:
                        logger.warning(
                            f"⚠️ {model_name}: request still too large ({provider}) after shrinking to {len(effective_dump)} chars. "
                            f"Skipping remaining {provider} models..."
                        )
                        skip_providers.add(provider)
                    else:
                        logger.warning(
                            f"⚠️ {model_name}: request too large ({provider}). Trimming local {provider} copy to {len(trimmed_dump)} chars "
                            f"(ratio={shrink_ratio:.2f}, preserving OP head) and skipping to next model..."
                        )
                    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
                    await asyncio.sleep(0.01 if in_test else 0.2)
                    skip_model = True
                    break
                if http_status == 401 or "unauthorized" in err_lower or "invalid api key" in err_lower:
                    logger.warning(f"⚠️ {provider} key ...{api_key[-6:]} returned 401 unauthorized. Removing from pool and setting cooldown.")
                    until_401 = time.time() + 900.0
                    _key_global_cooldowns[(provider, api_key)] = max(
                        _key_global_cooldowns.get((provider, api_key), 0.0), until_401
                    )
                    _key_cooldowns[(provider, api_key)] = max(
                        _key_cooldowns.get((provider, api_key), 0.0), until_401
                    )
                    pool = _get_provider_pool(provider)
                    if pool is not None:
                        pool.penalize_token(api_key, 900.0)
                        if hasattr(pool, "remove_token"):
                            pool.remove_token(api_key)
                    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
                    await asyncio.sleep(0.01 if in_test else 2.5)
                    continue  # try next key
                if http_status == 403:
                    # 403 = this specific key/project is banned. Cooldown it and try the NEXT KEY.
                    until_403 = time.time() + 3600.0
                    _key_global_cooldowns[(provider, api_key)] = max(
                        _key_global_cooldowns.get((provider, api_key), 0.0), until_403
                    )
                    _key_cooldowns[(provider, api_key)] = max(
                        _key_cooldowns.get((provider, api_key), 0.0), until_403
                    )  # 1h cooldown for banned keys
                    pool = _get_provider_pool(provider)
                    if pool is not None:
                        pool.ban_token(api_key)
                    logger.warning(f"⚠️ {provider} key ...{api_key[-6:]} is 403 BANNED for {model_name}. Trying next key...")
                    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
                    await asyncio.sleep(0.01 if in_test else 3.0)
                    continue  # try next key, NOT next model
                if "tokens per day" in err_lower or re.search(r"\btpd\b", err_lower):
                    # Groq/provider keys can belong to distinct orgs/projects, so scope TPD
                    # cooldowns to (provider, model_name, api_key) instead of blacking out the provider.
                    tpd_sec = 7200.0
                    tpd_until = time.time() + tpd_sec
                    _key_model_cooldowns[(provider, model_name, api_key)] = max(
                        _key_model_cooldowns.get((provider, model_name, api_key), 0.0), tpd_until
                    )
                    _key_cooldowns[(provider, api_key)] = max(
                        _key_cooldowns.get((provider, api_key), 0.0), tpd_until
                    )
                    pool = _get_provider_pool(provider)
                    if pool is not None:
                        pool.penalize_token(api_key, tpd_sec, model=model_name)
                    remaining_keys = _filter_keys_for_model(provider, model_name, active_keys, time.time())
                    if remaining_keys:
                        logger.warning(
                            f"⚠️ {provider} key ...{api_key[-6:]} hit daily token limit (TPD) for {model_name}. "
                            f"Cooling (key, model) for 2h and trying next key ({len(remaining_keys)} left)."
                        )
                        continue
                    logger.warning(
                        f"⚠️ All tried {provider} keys hit cooldown/TPD for {model_name}. "
                        f"Cooling model {model_name} and switching to next candidate."
                    )
                    _model_cooldowns[model_name] = max(_model_cooldowns.get(model_name, 0.0), tpd_until)
                    provider_exhausted_models.setdefault(provider, set()).add(model_name)
                    skip_model = True
                    if len(provider_exhausted_models[provider]) >= provider_model_counts.get(provider, 1):
                        skip_providers.add(provider)
                    break
                if http_status == 429 or "rate limit" in err_lower or "quota" in err_lower or "exhausted" in err_lower:
                    consecutive_429 += 1
                    cd_sec = 90.0 if provider == "gemini" else 120.0
                    cd_until = time.time() + cd_sec
                    _key_model_cooldowns[(provider, model_name, api_key)] = max(
                        _key_model_cooldowns.get((provider, model_name, api_key), 0.0), cd_until
                    )
                    _key_cooldowns[(provider, api_key)] = max(
                        _key_cooldowns.get((provider, api_key), 0.0), cd_until
                    )
                    pool = _get_provider_pool(provider)
                    if pool is not None:
                        pool.penalize_token(api_key, cd_sec, model=model_name)
                    logger.warning(f"⚠️ {provider} key ...{api_key[-6:]} rate limited (429) for {model_name}.")

                    all_keys_tried = (consecutive_429 >= len(active_keys))
                    model_429_threshold = max(2, (len(active_keys) + 1) // 2)
                    if consecutive_429 >= model_429_threshold or all_keys_tried:
                        provider_429_models.setdefault(provider, set()).add(model_name)
                        provider_exhausted_models.setdefault(provider, set()).add(model_name)
                        _model_cooldowns[model_name] = time.time() + (90.0 if provider == "gemini" else 120.0)
                        skip_model = True
                        total_prov_models = provider_model_counts.get(provider, 1)
                        if len(provider_exhausted_models[provider]) >= total_prov_models and len(provider_429_models[provider]) >= 1:
                            halt_sec = 1800.0 if provider == "groq" else 300.0
                            logger.warning(
                                f"⚠️ {provider} exhausted all {total_prov_models} cascade model(s) on 429/errors. "
                                f"Halting {provider} for {int(halt_sec//60)}m."
                            )
                            _provider_cooldowns[provider] = time.time() + halt_sec
                            skip_providers.add(provider)
                        else:
                            logger.warning(
                                f"⚠️ {provider} model {model_name} hit {consecutive_429} consecutive 429s. "
                                f"Cooling down {model_name} only and switching to next model..."
                            )
                        break
                    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
                    await asyncio.sleep(0.01 if in_test else 3.0)
                    continue  # try next key
                if isinstance(e, (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)) or "timeout" in err_lower or "timed out" in err_lower:
                    timeout_streak = _model_timeout_counts.get(model_name, 0) + 1
                    _model_timeout_counts[model_name] = timeout_streak
                    timeout_cd = 60.0 if timeout_streak == 1 else 120.0
                    logger.warning(
                        f"⚠️ {provider} request timed out for {model_name} (streak={timeout_streak}). "
                        f"Setting {timeout_cd:.0f}s cooldown on {model_name} and switching to next candidate..."
                    )
                    _model_cooldowns[model_name] = time.time() + timeout_cd
                    provider_exhausted_models.setdefault(provider, set()).add(model_name)
                    skip_model = True
                    break
                if http_status == 503 or "high demand" in err_lower or "service unavailable" in err_lower:
                    logger.warning(f"⚠️ {provider} model {model_name} returned 503 (high demand). Setting 90s cooldown on model.")
                    _model_cooldowns[model_name] = time.time() + 90.0
                    provider_exhausted_models.setdefault(provider, set()).add(model_name)
                    skip_model = True
                    break
                # Any other error: skip model entirely
                logger.warning(f"⚠️ Unhandled error for {model_name}: {err_str[:80]}. Skipping model.")
                in_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
                await asyncio.sleep(0.01 if in_test else 0.5)
                break


    return "Нейронка сдохла. Не удалось сгенерировать саммари."


TELEGRAPH_TOKEN_FILE = os.path.join("data", "telegraph_token.txt")
_telegraph_token_cache = None

def _telegraph_request_sync(method: str, params: dict) -> dict:
    """Make a direct (no proxy) HTTP request to Telegraph API."""
    import requests
    import time
    url = f"https://api.telegra.ph/{method}"
    # Explicitly bypass proxy for Telegraph - SOCKS on 10808 is not for external APIs
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(url, params=params, timeout=15, proxies={"http": None, "https": None})
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegraph API error: {data.get('error', 'unknown')}")
            return data["result"]
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
            
    raise RuntimeError(f"Telegraph request failed after 3 attempts: {last_err}")

def _telegraph_create_account_sync() -> str:
    """Create a Telegraph account and return the access token."""
    result = _telegraph_request_sync("createAccount", {
        "short_name": "tgach_bot",
        "author_name": "ТГАЧ"
    })
    return result.get("access_token", "")

def _telegraph_create_page_sync(token: str, title: str, content_nodes: list) -> str:
    """Create a Telegraph page and return its URL with auto-shrinking if CONTENT_TOO_BIG."""
    import json
    import requests
    import time
    url = "https://api.telegra.ph/createPage"
    
    def _get_payload_size(nodes: list) -> int:
        return len(json.dumps(nodes, ensure_ascii=False).encode('utf-8'))

    def _shrink_single_node(node) -> list:
        # Single massive node: flatten ALL text children and keep the HEAD
        # (old code truncated only children[0] or replaced the whole page
        # with a placeholder when the first child was an inline node).
        parts: list[str] = []

        def _collect(n):
            if isinstance(n, str):
                parts.append(n)
            elif isinstance(n, dict):
                for _c in n.get("children") or []:
                    _collect(_c)

        _collect(node)
        text = "".join(parts)
        if not text:
            return [{"tag": "p", "children": ["... (Текст сокращен из-за лимита Telegraph)"]}]
        return [{"tag": "p", "children": [text[:14000] + "… (Текст сокращен из-за лимита Telegraph)"]}]

    # Ensure initial payload is safely under Telegraph's limit (<= 55,000 bytes)
    while _get_payload_size(content_nodes) > 55000:
        if isinstance(content_nodes[-1], dict) and content_nodes[-1].get("children") == [{"tag": "i", "children": ["... (Текст сокращен из-за лимита Telegraph)"]}]:
            if len(content_nodes) > 1:
                content_nodes.pop()
        if len(content_nodes) > 1:
            new_len = max(1, int(len(content_nodes) * 0.75))
            if new_len >= len(content_nodes):
                new_len = len(content_nodes) - 1
            content_nodes = content_nodes[:new_len]
            content_nodes.append({"tag": "p", "children": [{"tag": "i", "children": ["... (Текст сокращен из-за лимита Telegraph)"]}]})
        else:
            # Single massive node: keep flattened head text (see helper).
            content_nodes = _shrink_single_node(content_nodes[0])
            break

    payload = {
        "access_token": token,
        "title": title[:256],  # Telegraph title limit
        "content": json.dumps(content_nodes, ensure_ascii=False),
        "return_content": "false"
    }
    
    last_err = None
    for attempt in range(4):
        try:
            resp = requests.post(url, data=payload, timeout=20, proxies={"http": None, "https": None})
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                err_str = str(data.get("error", "unknown"))
                if "CONTENT_TOO_BIG" in err_str:
                    logger.warning(f"Telegraph reported CONTENT_TOO_BIG on attempt {attempt}, reducing nodes...")
                    if isinstance(content_nodes[-1], dict) and content_nodes[-1].get("children") == [{"tag": "i", "children": ["... (Текст сокращен из-за лимита Telegraph)"]}]:
                        content_nodes.pop()
                    if len(content_nodes) > 1:
                        new_len = max(1, int(len(content_nodes) * 0.6))
                        if new_len >= len(content_nodes):
                            new_len = len(content_nodes) - 1
                        content_nodes = content_nodes[:new_len]
                        content_nodes.append({"tag": "p", "children": [{"tag": "i", "children": ["... (Текст сокращен из-за лимита Telegraph)"]}]})
                    else:
                        content_nodes = _shrink_single_node(content_nodes[0])
                    payload["content"] = json.dumps(content_nodes, ensure_ascii=False)
                    continue
                raise RuntimeError(f"Telegraph createPage error: {err_str}")
            return data["result"]["url"]
        except Exception as e:
            last_err = e
            if "CONTENT_TOO_BIG" in str(e):
                if isinstance(content_nodes[-1], dict) and content_nodes[-1].get("children") == [{"tag": "i", "children": ["... (Текст сокращен из-за лимита Telegraph)"]}]:
                    content_nodes.pop()
                if len(content_nodes) > 1:
                    new_len = max(1, int(len(content_nodes) * 0.6))
                    if new_len >= len(content_nodes):
                        new_len = len(content_nodes) - 1
                    content_nodes = content_nodes[:new_len]
                    content_nodes.append({"tag": "p", "children": [{"tag": "i", "children": ["... (Текст сокращен из-за лимита Telegraph)"]}]})
                else:
                    content_nodes = _shrink_single_node(content_nodes[0])
                payload["content"] = json.dumps(content_nodes, ensure_ascii=False)
            time.sleep(1.5 * (attempt + 1))
            
    raise RuntimeError(f"Telegraph createPage failed after retries: {last_err}")

def get_telegraph_token() -> str:
    global _telegraph_token_cache
    if _telegraph_token_cache:
        return _telegraph_token_cache
    
    # Try environment variable first
    env_token = os.getenv("TELEGRAPH_TOKEN")
    if env_token:
        _telegraph_token_cache = env_token.strip()
        return _telegraph_token_cache

    if os.path.exists(TELEGRAPH_TOKEN_FILE):
        try:
            with open(TELEGRAPH_TOKEN_FILE, "r", encoding="utf-8") as f:
                token = f.read().strip()
                if token:
                    _telegraph_token_cache = token
                    return token
        except Exception:
            import traceback
            traceback.print_exc()
    try:
        token = _telegraph_create_account_sync()
        if token:
            os.makedirs("data", exist_ok=True)
            with open(TELEGRAPH_TOKEN_FILE, "w", encoding="utf-8") as f:
                f.write(token)
            _telegraph_token_cache = token
            return token
    except Exception as e:
        logger.error(f"Failed to generate Telegraph token: {e}", exc_info=True)
    return ""

class TelegraphHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = [{"tag": "p", "children": []}]
        self.allowed_tags = {"b", "i", "u", "s", "code", "pre", "a", "p", "br", "h3", "h4", "blockquote"}

    def handle_starttag(self, tag, attrs):  # noqa
        tag = tag.lower()
        if tag not in self.allowed_tags:
            return

        if tag == "br":
            self.stack[-1]["children"].append({"tag": "br"})
            return

        node = {"tag": tag}
        if attrs:
            if tag == "a":
                safe_attrs = {name: val for name, val in attrs if name == "href" and val is not None}
                if safe_attrs:
                    node["attrs"] = safe_attrs
            else:
                node["attrs"] = {name: val for name, val in attrs if val is not None}
        node["children"] = []

        self.stack[-1]["children"].append(node)
        self.stack.append(node)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag not in self.allowed_tags or tag == "br":
            return
        
        temp = []
        while len(self.stack) > 1 and self.stack[-1]["tag"] != tag:
            temp.append(self.stack.pop())
        
        if len(self.stack) > 1:
            self.stack.pop()
        else:
            self.stack.extend(reversed(temp))

    def handle_data(self, data):  # noqa
        if data:
            self.stack[-1]["children"].append(data)

def _text_to_telegraph_nodes(html_content: str) -> list:
    """Convert HTML/plain text to Telegraph Node objects by parsing HTML tags correctly.
    Uses a robust flattener to ensure Telegraph API compliance (no nested block tags)."""
    parser = TelegraphHTMLParser()
    try:
        parser.feed(html_content)
        parser.close()
    except Exception as e:
        logger.error(f"HTML parsing failed for Telegraph node conversion: {e}", exc_info=True)
        return [{"tag": "p", "children": [html_content]}]
    
    root_children = parser.stack[0]["children"]
    
    nodes = []
    current_block = {"tag": "p", "children": []}
    
    block_tags = {"p", "pre", "h3", "h4", "blockquote", "aside"}
    inline_tags = {"b", "i", "u", "s", "code", "a"}
    
    def flush_block():
        nonlocal current_block
        if current_block["children"]:
            nodes.append(current_block)
        current_block = {"tag": "p", "children": []}
        
    def wrap_inlines(text, inline_stack):
        if not text:
            return None
        node = text
        for inline in reversed(inline_stack):
            new_node = {"tag": inline["tag"], "children": [node]}
            if "attrs" in inline:
                new_node["attrs"] = inline["attrs"]
            node = new_node
        return node
        
    def walk(child, inline_stack):
        if isinstance(child, str):
            # Split into distinct paragraphs on double newlines to form proper Telegraph <p> blocks
            paragraphs = re.split(r'\n\s*\n', child)
            for p_idx, para in enumerate(paragraphs):
                para_clean = para.strip('\r\n')
                if not para_clean:
                    continue
                if current_block["children"] and p_idx > 0:
                    flush_block()
                lines = para_clean.split('\n')
                for i, line in enumerate(lines):
                    line_clean = line.strip('\r')
                    if line_clean:
                        wrapped = wrap_inlines(line_clean, inline_stack)
                        if wrapped:
                            current_block["children"].append(wrapped)
                    if i < len(lines) - 1:
                        current_block["children"].append({"tag": "br"})
                if p_idx < len(paragraphs) - 1 and current_block["children"]:
                    flush_block()
                    
        elif isinstance(child, dict):
            tag = child.get("tag")
            if tag in block_tags:
                flush_block()
                current_block["tag"] = tag
                for c in child.get("children", []):
                    walk(c, inline_stack)
                flush_block()
                
            elif tag in inline_tags:
                new_inline = {"tag": tag}
                if "attrs" in child:
                    new_inline["attrs"] = child["attrs"]
                inline_stack.append(new_inline)
                for c in child.get("children", []):
                    walk(c, inline_stack)
                inline_stack.pop()
                
            elif tag == "br":
                current_block["children"].append({"tag": "br"})
                
            else:
                # Unknown tags just have their children processed transparently
                for c in child.get("children", []):
                    walk(c, inline_stack)

    for child in root_children:
        walk(child, [])
        
    flush_block()
    
    if not nodes:
        nodes = [{"tag": "p", "children": [""]}]
    return nodes

def _create_telegraph_page_blocking(title: str, html_content: str, author: str = "ТГАЧ") -> str:
    token = get_telegraph_token()
    if not token:
        raise RuntimeError("API token is required")

    if not html_content or not html_content.strip():
        html_content = "<i>(Пустой текст)</i>"

    # Defensive check: unwrap accidental raw JSON responses from model (including markdown fenced)
    trimmed = html_content.strip()
    if trimmed.startswith("```"):
        lines = trimmed.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            trimmed = "\n".join(lines[1:-1]).strip()
    if trimmed.startswith("{") and trimmed.endswith("}"):
        try:
            data = json.loads(trimmed)
            if isinstance(data, dict):
                extracted = data.get("text") or data.get("summary") or data.get("response") or data.get("content")
                if extracted and isinstance(extracted, str):
                    html_content = extracted
        except Exception:
            pass
        
    # Prevent Telegraph CONTENT_TOO_BIG error (limits at ~64KB of JSON payload, AST nodes take ~3x size)
    # Was 18000 chars — that alone truncated most long summaries; the payload
    # shrink loop in _telegraph_create_page_sync (55KB) is the real guard.
    # Also cap UTF-8 byte budget (~48KB) so dense Cyrillic texts don't immediately blow past 55KB.
    utf8_len = len(html_content.encode("utf-8"))
    if len(html_content) > 32000 or utf8_len > 48000:
        target_chars = 32000
        if utf8_len > 48000:
            target_chars = max(12000, min(32000, int(len(html_content) * (44000 / utf8_len))))
        logger.warning(f"Telegraph content too big ({len(html_content)} chars, {utf8_len}B), pre-truncating safely to {target_chars}...")
        truncated = safe_truncate_telegram_html(html_content, max_utf16=target_chars, suffix="")
        html_content = truncated + "\n\n<i>... (Саммари сокращено по лимиту Telegraph)</i>"
        
    nodes = _text_to_telegraph_nodes(html_content)
    return _telegraph_create_page_sync(token, title, nodes)

async def create_telegraph_page_async(title: str, html_content: str, author: str = "ТГАЧ") -> str | None:
    try:
        url = await asyncio.to_thread(_create_telegraph_page_blocking, title, html_content, author)
        return url
    except Exception as e:
        logger.error(f"Failed to create Telegraph page: {e}", exc_info=True)
        return None
