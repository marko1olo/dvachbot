import base64
import contextlib
import hashlib
import json
import logging
import random
import asyncio
import time
import os
import re
import httpx
import io
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / '.env')
from PIL import Image
Image.MAX_IMAGE_PIXELS = 16_000_000
from openai import AsyncOpenAI
from common.secret_redaction import secret_fingerprint
from common.persona_sanitizer import strip_reasoning_and_markup
from common.token_pool import TokenRotator, google_pool, groq_pool

async def prepare_image_for_analysis(file_path: str, timeout: int = 45):
    """
    Inline implementation — media_tools не существует.
    Читает файл, ресайзит до 1024px по длинной стороне, возвращает JPEG bytes.
    """
    try:
        loop = asyncio.get_running_loop()
        def _load_and_resize():
            with Image.open(file_path) as img:
                w, h = img.size
                is_already_compact_jpeg = (img.format or "").upper() == "JPEG" and img.mode == "RGB" and max(w, h) <= 1024
                if is_already_compact_jpeg:
                    # Skip redundant decode/re-encode when tagging_worker already prepared a <=1024px RGB JPEG.
                    with open(file_path, "rb") as raw_f:
                        raw_bytes = raw_f.read()
                    if raw_bytes:
                        return raw_bytes
                img = img.convert("RGB")
                max_side = 1024
                if max(w, h) > max_side:
                    scale = max_side / max(w, h)
                    img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85)
                return buf.getvalue()
        data = await asyncio.wait_for(loop.run_in_executor(None, _load_and_resize), timeout=timeout)
        return data, None
    except asyncio.TimeoutError:
        logger.warning(f"⏱️ Image preparation timed out ({timeout}s) for {file_path}")
        return None, f"Image preparation timed out ({timeout}s)"
    except Image.DecompressionBombError:
        logger.warning("💣 Decompression bomb detected in prepare_image_for_analysis")
        return None, "Decompression bomb detected"
    except Exception as e:
        return None, str(e)

logger = logging.getLogger("site_tgach.vision")
logger.setLevel(logging.INFO)
GROQ_COOLDOWN_UNTIL = 0
_VISION_SEMAPHORE = None
_VISION_SEMAPHORE_LOOP = None
BANNED_GEMINI_KEYS = set()
_LAST_VISION_CALL_TIME: dict[str, float] = {}  # api_key -> timestamp (global pacing/TPD)
_LAST_VISION_MODEL_CALL: dict[tuple[str, str], float] = {}  # (api_key, model_name) -> cooldown timestamp
_GLOBAL_GEMINI_LAST_CALL = 0.0
_GLOBAL_GROQ_LAST_CALL = 0.0
_LAST_EXHAUSTED_LOG_TIME = 0.0
_KEY_RATE_LOCK = None
_KEY_RATE_LOCK_LOOP = None

def _get_key_rate_lock():
    global _KEY_RATE_LOCK, _KEY_RATE_LOCK_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _KEY_RATE_LOCK is None or _KEY_RATE_LOCK_LOOP != current_loop:
        _KEY_RATE_LOCK = asyncio.Lock()
        _KEY_RATE_LOCK_LOOP = current_loop
    return _KEY_RATE_LOCK
VISION_MODEL_FALLBACKS: dict[str, str] = {}
_MODEL_503_COOLDOWN: dict[str, float] = {}  # model_name -> cooldown timestamp
_MODEL_TRANSIENT_STREAK: dict[str, int] = {}  # model_name -> consecutive transient outage/timeout count
_MODEL_404_COOLDOWN: dict[str, float] = {}  # model_name -> cooldown timestamp
_TRANSIENT_5XX_RE = re.compile(r"\b(?:500|503|504)\b")


def _set_model_transient_cooldown(
    model_name: str,
    base_sec: float = 60.0,
    max_sec: float = 300.0,
) -> float:
    """Applies progressive per-model cooldown for 5xx/overload/repeated timeouts/fast 429 failovers."""
    now = time.time()
    prev_until = _MODEL_503_COOLDOWN.get(model_name)
    if prev_until is None or (now - prev_until) > 600.0:
        _MODEL_TRANSIENT_STREAK[model_name] = 0
    streak = _MODEL_TRANSIENT_STREAK.get(model_name, 0) + 1
    _MODEL_TRANSIENT_STREAK[model_name] = streak
    cd_sec = min(float(max_sec), float(base_sec) * (2 ** min(streak - 1, 3)))
    _MODEL_503_COOLDOWN[model_name] = max(prev_until or 0.0, now + cd_sec)
    return cd_sec
_SHARED_VISION_HTTP_CLIENT: httpx.AsyncClient | None = None
_SHARED_VISION_HTTP_CLIENT_LOOP: asyncio.AbstractEventLoop | None = None
# Bounded content-hash TTL cache & single-flight coalescing to avoid duplicate VLM calls on reposts/bursts
_VISION_CACHE: dict[str, tuple[str, float]] = {}
_VISION_CACHE_MAX_ENTRIES = 256
_VISION_CACHE_TTL_SEC = 300.0
_VISION_SAFETY_CACHE_TTL_SEC = 120.0
_VISION_IN_FLIGHT: dict[str, asyncio.Future] = {}
_USE_CACHE_IN_TESTS = False
_REASONING_LEAK_RE = re.compile(
    r"^\s*(?:the\s+user\s+wants\b|okay,\s*let(?:'s|\s+me)\b|let(?:'s|\s+me)\s+analyze\b|i\s+need\s+to\b|"
    r"first,\s*i\s+(?:need\s+to|should|will)\b|thinking\s+process\s*:)",
    re.IGNORECASE,
)


def _looks_like_reasoning_leak(text: str | None) -> bool:
    """Detects leaked English CoT preambles (e.g. 'The user wants a concise description...')."""
    if not text:
        return False
    return bool(_REASONING_LEAK_RE.search(text.strip()))


def _build_vision_cache_key(
    images_data: list[bytes],
    source: str,
    caption: str | None,
    is_video_storyboard: bool,
) -> str:
    h = hashlib.sha256()
    h.update(f"{source}|{int(bool(is_video_storyboard))}|{(caption or '').strip()}|".encode("utf-8"))
    for img_bytes in images_data:
        h.update(hashlib.sha256(img_bytes).digest())
    return h.hexdigest()


def _store_vision_cache(cache_key: str, result: str) -> None:
    if not result:
        return
    if result in ("error_api_exhausted", "error_413", "error_file_invalid"):
        return
    ttl = _VISION_SAFETY_CACHE_TTL_SEC if result == "safety_rejected" else _VISION_CACHE_TTL_SEC
    now = time.time()
    if len(_VISION_CACHE) >= _VISION_CACHE_MAX_ENTRIES:
        expired = [k for k, (_, exp) in _VISION_CACHE.items() if exp <= now]
        for k in expired:
            _VISION_CACHE.pop(k, None)
        if len(_VISION_CACHE) >= _VISION_CACHE_MAX_ENTRIES:
            oldest = sorted(_VISION_CACHE.items(), key=lambda it: it[1][1])[:max(1, _VISION_CACHE_MAX_ENTRIES // 4)]
            for k, _ in oldest:
                _VISION_CACHE.pop(k, None)
    _VISION_CACHE[cache_key] = (result, now + ttl)


def _get_pool_cooldown_until(pool, api_key: str, model_name: str | None = None) -> float:
    """Thread-safe lookup via TokenRotator's locked public helper (with mock fallback for unit tests)."""
    if isinstance(pool, TokenRotator):
        return float(pool.get_token_cooldown_until(api_key, model=model_name))
    getter = getattr(pool, "get_token_cooldown_until", None)
    if callable(getter):
        val = getter(api_key, model=model_name)
        if isinstance(val, (int, float)):
            return float(val)
    cd = 0.0
    cd_map = getattr(pool, "_cooldown_until", None)
    if isinstance(cd_map, dict):
        cd = max(cd, float(cd_map.get(api_key, 0.0) or 0.0))
    model_cd_map = getattr(pool, "_model_cooldown_until", None)
    if model_name and isinstance(model_cd_map, dict):
        cd = max(cd, float(model_cd_map.get((api_key, model_name), 0.0) or 0.0))
    return cd


def get_shared_vision_http_client(timeout: httpx.Timeout | None = None) -> httpx.AsyncClient:
    """Returns a loop-aware shared httpx.AsyncClient for Vision API calls."""
    global _SHARED_VISION_HTTP_CLIENT, _SHARED_VISION_HTTP_CLIENT_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if (
        _SHARED_VISION_HTTP_CLIENT is None
        or getattr(_SHARED_VISION_HTTP_CLIENT, "is_closed", False)
        or (
            current_loop is not None
            and _SHARED_VISION_HTTP_CLIENT_LOOP is not None
            and _SHARED_VISION_HTTP_CLIENT_LOOP is not current_loop
        )
    ):
        _SHARED_VISION_HTTP_CLIENT = httpx.AsyncClient(
            verify=True,
            trust_env=False,
            timeout=timeout or httpx.Timeout(
                GROQ_HTTP_TIMEOUT_SECONDS,
                connect=min(10.0, GROQ_HTTP_TIMEOUT_SECONDS),
                read=GROQ_HTTP_TIMEOUT_SECONDS,
                write=min(15.0, GROQ_HTTP_TIMEOUT_SECONDS),
                pool=5.0,
            ),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
        )
        _SHARED_VISION_HTTP_CLIENT_LOOP = current_loop
        try:
            from common.task_manager import register_http_client
            register_http_client(_SHARED_VISION_HTTP_CLIENT)
        except Exception:
            pass
    return _SHARED_VISION_HTTP_CLIENT


async def close_shared_vision_http_client() -> None:
    global _SHARED_VISION_HTTP_CLIENT, _SHARED_VISION_HTTP_CLIENT_LOOP
    client = _SHARED_VISION_HTTP_CLIENT
    _SHARED_VISION_HTTP_CLIENT = None
    _SHARED_VISION_HTTP_CLIENT_LOOP = None
    if client is not None and not getattr(client, "is_closed", False):
        try:
            await client.aclose()
        except Exception as e:
            logger.debug(f"Exception closing shared vision HTTP client: {e}")


def _env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


VISION_CONCURRENCY = max(1, _env_int("STOMCHAT_VISION_CONCURRENCY", 3))
GROQ_HTTP_TIMEOUT_SECONDS = max(5, _env_int("STOMCHAT_GROQ_HTTP_TIMEOUT_SECONDS", 30))
VISION_IMAGE_PREP_TIMEOUT_SECONDS = max(5, _env_int("STOMCHAT_VISION_IMAGE_PREP_TIMEOUT_SECONDS", 45))


def _get_vision_semaphore():
    global _VISION_SEMAPHORE, _VISION_SEMAPHORE_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _VISION_SEMAPHORE is None or _VISION_SEMAPHORE_LOOP != current_loop:
        _VISION_SEMAPHORE = asyncio.Semaphore(VISION_CONCURRENCY)
        _VISION_SEMAPHORE_LOOP = current_loop
    return _VISION_SEMAPHORE


def prepare_image_for_groq(file_path_or_bytes, max_size: int = 640):
    """
    Жесткий ресайз картинки (по умолчанию 640px), чтобы влезть в лимиты Groq + Base64
    и экономить TPD токены (не сжигать по 3000 токенов на картинку).
    """
    img = None
    try:
        Image.MAX_IMAGE_PIXELS = 16_000_000
        if file_path_or_bytes is None:
            return None, "Пустой файл"

        try:
            if isinstance(file_path_or_bytes, (str, Path)):
                if not os.path.exists(file_path_or_bytes) or os.path.getsize(file_path_or_bytes) <= 0:
                    return None, "Пустой файл"
                with Image.open(file_path_or_bytes) as source:
                    source.load()
                    img = source.convert('RGB') if source.mode != 'RGB' else source.copy()
            elif isinstance(file_path_or_bytes, (bytes, bytearray)):
                if len(file_path_or_bytes) == 0:
                    return None, "Пустые байты"
                with Image.open(io.BytesIO(file_path_or_bytes)) as source:
                    source.load()
                    img = source.convert('RGB') if source.mode != 'RGB' else source.copy()
            else:
                return None, "Неподдерживаемый тип входных данных"
        except Image.DecompressionBombError:
            logger.warning("💣 Decompression bomb detected in prepare_image_for_groq")
            return None, "Decompression bomb detected"
        except Exception as e:
            return None, f"Невалидный файл изображения: {e}"

        if max(img.size) > max_size:
            img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

        with io.BytesIO() as buffer:
            img.save(buffer, format="JPEG", quality=70, optimize=True)
            return buffer.getvalue(), None

    except Image.DecompressionBombError:
        logger.warning("💣 Decompression bomb detected in prepare_image_for_groq")
        return None, "Decompression bomb detected"
    except Exception as e:
        return None, f"Ошибка CPU обработки: {e}"
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass


NSFW_KEYWORDS = {
    # English (explicit only; mild anime words moved to SOFT_NSFW_KEYWORDS)
    "porn", "porno", "pornography", "nsfw", "hentai", "r18", "r-18", "xxx", "nude", "nudity", "naked",
    "erotic", "erotica", "sex", "sexual", "explicit", "boobs", "breast", "breasts", "tits",
    "pussy", "dick", "penis", "vagina", "fap", "blowjob", "handjob", "dildo",
    "orgasm", "anal", "bdsm", "upskirt", "topless", "bottomless", "lewd",
    "loli", "lolicon", "shota", "shotacon", "ahegao", "oppai", "futanari",
    # Russian
    "порно", "порнуха", "хентай", "хентайчик", "эротика", "секс", "сиськи", "грудь", "член",
    "хуй", "пизда", "вагина", "обнаженка", "обнаженный", "голая", "голый", "нюдс", "нюдсы",
    "дрочка", "дрочить", "минет", "куни", "анал", "эрекция", "оргазм",
    "лоли", "лоликон", "шота", "ахегао", "оппай", "футанари",
}

# Benign/mild anime & fashion terms that Gemini with BLOCK_NONE handles without skipping Gemini
SOFT_NSFW_KEYWORDS = {
    "ecchi", "lingerie",
}

# Unicode-aware alphanumeric boundaries that treat '_', '-', '/', '.' as separators
# (matches '/uploads/porno_pic.jpg' while blocking 'analysis'/'analog'/'canal'/'unisex'/'страх')
_NSFW_STEM_PATTERNS = (
    r"(?<![^\W_])masturbat[a-z]*(?![^\W_])",
    r"(?<![^\W_])трах(?:а[а-яё]*|н[уи][а-яё]*|ом)?(?![^\W_])",
    r"(?<![^\W_])шлюх(?:а|и|у|е|ой|ами|ах)?(?![^\W_])",
    r"(?<![^\W_])анальн[а-яё]*(?![^\W_])",
)

_NSFW_EXACT_RE = re.compile(
    r"(?<![^\W_])(?:" + "|".join(re.escape(kw) for kw in sorted(NSFW_KEYWORDS, key=len, reverse=True)) + r")(?![^\W_])",
    re.IGNORECASE,
)
_NSFW_STEM_RE = re.compile("|".join(_NSFW_STEM_PATTERNS), re.IGNORECASE)


def detect_high_skin_ratio(img_bytes: bytes, threshold: float = 0.35) -> bool:
    """
    Быстрая микросекундная эвристика доли телесных пикселей в цветовом пространстве YCbCr.
    Используется для защиты Gemini API ключей от сжигания ошибкой PROHIBITED_CONTENT.
    """
    if not img_bytes:
        return False
    try:
        with Image.open(io.BytesIO(img_bytes)) as img:
            img = img.convert("YCbCr")
            img = img.resize((64, 64), Image.Resampling.BOX)
            pixels = img.getdata()
            skin_count = 0
            total = len(pixels)
            for _, cb, cr in pixels:
                if 80 <= cb <= 125 and 133 <= cr <= 173:
                    skin_count += 1
            return (skin_count / total) >= threshold
    except Exception:
        return False


def _detect_image_mime(data: bytes) -> str:
    """Определяет точный MIME-тип изображения по сигнатуре первых байт."""
    if not data or len(data) < 4:
        return "image/jpeg"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _matches_nsfw_text(text: str) -> bool:
    return bool(_NSFW_EXACT_RE.search(text) or _NSFW_STEM_RE.search(text))


def is_nsfw_text(caption: str | None = None, file_paths: list | str | None = None) -> bool:
    """Проверяет наличие явных NSFW/порно ключевых слов по границам слов в тексте или именах файлов."""
    if caption and _matches_nsfw_text(caption):
        return True

    if file_paths:
        fps = [file_paths] if isinstance(file_paths, (str, Path)) else file_paths
        for fp in fps:
            if _matches_nsfw_text(str(fp)):
                return True
    return False


def is_nsfw_content(
    caption: str | None = None,
    file_paths: list | str | None = None,
    images_data: list[bytes] | None = None,
) -> bool:
    """
    Определяет, содержит ли запрос порно/NSFW элементы (по описанию, имени файла или изображению).
    """
    if is_nsfw_text(caption=caption, file_paths=file_paths):
        return True

    if images_data:
        for b in images_data:
            if detect_high_skin_ratio(b, threshold=0.45):
                return True

    return False


GEMINI_SAFETY_CATEGORIES = [
    "HARM_CATEGORY_HARASSMENT",
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
    "HARM_CATEGORY_CIVIC_INTEGRITY",
]


def _build_gemini_safety_settings(threshold: str = "BLOCK_NONE"):
    return [{"category": cat, "threshold": threshold} for cat in GEMINI_SAFETY_CATEGORIES]


async def _call_gemini_native(
    http_client: httpx.AsyncClient,
    model_name: str,
    api_key: str,
    prompt_text: str,
    images_data: list[bytes],
    timeout: float = 60.0,
    source: str = "SITE",
) -> tuple[str | None, str | None]:
    """
    Вызывает нативный REST API Gemini (generateContent).
    Передает safetySettings: BLOCK_NONE (с fallback на BLOCK_ONLY_HIGH при 400 ошибке)
    и responseMimeType: "application/json".
    Возвращает (content_text, finish_reason).
    """
    parts = [{"text": prompt_text}]
    for img_bytes in images_data:
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        mime = _detect_image_mime(img_bytes)
        parts.append({
            "inlineData": {
                "mimeType": mime,
                "data": b64
            }
        })

    model_name = VISION_MODEL_FALLBACKS.get(model_name, model_name)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    thresholds_to_try = ["BLOCK_NONE", "BLOCK_ONLY_HIGH"]
    last_resp = None
    use_thinking_low = model_name in (
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3-flash-preview",
        "gemini-helium",
    )
    for threshold in thresholds_to_try:
        gen_cfg = {
            "responseMimeType": "application/json",
            "temperature": 0.2,
        }
        if model_name.startswith("gemma-"):
            est_in = int(len(prompt_text) / 1.7) + (300 * len(images_data))
            if est_in > 13000:
                logger.info(f"ℹ️ [VISION] [{source}] Skipping {model_name}: est_in={est_in} > 13000 (16K TPM guard)")
                return None, "skipped_tpm_guard"
            gen_cfg["maxOutputTokens"] = max(1024, min(8192, 15500 - est_in))
        if use_thinking_low:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "low"}
        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": gen_cfg,
            "safetySettings": _build_gemini_safety_settings(threshold)
        }

        resp = await http_client.post(url, json=payload, headers=headers, timeout=timeout)
        last_resp = resp
        if resp.status_code == 400 and "thinkingConfig" in gen_cfg and "thinking" in resp.text.lower():
            use_thinking_low = False
            gen_cfg.pop("thinkingConfig", None)
            payload["generationConfig"] = gen_cfg
            resp = await http_client.post(url, json=payload, headers=headers, timeout=timeout)
            last_resp = resp
        if resp.status_code == 400:
            if "prohibited" in resp.text.lower() or "safety" in resp.text.lower():
                logger.warning(f"🚫 [VISION] [{source}] Gemini 400 PROHIBITED_CONTENT: {resp.text[:120]}")
                return None, "safety"
            if threshold == "BLOCK_NONE":
                logger.warning(f"⚠️ [VISION] [{source}] Gemini 400 with BLOCK_NONE ({resp.text[:120]}). Retrying with BLOCK_ONLY_HIGH...")
                continue
        break

    if last_resp is None:
        raise RuntimeError("No response received from Gemini REST API")

    if last_resp.status_code != 200:
        if last_resp.status_code == 400 and ("prohibited" in last_resp.text.lower() or "safety" in last_resp.text.lower()):
            logger.warning(f"🚫 [VISION] [{source}] Gemini 400 PROHIBITED_CONTENT: {last_resp.text[:120]}")
            return None, "safety"
        last_resp.raise_for_status()

    data = last_resp.json()
    prompt_feedback = data.get("promptFeedback") or {}
    block_reason = prompt_feedback.get("blockReason")
    if block_reason:
        logger.warning(f"⚠️ [VISION] [{source}] Gemini prompt blocked: {block_reason}")
        return None, "safety"

    for sr in prompt_feedback.get("safetyRatings") or []:
        if sr.get("blocked") is True:
            logger.warning(f"⚠️ [VISION] [{source}] Gemini prompt blocked by safety rating: {sr.get('category')}")
            return None, "safety"

    candidates = data.get("candidates") or []
    if not candidates:
        return None, "empty_response"

    candidate = candidates[0]
    finish_reason = (candidate.get("finishReason") or "").lower()
    content_obj = candidate.get("content") or {}
    parts_resp = content_obj.get("parts") or []
    text_content = ""
    for p in parts_resp:
        if isinstance(p, dict) and p.get("thought") is not True and "text" in p:
            text_content += str(p["text"])
    text_content = text_content.strip() or None

    for sr in candidate.get("safetyRatings") or []:
        if sr.get("blocked") is True:
            logger.warning(f"⚠️ [VISION] [{source}] Gemini candidate blocked by safety rating: {sr.get('category')}")
            return text_content, "safety"

    if finish_reason in ("safety", "content_filter", "image_safety", "prohibited_content", "blocklist") or (finish_reason == "other" and not text_content):
        return text_content, "safety"

    return text_content, finish_reason or "stop"


# Per-provider timestamps moved to module-level dict above

def _extract_retry_after_seconds(err_str: str, default_sec: float = 30.0) -> float:
    """Извлекает длительность ожидания из текста ошибки rate-limit (например, 'try again in 3m45s')."""
    m_h = re.search(r'try again in (?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+(?:\.\d+)?)\s*s)?', err_str)
    if m_h and any(m_h.groups()):
        h = float(m_h.group(1) or 0)
        m = float(m_h.group(2) or 0)
        s = float(m_h.group(3) or 0)
        total = h * 3600.0 + m * 60.0 + s
        if total > 0:
            return total + 5.0
    m_simple = re.search(r'try again in (\d+(?:\.\d+)?)\s*(s|m|h)?', err_str)
    if m_simple:
        val = float(m_simple.group(1))
        unit = m_simple.group(2)
        if unit == 'h': return val * 3600.0 + 5.0
        if unit == 'm': return val * 60.0 + 5.0
        return val + 5.0
    return default_sec


_STORYBOARD_JUNK_TAGS = frozenset({
    "collage",
    "4panel",
    "four_panel",
    "4_panel",
    "four_panels",
    "multiple_views",
    "multi_view",
    "four_views",
    "grid_view",
    "split_view",
    "split_screen",
    "contact_sheet",
    "tiles",
    "quad",
    "2x2",
    "storyboard",
    "montage",
    "grid",
    "photo_collage",
    "4_panels",
    "multi_panel",
})

_SB_COLLAGE_NOUN = r"(?:видеоколлаж[а-яё]*|фотоколлаж[а-яё]*|коллаж[а-яё]*|сетк[а-яё]+|раскадровк[а-яё]+|мультипанел[а-яё]+)"
_SB_GRID_SPEC = r"(?:\s+(?:2\s*[xх×]\s*2|2\s*на\s*2))?"
_SB_FRAME_TAIL = (
    r"(?:\s+из\s+(?:4|четыр[её]х|четыре|нескольких)\s+"
    r"(?:кадров|фотографий|фото|снимков|панелей|изображений|скриншотов)"
    r"(?:\s+(?:видео(?:записи|ролика)?|одного\s+видео))?"
    r"(?:(?:,\s*выполненн[а-яё]+)?\s+(?:в\s+формате|в\s+виде\s+сетки)\s+2\s*[xх×]\s*2|\s*\(2\s*[xх×]\s*2\))?"
    r")?"
)
_SB_INTRO = (
    r"(?:(?:на\s+(?:(?:данном|этом|представленном)\s+)?)?изображени[ие]\s+"
    r"(?:представлен[аоы]?|представляет\s+собой|содержит|показан[аоы]?|изображ[её]н[аоы]?|мы\s+видим)\s+"
    r"|(?:это|данное\s+изображение)\s*(?:—|–|-|:)?\s*(?:представляет\s+собой\s+)?"
    r"|перед\s+нами\s+)?"
)
_SB_CORE = _SB_INTRO + _SB_COLLAGE_NOUN + _SB_GRID_SPEC + _SB_FRAME_TAIL
_SB_ON_COLLAGE = rf"на\s+(?:(?:данном|этом|представленном)\s+)?{_SB_COLLAGE_NOUN}{_SB_GRID_SPEC}{_SB_FRAME_TAIL}"
_SB_THIS_COLLAGE = rf"(?:(?:данн|эт)[а-яё]+\s+)?{_SB_COLLAGE_NOUN}{_SB_GRID_SPEC}{_SB_FRAME_TAIL}"
_SB_FOUR_FRAMES = (
    r"(?:4|четыр[её]х|четыре)\s+"
    r"(?:кадр[а-яё]*|панел[а-яё]*|снимк[а-яё]*|скриншот[а-яё]*|част[а-яё]*|секци[а-яё]*|фрагмент[а-яё]*)"
    r"(?:\s+(?:из\s+видео(?:записи|ролика)?|видео(?:записи|ролика)?|одного\s+видео))?"
)
_SB_MERGED_SHOTS = (
    r"(?:(?:на\s+(?:(?:данном|этом|представленном)\s+)?)?изображени[ие]\s+"
    r"(?:представлен[аоы]?|представляет\s+собой|содержит|показан[аоы]?|мы\s+видим)\s+)?"
    r"(?:скриншот[а-яё]*|кадр[а-яё]*|снимк[а-яё]*)\s+"
    r"(?:из\s+видео(?:записи|ролика)?|одного\s+видео)"
    r"(?:\s*,\s*объедин[её]нн[а-яё]*(?:\s+в\s+(?:единый\s+|один\s+|одну\s+)?(?:коллаж|видеоколлаж|сетку|раскадровку|изображение|картинку|панель|4\s+панели|четыре\s+панели)(?:\s+2\s*[xх×]\s*2)?)?)?"
)
_SB_SPLIT_IMAGE = (
    r"(?:данн[а-яё]+\s+|эт[а-яё]+\s+)?(?:изображени[ея]|картинка|фотография|фото)\s+"
    r"разделен[аоы]?\s+на\s+(?:4|четыре|четыр[её]х|несколько)\s+"
    r"(?:част[а-яё]*|секци[а-яё]*|панел[а-яё]*|кадр[а-яё]*|квадрат[а-яё]*|сегмент[а-яё]*|блоков|окна|окон)"
    r"(?:\s+(?:в\s+формате|в\s+виде\s+сетки)\s+2\s*[xх×]\s*2|\s*\(2\s*[xх×]\s*2\))?"
)

_STORYBOARD_PARTICIPLE_REPLACEMENTS = (
    ("демонстрирующ", "Видео демонстрирует "),
    ("показывающ", "Видео показывает "),
    ("отображающ", "Видео отображает "),
    ("иллюстрирующ", "Видео иллюстрирует "),
    ("содержащ", "Видео содержит "),
    ("запечатлевш", "Видео запечатлевает "),
)

_STORYBOARD_DESC_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"^\s*{_SB_SPLIT_IMAGE}\s*,\s*(?:(?:на|в)\s+кажд(?:ой|ом)(?:\s+из\s+которых)?|(?:на|в)\s+котор(?:ых|ом)|где)\s+(?:(?:показано|видно|запечатлено)\s*,\s*как\s+)?",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*{_SB_SPLIT_IMAGE}\s*,\s*(?:показывающ|демонстрирующ|отображающ|иллюстрирующ|содержащ)[а-яё]*\s*,\s*как\s+",
            re.IGNORECASE,
        ),
        "",
    ),
    *(
        (
            re.compile(rf"^\s*{_SB_SPLIT_IMAGE}\s*,\s*{stem}[а-яё]*\s+", re.IGNORECASE),
            replacement,
        )
        for stem, replacement in _STORYBOARD_PARTICIPLE_REPLACEMENTS
    ),
    (
        re.compile(
            rf"^\s*{_SB_SPLIT_IMAGE}\s+((?:с|со)\s+)",
            re.IGNORECASE,
        ),
        r"Видеозапись \1",
    ),
    (
        re.compile(rf"^\s*{_SB_SPLIT_IMAGE}\s*[,.:;—–-]+\s*", re.IGNORECASE),
        "",
    ),
    (
        re.compile(rf"^\s*{_SB_SPLIT_IMAGE}\s*\.?\s*$", re.IGNORECASE),
        "",
    ),
    (
        re.compile(
            rf"^\s*{_SB_MERGED_SHOTS}\s*,\s*(?:на\s+котор(?:ых|ом)|где)\s+(?:(?:показано|видно|запечатлено)\s*,\s*как\s+)?",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*{_SB_MERGED_SHOTS}\s*[,]?\s*(показыва)ют\s+",
            re.IGNORECASE,
        ),
        r"Видео \1ет ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_MERGED_SHOTS}\s*[,]?\s*(демонстриру)ют\s+",
            re.IGNORECASE,
        ),
        r"Видео \1ет ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_MERGED_SHOTS}\s*[,]?\s*(отобража)ют\s+",
            re.IGNORECASE,
        ),
        r"Видео \1ет ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_MERGED_SHOTS}\s*[,]?\s*(иллюстриру)ют\s+",
            re.IGNORECASE,
        ),
        r"Видео \1ет ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_MERGED_SHOTS}\s*[,]?\s*(содерж)ат\s+",
            re.IGNORECASE,
        ),
        r"Видео \1ит ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_MERGED_SHOTS}\s*[,]?\s*изображают\s+",
            re.IGNORECASE,
        ),
        "Видео показывает ",
    ),
    (
        re.compile(rf"^\s*{_SB_MERGED_SHOTS}\s*[,.:;—–-]+\s*", re.IGNORECASE),
        "",
    ),
    (
        re.compile(rf"^\s*{_SB_MERGED_SHOTS}\s*\.?\s*$", re.IGNORECASE),
        "",
    ),
    (
        re.compile(
            rf"^\s*(?:это\s+|перед\s+нами\s+)?{_SB_FOUR_FRAMES}\s*,\s*(?:(?:на|в)\s+котор(?:ых|ом)|где)\s+(?:(?:показано|видно|запечатлено)\s*,\s*как\s+)?",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*(?:это\s+|перед\s+нами\s+)?{_SB_FOUR_FRAMES}\s*[,.:;—–-]+\s+",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*на\s+(?:(?:этих|данных|представленных)\s+)?{_SB_FOUR_FRAMES}\s*,\s*(?:(?:на|в)\s+котор(?:ых|ом)|где)\s+(?:(?:показано|видно|запечатлено)\s*,\s*как\s+)?",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*на\s+(?:(?:этих|данных|представленных)\s+)?{_SB_FOUR_FRAMES}\s+(?:показано|видно|запечатлено)\s*,\s*как\s+",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*на\s+(?:(?:этих|данных|представленных)\s+)?{_SB_FOUR_FRAMES}\s*[,.:;—–-]?\s+",
            re.IGNORECASE,
        ),
        "На видео ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_CORE}\s*,\s*(?:на\s+котор(?:ых|ом)|где)\s+(?:(?:показано|видно|запечатлено)\s*,\s*как\s+)?",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*{_SB_CORE}\s*,\s*(?:демонстрирующ|показывающ|отображающ|иллюстрирующ|содержащ|запечатлевш)[а-яё]*\s*,\s*как\s+",
            re.IGNORECASE,
        ),
        "",
    ),
    *(
        (
            re.compile(rf"^\s*{_SB_CORE}\s*,\s*{stem}[а-яё]*\s+", re.IGNORECASE),
            replacement,
        )
        for stem, replacement in _STORYBOARD_PARTICIPLE_REPLACEMENTS
    ),
    (
        re.compile(
            rf"^\s*{_SB_CORE}\s*,\s*представляющ[а-яё]*\s+собой\s+",
            re.IGNORECASE,
        ),
        "Видео представляет собой ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_CORE}\s+(?!из\s+(?:4|четыр[её]х|четыре|нескольких)\s+(?:кадров|фотографий|фото|снимков|панелей|изображений|скриншотов))((?:с|со|в|во|на|по|из|от|об?)\s+)",
            re.IGNORECASE,
        ),
        r"Видеозапись \1",
    ),
    (
        re.compile(
            rf"^\s*{_SB_ON_COLLAGE}\s*,\s*(?:на\s+котор(?:ых|ом)|где)\s+(?:(?:показано|видно|запечатлено)\s*,\s*как\s+)?",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*{_SB_ON_COLLAGE}\s+(?:показано|видно|запечатлено)\s*,\s*как\s+",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        re.compile(
            rf"^\s*{_SB_ON_COLLAGE}\s*[,.:;—–-]?\s+",
            re.IGNORECASE,
        ),
        "На видео ",
    ),
    (
        re.compile(
            rf"^\s*{_SB_THIS_COLLAGE}\s+(показывает|демонстрирует|содержит|отображает|представляет\s+собой|иллюстрирует|запечатлевает)\s+",
            re.IGNORECASE,
        ),
        r"Видео \1 ",
    ),
    (
        re.compile(rf"^\s*{_SB_CORE}\s*(?:[,.:;—–-]+\s*|\s+)", re.IGNORECASE),
        "",
    ),
    (
        re.compile(rf"^\s*{_SB_CORE}\s*\.?\s*$", re.IGNORECASE),
        "",
    ),
)


def _scrub_video_storyboard_artifacts(tags_str: str, desc_str: str) -> tuple[str, str]:
    """Removes 2x2 storyboard/collage tags and leading Russian collage boilerplate for video inputs."""
    kept_tags: list[str] = []
    for raw_tag in (tags_str or "").split(","):
        tag = raw_tag.strip()
        if not tag:
            continue
        norm = re.sub(r"[\s\-]+", "_", tag.lower()).replace("×", "x")
        if norm in _STORYBOARD_JUNK_TAGS:
            continue
        kept_tags.append(tag)
    clean_tags = ", ".join(kept_tags) if kept_tags else "video"

    clean_desc = (desc_str or "").strip()
    if clean_desc:
        matched_rule = False
        for pattern, replacement in _STORYBOARD_DESC_RULES:
            new_desc, count = pattern.subn(replacement, clean_desc, count=1)
            if count:
                matched_rule = True
                clean_desc = new_desc
                break
        if matched_rule:
            clean_desc = re.sub(r"^[\s,:;—–\-]+", "", clean_desc).strip()
            if not clean_desc:
                clean_desc = "Видеозапись."
            else:
                clean_desc = clean_desc[0].upper() + clean_desc[1:]

    return clean_tags, clean_desc


async def describe_image(
    file_paths,
    caption: str = None,
    is_passive: bool = False,
    source: str = "SITE",
    is_video_storyboard: bool = False,
) -> str:
    """Анализирует изображение(я) через каскад Vision (Gemini 3.1 -> Gemini 2.5 -> Gemini 3.5 -> Qwen 3.8 -> Qwen 3.6)."""
    global _GLOBAL_GEMINI_LAST_CALL, _GLOBAL_GROQ_LAST_CALL, GROQ_COOLDOWN_UNTIL

    if isinstance(file_paths, str):
        file_paths = [file_paths]

    logger.info(f"🖼 [VISION] [{source}] Starting image analysis for {len(file_paths)} image(s) (caption='{caption or ''}')")

    # Prepare images BEFORE acquiring the Vision semaphore so duplicate/cached reposts return without blocking API slots.
    image_urls = []
    images_data = []
    try:
        for fp in file_paths:
            resized_bytes, error = await prepare_image_for_analysis(
                fp,
                timeout=VISION_IMAGE_PREP_TIMEOUT_SECONDS,
            )
            if not error and resized_bytes:
                image_urls.append(f"data:image/jpeg;base64,{base64.b64encode(resized_bytes).decode('utf-8')}")
                images_data.append(resized_bytes)
    except Exception as prep_err:
        logger.error(f"❌ [VISION] [{source}] Critical error preparing image: {prep_err}", exc_info=True)
        return "error_api_exhausted"

    if not image_urls:
        logger.error(f"❌ [VISION] [{source}] Ошибка подготовки фото: ни одно фото не удалось обработать.")
        return "error_file_invalid"

    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST")) and not _USE_CACHE_IN_TESTS
    cache_key: str | None = None
    if not in_test:
        cache_key = _build_vision_cache_key(images_data, source, caption, is_video_storyboard)
        cached = _VISION_CACHE.get(cache_key)
        if cached and time.time() < cached[1]:
            logger.info(f"⚡ [VISION] [{source}] Cache hit for image hash {cache_key[:8]}.")
            return cached[0]
        in_flight_fut = _VISION_IN_FLIGHT.get(cache_key)
        if in_flight_fut is not None and not in_flight_fut.done():
            try:
                fut_loop = in_flight_fut.get_loop()
                cur_loop = asyncio.get_running_loop()
            except Exception:
                fut_loop, cur_loop = None, None
            if fut_loop is cur_loop and fut_loop is not None:
                logger.info(f"⚡ [VISION] [{source}] Coalescing in-flight call for hash {cache_key[:8]}.")
                return await asyncio.shield(in_flight_fut)

    my_fut = None
    if cache_key and not in_test:
        try:
            my_fut = asyncio.get_running_loop().create_future()
            _VISION_IN_FLIGHT[cache_key] = my_fut
        except Exception:
            my_fut = None

    final_result = "error_api_exhausted"
    leader_exc: BaseException | None = None
    leader_cancelled = False
    try:
        async with _get_vision_semaphore():
            if cache_key and not in_test:
                cached = _VISION_CACHE.get(cache_key)
                if cached and time.time() < cached[1]:
                    final_result = cached[0]
                    return final_result

            context = f" Context from the author: '{caption}'." if caption else ""
            storyboard_note = ""
            if is_video_storyboard:
                storyboard_note = (
                    "IMPORTANT — VIDEO STORYBOARD INPUT:\n"
                    "This image is a 2x2 keyframe storyboard sampled sequentially across ONE single video "
                    "(top-left ~10%, top-right ~35%, bottom-left ~65%, bottom-right ~85% of duration). "
                    "It is NOT a photo collage, split-screen, or 4-panel meme. "
                    "Describe the video itself — subjects, setting, visual style, and action progression over time — in natural Russian. "
                    "NEVER mention \"коллаж\", \"4 кадра\", \"четыре кадра\", \"четыре панели\", \"split_screen\", \"2x2\", or separate photographs/panels. "
                    "Include the tag 'video' and do NOT output layout tags such as collage, 4panel, four_panel, multiple_views, multi_view, four_views, grid_view, split_view, split_screen, contact_sheet, tiles, quad, 2x2, storyboard, montage, grid, photo_collage, 4_panels, multi_panel.\n\n"
                )
            system_prompt = (
                f"You are an objective visual cataloging and archiving engine analyzing imageboard media.{context}\n"
                f"Your task is to provide an accurate, clinical, and neutral description in Russian (3-6 sentences) and standard booru tags for archival categorization.\n\n"
                f"GUIDELINES:\n"
                f"1. SUBJECT & ANATOMY: Objectively document characters, anatomy, physical attributes, poses, clothing, or exposure with clinical accuracy and neutral terminology (e.g. nudity, anatomy, swimwear, underwear).\n"
                f"2. ACTION & INTERACTION: Record actions, interactions between subjects, postures, and spatial composition factually without sensationalism.\n"
                f"3. VIOLENCE & DAMAGE: Clinically record any visible injuries, blood, weapons, execution, throat-cutting, or conflict neutrally as archival documentation. If real human violence/execution occurs in real footage, tag 'real_life' and specific clinical tags (e.g. 'execution', 'beheading', 'throat_slit', 'blood', 'corpse').\n"
                f"4. TEXT & INSCRIPTIONS: Transcribe visible text, captions, chat logs, or watermarks in quotation marks: \"...\". Note meme formats or cultural context if recognized (e.g. 'meme', 'wojak', 'soyjak').\n"
                f"5. STYLE & MEDIUM: Identify the medium precisely (e.g., photograph, video_frame, 2D digital art, anime illustration, 3D render, video_game screenshot, sculpture/statue, historical photograph, manga scan) and ALWAYS include tags distinguishing statues/monuments ('statue', 'sculpture', 'bronze', 'monument'), historical archival photos ('historical', 'black_and_white'), memes ('meme', 'cartoon'), or video games ('video_game', 'screenshot', '3d', 'cgi') when applicable.\n\n"
                f"{storyboard_note}"
                f"OUTPUT FORMAT (STRICT JSON ONLY):\n"
                f"{{\n"
                f"  \"tags\": \"1girl, solo, anime, blonde_hair, swimsuit, outdoors, day, text\",\n"
                f"  \"description\": \"Объективное клиническое описание изображения на русском языке с перечислением композиции, персонажей, деталей окружения и текста.\"\n"
                f"}}\n"
                f"Do not wrap in markdown (```). Output ONLY the raw JSON object."
            )
            # Vision cascade: Gemini Flash prioritized for SFW TAGGER and user/site inspection
            # (12 Gemini keys vs 7 shared Groq keys — keeps Groq quota free for Cyberchad).
            # High-skin-ratio TAGGER images route Groq-first to protect Gemini keys and avoid terminal safety_rejected.
            high_skin_tagger = False
            if source == "TAGGER":
                for img_bytes in images_data:
                    try:
                        if detect_high_skin_ratio(img_bytes, threshold=0.45):
                            high_skin_tagger = True
                            break
                    except Exception:
                        pass
            if source == "TAGGER":
                if high_skin_tagger:
                    logger.info(
                        f"🔞 [VISION] [{source}] High skin ratio detected; routing Groq-first to protect Gemini keys."
                    )
                    models_cascade = [
                        ("qwen/qwen3.8-27b", "groq"),
                        ("gemini-3.1-flash-lite", "gemini"),
                        ("gemini-3.5-flash-lite", "gemini"),
                        ("gemini-4-hydrogen", "gemini"),
                        ("gemini-3.8-flash", "gemini"),
                        ("gemini-3.6-flash", "gemini"),
                        ("gemini-3-flash-preview", "gemini"),
                        ("gemini-helium", "gemini"),
                    ]
                else:
                    models_cascade = [
                        ("gemini-3.1-flash-lite", "gemini"),
                        ("gemini-3.5-flash-lite", "gemini"),
                        ("gemini-4-hydrogen", "gemini"),
                        ("gemini-3.8-flash", "gemini"),
                        ("gemini-3.6-flash", "gemini"),
                        ("gemini-3-flash-preview", "gemini"),
                        ("gemini-helium", "gemini"),
                        ("qwen/qwen3.8-27b", "groq"),
                    ]
            else:
                models_cascade = [
                    ("gemini-3.1-flash-lite", "gemini"),
                    ("gemini-3.5-flash-lite", "gemini"),
                    ("gemini-4-hydrogen", "gemini"),
                    ("gemini-3.8-flash", "gemini"),
                    ("qwen/qwen3.8-27b", "groq"),
                    ("gemini-3.6-flash", "gemini"),
                    ("gemini-3-flash-preview", "gemini"),
                    ("gemini-helium", "gemini"),
                ]

            skip_gemini_models = False
            skip_groq_models = False

            explicit_nsfw_text = is_nsfw_text(caption=caption, file_paths=file_paths)

            if explicit_nsfw_text:
                skip_gemini_models = True
                logger.info(f"🔞 [VISION] [{source}] Explicit NSFW text keywords detected. Skipping Gemini models to prevent PROHIBITED_CONTENT key bans.")

            permanent_model_failures = 0
            had_safety_block = False

            timeout = httpx.Timeout(
                GROQ_HTTP_TIMEOUT_SECONDS,
                connect=min(10.0, GROQ_HTTP_TIMEOUT_SECONDS),
                read=GROQ_HTTP_TIMEOUT_SECONDS,
                write=min(15.0, GROQ_HTTP_TIMEOUT_SECONDS),
                pool=5.0,
            )

            # Lazily prepare images for Groq only if/when the Groq fallback branch runs
            groq_image_urls: list[str] | None = None

            prompt_text = system_prompt + "\nDo NOT generate thinking tags or reasoning. Output only JSON immediately."

            with contextlib.nullcontext(get_shared_vision_http_client(timeout=timeout)) as http_client:
                provider_model_counts: dict[str, int] = {}
                for _rm, _pv in models_cascade:
                    provider_model_counts[_pv] = provider_model_counts.get(_pv, 0) + 1
                provider_exhausted_models: dict[str, set[str]] = {}

                for raw_model_name, provider in models_cascade:
                    model_name = VISION_MODEL_FALLBACKS.get(raw_model_name, raw_model_name)
                    if time.time() < _MODEL_503_COOLDOWN.get(model_name, 0.0) or time.time() < _MODEL_404_COOLDOWN.get(model_name, 0.0):
                        logger.debug(f"ℹ️ [VISION] [{source}] Model {model_name} in cooldown, skipping.")
                        provider_exhausted_models.setdefault(provider, set()).add(model_name)
                        continue
                    if provider == "gemini" and skip_gemini_models:
                        continue
                    if provider == "groq" and skip_groq_models:
                        continue

                    pool = google_pool if provider == "gemini" else groq_pool

                    # Check global provider cooldown before acquiring keys
                    now = time.time()
                    provider_last = _GLOBAL_GEMINI_LAST_CALL if provider == "gemini" else _GLOBAL_GROQ_LAST_CALL
                    if provider_last > now + 10.0:
                        logger.debug(f"ℹ️ [VISION] [{source}] {provider} globally cooling down ({(provider_last - now):.1f}s left). Skipping.")
                        if provider == "gemini":
                            skip_gemini_models = True
                        else:
                            skip_groq_models = True
                        continue

                    keys = pool.get_all_active_tokens()
                    if not keys:
                        continue

                    # Fast pre-check: if ALL keys for this (provider, model_name) have cooldown > now + 15.0,
                    # skip this model (and halt provider only if all its cascade models are exhausted).
                    all_penalized = all(
                        max(
                            _LAST_VISION_CALL_TIME.get(k, 0.0),
                            _LAST_VISION_MODEL_CALL.get((k, model_name), 0.0),
                            _get_pool_cooldown_until(pool, k, model_name),
                        ) > now + 15.0
                        for k in keys
                    )
                    if all_penalized:
                        min_cd = min(
                            max(
                                _LAST_VISION_CALL_TIME.get(k, 0.0),
                                _LAST_VISION_MODEL_CALL.get((k, model_name), 0.0),
                                _get_pool_cooldown_until(pool, k, model_name),
                            )
                            for k in keys
                        )
                        provider_exhausted_models.setdefault(provider, set()).add(model_name)
                        all_provider_models_exhausted = (
                            len(provider_exhausted_models[provider]) >= provider_model_counts.get(provider, 1)
                        )
                        if all_provider_models_exhausted and min_cd > now + 15.0:
                            async with _get_key_rate_lock():
                                if provider == "groq":
                                    _GLOBAL_GROQ_LAST_CALL = max(_GLOBAL_GROQ_LAST_CALL, min(min_cd, now + 300.0))
                                else:
                                    _GLOBAL_GEMINI_LAST_CALL = max(_GLOBAL_GEMINI_LAST_CALL, min(min_cd, now + 180.0))
                        logger.info(f"ℹ️ [VISION] [{source}] All keys for {provider} ({model_name}) are in cooldown. Skipping model.")
                        if all_provider_models_exhausted:
                            if provider == "groq":
                                skip_groq_models = True
                            else:
                                skip_gemini_models = True
                        continue

                    available_keys = list(keys)
                    random.shuffle(available_keys)

                    consecutive_429 = 0
                    model_timeouts = 0
                    while available_keys:
                        selected_key = None
                        sleep_time = 0.0

                        async with _get_key_rate_lock():
                            now = time.time()
                            provider_last = _GLOBAL_GEMINI_LAST_CALL if provider == "gemini" else _GLOBAL_GROQ_LAST_CALL
                            global_wait = max(0.0, provider_last - now)
                            if global_wait > 10.0:
                                logger.warning(f"⚠️ [VISION] [{source}] {provider} is in cooldown ({global_wait:.1f}s remaining). Skipping {provider} models.")
                                if provider == "gemini":
                                    skip_gemini_models = True
                                else:
                                    skip_groq_models = True
                                break
                            eff_now = now + global_wait

                            # PASS 1: Try to find a completely free key (no sleep beyond global_wait)
                            for api_key in available_keys:
                                pool_cd = _get_pool_cooldown_until(pool, api_key, model_name)
                                last_call = max(
                                    _LAST_VISION_CALL_TIME.get(api_key, 0.0),
                                    _LAST_VISION_MODEL_CALL.get((api_key, model_name), 0.0),
                                    pool_cd,
                                )
                                if last_call > eff_now + 15.0:
                                    continue
                                if eff_now >= last_call:
                                    selected_key = api_key
                                    sleep_time = global_wait
                                    _LAST_VISION_CALL_TIME[api_key] = eff_now + 3.0
                                    if provider == "gemini":
                                        _GLOBAL_GEMINI_LAST_CALL = max(_GLOBAL_GEMINI_LAST_CALL, min(eff_now + 0.25, time.time() + 1.5))
                                    else:
                                        _GLOBAL_GROQ_LAST_CALL = max(_GLOBAL_GROQ_LAST_CALL, min(eff_now + 0.25, time.time() + 1.5))
                                    break

                            # PASS 2: Find key with the minimum wait time
                            if not selected_key:
                                best_key = None
                                min_wait = float('inf')
                                for api_key in available_keys:
                                    pool_cd = _get_pool_cooldown_until(pool, api_key, model_name)
                                    last_call = max(
                                        _LAST_VISION_CALL_TIME.get(api_key, 0.0),
                                        _LAST_VISION_MODEL_CALL.get((api_key, model_name), 0.0),
                                        pool_cd,
                                    )
                                    if last_call > eff_now + 15.0:
                                        continue
                                    wait_time = last_call - eff_now
                                    if 0 < wait_time < min_wait:
                                        min_wait = wait_time
                                        best_key = api_key
                                pass
                                if best_key:
                                    selected_key = best_key
                                    sleep_time = global_wait + min_wait
                                    _LAST_VISION_CALL_TIME[selected_key] = eff_now + min_wait + 3.0
                                    if provider == "gemini":
                                        _GLOBAL_GEMINI_LAST_CALL = max(_GLOBAL_GEMINI_LAST_CALL, min(eff_now + 0.25, time.time() + 1.5))
                                    else:
                                        _GLOBAL_GROQ_LAST_CALL = max(_GLOBAL_GROQ_LAST_CALL, min(eff_now + 0.25, time.time() + 1.5))

                        if not selected_key:
                            logger.warning(f"⚠️ [VISION] [{source}] All keys for {model_name} are penalized. Skipping model.")
                            provider_exhausted_models.setdefault(provider, set()).add(model_name)
                            if len(provider_exhausted_models[provider]) >= provider_model_counts.get(provider, 1):
                                if provider == "groq":
                                    skip_groq_models = True
                                else:
                                    skip_gemini_models = True
                            break

                        if sleep_time > 0:
                            await asyncio.sleep(sleep_time)

                        req_timeout = min(30.0, float(GROQ_HTTP_TIMEOUT_SECONDS)) if provider == "gemini" else float(GROQ_HTTP_TIMEOUT_SECONDS)
                        try:
                            content = None
                            finish_reason = None

                            if provider == "gemini":
                                content, finish_reason = await _call_gemini_native(
                                    http_client=http_client,
                                    model_name=model_name,
                                    api_key=selected_key,
                                    prompt_text=prompt_text,
                                    images_data=images_data,
                                    timeout=req_timeout,
                                    source=source,
                                )
                            else:
                                if groq_image_urls is None:
                                    groq_image_urls = []
                                    for img_bytes in images_data:
                                        # Reuse already-loaded JPEG bytes instead of re-reading file_paths from disk
                                        groq_bytes, g_err = await asyncio.to_thread(prepare_image_for_groq, img_bytes, 640)
                                        if not g_err and groq_bytes:
                                            b64_g = base64.b64encode(groq_bytes).decode("utf-8")
                                            groq_image_urls.append(f"data:image/jpeg;base64,{b64_g}")
                                        else:
                                            b64_g = base64.b64encode(img_bytes).decode("utf-8")
                                            groq_image_urls.append(f"data:image/jpeg;base64,{b64_g}")
                                client = AsyncOpenAI(
                                    api_key=selected_key,
                                    base_url="https://api.groq.com/openai/v1",
                                    http_client=http_client,
                                    max_retries=0,
                                    timeout=req_timeout,
                                )
                                content_arr = [{"type": "text", "text": prompt_text}]
                                for iu in groq_image_urls:
                                    content_arr.append({"type": "image_url", "image_url": {"url": iu}})

                                kwargs = {
                                    "model": model_name,
                                    "messages": [{"role": "user", "content": content_arr}],
                                    "max_tokens": 4096,
                                    "temperature": 0.2,
                                }
                                try:
                                    resp = await client.chat.completions.create(**kwargs)
                                except Exception as groq_req_err:
                                    ge_low = str(groq_req_err).lower()
                                    is_max_tok_400 = (
                                        ("400" in ge_low or "invalid" in ge_low or "bad request" in ge_low or "unsupported" in ge_low)
                                        and any(k in ge_low for k in ("max_tokens", "max_completion_tokens", "max completion tokens"))
                                    )
                                    if not is_max_tok_400:
                                        raise
                                    retry_kwargs = dict(kwargs)
                                    m_cap = re.search(
                                        r"(?:less than or equal to|<=|at most|maximum[^0-9]{0,20}|exceeds[^0-9]{0,20})\s*(\d+)",
                                        ge_low,
                                    )
                                    if (
                                        m_cap
                                        and 1 <= int(m_cap.group(1)) < kwargs["max_tokens"]
                                        and not any(u in ge_low for u in ("unsupported", "unknown", "unrecognized", "not allowed"))
                                    ):
                                        retry_kwargs["max_tokens"] = int(m_cap.group(1))
                                    else:
                                        retry_kwargs.pop("max_tokens", None)
                                    logger.warning(
                                        f"⚠️ [VISION] [{source}] Groq 400 max_tokens on {model_name} ({str(groq_req_err)[:120]}); "
                                        f"retrying with max_tokens={retry_kwargs.get('max_tokens', '<omitted>')}"
                                    )
                                    resp = await client.chat.completions.create(**retry_kwargs)
                                if resp and getattr(resp, "choices", None) and len(resp.choices) > 0:
                                    choice = resp.choices[0]
                                    finish_reason = getattr(choice, "finish_reason", None)
                                    msg_obj = getattr(choice, "message", None)
                                    if msg_obj:
                                        content = getattr(msg_obj, "content", None)
                                        if not content and hasattr(msg_obj, "reasoning_content"):
                                            content = getattr(msg_obj, "reasoning_content", None)

                            # Update post-request cooldown to ensure strict >= 3.0s between requests
                            async with _get_key_rate_lock():
                                fin_now = time.time()
                                _LAST_VISION_CALL_TIME[selected_key] = fin_now + 3.0
                                if provider == "gemini":
                                    _GLOBAL_GEMINI_LAST_CALL = max(_GLOBAL_GEMINI_LAST_CALL, fin_now + 3.0)
                                else:
                                    _GLOBAL_GROQ_LAST_CALL = max(_GLOBAL_GROQ_LAST_CALL, fin_now + 2.5)

                            if finish_reason in ("content_filter", "safety"):
                                logger.warning(f"⚠️ [VISION] [{source}] {provider} ({model_name}) blocked by safety filter. Switching to next model candidate.")
                                permanent_model_failures += 1
                                had_safety_block = True
                                if provider == "gemini":
                                    skip_gemini_models = True
                                    logger.info(f"⏭️ [VISION] [{source}] Gemini safety block detected ({finish_reason}). Skipping all remaining Gemini models.")
                                break

                            if content:
                                # Strip closed/escaped/unclosed <think>/<reasoning>/<thought> and DSML leaks
                                content = strip_reasoning_and_markup(content)
                                content = content.replace("```json", "").replace("```", "").strip()
                                if not content:
                                    logger.info(f"ℹ️ [VISION] [{source}] {provider} ({model_name}) empty after reasoning strip. Trying next model candidate...")
                                    break

                                try:
                                    # Extract JSON substring if the model added conversational text
                                    start_idx_c = content.find('{')
                                    end_idx_c = content.rfind('}')
                                    if start_idx_c != -1 and end_idx_c != -1 and end_idx_c > start_idx_c:
                                        json_str = content[start_idx_c:end_idx_c+1]
                                    else:
                                        json_str = content

                                    parsed = json.loads(json_str)
                                    raw_t = parsed.get("tags")
                                    raw_d = parsed.get("description")

                                    if raw_t is not None and raw_d is not None:
                                        if isinstance(raw_t, list):
                                            tags_str = ", ".join(str(t).strip() for t in raw_t if t)
                                        else:
                                            tags_str = str(raw_t).strip()
                                        desc_str = strip_reasoning_and_markup(str(raw_d).strip())
                                        if _looks_like_reasoning_leak(tags_str) or _looks_like_reasoning_leak(desc_str):
                                            logger.warning(f"⚠️ [VISION] [{source}] {provider} ({model_name}) leaked reasoning preamble inside JSON. Trying next model.")
                                            break
                                        if is_video_storyboard:
                                            tags_str, desc_str = _scrub_video_storyboard_artifacts(tags_str, desc_str)

                                        _MODEL_503_COOLDOWN.pop(model_name, None)
                                        _MODEL_TRANSIENT_STREAK.pop(model_name, None)
                                        logger.info(f"👁️ [VISION] [{source}] ✅ Success via {provider} ({model_name}).")
                                        final_result = json.dumps({"tags": tags_str, "description": desc_str}, ensure_ascii=False)
                                        if cache_key and not in_test:
                                            _store_vision_cache(cache_key, final_result)
                                        return final_result
                                    else:
                                        logger.warning(f"⚠️ [VISION] [{source}] {provider} JSON missing 'tags'/'description' keys. Trying next model.")
                                        permanent_model_failures += 1
                                        break  # malformed schema — next model
                                except (json.JSONDecodeError, Exception):
                                    # Reject unstructured reasoning leaks instead of synthesizing junk tags like 'the, user, wants'
                                    if _looks_like_reasoning_leak(content):
                                        logger.warning(f"⚠️ [VISION] [{source}] {provider} ({model_name}) returned unstructured reasoning leak. Trying next model.")
                                        break
                                    # Fallback: extract tags and description via regex before saving
                                    tags_match = re.search(r'"tags"\s*:\s*\[?(?:"([^"]+)"|([^}\]\n]+))', content)
                                    desc_match = re.search(r'"description"\s*:\s*"([^"]*(?:\\.[^"]*)*)"', content, flags=re.DOTALL)
                                    if not desc_match:
                                        desc_match = re.search(r'"description"\s*:\s*(.+?)(?=\n\s*"|\n\s*}|$)', content, flags=re.DOTALL)

                                    extracted_tags = tags_match.group(1) or tags_match.group(2) if tags_match else None
                                    extracted_desc = desc_match.group(1).strip('" \t\r\n') if desc_match else content.strip()
                                    if _looks_like_reasoning_leak(extracted_tags) or _looks_like_reasoning_leak(extracted_desc):
                                        logger.warning(f"⚠️ [VISION] [{source}] {provider} ({model_name}) regex-recovered reasoning leak. Trying next model.")
                                        break

                                    if extracted_tags and len(extracted_tags.strip()) > 3:
                                        cleaned_tags = extracted_tags.replace('"', '').replace('[', '').replace(']', '').strip()
                                        if is_video_storyboard:
                                            cleaned_tags, extracted_desc = _scrub_video_storyboard_artifacts(cleaned_tags, extracted_desc)
                                        _MODEL_503_COOLDOWN.pop(model_name, None)
                                        _MODEL_TRANSIENT_STREAK.pop(model_name, None)
                                        logger.info(f"👁️ [VISION] [{source}] ✅ Recovered JSON via regex from {provider} ({model_name}).")
                                        final_result = json.dumps({"tags": cleaned_tags, "description": extracted_desc}, ensure_ascii=False)
                                        if cache_key and not in_test:
                                            _store_vision_cache(cache_key, final_result)
                                        return final_result

                                    words = [w.lower().strip(".,!?:;()[]\"'") for w in extracted_desc.split() if len(w) > 3]
                                    clean_words = [w for w in words if not w.startswith("http") and not w.startswith("data:")]
                                    synthesized_tags = ", ".join(list(dict.fromkeys(clean_words))[:10]) if clean_words else "media, image"
                                    if is_video_storyboard:
                                        synthesized_tags, extracted_desc = _scrub_video_storyboard_artifacts(synthesized_tags, extracted_desc)
                                    _MODEL_503_COOLDOWN.pop(model_name, None)
                                    _MODEL_TRANSIENT_STREAK.pop(model_name, None)
                                    logger.warning(f"⚠️ [VISION] [{source}] {provider} returned unstructured text. Synthesized tags: {synthesized_tags[:60]}")
                                    final_result = json.dumps({"tags": synthesized_tags, "description": extracted_desc}, ensure_ascii=False)
                                    if cache_key and not in_test:
                                        _store_vision_cache(cache_key, final_result)
                                    return final_result

                            else:
                                if provider == "gemini" and finish_reason in ("safety", "content_filter", "other"):
                                    skip_gemini_models = True
                                    permanent_model_failures += 1
                                    had_safety_block = True
                                    logger.warning(f"⚠️ [VISION] [{source}] Gemini ({model_name}) empty response due to safety filter ({finish_reason}). Skipping all remaining Gemini models.")
                                else:
                                    logger.info(f"ℹ️ [VISION] [{source}] {provider} ({model_name}) empty response. Trying next model candidate...")
                                break
                        except Exception as e:
                            err_str = str(e).lower()
                            if provider == "gemini" and any(k in err_str for k in ("safety", "content_filter", "prompt blocked", "content blocked", "prohibited_content", "prohibited")):
                                logger.warning(f"⚠️ [VISION] [{source}] Gemini safety/prohibited error ({err_str[:120]}). Skipping all remaining Gemini models.")
                                skip_gemini_models = True
                                permanent_model_failures += 1
                                had_safety_block = True
                                break
                            if "413" in err_str: return "error_413"
                            if "404" in err_str or "model_not_found" in err_str or "does not exist" in err_str:
                                logger.warning(f"⚠️ [VISION] [{source}] {provider} model {model_name} not found (404). Silencing model for 24h.")
                                _MODEL_404_COOLDOWN[model_name] = time.time() + 86400.0
                                permanent_model_failures += 1
                                pool.penalize_token(selected_key, 2.5, model=model_name)
                                async with _get_key_rate_lock():
                                    fin_now = time.time()
                                    _LAST_VISION_CALL_TIME[selected_key] = fin_now + 2.5
                                    if provider == "gemini":
                                        _GLOBAL_GEMINI_LAST_CALL = max(_GLOBAL_GEMINI_LAST_CALL, fin_now + 2.5)
                                    else:
                                        _GLOBAL_GROQ_LAST_CALL = max(_GLOBAL_GROQ_LAST_CALL, fin_now + 2.5)
                                await asyncio.sleep(2.5)
                                break
                            if "json_validate" in err_str or "max completion tokens" in err_str or "400" in err_str:
                                logger.warning(f"⚠️ [VISION] [{source}] {provider} model {model_name} failed ({err_str[:120]}). Trying next model...")
                                if not ("image_url" in err_str or "not support" in err_str):
                                    permanent_model_failures += 1
                                break
                            if _TRANSIENT_5XX_RE.search(err_str) or "unavailable" in err_str:
                                cd_sec = _set_model_transient_cooldown(model_name, base_sec=60.0, max_sec=300.0)
                                logger.warning(
                                    f"⚠️ [VISION] [{source}] {provider} server overloaded ({err_str[:160]}). "
                                    f"Skipping model {model_name} for {cd_sec:.0f}s."
                                )
                                break
                            if "tokens per day" in err_str or re.search(r"\btpd\b", err_str):
                                cd_duration = _extract_retry_after_seconds(err_str, default_sec=600.0)
                                logger.warning(f"⚠️ [VISION] [{source}] {provider} key {secret_fingerprint(selected_key)} daily token limit (TPD) reached on {model_name}. Penalizing key-model for {cd_duration:.0f}s.")
                                pool.penalize_token(selected_key, cd_duration, model=model_name)
                                async with _get_key_rate_lock():
                                    _LAST_VISION_MODEL_CALL[(selected_key, model_name)] = max(
                                        _LAST_VISION_MODEL_CALL.get((selected_key, model_name), 0.0),
                                        time.time() + cd_duration,
                                    )
                                available_keys.remove(selected_key)
                                consecutive_429 += 1
                                if len(available_keys) == 0:
                                    halt_sec = min(cd_duration, 1800.0)
                                    logger.warning(f"⚠️ [VISION] [{source}] {provider} all keys exhausted (TPD). Halting {provider} for {int(halt_sec//60)}m.")
                                    async with _get_key_rate_lock():
                                        if provider == "gemini":
                                            _GLOBAL_GEMINI_LAST_CALL = time.time() + halt_sec
                                            skip_gemini_models = True
                                        else:
                                            _GLOBAL_GROQ_LAST_CALL = time.time() + halt_sec
                                            skip_groq_models = True
                                    break
                                continue
                            if "429" in err_str or "rate limit" in err_str or "quota" in err_str:
                                consecutive_429 += 1
                                jitter = random.uniform(0.5, 2.0)
                                if provider == "groq":
                                    # Short per-call wait so high-skin fallback never stalls the semaphore for 2 minutes
                                    groq_backoff = min(4.0, 1.0 * (2 ** min(consecutive_429 - 1, 2))) + jitter
                                    cd_duration = _extract_retry_after_seconds(
                                        err_str,
                                        default_sec=min(300.0, 30.0 * (2 ** (consecutive_429 - 1)))
                                    ) + jitter
                                else:
                                    groq_backoff = min(6.0, 1.5 * (1.5 ** min(consecutive_429 - 1, 2))) + jitter
                                    cd_duration = _extract_retry_after_seconds(
                                        err_str,
                                        default_sec=min(180.0, 45.0 * (1.5 ** (consecutive_429 - 1)))
                                    ) + jitter

                                logger.info(f"ℹ️ [VISION] [{source}] {provider} key {secret_fingerprint(selected_key)} rate limited (429) on {model_name}. Penalizing for {cd_duration:.0f}s.")
                                pool.penalize_token(selected_key, cd_duration, model=model_name)
                                async with _get_key_rate_lock():
                                    _LAST_VISION_MODEL_CALL[(selected_key, model_name)] = time.time() + cd_duration
                                    if provider == "gemini":
                                        _GLOBAL_GEMINI_LAST_CALL = max(_GLOBAL_GEMINI_LAST_CALL, time.time() + min(3.0, groq_backoff))
                                    else:
                                        _GLOBAL_GROQ_LAST_CALL = max(_GLOBAL_GROQ_LAST_CALL, time.time() + groq_backoff)
                                        GROQ_COOLDOWN_UNTIL = max(GROQ_COOLDOWN_UNTIL, time.time() + groq_backoff)
                                available_keys.remove(selected_key)

                                if len(available_keys) == 0:
                                    provider_exhausted_models.setdefault(provider, set()).add(model_name)
                                    if len(provider_exhausted_models[provider]) >= provider_model_counts.get(provider, 1):
                                        # Transient RPM 429 uses 5m halt (TPD branch above uses up to 30m)
                                        halt_sec = 300.0 + random.uniform(5.0, 30.0)
                                        logger.warning(f"⚠️ [VISION] [{source}] {provider} exhausted all models on rate limits. Halting {provider} for {int(halt_sec//60)}m to protect keys.")
                                        async with _get_key_rate_lock():
                                            if provider == "gemini":
                                                _GLOBAL_GEMINI_LAST_CALL = time.time() + halt_sec
                                                skip_gemini_models = True
                                            else:
                                                _GLOBAL_GROQ_LAST_CALL = time.time() + halt_sec
                                                skip_groq_models = True
                                    else:
                                        logger.warning(f"⚠️ [VISION] [{source}] {provider} model {model_name} exhausted keys on 429; switching to next {provider} model.")
                                    break

                                # Fail over fast from Groq-first high-skin routing when Gemini fallback is still available
                                if provider == "groq" and consecutive_429 >= 2 and not explicit_nsfw_text and not skip_gemini_models:
                                    cd_sec = _set_model_transient_cooldown(model_name, base_sec=60.0, max_sec=180.0)
                                    logger.warning(
                                        f"⚠️ [VISION] [{source}] groq hit {consecutive_429}x 429 on {model_name}; "
                                        f"cooling model for {cd_sec:.0f}s and failing over to Gemini immediately."
                                    )
                                    break

                                sleep_sec = groq_backoff if provider == "groq" else (2.0 + jitter)
                                await asyncio.sleep(sleep_sec)
                                continue
                            if isinstance(e, (httpx.TimeoutException, asyncio.TimeoutError)) or "timeout" in err_str or "timed out" in err_str:
                                model_timeouts += 1
                                available_keys.remove(selected_key)
                                if model_timeouts >= 2 or not available_keys:
                                    cd_sec = _set_model_transient_cooldown(model_name, base_sec=60.0, max_sec=300.0)
                                    logger.warning(
                                        f"⚠️ [VISION] [{source}] {provider} model {model_name} timed out "
                                        f"({model_timeouts}x, last key {secret_fingerprint(selected_key)}). "
                                        f"Cooling model for {cd_sec:.0f}s and trying next model candidate..."
                                    )
                                    break
                                logger.warning(f"⚠️ [VISION] [{source}] {provider} model {model_name} timed out for key {secret_fingerprint(selected_key)} ({type(e).__name__}); retrying once on another key.")
                                continue
                            if (re.search(r'\b401\b', err_str) or "invalid api key" in err_str or "unauthorized" in err_str) and "413" not in err_str:
                                logger.error(f"❌ [VISION] [{source}] {provider} key {secret_fingerprint(selected_key)} unauthorized (401). Penalizing token.")
                                pool.penalize_token(selected_key, 900.0)
                                available_keys.remove(selected_key)
                                continue
                            if provider == "gemini" and ("403" in err_str or "permission_denied" in err_str):
                                logger.error(f"❌ [VISION] [{source}] Gemini key {secret_fingerprint(selected_key)} is permanently banned (403). Removing from pool.")
                                pool.ban_token(selected_key)
                                available_keys.remove(selected_key)
                                continue

                            logger.warning(f"⚠️ [VISION] [{source}] {provider} key failed ({model_name}): {type(e).__name__}: {repr(e)}")
                            available_keys.remove(selected_key)
                            continue

            if had_safety_block:
                logger.warning(f"🚫 [VISION] [{source}] Image rejected by safety filter. Returning 'safety_rejected'.")
                final_result = "safety_rejected"
                if cache_key and not in_test:
                    _store_vision_cache(cache_key, final_result)
                return final_result

            if explicit_nsfw_text and skip_gemini_models:
                logger.warning(f"🚫 [VISION] [{source}] Explicit NSFW text detected and Groq models exhausted. Returning 'safety_rejected'.")
                final_result = "safety_rejected"
                if cache_key and not in_test:
                    _store_vision_cache(cache_key, final_result)
                return final_result

            if permanent_model_failures >= len(models_cascade):
                logger.error(f"\u274c [VISION] [{source}] Image rejected by all models (permanent error). Marking as invalid.")
                final_result = "error_file_invalid"
                return final_result

            global _LAST_EXHAUSTED_LOG_TIME
            now_log = time.time()
            if now_log - _LAST_EXHAUSTED_LOG_TIME > 60.0:
                logger.warning(f"⚠️ [VISION] [{source}] All vision models currently in cooldown/exhausted. Temporary backoff.")
                _LAST_EXHAUSTED_LOG_TIME = now_log
            else:
                logger.debug(f"ℹ️ [VISION] [{source}] Vision models still in cooldown/exhausted.")
            final_result = "error_api_exhausted"
            return final_result

    except asyncio.CancelledError as ce:
        leader_cancelled = True
        leader_exc = ce
        raise
    except Exception as e:
        logger.error(f"\u274c [VISION] [{source}] Critical error in Vision module: {e}", exc_info=True)
        final_result = "error_api_exhausted"
        return final_result
    finally:
        if my_fut is not None and cache_key is not None:
            _VISION_IN_FLIGHT.pop(cache_key, None)
            if not my_fut.done():
                try:
                    if leader_cancelled:
                        my_fut.cancel()
                    elif leader_exc is not None:
                        my_fut.set_exception(leader_exc)
                        my_fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                    else:
                        my_fut.set_result(final_result)
                except asyncio.InvalidStateError:
                    pass
