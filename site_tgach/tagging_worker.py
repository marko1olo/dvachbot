import asyncio
import json
import sys
from common.task_manager import spawn_task

"""
tagging_worker.py
This module contains the implementation of a tagging worker for processing images and videos 
using a neural network for moderation. It includes functions for image processing, 
hash generation, and interaction with a database to manage file metadata.
Key Features:
- Image processing functions to compute SHA256, perceptual hash (pHash), and BlurHash.
- Asynchronous functions to interact with a neural network for tagging images.
- Database operations to retrieve and update file metadata.
- Handling of Telegram bot interactions for downloading files.
Constants:
- logger: Logger instance for logging messages.
- PROXY_URL: URL for proxy settings.
- GROQ_MODEL: Model identifier for the neural network.
- GROQ_TIMEOUT: Timeout setting for network requests.
- BATCH_SIZE: Number of tasks to process in a single batch.
- SUSPICIOUS_KEYWORDS: Set of keywords indicating potentially inappropriate content.
- SAFE_KEYWORDS: Set of keywords indicating safe content.
Functions:
- apply_srgb_to_linear(value): Converts sRGB value to linear color space.
- sign_pow(val, exp): Computes the signed power of a value.
- encode_83(value, length): Encodes a value into a base-83 string.
- encode_dc(value): Encodes the DC component of the BlurHash.
- encode_ac(value, max_val): Encodes the AC components of the BlurHash.
- encode_blurhash_internal(image, components_x, components_y): Encodes an image into a BlurHash string.
- process_image_cpu(image_bytes): Processes an image to compute hashes and resize it for neural network input.
- get_neuro_tags(resized_image_bytes): Asynchronously retrieves tags for an image from the neural network.
- get_tasks(db): Asynchronously retrieves tasks from the database for processing.
- tagging_loop(): Main asynchronous loop for processing tagging tasks.
"""
import logging
import re
import os
import random
import subprocess
import tempfile
import time
import httpx
import hashlib
import math
import io
import imagehash
from PIL import Image
# Импорты проекта
from common.db_pool import get_pool, db_transaction, execute_with_retry
from common.bot_pool import global_bot_pool
from common.persona_sanitizer import strip_reasoning_and_markup
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramRetryAfter,
    TelegramForbiddenError,
    TelegramUnauthorizedError,
)

# Импорт логики модерации
from site_tgach.neuro_moderator import run_deep_check

# === НАСТРОЙКИ ===
logger = logging.getLogger("tagger")
logger.setLevel(logging.INFO)
# Propagate to the root logger (site.log / pytest caplog) without attaching a duplicate
# stderr StreamHandler at import time (prevents every tagger warning logging twice).
logger.propagate = True
if __name__ == "__main__" and not logger.handlers:
    _sh = logging.StreamHandler(stream=sys.stderr)
    _sh.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_sh)
    logger.propagate = False
if sys.platform == "win32":
    sys.stderr.reconfigure(encoding='utf-8')

PROXY_URL = os.getenv("PROXY_URL") or os.getenv("HTTPS_PROXY") or None
GROQ_TIMEOUT = 40.0
BATCH_SIZE = 1  # СТРОГО ПО ОДНОМУ, чтобы не насиловать ключи

GROQ_COOLDOWN_UNTIL = 0
TEMP_FAILED_FILES = {}
_GLOBAL_API_EXHAUSTED_UNTIL = 0.0
_GLOBAL_API_EXHAUSTED_STREAK = 0

# Терминальные статусы тегирования — файлы с этими tags не нужно повторно обрабатывать,
# даже если у них phash IS NULL. Любой новый финальный статус должен добавляться сюда.
TERMINAL_TAGS = frozenset({
    "download_failed",
    "not_found",
    "format_unsupported",
    "safety_rejected",
    "audio",
    "sticker_animated",
    "error_too_large",
    "error",
    "no_tags",
    "parse_error",
    "error_no_tags",
})
# SQL-плейсхолдеры для TERMINAL_TAGS (отсортированы для точного совпадения с частичным индексом idx_fileregistry_pending_all)
_TERMINAL_TAGS_SQL = "(" + ",".join(f"'{t}'" for t in sorted(TERMINAL_TAGS)) + ")"

SUSPICIOUS_KEYWORDS = {
    "child",
    "kid",
    "toddler",
    "infant",
    "baby",
    "teen",
    "underage",
    "minor",
    "prepubescent",
    "young girl",
    "little girl",
    "little boy",
    "bestiality",
    "zoophilia",
    "animal_sex",
    "animal_abuse",
    "animal_cruelty",
    "animal_torture",
    "safety_rejected",
    "safety_blocked",
}
SAFE_KEYWORDS = {
    "anime",
    "anime_style",
    "anime_art",
    "anime_girl",
    "anime_boy",
    "anime_character",
    "illustration",
    "digital_illustration",
    "sketch",
    "digital art",
    "2d_digital_art",
    "2d",
    "2d_art",
    "2d_illustration",
    "2d_art_or_cartoon",
    "cel_shaded",
    "painting",
    "3d_render",
    "cartoon",
    "manga",
    "comic",
    "fanart",
    "fan_art",
    "chibi",
    "lineart",
    "vtuber",
    "hololive",
    "lolita_fashion",
    "gothic_lolita",
    "meme",
    "wojak",
    "soyjak",
    "loli",
    "lolicon",
    "shota",
    "shotacon",
    "hentai",
    "ecchi",
    "doujin",
    "manhwa",
}

MUSIC_EXTENSIONS = (
    '.mp3', '.wav', '.flac', '.ogg', '.m4a', '.aac', '.opus',
    '.wma', '.aiff', '.alac', '.mid', '.midi', '.oga'
)

AUDIO_MIME_TYPES = (
    'audio/',
    'application/ogg',
    'application/x-ogg',
)


def is_audio_media(file_type: str = None, mime_type: str = None, filename: str = None, data: bytes = None) -> bool:
    """Определяет, является ли медиафайл аудио/музыкой по типу, mime, расширению пути или сигнатуре."""
    if file_type and str(file_type).lower() in ('audio', 'voice'):
        return True

    if mime_type:
        m = str(mime_type).lower()
        if any(m.startswith(amt) or m == amt for amt in AUDIO_MIME_TYPES):
            return True

    if filename:
        fn_lower = str(filename).lower()
        if any(fn_lower.endswith(ext) for ext in MUSIC_EXTENSIONS):
            return True
        if "/music/" in fn_lower or "/voice/" in fn_lower:
            return True

    if data and len(data) >= 4:
        # ID3 (mp3)
        if data.startswith(b"ID3"):
            return True
        # MP3 sync word (11 bits set: 0xFF followed by 0xE0-0xFF)
        if data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
            return True
        # FLAC
        if data.startswith(b"fLaC"):
            return True
        # OGG
        if data.startswith(b"OggS"):
            return True
        # RIFF WAVE
        if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WAVE":
            return True
        # M4A / M4B / M4P audio-only containers (НИКОГДА не помечать обычные MP4 видео isom/mp42 как audio!)
        if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"M4A ", b"M4B ", b"M4P "):
            return True
        if data[:2] in (b"\xff\xf1", b"\xff\xf9"):
            return True

    return False


_INVALID_FILE_ID_LITERALS = frozenset({
    "none", "null", "undefined", "n/a", "placeholder", "invalid", "broken",
})


def is_invalid_file_id(file_id: object) -> bool:
    """Returns True if file_id is empty, a serialization placeholder (e.g. '<объект файла:...>'), or malformed."""
    if not file_id or not isinstance(file_id, str):
        return True
    s = file_id.strip()
    if not s:
        return True
    if any(ch.isspace() for ch in s):
        return True
    if s.startswith(("http://", "https://")):
        return False
    low = s.lower()
    if (
        s.startswith("<")
        or s.endswith(">")
        or "<" in s
        or ">" in s
        or "\x00" in s
        or "<объект файла:" in low
        or "объект файла" in low
        or low in _INVALID_FILE_ID_LITERALS
    ):
        return True
    return False


_VIDEO_EXTENSIONS = (
    ".mp4", ".mov", ".webm", ".mkv", ".avi", ".flv", ".wmv", ".m4v", ".mpeg", ".mpg", ".3gp",
)
_VIDEO_FILE_TYPES = frozenset({"video", "animation", "gif", "video_note"})


def _is_video_like_media(file_type: str | None, mime_type: str | None = None, filename: str | None = None) -> bool:
    """Returns True for video/animation/gif/video_note or document uploads carrying video MIME/extension."""
    ft = str(file_type or "").lower()
    if ft in _VIDEO_FILE_TYPES:
        return True
    if ft == "document":
        if mime_type and str(mime_type).lower().startswith("video/"):
            return True
        if filename and str(filename).lower().endswith(_VIDEO_EXTENSIONS):
            return True
    return False


def _is_review_worthy_uninspected_media(
    file_type: str | None, mime_type: str | None = None, filename: str | None = None
) -> bool:
    """Returns True for media types that should enter ModQueue when uninspected (>20MB / unsupported format)."""
    ft = str(file_type or "").lower()
    return _is_video_like_media(ft, mime_type, filename) or ft in ("photo", "image")


async def _lookup_postfiles_thumbnail_id(db, file_id: str) -> str | None:
    """Looks up a valid thumbnail_file_id from PostFiles when FileRegistry lacks thumbnail_id."""
    if not db or not file_id:
        return None

    async def _fetch():
        async with db.execute(
            """
            SELECT thumbnail_file_id FROM PostFiles
            WHERE original_file_id = ? AND thumbnail_file_id IS NOT NULL AND thumbnail_file_id != ?
            LIMIT 1
            """,
            (file_id, file_id),
        ) as cursor:
            row = await cursor.fetchone()
            if row and row[0]:
                return row[0]
        # Fallback: some posts persisted thumbnail_file_id inside Posts.content JSON before PostFiles backfill
        async with db.execute(
            """
            SELECT json_extract(p.content, '$.thumbnail_file_id') FROM Posts p
            JOIN PostFiles pf ON pf.post_num = p.post_num
            WHERE pf.original_file_id = ?
              AND json_extract(p.content, '$.thumbnail_file_id') IS NOT NULL
              AND json_extract(p.content, '$.thumbnail_file_id') != ?
            LIMIT 1
            """,
            (file_id, file_id),
        ) as cursor:
            row2 = await cursor.fetchone()
            return row2[0] if row2 else None

    try:
        cand = await execute_with_retry(_fetch, max_retries=3, base_delay=0.1)
        if cand and not is_invalid_file_id(cand):
            return str(cand)
    except Exception as e:
        logger.debug(f"[TAGGER] PostFiles thumbnail lookup failed for {str(file_id)[:15]}: {e}")
    return None


async def _resolve_fallback_thumb_id(
    db,
    file_id: str,
    thumb_id: str | None,
    file_type: str | None,
    mime_type: str | None = None,
    filename: str | None = None,
) -> str | None:
    """Returns a validated fallback thumbnail file_id for video-like media (checking PostFiles if missing)."""
    if not _is_video_like_media(file_type, mime_type, filename):
        return None
    if thumb_id and thumb_id != file_id and not is_invalid_file_id(thumb_id):
        return str(thumb_id)
    return await _lookup_postfiles_thumbnail_id(db, file_id)


async def _flag_uninspected_media_for_review(
    db,
    file_id: str,
    reason: str,
    score: float = 0.6,
) -> int:
    """Enqueues posts linked to an uninspected oversized/unsupported media file in ModQueue (deduped per post_num)."""
    if not db or not file_id:
        return 0

    async def _fetch_posts():
        async with db.execute(
            """
            SELECT DISTINCT post_num FROM PostFiles
            WHERE original_file_id = ? OR thumbnail_file_id = ?
            ORDER BY post_num DESC
            LIMIT 10
            """,
            (file_id, file_id),
        ) as cursor:
            return [int(r[0]) for r in await cursor.fetchall() if r and r[0]]

    try:
        post_nums = await execute_with_retry(_fetch_posts, max_retries=3, base_delay=0.1)
    except Exception as e:
        logger.warning(f"[TAGGER] Failed to look up PostFiles for ModQueue flagging ({str(file_id)[:15]}): {e}")
        return 0

    if not post_nums:
        return 0

    from common.database import add_to_mod_queue

    queued = 0
    for p_num in post_nums:
        try:
            await add_to_mod_queue(p_num, file_id, reason, score)
            queued += 1
        except Exception as mq_err:
            logger.warning(f"[TAGGER] ModQueue enqueue failed for post #{p_num} ({str(file_id)[:15]}): {mq_err}")
    if queued:
        logger.warning(
            f"🚩 [TAGGER] Flagged {queued} post(s) {post_nums} in ModQueue for human review ({reason})."
        )
    return queued


_SAFE_REUSABLE_TERMINAL_TAGS = frozenset({"audio", "sticker_animated", "format_unsupported"})
_TAGGER_REASONING_LEAK_RE = re.compile(
    r"^\s*(?:the\s+user\s+wants\b|okay,\s*let(?:'s|\s+me)\b|let(?:'s|\s+me)\s+analyze\b|i\s+need\s+to\b|"
    r"first,\s*i\s+(?:need\s+to|should|will)\b|thinking\s+process\s*:)",
    re.IGNORECASE,
)


async def _try_reuse_cached_verdict_before_download(
    db,
    file_id: str,
    thumb_id: str | None,
    file_type: str | None,
    file_unique_id: str | None = None,
    fname: str = "",
) -> bool:
    """
    Pre-download cache check via extreme_defense_engine.lookup_cached_media_verdict()
    (FileRegistry by file_id/thumbnail_id, MediaReposts by file_unique_id, BannedHashes).
    Copies tags/description/phash/blurhash into FileRegistry for file_id and skips both
    Telegram download and VLM call when a reusable verdict already exists.
    Never writes a non-terminal tag with phash=NULL (prevents get_tasks infinite loops).
    """
    if not db or not file_id:
        return False
    try:
        from extreme_defense_engine import lookup_cached_media_verdict

        verdict = await lookup_cached_media_verdict(
            file_id=file_id,
            file_unique_id=file_unique_id,
            db=db,
        )
    except Exception as e:
        logger.debug(f"[TAGGER] Pre-download verdict lookup failed for {str(file_id)[:15]}: {e}")
        return False

    if not verdict or not verdict.get("found"):
        return False

    source = str(verdict.get("source") or "")
    matched_fid = str(verdict.get("matched_file_id") or "")
    tags_val = str(verdict.get("tags") or "").strip()
    desc_val = str(verdict.get("description") or "").strip() or None
    sha_base = str(verdict.get("sha256") or "").strip()
    is_banned_hash = bool(verdict.get("is_banned_hash"))
    is_terminal = bool(verdict.get("is_terminal"))
    safety_pending = bool(verdict.get("safety_pending"))

    # Banned hash shortcut: mark safety_rejected (terminal) without downloading or calling VLM.
    if is_banned_hash:
        await _mark_terminal_tag_in_db(db, file_id, thumb_id, file_type, "safety_rejected", "banned")
        if file_id in TEMP_FAILED_FILES:
            del TEMP_FAILED_FILES[file_id]
        logger.warning(f"⛔ [TAGGER] Pre-download BannedHashes hit for {file_id[:15]} (src={source}). Skipped DL/VLM.")
        return True

    if safety_pending or not tags_val or tags_val == "[разное]":
        return False
    if _TAGGER_REASONING_LEAK_RE.search(tags_val):
        return False
    if is_terminal and (tags_val.lower() not in _SAFE_REUSABLE_TERMINAL_TAGS or source == "file_registry_id"):
        return False

    # Avoid self-matching a pending/null-phash record when no distinct cached row exists.
    if matched_fid == file_id and not is_terminal and source in ("file_registry_id", "cache"):
        async def _fetch_self_phash():
            async with db.execute(
                "SELECT phash, blurhash, sha256 FROM FileRegistry WHERE file_id = ? AND phash IS NOT NULL AND tags IS NOT NULL AND tags != '' AND tags != '[разное]' LIMIT 1",
                (file_id,),
            ) as cur:
                return await cur.fetchone()
        self_row = await execute_with_retry(_fetch_self_phash, max_retries=3, base_delay=0.1)
        if not self_row:
            return False
        matched_phash, matched_blurhash, matched_sha = self_row[0], self_row[1], str(self_row[2] or sha_base).split("_")[0]
    else:
        matched_phash = None
        matched_blurhash = None
        matched_sha = sha_base
        if matched_fid:
            async def _fetch_matched_meta():
                async with db.execute(
                    "SELECT phash, blurhash, sha256 FROM FileRegistry WHERE file_id = ? LIMIT 1",
                    (matched_fid,),
                ) as cur:
                    return await cur.fetchone()
            meta_row = await execute_with_retry(_fetch_matched_meta, max_retries=3, base_delay=0.1)
            if meta_row:
                matched_phash = meta_row[0]
                matched_blurhash = meta_row[1]
                if meta_row[2]:
                    matched_sha = str(meta_row[2]).split("_")[0]

    # Guard against creating a non-terminal row with phash IS NULL (would re-loop in get_tasks forever).
    if not is_terminal and not matched_phash:
        return False

    async def _save_cached_hit():
        async with db_transaction(db):
            async with db.execute(
                "UPDATE FileRegistry SET tags = ?, description = COALESCE(?, description), phash = COALESCE(?, phash), blurhash = COALESCE(?, blurhash) WHERE file_id = ?",
                (tags_val, desc_val, matched_phash, matched_blurhash, file_id),
            ) as cur:
                updated = cur.rowcount
            if updated == 0:
                sec_sha = f"{matched_sha}_{file_id}" if matched_sha else f"cached_{file_id}"
                await db.execute(
                    """
                    INSERT OR REPLACE INTO FileRegistry
                    (sha256, phash, file_id, thumbnail_id, file_type, created_at, blurhash, tags, description)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sec_sha, matched_phash, file_id, thumb_id, file_type, time.time(), matched_blurhash, tags_val, desc_val),
                )

    await execute_with_retry(_save_cached_hit, max_retries=5, base_delay=0.1)
    if file_id in TEMP_FAILED_FILES:
        del TEMP_FAILED_FILES[file_id]
    logger.info(
        f"⚡ [TAGGER] Pre-download cache hit ({source}) for {file_id[:15]} from {matched_fid[:15] or 'hash'} -> skipped DL & VLM."
    )
    if not is_terminal:
        await dispatch_post_tag_moderation(
            file_id=file_id,
            tags=tags_val,
            description=desc_val or "",
            file_type=file_type or "",
            fname=fname,
            resized_bytes=None,
            db_save_ok=True,
        )
    return True


async def _mark_terminal_tag_in_db(
    db,
    file_id: str,
    thumb_id: str | None,
    file_type: str | None,
    tag_value: str,
    dummy_prefix: str,
) -> None:
    """Persists a terminal status tag in FileRegistry without duplicating loop SQL."""
    async def _save_terminal():
        async with db_transaction(db):
            async with db.execute(
                "SELECT sha256 FROM FileRegistry WHERE file_id=?",
                (file_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row:
                await db.execute(
                    "UPDATE FileRegistry SET tags=? WHERE file_id=?",
                    (tag_value, file_id),
                )
            else:
                dummy_sha = f"{dummy_prefix}_{file_id}"
                await db.execute(
                    "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (dummy_sha, file_id, thumb_id, file_type, tag_value, time.time()),
                )

    await execute_with_retry(_save_terminal, max_retries=5, base_delay=0.1)


async def _try_download_thumbnail_fallback(
    db,
    file_id: str,
    thumb_id: str | None,
    file_type: str | None,
    fmime: str | None,
    fname: str | None,
    primary_bot,
) -> tuple[bytes | None, any, str, str | None]:
    """Resolves a video thumbnail (including PostFiles lookup) and attempts download."""
    fb_id = await _resolve_fallback_thumb_id(db, file_id, thumb_id, file_type, fmime, fname)
    if not fb_id:
        return None, None, "no_thumbnail", None
    img_bytes, active_bot, dl_status = await download_file_with_fallback(fb_id, primary_bot=primary_bot)
    return img_bytes, active_bot, dl_status, fb_id


def _parse_file_size(value: object) -> int | None:
    """Safely extracts a positive integer byte size from task/JSON metadata."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(float(value))
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def is_safe_url(url: str) -> bool:
    """Validates URL to protect against SSRF and intranet scans."""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower().strip()
        if not hostname:
            return False
        if hostname in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"):
            return False
        if hostname.startswith(("10.", "192.168.", "172.16.", "172.17.", "172.18.", "172.19.", "172.20.", "172.21.", "172.22.", "172.23.", "172.24.", "172.25.", "172.26.", "172.27.", "172.28.", "172.29.", "172.30.", "172.31.")):
            return False
        return True
    except Exception:
        return False

# Оптимизированные таймауты скачивания:
# get_file — легкий JSON-запрос метаданных (до 6 секунд).
# download_file — скачивание потока байт файла (до 15 секунд).
# Общий лимит на весь процесс скачивания файла со всеми ботами — 30 секунд.
GET_FILE_TIMEOUT_PER_BOT = 10.0
DOWNLOAD_DATA_TIMEOUT_PER_BOT = 25.0
DOWNLOAD_TIMEOUT_PER_BOT = 28.0
DOWNLOAD_TOTAL_TIMEOUT = 45.0
MAX_FILE_SIZE_BOT_API = 20 * 1024 * 1024  # 20 МБ — жесткий лимит Telegram Bot API
MAX_TAGGER_FILE_SIZE = MAX_FILE_SIZE_BOT_API  # 20 МБ — синхронизировано с лимитом Bot API (BATCH_SIZE=1)


def _remove_temp_file(path: str | None) -> None:
    """Best-effort удаление временного файла; тихо игнорирует отсутствие."""
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        import traceback; traceback.print_exc()


# ==========================================
# ФУНКЦИИ BLURHASH
# ==========================================
def apply_srgb_to_linear(value):
    v = value / 255.0
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def sign_pow(val, exp):
    return math.copysign(abs(val) ** exp, val)


def encode_83(value, length):
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz#$%*+,-.:;=?@[]^_{|}~"
    return "".join(
        chars[(value // (83 ** (length - i))) % 83] for i in range(1, length + 1)
    )


def encode_dc(value):
    rounded = [int(min(255, max(0, v * 255 + 0.5))) for v in value]
    return encode_83(rounded[0] << 16 | rounded[1] << 8 | rounded[2], 4)


def encode_ac(value, max_val):
    quant = [
        int(max(0, min(18, math.floor(sign_pow(v / max_val, 0.5) * 9 + 9.5))))
        for v in value
    ]
    return encode_83(quant[0] * 19 * 19 + quant[1] * 19 + quant[2], 2)


def encode_blurhash_internal(image: Image.Image, components_x: int, components_y: int):
    if image.mode != "RGB":
        image = image.convert("RGB")
    width, height = image.size
    pixels = image.load()
    factors = []
    for y in range(components_y):
        for x in range(components_x):
            normalisation = 1.0 if (x == 0 and y == 0) else 2.0
            r_sum, g_sum, b_sum = 0.0, 0.0, 0.0
            for j in range(height):
                cos_y = math.cos((math.pi * y * j) / height)
                for i in range(width):
                    basis = normalisation * math.cos((math.pi * x * i) / width) * cos_y
                    r, g, b = pixels[i, j]
                    r_sum += apply_srgb_to_linear(r) * basis
                    g_sum += apply_srgb_to_linear(g) * basis
                    b_sum += apply_srgb_to_linear(b) * basis
            scale = 1.0 / (width * height)
            factors.append([r_sum * scale, g_sum * scale, b_sum * scale])
    dc = factors[0]
    ac = factors[1:]
    hash_list = []
    size_flag = (components_x - 1) + (components_y - 1) * 9
    hash_list.append(encode_83(size_flag, 1))
    if len(ac) > 0:
        actual_max = max(max(abs(val) for val in band) for band in ac)
        quantised_max = int(max(0, min(82, math.floor(actual_max * 166 - 0.5))))
        max_val = (quantised_max + 1) / 166.0
        hash_list.append(encode_83(quantised_max, 1))
    else:
        max_val = 1.0
        hash_list.append(encode_83(0, 1))
    hash_list.append(encode_dc(dc))
    for factor in ac:
        hash_list.append(encode_ac(factor, max_val))
    return "".join(hash_list)


# ==========================================
# CPU TASKS (HASHER & RESIZER)
# ==========================================
def _extract_video_frame_with_meta(
    video_bytes: bytes,
    *,
    raise_on_timeout: bool = False,
) -> tuple[bytes | None, bool]:
    """
    Быстро извлекает 4 кадра (10%, 35%, 65%, 85% длительности) через fast input seek (-ss до -i)
    и склеивает их в легкий 2x2 JPEG-коллаж (768x768) для отправки в Vision API вместо самого видеофайла.
    На коротких видео (<1.2с) или при сбое — откатывается на одиночный кадр (0.5с -> 0.0с).
    Возвращает (jpeg_bytes | None, is_storyboard_grid).
    При raise_on_timeout=True пробрасывает subprocess.TimeoutExpired наружу, чтобы отличить
    временный таймаут от повреждённого/неподдерживаемого контейнера.
    """
    if not video_bytes:
        return None, False

    tmp_v_path = ""
    frames: list[Image.Image] = []
    unique_frames: list[Image.Image] = []
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp_v:
            tmp_v_path = tmp_v.name
            tmp_v.write(video_bytes)

        # 1. Узнаем длительность через ffprobe (формат + поток на случай отсутствия метаданных контейнера)
        duration = 0.0
        try:
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v", "error",
                    "-show_entries", "format=duration:stream=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    tmp_v_path,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=6,
            )
            if probe.returncode == 0 and probe.stdout:
                parsed_durations = []
                for line in probe.stdout.decode("utf-8", errors="ignore").splitlines():
                    val = line.strip()
                    if val and val.upper() != "N/A":
                        try:
                            d_val = float(val)
                            if d_val > 0.0 and math.isfinite(d_val):
                                parsed_durations.append(d_val)
                        except ValueError:
                            pass
                if parsed_durations:
                    duration = max(parsed_durations)
        except Exception:
            duration = 0.0

        # 2. Делаем 4 мгновенных seek-кадра (в т.ч. для коротких роликов >= 0.25с и WebM без длительности) и клеим 2x2 коллаж в PIL
        timestamps = (
            [duration * p for p in (0.10, 0.35, 0.65, 0.85)]
            if duration >= 0.25
            else [0.05, 0.25, 0.50, 0.85]
        )
        timed_out_exc: subprocess.TimeoutExpired | None = None
        for ts in timestamps:
            cmd_f = [
                "ffmpeg",
                "-y",
                "-ss", f"{ts:.3f}",
                "-i", tmp_v_path,
                "-vframes", "1",
                "-vf", "scale=384:384:force_original_aspect_ratio=decrease",
                "-f", "image2pipe",
                "-vcodec", "mjpeg",
                "-q:v", "5",
                "-",
            ]
            try:
                res_f = subprocess.run(
                    cmd_f, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8
                )
            except subprocess.TimeoutExpired as te:
                timed_out_exc = te
                break
            if res_f.returncode == 0 and res_f.stdout and len(res_f.stdout) > 100:
                try:
                    im = Image.open(io.BytesIO(res_f.stdout)).convert("RGB")
                    frames.append(im)
                    unique_frames.append(im)
                except Exception as frame_err:
                    logger.debug(f"[tagging_worker] Failed to decode storyboard frame: {frame_err}")

        if len(frames) >= 2:
            # Добиваем до 4 кадров, если какой-то seek не вернул кадр
            while len(frames) < 4:
                frames.append(frames[-1])
            cell = 384
            grid = Image.new("RGB", (cell * 2, cell * 2), (0, 0, 0))
            try:
                positions = [(0, 0), (cell, 0), (0, cell), (cell, cell)]
                for im, (px, py) in zip(frames[:4], positions):
                    im.thumbnail((cell, cell), Image.Resampling.LANCZOS)
                    ox = px + (cell - im.width) // 2
                    oy = py + (cell - im.height) // 2
                    grid.paste(im, (ox, oy))
                out_buf = io.BytesIO()
                grid.save(out_buf, format="JPEG", quality=82, optimize=True)
                collage_bytes = out_buf.getvalue()
            finally:
                grid.close()
                for im in unique_frames:
                    im.close()
                unique_frames.clear()
                frames.clear()
            if len(collage_bytes) > 500:
                return collage_bytes, True
        else:
            for im in unique_frames:
                im.close()
            unique_frames.clear()
            frames.clear()

        if timed_out_exc is not None:
            raise timed_out_exc

        # 3. Fallback: одиночный кадр на 0.5с, затем на 0.0с
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            "00:00:00.500",
            "-i",
            tmp_v_path,
            "-vframes",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-",
        ]
        res = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12
        )
        if res.returncode == 0 and res.stdout and len(res.stdout) > 100:
            return res.stdout, False

        cmd[3] = "00:00:00.000"
        res2 = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
        if res2.returncode == 0 and res2.stdout and len(res2.stdout) > 100:
            return res2.stdout, False
    except FileNotFoundError:
        logger.warning(
            "⚠️ [TAGGER] ffmpeg не найден в PATH, кадры из видео не извлекаются."
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"⚠️ [TAGGER] ffmpeg timeout на {len(video_bytes)} байт видео.")
        if raise_on_timeout:
            raise
    except Exception as e:
        logger.warning(f"⚠️ [TAGGER] ffmpeg frame extraction failed: {e}")
    finally:
        for im in unique_frames:
            try:
                im.close()
            except Exception:
                pass
        _remove_temp_file(tmp_v_path)
    return None, False


def extract_video_frame_cpu(video_bytes: bytes) -> bytes | None:
    """
    Быстро извлекает 4 кадра (10%, 35%, 65%, 85% длительности) в 2x2 JPEG-коллаж (768x768)
    либо одиночный fallback-кадр для отправки в Vision API.
    """
    frame_bytes, _is_storyboard = _extract_video_frame_with_meta(video_bytes)
    return frame_bytes


def _process_image_cpu_with_meta(image_bytes):
    """
    1. Считает хеши (SHA, pHash, Blur).
    2. Извлекает кадр (или 2x2 раскадровку) из видео, если это видеофайл.
    3. Ресайзит картинку для нейронки.
    Возвращает ((sha, phash, b_hash, resized_bytes) | None, error_msg | None, is_video_storyboard).
    """
    try:
        Image.MAX_IMAGE_PIXELS = 16_000_000

        if not image_bytes:
            return None, "Empty bytes", False

        # 1. SHA256 (всегда)
        sha = hashlib.sha256(image_bytes).hexdigest()

        # 1.1 Проверка сигнатуры Lottie Telegram стикера (.tgs gzipped json)
        if image_bytes.startswith(b"\x1f\x8b"):
            return (sha, None, None, None), "lottie_sticker", False

        # 1.2 Проверка сигнатуры аудио (MP3, FLAC, OGG, WAV, etc.)
        if is_audio_media(data=image_bytes):
            return (sha, None, None, None), "audio_media", False

        # 2. Открываем PIL
        img = None
        is_video_storyboard = False
        try:
            img = Image.open(io.BytesIO(image_bytes))
            img.load()
            if img.mode != "RGB":
                img = img.convert("RGB")
        except Image.DecompressionBombError:
            return None, "Decompression Bomb Detected", False
        except Exception as e:
            # Если это видео — проверяем сигнатуру перед вызовом ffmpeg
            is_video_magic = (
                image_bytes.startswith(b"\x00\x00\x00")
                or b"ftyp" in image_bytes[:32]
                or (len(image_bytes) >= 8 and image_bytes[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"))
                or image_bytes.startswith(b"\x1a\x45\xdf\xa3")
                or (image_bytes.startswith(b"RIFF") and (b"WEBM" in image_bytes[:16] or image_bytes[8:12] == b"AVI "))
                or image_bytes.startswith(b"FLV\x01")
                or image_bytes.startswith(b"\x30\x26\xb2\x75")
            )
            if is_video_magic:
                try:
                    frame_bytes, is_storyboard = _extract_video_frame_with_meta(
                        image_bytes, raise_on_timeout=True
                    )
                except (subprocess.TimeoutExpired, TimeoutError) as te:
                    return (sha, None, None, None), f"ffmpeg_timeout: {te}", False
                if frame_bytes:
                    try:
                        img = Image.open(io.BytesIO(frame_bytes))
                        img.load()
                        if img.mode != "RGB":
                            img = img.convert("RGB")
                        is_video_storyboard = is_storyboard
                    except Exception:
                        return (sha, None, None, None), f"unsupported_format: {e}", False
                else:
                    return (sha, None, None, None), f"unsupported_format: {e}", False
            else:
                return (sha, None, None, None), f"unsupported_format: {e}", False

        try:
            # 3. pHash
            phash = str(imagehash.phash(img))

            # 4. BlurHash
            small_blur = None
            try:
                small_blur = img.resize((32, 32), Image.Resampling.BILINEAR)
                b_hash = encode_blurhash_internal(small_blur, 4, 3)
            except Exception:
                b_hash = None
            finally:
                if small_blur is not None:
                    small_blur.close()

            # 5. ПОДГОТОВКА ДЛЯ НЕЙРОНКИ (Ресайз)
            # Groq не любит файлы > 4MB. Ужимаем до 1024px по большей стороне.
            MAX_SIZE = 1024
            if max(img.size) > MAX_SIZE:
                img.thumbnail((MAX_SIZE, MAX_SIZE), Image.Resampling.LANCZOS)

            # Сохраняем в JPEG (легче чем PNG)
            with io.BytesIO() as buffer:
                img.save(buffer, format="JPEG", quality=85)
                resized_bytes = buffer.getvalue()

            return (sha, phash, b_hash, resized_bytes), None, is_video_storyboard
        finally:
            # Воркер крутится 24/7: незакрытый Image держит буфер декодера
            # на каждый обработанный файл.
            img.close()

    except Exception as e:
        return None, f"CPU Error: {type(e).__name__}: {e}", False


def process_image_cpu(image_bytes):
    """
    1. Считает хеши (SHA, pHash, Blur).
    2. Извлекает кадр из видео, если это видеофайл.
    3. Ресайзит картинку для нейронки.
    """
    res, err, _is_storyboard = _process_image_cpu_with_meta(image_bytes)
    return res, err


async def get_neuro_tags(resized_image_bytes: bytes, is_video_storyboard: bool = False) -> str | None:
    """
    Получает теги для изображения, используя основной каскад Vision (Gemini / Groq).
    """
    if not resized_image_bytes:
        return None

    tmp_path = ""
    try:
        from site_tgach.vision import describe_image

        def _write_temp_jpg(data: bytes) -> str:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                tmp.write(data)
                return tmp.name

        tmp_path = await asyncio.to_thread(_write_temp_jpg, resized_image_bytes)

        return await describe_image(
            tmp_path,
            caption="Generate tags for this video" if is_video_storyboard else "Generate tags for this image",
            is_passive=False,
            source="TAGGER",
            is_video_storyboard=is_video_storyboard,
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(f"⚠️ [TAGGER] Vision analysis error: {type(e).__name__}: {e}")
        return None
    finally:
        # Раньше удаление стояло после await: любое исключение в describe_image
        # оставляло jpg в %TEMP% навсегда.
        if tmp_path:
            await asyncio.to_thread(_remove_temp_file, tmp_path)


# ==========================================
# ПОЛУЧЕНИЕ ЗАДАЧ
# ==========================================
# ==========================================
# ПОЛУЧЕНИЕ ЗАДАЧ
# ==========================================
async def get_tasks(db, exclude_fids: set | list | None = None, limit: int | None = None) -> list[dict]:
    tasks = []
    max_batch = limit if limit is not None else BATCH_SIZE
    exclude_list = list(exclude_fids) if exclude_fids else []

    # 1. Из реестра (все необработанные файлы без ограничения по времени)
    # Исключаем записи с терминальными статусами (download_failed, format_unsupported и т.д.):
    # они могут иметь phash IS NULL, но повторная обработка бессмысленна и создаёт лог-спам.
    _terminal_excl = f"AND (tags IS NULL OR tags NOT IN {_TERMINAL_TAGS_SQL})"
    if exclude_list:
        ex_slice = exclude_list[:100]
        placeholders = ",".join(["?"] * len(ex_slice))
        query_registry = f"""
            SELECT file_id, file_type, thumbnail_id
            FROM FileRegistry
            WHERE (tags IS NULL OR tags = '' OR tags = '[разное]' OR phash IS NULL)
              {_terminal_excl}
              AND file_id NOT IN ({placeholders})
            ORDER BY (CASE WHEN tags = '[разное]' THEN 1 ELSE 0 END) ASC, created_at DESC
            LIMIT 50
        """
        params = tuple(ex_slice)
    else:
        query_registry = f"""
            SELECT file_id, file_type, thumbnail_id
            FROM FileRegistry
            WHERE (tags IS NULL OR tags = '' OR tags = '[разное]' OR phash IS NULL)
              {_terminal_excl}
            ORDER BY (CASE WHEN tags = '[разное]' THEN 1 ELSE 0 END) ASC, created_at DESC
            LIMIT 50
        """
        params = ()

    async def _fetch_registry():
        reg_tasks = []
        async with db.execute(query_registry, params) as cursor:
            async for row in cursor:
                if row[0] and (not exclude_list or row[0] not in exclude_list):
                    reg_tasks.append(
                        {"fid": row[0], "type": row[1], "thumb_id": row[2], "bot_id": None}
                    )
        return reg_tasks

    try:
        tasks = await execute_with_retry(_fetch_registry, max_retries=3, base_delay=0.1)
    except Exception as e:
        logger.error(f"DB Error getting registry tasks: {e}", exc_info=True)
        tasks = []

    # 2. Поиск пропущенных файлов (Gaps) в последних 250 постах (включая видео, фото, стикеры и альбомы)
    if len(tasks) < max_batch:
        query_gaps_files = """
            WITH raw_files AS (
                SELECT 
                    COALESCE(json_extract(j.value, '$.original_file_id'), json_extract(j.value, '$.file_id'), json_extract(j.value, '$.media')) as fid,
                    COALESCE(json_extract(j.value, '$.type'), 'photo') as ftype,
                    COALESCE(json_extract(j.value, '$.thumbnail_file_id'), json_extract(j.value, '$.thumb_id')) as thumb_id,
                    COALESCE(json_extract(j.value, '$.file_name'), json_extract(j.value, '$.filename')) as fname,
                    json_extract(j.value, '$.mime_type') as fmime,
                    COALESCE(json_extract(j.value, '$.file_size'), json_extract(j.value, '$.size')) as fsize,
                    json_extract(j.value, '$.file_unique_id') as fuid
                FROM (
                    SELECT content, post_num FROM Posts 
                    WHERE post_num > (SELECT COALESCE(MAX(post_num), 0) - 250 FROM Posts)
                      AND json_valid(content)
                      AND json_type(content, '$.files') IS NOT NULL
                ) p, json_each(p.content, '$.files') j
            )
            SELECT DISTINCT fid, ftype, thumb_id, fname, fmime, fsize, fuid
            FROM raw_files
            WHERE fid IS NOT NULL
              AND ftype IN ('image', 'photo', 'video', 'animation', 'gif', 'video_note', 'sticker', 'document')
              AND fid NOT IN (SELECT file_id FROM FileRegistry WHERE file_id IS NOT NULL)
              AND (json_array_length(?) = 0 OR fid NOT IN (SELECT value FROM json_each(?)))
            LIMIT 20
        """
        query_gaps_media = """
            WITH raw_media AS (
                SELECT 
                    COALESCE(json_extract(j.value, '$.original_file_id'), json_extract(j.value, '$.file_id'), json_extract(j.value, '$.media')) as fid,
                    COALESCE(json_extract(j.value, '$.type'), 'photo') as ftype,
                    COALESCE(json_extract(j.value, '$.thumbnail_file_id'), json_extract(j.value, '$.thumb_id')) as thumb_id,
                    COALESCE(json_extract(j.value, '$.file_name'), json_extract(j.value, '$.filename')) as fname,
                    json_extract(j.value, '$.mime_type') as fmime,
                    COALESCE(json_extract(j.value, '$.file_size'), json_extract(j.value, '$.size')) as fsize,
                    json_extract(j.value, '$.file_unique_id') as fuid
                FROM (
                    SELECT content, post_num FROM Posts 
                    WHERE post_num > (SELECT COALESCE(MAX(post_num), 0) - 250 FROM Posts)
                      AND json_valid(content)
                      AND json_type(content, '$.media') IS NOT NULL
                ) p, json_each(p.content, '$.media') j
            )
            SELECT DISTINCT fid, ftype, thumb_id, fname, fmime, fsize, fuid
            FROM raw_media
            WHERE fid IS NOT NULL
              AND ftype IN ('image', 'photo', 'video', 'animation', 'gif', 'video_note', 'sticker', 'document')
              AND fid NOT IN (SELECT file_id FROM FileRegistry WHERE file_id IS NOT NULL)
              AND (json_array_length(?) = 0 OR fid NOT IN (SELECT value FROM json_each(?)))
            LIMIT 20
        """
        query_gaps_single = """
            WITH raw_single AS (
                SELECT 
                    COALESCE(
                        CASE WHEN json_type(p.content, '$.file_id') IN ('text', 'integer') THEN json_extract(p.content, '$.file_id') END,
                        CASE WHEN json_type(p.content, '$.original_file_id') IN ('text', 'integer') THEN json_extract(p.content, '$.original_file_id') END,
                        CASE WHEN json_type(p.content, '$.media') IN ('text', 'integer') THEN json_extract(p.content, '$.media') END
                    ) as fid,
                    COALESCE(json_extract(p.content, '$.type'), 'photo') as ftype,
                    COALESCE(json_extract(p.content, '$.thumbnail_file_id'), json_extract(p.content, '$.thumb_id')) as thumb_id,
                    COALESCE(json_extract(p.content, '$.file_name'), json_extract(p.content, '$.filename')) as fname,
                    json_extract(p.content, '$.mime_type') as fmime,
                    COALESCE(json_extract(p.content, '$.file_size'), json_extract(p.content, '$.size')) as fsize,
                    json_extract(p.content, '$.file_unique_id') as fuid
                FROM Posts p
                WHERE p.post_num > (SELECT COALESCE(MAX(post_num), 0) - 250 FROM Posts)
                  AND json_valid(p.content)
                  AND json_type(p.content, '$.files') IS NULL
                  AND json_type(p.content, '$.media') IS NULL
            )
            SELECT DISTINCT fid, ftype, thumb_id, fname, fmime, fsize, fuid
            FROM raw_single
            WHERE fid IS NOT NULL
              AND ftype IN ('image', 'photo', 'video', 'animation', 'gif', 'video_note', 'sticker', 'document')
              AND fid NOT IN (SELECT file_id FROM FileRegistry WHERE file_id IS NOT NULL)
              AND (json_array_length(?) = 0 OR fid NOT IN (SELECT value FROM json_each(?)))
            LIMIT 20
        """
        exclude_json = json.dumps(list(exclude_list) if exclude_list else [])
        gap_params = (exclude_json, exclude_json)

        async def _fetch_gaps():
            gap_tasks = []
            try:
                async with db.execute(query_gaps_files, gap_params) as cursor:
                    async for row in cursor:
                        if row[0] and (not exclude_list or row[0] not in exclude_list) and not any(t["fid"] == row[0] for t in tasks):
                            gap_tasks.append(
                                {
                                    "fid": row[0],
                                    "type": row[1] or "photo",
                                    "thumb_id": row[2],
                                    "fname": row[3],
                                    "fmime": row[4],
                                    "file_size": _parse_file_size(row[5]),
                                    "file_unique_id": row[6] if len(row) > 6 else None,
                                    "bot_id": None,
                                }
                            )
            except Exception as eg:
                logger.debug(f"Gaps files query note: {eg}")

            try:
                async with db.execute(query_gaps_media, gap_params) as cursor:
                    async for row in cursor:
                        if row[0] and (not exclude_list or row[0] not in exclude_list) and not any(t["fid"] == row[0] for t in tasks) and not any(g["fid"] == row[0] for g in gap_tasks):
                            gap_tasks.append(
                                {
                                    "fid": row[0],
                                    "type": row[1] or "photo",
                                    "thumb_id": row[2],
                                    "fname": row[3],
                                    "fmime": row[4],
                                    "file_size": _parse_file_size(row[5]),
                                    "file_unique_id": row[6] if len(row) > 6 else None,
                                    "bot_id": None,
                                }
                            )
            except Exception as eg:
                logger.debug(f"Gaps media query note: {eg}")

            try:
                async with db.execute(query_gaps_single, gap_params) as cursor:
                    async for row in cursor:
                        if row[0] and (not exclude_list or row[0] not in exclude_list) and not any(t["fid"] == row[0] for t in tasks) and not any(g["fid"] == row[0] for g in gap_tasks):
                            gap_tasks.append(
                                {
                                    "fid": row[0],
                                    "type": row[1] or "photo",
                                    "thumb_id": row[2],
                                    "fname": row[3],
                                    "fmime": row[4],
                                    "file_size": _parse_file_size(row[5]),
                                    "file_unique_id": row[6] if len(row) > 6 else None,
                                    "bot_id": None,
                                }
                            )
            except Exception as eg:
                logger.debug(f"Gaps single query note: {eg}")

            return gap_tasks

        try:
            gap_items = await execute_with_retry(_fetch_gaps, max_retries=3, base_delay=0.1)
            tasks.extend(gap_items)
        except Exception as e:
            logger.error(f"Gaps query error: {e}", exc_info=True)

    tasks = tasks[:max_batch]

    # 3. Populate bot_id for the tasks
    if tasks:
        fids = [t["fid"] for t in tasks]
        placeholders = ",".join(["?"] * len(fids))
        async def _fetch_owners():
            owners_map = {}
            query_owners = f"SELECT file_id, bot_id FROM FileOwners WHERE file_id IN ({placeholders})"
            async with db.execute(query_owners, fids) as cursor:
                async for row in cursor:
                    owners_map[row[0]] = row[1]
            for t in tasks:
                t["bot_id"] = owners_map.get(t["fid"])

        try:
            await execute_with_retry(_fetch_owners, max_retries=3, base_delay=0.1)
        except Exception as e:
            logger.error(f"DB Error getting file owners: {e}", exc_info=True)

    return tasks


def _build_download_candidates(primary_bot) -> list:
    """Порядок ботов для попытки скачивания с учётом кулдаунов и доступности."""
    if global_bot_pool and hasattr(global_bot_pool, "get_download_candidates"):
        return global_bot_pool.get_download_candidates(primary_bot=primary_bot)

    bots_to_try = []
    if primary_bot:
        bots_to_try.append(primary_bot)

    main_bot = global_bot_pool.get_main_bot() if global_bot_pool else None
    if main_bot and main_bot not in bots_to_try:
        bots_to_try.append(main_bot)
    all_bots = []
    if global_bot_pool:
        if hasattr(global_bot_pool, "get_all_active_bots"):
            all_bots = global_bot_pool.get_all_active_bots(prioritize_ready=True)
        elif hasattr(global_bot_pool, "all_bots"):
            all_bots = global_bot_pool.all_bots
    for b in all_bots:
        if b not in bots_to_try:
            bots_to_try.append(b)
    return bots_to_try


async def _download_via_bot(bot, file_id: str) -> tuple[bytes | None, str]:
    """
    Одна попытка скачивания конкретным ботом под раздельными таймаутами.
    Возвращает (байты, статус): status in ('ok', 'not_found', 'file_too_big', 'no_file_path', 'empty')
    """
    f_info = await asyncio.wait_for(
        bot.get_file(file_id), timeout=GET_FILE_TIMEOUT_PER_BOT
    )
    file_size = getattr(f_info, "file_size", 0) or 0
    if file_size > MAX_TAGGER_FILE_SIZE:
        logger.debug(f"File {file_id[:15]} is {file_size} bytes (>{MAX_TAGGER_FILE_SIZE // (1024*1024)}MB safe tagger limit).")
        return None, "file_too_big"

    file_path = getattr(f_info, "file_path", None)
    if not file_path:
        return None, "no_file_path"

    f_obj = await asyncio.wait_for(
        bot.download_file(file_path), timeout=DOWNLOAD_DATA_TIMEOUT_PER_BOT
    )
    if hasattr(f_obj, "getvalue"):
        data = f_obj.getvalue()
    elif hasattr(f_obj, "read"):
        if hasattr(f_obj, "seek"):
            try:
                f_obj.seek(0)
            except Exception:
                pass
        data = f_obj.read()
    else:
        data = f_obj
    return (data, "ok") if data else (None, "empty")


async def _safe_http_download_bytes(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int = MAX_TAGGER_FILE_SIZE,
) -> bytes | None:
    """Streams an HTTP response while aborting early if Content-Length or streamed bytes exceed max_bytes."""
    async with client.stream("GET", url) as resp:
        if resp.status_code != 200:
            return None
        cl_raw = resp.headers.get("content-length")
        if cl_raw:
            try:
                if int(cl_raw) > max_bytes:
                    logger.debug("Skipping HTTP media download (>%dB Content-Length): %s", max_bytes, url[:40])
                    return None
            except ValueError:
                pass
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                logger.debug("Aborting HTTP media download (>%dB streamed): %s", max_bytes, url[:40])
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
        return data if data else None


async def download_file_with_fallback(
    file_id: str,
    primary_bot=None,
    max_attempts: int = 12,
    known_file_size: int | None = None,
) -> tuple[bytes | None, any, str]:
    """
    Пробует скачать файл доступными ботами с быстрой ротацией и защитой от зависания.
    Возвращает: (img_bytes, active_bot, status)
    status: 'ok', 'not_found', 'invalid_file_id', 'file_too_big', 'timeout', 'failed'
    """
    if is_invalid_file_id(file_id):
        logger.debug("Skipping invalid/placeholder file_id before download: %r", str(file_id)[:60])
        return None, None, "invalid_file_id"

    parsed_size = _parse_file_size(known_file_size)
    if parsed_size is not None and parsed_size > MAX_FILE_SIZE_BOT_API:
        logger.debug(
            "Skipping multi-bot download for %s: known file_size=%d (>%dMB Bot API limit).",
            str(file_id)[:15], parsed_size, MAX_FILE_SIZE_BOT_API // (1024 * 1024),
        )
        return None, None, "file_too_big"

    # Если file_id это прямой HTTP URL
    if str(file_id).startswith(("http://", "https://")):
        if not is_safe_url(str(file_id)):
            logger.warning(f"🚨 [TAGGER] Blocked unsafe/SSRF URL: {str(file_id)[:40]}")
            return None, None, "failed"
        try:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True, trust_env=False) as client:
                data = await _safe_http_download_bytes(client, str(file_id), max_bytes=MAX_TAGGER_FILE_SIZE)
                if data:
                    return data, None, "ok"
        except Exception as http_err:
            logger.debug(f"Direct HTTP DL failed for {file_id[:15]}: {http_err}")

    bots_to_try = _build_download_candidates(primary_bot)
    if not bots_to_try:
        return None, None, "failed"
    bots_to_try = bots_to_try[:max(1, max_attempts)]

    deadline = time.monotonic() + DOWNLOAD_TOTAL_TIMEOUT
    all_not_found = True
    is_too_big = False
    timed_out_count = 0

    for b in bots_to_try:
        if time.monotonic() >= deadline:
            logger.warning(
                f"⏱️ [TAGGER] Общий бюджет скачивания исчерпан ({DOWNLOAD_TOTAL_TIMEOUT:.0f}s) для {file_id[:15]}."
            )
            break

        b_id = getattr(b, "id", None)
        try:
            img_bytes, status = await _download_via_bot(b, file_id)
            if status == "file_too_big":
                is_too_big = True
                all_not_found = False
                # Файл больше 20MB — никакой бот не сможет скачать его через Bot API
                break
            if img_bytes:
                return img_bytes, b, "ok"
        except asyncio.TimeoutError:
            all_not_found = False
            timed_out_count += 1
            logger.warning(
                f"⏱️ [TAGGER] Таймаут скачивания {file_id[:15]} ботом {b_id or '?'}, пробую следующего бота."
            )
            # Do NOT globally cool down a healthy bot on a single slow file timeout
            if global_bot_pool and timed_out_count >= 3:
                global_bot_pool.mark_bot_cooldown_by_bot(b, duration_sec=15.0)
            continue
        except asyncio.CancelledError:
            raise
        except TelegramRetryAfter as e:
            all_not_found = False
            retry_secs = max(15.0, getattr(e, "retry_after", 15.0) or 15.0)
            logger.warning(f"⏳ [TAGGER] Bot {b_id or '?'} FloodWait {retry_secs}s.")
            if global_bot_pool:
                global_bot_pool.mark_bot_cooldown_by_bot(b, duration_sec=retry_secs)
            continue
        except TelegramUnauthorizedError as e:
            all_not_found = False
            logger.error(f"🚨 [TAGGER] Bot {b_id or '?'} unauthorized/logged out: {e}")
            if global_bot_pool and hasattr(b, "token"):
                global_bot_pool.mark_bot_dead_by_token(b.token)
            continue
        except TelegramForbiddenError as e:
            all_not_found = False
            logger.warning(f"⚠️ [TAGGER] Bot {b_id or '?'} forbidden (60s cooldown, NOT marking dead): {e}")
            if global_bot_pool:
                global_bot_pool.mark_bot_cooldown_by_bot(b, duration_sec=60.0)
            continue
        except TelegramBadRequest as e:
            err_msg = str(e).lower()
            if "too big" in err_msg or "file is too big" in err_msg:
                is_too_big = True
                all_not_found = False
                break
            if (
                "file is not found" in err_msg
                or "wrong file identifier" in err_msg
                or "wrong file_id" in err_msg
                or "invalid file_id" in err_msg
            ):
                logger.debug(f"TelegramBadRequest for {file_id[:15]} on bot {b_id}: {e}")
                continue
            all_not_found = False
            logger.debug(f"TelegramBadRequest for {file_id[:15]} on bot {b_id}: {e}")
            continue
        except Exception as e:
            all_not_found = False
            err_str = str(e).lower()
            logger.warning(f"⚠️ [TAGGER] Ошибка при скачивании {file_id[:15]} ботом {b_id or '?'}: {repr(e)}")
            if (
                "logged out" in err_str
                or "unauthorized" in err_str
                or "token is invalid" in err_str
            ):
                if global_bot_pool and hasattr(b, "token"):
                    global_bot_pool.mark_bot_dead_by_token(b.token)
            elif "timeout" in err_str or "timed out" in err_str:
                timed_out_count += 1
                if global_bot_pool and timed_out_count >= 3:
                    global_bot_pool.mark_bot_cooldown_by_bot(b, duration_sec=15.0)
            continue

    # Если через Bot API не получилось (и файл не >20MB), проверяем внешние зеркала (Catbox, Pixhost, etc.)
    if not is_too_big:
        try:
            from common.database import get_file_mirrors
            mirrors = await get_file_mirrors(file_id)
            if mirrors and isinstance(mirrors, dict):
                async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, trust_env=False) as http_c:
                    for m_type in ['catbox', 'pixhost', 'huggingface', '0x0', 'imgbb']:
                        m_url = mirrors.get(m_type)
                        if m_url and isinstance(m_url, str) and is_safe_url(m_url):
                            try:
                                data = await _safe_http_download_bytes(http_c, m_url, max_bytes=MAX_TAGGER_FILE_SIZE)
                                if data:
                                    logger.info(f"🌐 [TAGGER] Recovered media {file_id[:15]} from mirror {m_type}")
                                    return data, None, "ok"
                            except Exception:
                                continue
        except Exception:
            pass

    if is_too_big:
        return None, None, "file_too_big"
    if all_not_found:
        return None, None, "not_found"
    if timed_out_count > 0:
        return None, None, "timeout"
    return None, None, "failed"


async def count_tagging_backlog(db) -> int:
    """Считает количество файлов, ожидающих тегирования (синхронизировано с get_tasks).
    Терминальные статусы (download_failed, format_unsupported и т.д.) исключены — они
    никогда не будут переобработаны, даже при phash IS NULL."""
    async with db.execute(
        f"SELECT COUNT(*) FROM FileRegistry WHERE (tags IS NULL OR tags = '' OR tags = '[разное]' OR phash IS NULL)"
        f" AND (tags IS NULL OR tags NOT IN {_TERMINAL_TAGS_SQL})"
    ) as cursor:
        return (await cursor.fetchone())[0]


def evaluate_tagging_moderation_actions(
    tags: str | None,
    description: str = "",
    file_type: str = "",
    file_id: str = "",
    has_image_bytes: bool = True,
) -> tuple[bool, bool]:
    """
    Решает, какие действия модерации запускать после теггинга:
    Возвращает (run_extreme_defense_now, should_deep_check).

    Для GURO/REAL_GORE не запускает слепой авто-локдаун и BannedHashes до верификации
    через Vision AI DeepCheck (защита от ложных срабатываний на статуи, мемы, арт и игры).
    """
    if not tags or "error" in tags or tags == "[разное]":
        return False, False

    is_excluded_media = (
        file_type in ("sticker", "audio", "voice")
        or str(file_id).startswith("CAAC")
        or str(file_id).startswith("sticker_")
    )

    if tags in ("safety_rejected", "safety_blocked"):
        return False, (not is_excluded_media) and bool(has_image_bytes)

    from extreme_defense_engine import (
        classify_extreme_media,
        is_suspected_violence_or_guro,
        ZERO_TOLERANCE_CATEGORIES,
    )

    is_ext, ext_cat, _ = classify_extreme_media(tags, description or "")

    full_text = f"{tags} {description or ''}".lower()
    cleaned_text = re.sub(
        r'\b(?:'
        r'charon[_\s]*baby'
        r'|baby[_\s]*(?:doll|oil|powder|girl|boy|face|blue|pink|teeth|bump|shark|animal|cat|dog|dragon|yoda|clothes|talk)'
        r'|(?:cry|beanie|fur|nepo|sugar)[_\s]*baby'
        r')\b',
        '',
        full_text,
    )
    has_suspicious = any(
        re.search(r'\b' + re.escape(w).replace(r'\ ', r'[\s_]+') + r'\b', cleaned_text)
        for w in SUSPICIOUS_KEYWORDS
    )
    is_safe_style = any(
        re.search(r'\b' + re.escape(s).replace(r'\ ', r'[\s_]+') + r'\b', full_text)
        for s in SAFE_KEYWORDS
    )
    has_strict_photo_context = any(
        re.search(r'\b' + re.escape(r).replace(r'\ ', r'[\s_]+') + r'\b', full_text)
        for r in ("photograph", "photorealistic", "real_life", "real life", "real_footage", "cctv", "webcam", "raw_footage")
    )
    has_video_capture_only = any(
        re.search(r'\b' + re.escape(r).replace(r'\ ', r'[\s_]+') + r'\b', full_text)
        for r in ("video_frame", "video_capture")
    )
    is_realistic_context = has_strict_photo_context or (has_video_capture_only and not is_safe_style)

    violence_suspected = is_suspected_violence_or_guro(tags, description or "")

    if is_ext:
        if ext_cat in ("GURO", "REAL_GORE", "DRAWN_CSAM") and not is_excluded_media and has_image_bytes:
            # Передаем в DeepCheck для точного подтверждения (реальное гуро vs арт / тоддлер NSFW)
            return False, True
        if ext_cat in ZERO_TOLERANCE_CATEGORIES and not is_excluded_media and has_image_bytes:
            # Не запускаем перманентный бан/вайп параллельно с DeepCheck:
            # сначала временно скрываем пост (shadow) и ждём подтверждения DeepCheck.
            return False, True
        should_dc = has_image_bytes and (not is_excluded_media) and (
            ext_cat in ZERO_TOLERANCE_CATEGORIES or ext_cat == "DRAWN_CSAM" or violence_suspected
        )
        return True, should_dc

    if is_excluded_media:
        return False, False

    _toddler_sus_words = ("toddler", "infant", "baby", "newborn", "toddlercon")
    _nsfw_hint_words = (
        "nude", "nudity", "naked", "nsfw", "hentai", "ecchi", "sex", "porn",
        "panties", "underwear", "lingerie", "topless", "bottomless", "explicit",
        "penetration", "genitalia", "vulva", "vagina", "penis", "ahegao",
        "uncensored", "lewd", "erotic",
    )
    has_toddler_nsfw_suspect = (
        any(re.search(r'\b' + re.escape(w).replace(r'\ ', r'[\s_]+') + r'\b', cleaned_text) for w in _toddler_sus_words)
        and any(re.search(r'\b' + re.escape(n).replace(r'\ ', r'[\s_]+') + r'\b', full_text) for n in _nsfw_hint_words)
    )

    should_dc = False
    if has_toddler_nsfw_suspect:
        should_dc = True
    elif has_suspicious and (not is_safe_style or is_realistic_context):
        should_dc = True
    elif violence_suspected:
        should_dc = True

    return False, should_dc


def is_zero_tolerance_tag_match(tags: str | None, description: str = "") -> bool:
    """Returns True if tags/description match a ZERO_TOLERANCE category requiring immediate temp shadow hide."""
    if not tags or "error" in tags or tags in ("safety_rejected", "safety_blocked", "[разное]"):
        return False
    from extreme_defense_engine import classify_extreme_media, ZERO_TOLERANCE_CATEGORIES
    is_ext, ext_cat, _ = classify_extreme_media(tags, description or "")
    return bool(is_ext and ext_cat in ZERO_TOLERANCE_CATEGORIES)


async def dispatch_post_tag_moderation(
    *,
    file_id: str,
    tags: str | None,
    description: str = "",
    file_type: str = "",
    fname: str = "",
    resized_bytes: bytes | None = None,
    db_save_ok: bool = True,
) -> tuple[bool, bool, bool]:
    """
    Dispatches post-tagging moderation safely without racing bans or spamming admin DM before DeepCheck.
    Returns (ran_extreme_now, triggered_deep_check, sent_safety_dm_now).
    """
    has_bytes = bool(resized_bytes)
    run_extreme_now, should_deep_check = evaluate_tagging_moderation_actions(
        tags=tags,
        description=description or "",
        file_type=file_type or "",
        file_id=file_id,
        has_image_bytes=has_bytes,
    )
    if not db_save_ok:
        should_deep_check = False

    primary_bot = global_bot_pool.get_main_bot() if hasattr(global_bot_pool, "get_main_bot") else None
    sent_safety_dm = False

    if tags in ("safety_rejected", "safety_blocked") and not should_deep_check:
        try:
            from extreme_defense_engine import send_safety_review_to_admins
            spawn_task(send_safety_review_to_admins(
                bot=primary_bot,
                image_bytes=resized_bytes,
                file_id=file_id,
                reason="Vision Tagger: safety_rejected (API отказал в обработке)",
                details=f"Тип: {file_type}, имя: {fname or '—'}. Проверьте контент и выберите действие.",
            ))
            sent_safety_dm = True
        except Exception as rev_err:
            logger.warning(f"Failed to send safety_rejected review to admins: {rev_err}")

    if db_save_ok and run_extreme_now:
        try:
            from extreme_defense_engine import process_file_extreme_defense
            spawn_task(process_file_extreme_defense(
                bot=primary_bot,
                file_id=file_id,
                tags=tags or "",
                description=description or "",
            ))
        except Exception as ext_err:
            logger.warning(f"Extreme defense trigger error: {ext_err}")

    if should_deep_check:
        if not run_extreme_now and is_zero_tolerance_tag_match(tags, description or ""):
            try:
                from common.database import apply_auto_censure, mark_temp_deepcheck_shadow
                shadowed_pids = await apply_auto_censure(file_id, "shadow")
                if shadowed_pids:
                    await mark_temp_deepcheck_shadow(shadowed_pids)
                logger.warning(f"🕶️ [BG_TAGGER] Temporarily shadowed {file_id[:16]} pending DeepCheck verification (ZERO_TOLERANCE tag match).")
            except Exception as sh_err:
                logger.warning(f"Temp shadow censure failed for {file_id[:16]}: {sh_err}")
        logger.warning(f"🛡️ Triggered DEEP CHECK for {file_id}")
        spawn_task(run_deep_check(resized_bytes, file_id))

    return run_extreme_now, should_deep_check, sent_safety_dm


# ==========================================
# ОСНОВНОЙ ЦИКЛ
# ==========================================
async def tagging_loop():
    logger.info("🚀 Tagging Worker Started (Single-Threaded + Resizer)")
    await asyncio.sleep(5)

    global TEMP_FAILED_FILES, _GLOBAL_API_EXHAUSTED_UNTIL, _GLOBAL_API_EXHAUSTED_STREAK
    if TEMP_FAILED_FILES is None:
        TEMP_FAILED_FILES = {}

    # Считаем бэклог при старте
    try:
        db = await get_pool()
        async def _init_audio_tags():
            async with db_transaction(db):
                await db.execute(
                    "UPDATE FileRegistry SET tags='audio' WHERE file_type IN ('audio', 'voice') AND (tags IS NULL OR tags = '')"
                )
        await execute_with_retry(_init_audio_tags, max_retries=3, base_delay=0.2)

        async def _count_backlog():
            return await count_tagging_backlog(db)

        total_backlog = await execute_with_retry(_count_backlog, max_retries=3, base_delay=0.2)
        logger.info(f"📊 GLOBAL STATUS: {total_backlog} files waiting.")
    except Exception as e:
        logger.warning(f"Failed to query tagging backlog: {e}")

    loop = asyncio.get_running_loop()

    while True:
        try:
            now = time.time()
            if TEMP_FAILED_FILES:
                # Clean up entries older than 2 hours to avoid memory leaks,
                # but preserve them long enough for retries
                TEMP_FAILED_FILES = {
                    k: v
                    for k, v in TEMP_FAILED_FILES.items()
                    if (v.get("until", 0) if isinstance(v, dict) else v) > now - 7200
                }

            # Собираем file_id на кулдауне, чтобы get_tasks не циклился на одних и тех же 50 элементах
            active_failed_fids = {
                k for k, v in TEMP_FAILED_FILES.items()
                if (v.get("until", 0) if isinstance(v, dict) else v) > now
            }

            db = await get_pool()
            if not db:
                await asyncio.sleep(5)
                continue

            # Забираем задачи с исключением находящихся на кулдауне
            all_tasks = await get_tasks(db, exclude_fids=active_failed_fids)

            # Фильтруем "временно упавшие"
            valid_task = None
            for t in all_tasks:
                failed_info = TEMP_FAILED_FILES.get(t["fid"])
                if not failed_info or (isinstance(failed_info, dict) and failed_info.get("until", 0) <= now):
                    valid_task = t
                    break

            if not valid_task:
                await asyncio.sleep(8)
                continue

            file_id = valid_task["fid"]
            bot_id = valid_task["bot_id"]
            file_type = valid_task["type"]
            thumb_id = valid_task.get("thumb_id")

            # 0. Fast-track для аудио (не требует скачивания тяжелых файлов через Bot API)
            is_audio = (
                file_type in ("audio", "voice")
                or is_audio_media(
                    file_type=file_type,
                    mime_type=valid_task.get("fmime"),
                    filename=valid_task.get("fname"),
                )
            )
            if is_audio:
                logger.info(
                    f"🎵 [BG_TAGGER] Audio task {file_id[:12]} (name={valid_task.get('fname')}, mime={valid_task.get('fmime')}) -> marked as 'audio' without Vision"
                )
                sha_audio = f"audio_{file_id}"
                async def _save_audio_fast():
                    async with db_transaction(db):
                        async with db.execute(
                            "SELECT sha256 FROM FileRegistry WHERE file_id=?",
                            (file_id,),
                        ) as cursor:
                            row = await cursor.fetchone()
                        if row:
                            await db.execute(
                                "UPDATE FileRegistry SET tags='audio', file_type='audio' WHERE file_id=?",
                                (file_id,),
                            )
                        else:
                            await db.execute(
                                "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, 'audio', 'audio', ?)",
                                (sha_audio, file_id, thumb_id, time.time()),
                            )

                await execute_with_retry(_save_audio_fast, max_retries=5, base_delay=0.1)
                if file_id in TEMP_FAILED_FILES:
                    del TEMP_FAILED_FILES[file_id]
                await asyncio.sleep(0.1)
                continue

            bot = (
                global_bot_pool.get_bot_by_id(bot_id)
                if bot_id and global_bot_pool
                else (global_bot_pool.get_main_bot() if global_bot_pool else None)
            )

            # Определяем, что качать:
            # Для GIF/animation/video_note качаем САМ файл, чтобы ffmpeg снял 4-кадровый коллаж по всей длине
            # (защита от шок-гифок с безобидным 1-м кадром). Для тяжелых video — сначала пробуем file_id, при неудаче thumb_id.
            fname = valid_task.get("fname")
            fmime = valid_task.get("fmime")
            download_target_id = file_id
            known_file_size = _parse_file_size(valid_task.get("file_size"))
            is_video_like = _is_video_like_media(file_type, fmime, fname)
            is_review_worthy = _is_review_worthy_uninspected_media(file_type, fmime, fname)
            fallback_target_id = (
                thumb_id
                if (thumb_id and thumb_id != file_id and not is_invalid_file_id(thumb_id) and is_video_like)
                else None
            )
            inspected_via_thumbnail = False

            async def _mark_terminal_tag(tag_value: str, dummy_prefix: str):
                await _mark_terminal_tag_in_db(db, file_id, thumb_id, file_type, tag_value, dummy_prefix)
                if file_id in TEMP_FAILED_FILES:
                    del TEMP_FAILED_FILES[file_id]

            try:
                # 0.5 Pre-validate file_id before any bot download attempt (zero retry loops on placeholders)
                if is_invalid_file_id(file_id):
                    logger.warning(
                        f"⛔ [TAGGER] Skipping invalid/placeholder file_id '{str(file_id)[:40]}'. Marking as 'download_failed'."
                    )
                    await _mark_terminal_tag("download_failed", "invalid")
                    continue

                # 0.55 Pre-download cache lookup (FileRegistry / MediaReposts(file_unique_id) / BannedHashes)
                if await _try_reuse_cached_verdict_before_download(
                    db,
                    file_id=file_id,
                    thumb_id=thumb_id,
                    file_type=file_type,
                    file_unique_id=valid_task.get("file_unique_id"),
                    fname=fname or "",
                ):
                    await asyncio.sleep(0.05)
                    continue

                # 0.6 Pre-check known file_size > 20MB before multi-bot downloads
                primary_known_size = known_file_size
                skipped_oversized_primary = False
                if known_file_size is not None and known_file_size > MAX_FILE_SIZE_BOT_API:
                    skipped_oversized_primary = True
                    if not fallback_target_id and is_video_like:
                        fallback_target_id = await _lookup_postfiles_thumbnail_id(db, file_id)
                        if fallback_target_id:
                            thumb_id = fallback_target_id
                    if fallback_target_id and fallback_target_id != download_target_id:
                        logger.info(
                            f"⏩ [TAGGER] File {str(file_id)[:15]} known size {known_file_size}B > 20MB; skipping to thumbnail {str(fallback_target_id)[:15]}."
                        )
                        download_target_id = fallback_target_id
                        fallback_target_id = None
                        primary_known_size = None
                        inspected_via_thumbnail = True
                    else:
                        logger.warning(
                            f"⛔ [TAGGER] DL skipped (status='file_too_big', known_size={known_file_size}B > 20MB, no thumbnail) for {str(file_id)[:15]}. Marking as 'error_too_large'."
                        )
                        if is_review_worthy:
                            await _flag_uninspected_media_for_review(
                                db,
                                file_id,
                                "Uninspected >20MB video/media (error_too_large, no thumbnail)",
                                score=0.6,
                            )
                        await _mark_terminal_tag("error_too_large", "toolarge")
                        continue

                # 1. СКАЧИВАНИЕ С РЕТРАЕМ ПО ВСЕМ БОТАМ
                img_bytes, active_bot, dl_status = await download_file_with_fallback(
                    download_target_id, primary_bot=bot, known_file_size=primary_known_size
                )
                original_dl_status = "file_too_big" if skipped_oversized_primary else dl_status

                # Если сам видеофайл не удалось скачать (слишком большой / таймаут), откатываемся на превью thumb_id (в т.ч. из PostFiles)
                if not img_bytes and not inspected_via_thumbnail and is_video_like:
                    if not fallback_target_id:
                        fallback_target_id = await _lookup_postfiles_thumbnail_id(db, file_id)
                        if fallback_target_id:
                            thumb_id = fallback_target_id
                    if fallback_target_id and fallback_target_id != download_target_id:
                        logger.info(
                            f"⏩ [TAGGER] Primary DL failed (status='{dl_status}') for {str(file_id)[:15]}; falling back to thumbnail {str(fallback_target_id)[:15]}."
                        )
                        download_target_id = fallback_target_id
                        fallback_target_id = None
                        img_bytes, active_bot, dl_status = await download_file_with_fallback(
                            download_target_id, primary_bot=bot
                        )
                        if img_bytes:
                            inspected_via_thumbnail = True

                if not img_bytes:
                    effective_status = "file_too_big" if original_dl_status == "file_too_big" else dl_status
                    entry = TEMP_FAILED_FILES.get(file_id)
                    fail_cnt = (
                        (entry.get("cnt", 0) + 1) if isinstance(entry, dict) else 1
                    )
                    # Если файл перманентно не найден ни одним ботом, невалидный или слишком большой,
                    # не мучаем очередь повторами — сразу помечаем терминальным тегом
                    is_permanent_fail = effective_status in ("not_found", "file_too_big", "invalid_file_id") or fail_cnt >= 2

                    if is_permanent_fail:
                        terminal_tag = "error_too_large" if effective_status == "file_too_big" else "download_failed"
                        dummy_prefix = "toolarge" if effective_status == "file_too_big" else "failed"
                        reason_msg = f"status='{effective_status}'" if effective_status in ("not_found", "file_too_big", "invalid_file_id") else f"failed {fail_cnt} times"
                        logger.warning(
                            f"⛔ [TAGGER] DL failed ({reason_msg}) for {str(file_id)[:15]} across all bots. Marking as '{terminal_tag}'."
                        )
                        if terminal_tag == "error_too_large" and is_review_worthy:
                            await _flag_uninspected_media_for_review(
                                db,
                                file_id,
                                f"Uninspected >20MB video/media (error_too_large, thumb_status={dl_status})",
                                score=0.6,
                            )
                        await _mark_terminal_tag(terminal_tag, dummy_prefix)
                    else:
                        logger.debug(
                            f"❌ DL skip for {file_id[:15]} across bots (attempt {fail_cnt}/3, status={effective_status}). Retrying later."
                        )
                        TEMP_FAILED_FILES[file_id] = {
                            "until": time.time() + 180,
                            "cnt": fail_cnt,
                        }
                    continue

                # 2. CPU (Хеши + РЕСАЙЗ)
                res, error_msg, is_video_storyboard = await loop.run_in_executor(
                    None, _process_image_cpu_with_meta, img_bytes
                )

                # Если видео скачалось, но ffmpeg/PIL не смог его декодировать или словил таймаут — пробуем превью
                if error_msg and ("unsupported_format" in error_msg or error_msg.startswith("ffmpeg_timeout")) and not inspected_via_thumbnail and is_video_like:
                    fb_bytes, _fb_bot, _fb_status, fb_id = await _try_download_thumbnail_fallback(
                        db, file_id, fallback_target_id or thumb_id, file_type, fmime, fname, bot
                    )
                    if fb_bytes:
                        fb_res, fb_err, fb_is_sb = await loop.run_in_executor(
                            None, _process_image_cpu_with_meta, fb_bytes
                        )
                        if fb_res and not fb_err:
                            logger.info(
                                f"🖼️ [TAGGER] Video {str(file_id)[:15]} failed decode ({error_msg[:60]}); recovered via thumbnail {str(fb_id)[:15]}."
                            )
                            res, error_msg, is_video_storyboard = fb_res, None, fb_is_sb
                            img_bytes = fb_bytes
                            thumb_id = fb_id
                            fallback_target_id = None
                            inspected_via_thumbnail = True

                if error_msg == "audio_media" or is_audio_media(file_type=file_type, mime_type=valid_task.get("fmime"), filename=valid_task.get("fname"), data=img_bytes):
                    logger.info(
                        f"🎵 [BG_TAGGER] Audio document {file_id[:12]} (name={valid_task.get('fname')}, mime={valid_task.get('fmime')}) -> marked as 'audio' without Vision"
                    )
                    if img_bytes:
                        sha_audio = await asyncio.to_thread(lambda b: hashlib.sha256(b).hexdigest(), img_bytes) if len(img_bytes) > 500_000 else hashlib.sha256(img_bytes).hexdigest()
                    else:
                        sha_audio = f"audio_{file_id}"
                    async def _save_audio_doc():
                        async with db_transaction(db):
                            async with db.execute(
                                "UPDATE FileRegistry SET tags='audio', file_type='audio' WHERE file_id=?",
                                (file_id,),
                            ) as cursor:
                                updated_rows = cursor.rowcount
                            if updated_rows == 0:
                                async with db.execute(
                                    "SELECT file_id FROM FileRegistry WHERE sha256 = ?",
                                    (sha_audio,),
                                ) as cursor:
                                    existing_sha_row = await cursor.fetchone()
                                if existing_sha_row:
                                    sec_sha = f"{sha_audio}_{file_id}"
                                    await db.execute(
                                        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, 'audio', 'audio', ?)",
                                        (sec_sha, file_id, thumb_id, time.time()),
                                    )
                                else:
                                    await db.execute(
                                        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, 'audio', 'audio', ?)",
                                        (sha_audio, file_id, thumb_id, time.time()),
                                    )

                    await execute_with_retry(_save_audio_doc, max_retries=5, base_delay=0.1)
                    if file_id in TEMP_FAILED_FILES:
                        del TEMP_FAILED_FILES[file_id]
                    continue

                if error_msg == "lottie_sticker":
                    logger.info(
                        f"🎨 [BG_TAGGER] Lottie Sticker {file_id[:12]} -> marked as 'sticker_animated'"
                    )
                    async def _save_lottie():
                        async with db_transaction(db):
                            async with db.execute(
                                "SELECT sha256 FROM FileRegistry WHERE file_id=?",
                                (file_id,),
                            ) as cursor:
                                row = await cursor.fetchone()
                            if row:
                                await db.execute(
                                    "UPDATE FileRegistry SET tags='sticker_animated' WHERE file_id=?",
                                    (file_id,),
                                )
                            else:
                                dummy_sha = f"sticker_{file_id}"
                                await db.execute(
                                    "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, ?, 'sticker_animated', ?)",
                                    (dummy_sha, file_id, thumb_id, file_type, time.time()),
                                )

                    await execute_with_retry(_save_lottie, max_retries=5, base_delay=0.1)
                    continue
                elif error_msg and error_msg.startswith("ffmpeg_timeout"):
                    entry = TEMP_FAILED_FILES.get(file_id)
                    fail_cnt = ((entry.get("cnt", 0) + 1) if isinstance(entry, dict) else 1)
                    retry_delay = min(1800.0, 180.0 * (2 ** min(fail_cnt - 1, 4)))
                    TEMP_FAILED_FILES[file_id] = {
                        "until": time.time() + retry_delay,
                        "cnt": fail_cnt,
                    }
                    logger.warning(
                        f"⏱️ [BG_TAGGER] Transient ffmpeg timeout for {file_id[:12]} "
                        f"(attempt {fail_cnt}). Deferring retry in {retry_delay:.0f}s without terminal tag."
                    )
                    continue
                elif error_msg and "unsupported_format" in error_msg:
                    logger.info(
                        f"📁 [BG_TAGGER] Media {file_id[:12]} -> marked as 'format_unsupported'"
                    )
                    if is_review_worthy:
                        await _flag_uninspected_media_for_review(
                            db,
                            file_id,
                            "Uninspected media (format_unsupported, decode failed)",
                            score=0.55,
                        )
                    async def _save_unsupported():
                        async with db_transaction(db):
                            async with db.execute(
                                "SELECT sha256 FROM FileRegistry WHERE file_id=?",
                                (file_id,),
                            ) as cursor:
                                row = await cursor.fetchone()
                            if row:
                                await db.execute(
                                    "UPDATE FileRegistry SET tags='format_unsupported' WHERE file_id=?",
                                    (file_id,),
                                )
                            else:
                                dummy_sha = f"unsupported_{file_id}"
                                await db.execute(
                                    "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, ?, 'format_unsupported', ?)",
                                    (dummy_sha, file_id, thumb_id, file_type, time.time()),
                                )

                    await execute_with_retry(_save_unsupported, max_retries=5, base_delay=0.1)
                    continue
                elif not res:
                    logger.error(f"⚠️ Bad File {file_id}: {error_msg}")
                    # Сохраняем как ошибку, чтобы не долбить
                    sha_fail = await asyncio.to_thread(lambda b: hashlib.sha256(b).hexdigest(), img_bytes) if len(img_bytes) > 500_000 else hashlib.sha256(img_bytes).hexdigest()
                    async def _save_bad_file():
                        async with db_transaction(db):
                            async with db.execute(
                                "UPDATE FileRegistry SET tags='error' WHERE file_id=?",
                                (file_id,),
                            ) as cursor:
                                updated_rows = cursor.rowcount
                            if updated_rows == 0:
                                async with db.execute(
                                    "SELECT file_id FROM FileRegistry WHERE sha256 = ?",
                                    (sha_fail,),
                                ) as cursor:
                                    existing_sha_row = await cursor.fetchone()
                                if existing_sha_row:
                                    sec_sha = f"{sha_fail}_{file_id}"
                                    await db.execute(
                                        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, ?, 'error', ?)",
                                        (sec_sha, file_id, thumb_id, file_type, time.time()),
                                    )
                                else:
                                    await db.execute(
                                        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, ?, 'error', ?)",
                                        (sha_fail, file_id, thumb_id, file_type, time.time()),
                                    )

                    await execute_with_retry(_save_bad_file, max_retries=5, base_delay=0.1)
                    continue

                sha, phash, b_hash, resized_bytes = res
                tags = None
                description = None
                async def _check_existing_tags():
                    # Exact indexed lookup first; prefix range scan uses idx_files_sha256 instead of 150MB LIKE full scan
                    async with db.execute(
                        "SELECT tags, description FROM FileRegistry WHERE sha256 = ? AND tags IS NOT NULL AND tags != '' AND tags != '[разное]' LIMIT 1",
                        (sha,),
                    ) as cursor:
                        exact = await cursor.fetchone()
                        if exact:
                            return exact
                    async with db.execute(
                        "SELECT tags, description FROM FileRegistry WHERE sha256 >= ? AND sha256 < ? AND tags IS NOT NULL AND tags != '' AND tags != '[разное]' LIMIT 1",
                        (f"{sha}_", f"{sha}`"),
                    ) as cursor:
                        return await cursor.fetchone()

                try:
                    row = await execute_with_retry(_check_existing_tags, max_retries=3, base_delay=0.1)
                    if row:
                        tags = row[0]
                        if row[1]:
                            description = row[1]
                        logger.info(f"♻️ Skip Neuro: Tags found for SHA {sha[:8]}")
                except Exception as e:
                    logger.error(
                        f"DB Error checking existing tags for SHA {sha[:8]}: {e}",
                        exc_info=True,
                    )

                # 3. НЕЙРОНКА (Только если теги еще не найдены в БД или стоят временные fallback '[разное]')
                if tags is None or tags == "[разное]":
                    tags = None
                    now_ts = time.time()
                    if now_ts < _GLOBAL_API_EXHAUSTED_UNTIL:
                        logger.debug(
                            f"⏸️ [TAGGER] Vision APIs currently in cooldown ({(_GLOBAL_API_EXHAUSTED_UNTIL - now_ts):.1f}s left). Applying fallback '[разное]' without API call."
                        )
                        ai_response = "error_api_exhausted"
                    else:
                        ai_response = await get_neuro_tags(
                            resized_bytes,
                            is_video_storyboard=is_video_storyboard,
                        )
                    if ai_response in ("error_413", "error_too_large"):
                        tags = "error_too_large"
                        if is_review_worthy:
                            await _flag_uninspected_media_for_review(
                                db,
                                file_id,
                                f"Uninspected oversized media (Vision {ai_response})",
                                score=0.6,
                            )
                    elif ai_response in ("safety_rejected", "safety_blocked"):
                        # КРИТИЧЕСКИ: НИКОГДА не маскировать safety_rejected под аниме/этти!
                        # Не спамим админам в ЛС ДО DeepCheck: если DeepCheck запустится ниже, он сам
                        # вынесет вердикт и при необходимости отправит медиа на ревью.
                        tags = "safety_rejected"
                        description = "Vision API Safety Refusal (Pending DeepCheck Verification)"
                        logger.warning(f"🚨 [TAGGER] Vision API SAFETY REJECTION for {file_id[:16]}! Deferring admin DM until DeepCheck decides.")
                    elif ai_response == "error_api_exhausted":
                        tags = None  # Handled below
                    elif ai_response == "error_file_invalid":
                        tags = "error_no_tags"  # Permanent failure
                    elif ai_response:
                        import json
                        stripped = strip_reasoning_and_markup(ai_response).strip()
                        # Strip markdown fences if present
                        if stripped.startswith("```"):
                            lines = stripped.splitlines()
                            if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                                stripped = "\n".join(lines[1:-1]).strip()
                        # Extract and parse JSON object if present
                        s_idx = stripped.find("{")
                        e_idx = stripped.rfind("}")
                        if s_idx != -1 and e_idx != -1 and e_idx > s_idx:
                            try:
                                parsed = json.loads(stripped[s_idx:e_idx+1])
                                if isinstance(parsed, dict):
                                    raw_t = parsed.get("tags", "")
                                    if isinstance(raw_t, list):
                                        tags = ", ".join(str(t).strip() for t in raw_t if t)
                                    else:
                                        tags = str(raw_t or "").strip()
                                    if tags == "parse_error":
                                        tags = "media, photo"
                                    description = strip_reasoning_and_markup(str(parsed.get("description", "")).strip())
                                    if tags and _TAGGER_REASONING_LEAK_RE.search(tags):
                                        logger.warning(f"⚠️ [TAGGER] Rejected reasoning-leak tags for {file_id[:15]}.")
                                        tags = None
                                    if description and _TAGGER_REASONING_LEAK_RE.search(description):
                                        description = ""
                                    if tags:
                                        tags = re.sub(r"[\r\n\t]+", " ", tags)
                                        tags = re.sub(r"\s{2,}", " ", tags).strip()
                                        if len(tags) > 180 and re.match(r"^(?:на\s+изображении|это\s+)", tags, re.IGNORECASE):
                                            if not description:
                                                description = tags
                                            tags = "video" if is_video_storyboard else "media, photo"
                                    _GLOBAL_API_EXHAUSTED_STREAK = 0
                                    _GLOBAL_API_EXHAUSTED_UNTIL = 0.0
                            except Exception:
                                tags = None if _TAGGER_REASONING_LEAK_RE.search(stripped) else stripped
                        else:
                            tags = None if _TAGGER_REASONING_LEAK_RE.search(stripped) else stripped
                        if tags:
                            tags = re.sub(r"[\r\n\t]+", " ", tags)
                            tags = re.sub(r"\s{2,}", " ", tags).strip()
                            if len(tags) > 180 and re.match(r"^(?:на\s+изображении|это\s+)", tags, re.IGNORECASE):
                                if not description:
                                    description = tags
                                tags = "video" if is_video_storyboard else "media, photo"

                if tags is not None and tags != "[разное]" and file_id in TEMP_FAILED_FILES:
                    del TEMP_FAILED_FILES[file_id]

                worker_sleep = 0.0
                if tags is None and ai_response == "error_api_exhausted":
                    _GLOBAL_API_EXHAUSTED_STREAK += 1
                    entry = TEMP_FAILED_FILES.get(file_id)
                    fail_cnt = ((entry.get("cnt", 0) + 1) if isinstance(entry, dict) else 1)

                    # Worker-level exponential backoff with jitter (20s, 30s, 45s, 67s... max 180s)
                    worker_sleep = min(180.0, 20.0 * (1.5 ** min(_GLOBAL_API_EXHAUSTED_STREAK - 1, 4))) + random.uniform(2.0, 8.0)
                    _GLOBAL_API_EXHAUSTED_UNTIL = time.time() + worker_sleep

                    if fail_cnt >= 3:
                        # Max retries reached — settle permanently as safe local tag 'разное'
                        tags = "разное"
                        description = "Медиафайл [разное] (исчерпаны попытки нейро-тегирования из-за лимитов API)"
                        logger.warning(
                            f"⚠️ [TAGGER] AI tagging permanently exhausted after {fail_cnt} attempts for {file_id[:15]}. Settled with tag 'разное'."
                        )
                        if file_id in TEMP_FAILED_FILES:
                            del TEMP_FAILED_FILES[file_id]
                    else:
                        # Graceful fallback: assign safe default tag '[разное]' and schedule queue retry
                        tags = "[разное]"
                        description = f"Медиафайл [разное] (автоматическое тегирование временно недоступно из-за лимитов API, попытка {fail_cnt}/3)"

                        # Exponential backoff with jitter for individual file retry in queue
                        retry_delay = min(600.0, 60.0 * (1.5 ** (fail_cnt - 1))) + random.uniform(5.0, 20.0)
                        TEMP_FAILED_FILES[file_id] = {
                            "until": time.time() + retry_delay,
                            "cnt": fail_cnt,
                        }
                        logger.warning(
                            f"⏸️ [TAGGER] Vision models exhausted (attempt {fail_cnt}/3 for {file_id[:15]}). "
                            f"Applied fallback '[разное]', scheduled queue retry in {retry_delay:.0f}s. Worker pause {worker_sleep:.1f}s."
                        )

                elif tags is None:
                    entry = TEMP_FAILED_FILES.get(file_id)
                    fail_cnt = ((entry.get("cnt", 0) + 1) if isinstance(entry, dict) else 1)
                    if fail_cnt >= 2:
                        default_style = "media, photo" if file_type in ("photo", "image") else (f"media, {file_type}" if file_type else "media, image")
                        tags = default_style
                        description = "Медиафайл (автоматическое тегирование временно недоступно)"
                        logger.warning(f"⚠️ [TAGGER] AI tagging failed after {fail_cnt} attempts for {file_id[:15]}. Applying fallback tags ('{tags}') with visual hashes.")
                        if file_id in TEMP_FAILED_FILES:
                            del TEMP_FAILED_FILES[file_id]
                    else:
                        cooldown_secs = 10
                        logger.warning(f"⏸️ [TAGGER] Internal error (attempt {fail_cnt}/2 for {file_id[:15]}). Pausing tagger for {cooldown_secs}s cooldown before next file.")
                        TEMP_FAILED_FILES[file_id] = {
                            "until": time.time() + 180,
                            "cnt": fail_cnt,
                        }
                        # Save partial hashes right away
                        async def _save_partial_hashes_err():
                            async with db_transaction(db):
                                await db.execute(
                                    """
                                    INSERT INTO FileRegistry (sha256, phash, file_id, thumbnail_id, file_type, created_at, blurhash, tags)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                                    ON CONFLICT(sha256) DO UPDATE SET
                                        phash = COALESCE(excluded.phash, FileRegistry.phash),
                                        blurhash = COALESCE(excluded.blurhash, FileRegistry.blurhash)
                                    """,
                                    (sha, phash, file_id, thumb_id, file_type, time.time(), b_hash),
                                )
                        try:
                            await execute_with_retry(_save_partial_hashes_err, max_retries=3, base_delay=0.1)
                        except Exception as p_err:
                            logger.debug(f"Partial hashes save note: {p_err}")

                        await asyncio.sleep(cooldown_secs)
                        continue


                tag_mark = "🏷️" if (tags and "error" not in tags) else "⚪"

                async def _save_tags_registry():
                    async with db_transaction(db):
                        async with db.execute(
                            """
                            UPDATE FileRegistry 
                            SET tags = ?, description = COALESCE(?, description), phash = ?, blurhash = ?
                            WHERE file_id = ?
                        """,
                            (tags, description, phash, b_hash, file_id),
                        ) as cursor:
                            updated_rows = cursor.rowcount

                        if updated_rows == 0:
                            async with db.execute(
                                "SELECT file_id FROM FileRegistry WHERE sha256 = ?",
                                (sha,),
                            ) as cursor:
                                existing_sha_row = await cursor.fetchone()

                            if existing_sha_row:
                                # Update existing primary record
                                await db.execute(
                                    """
                                    UPDATE FileRegistry 
                                    SET tags = ?, description = COALESCE(?, description), phash = ?, blurhash = ?
                                    WHERE sha256 = ?
                                    """,
                                    (tags, description, phash, b_hash, sha),
                                )
                                # Permanently index the secondary file_id
                                sec_sha = f"{sha}_{file_id}"
                                await db.execute(
                                    """
                                    INSERT OR REPLACE INTO FileRegistry 
                                    (sha256, phash, file_id, thumbnail_id, file_type, created_at, blurhash, tags, description)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        sec_sha,
                                        phash,
                                        file_id,
                                        thumb_id,
                                        file_type,
                                        time.time(),
                                        b_hash,
                                        tags,
                                        description,
                                    ),
                                )
                            else:
                                await db.execute(
                                    """
                                    INSERT INTO FileRegistry 
                                    (sha256, phash, file_id, thumbnail_id, file_type, created_at, blurhash, tags, description)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    ON CONFLICT(sha256) DO UPDATE SET
                                        tags = excluded.tags,
                                        description = COALESCE(excluded.description, FileRegistry.description),
                                        phash = excluded.phash,
                                        blurhash = excluded.blurhash
                                    """,
                                    (
                                        sha,
                                        phash,
                                        file_id,
                                        thumb_id,
                                        file_type,
                                        time.time(),
                                        b_hash,
                                        tags,
                                        description,
                                    ),
                                )

                db_save_ok = False
                try:
                    await execute_with_retry(_save_tags_registry, max_retries=5, base_delay=0.1)
                    db_save_ok = True
                    logger.info(
                        f"🖼 [BG_TAGGER] ✅ {(file_type or 'media').upper()} {file_id[:12]} | {tag_mark} | Tags: '{tags[:200] if tags else 'none'}...'"
                    )
                except Exception as e:
                    logger.error(
                        f"❌ [BG_TAGGER] DB Save error for {file_id[:12]}: {e}",
                        exc_info=True,
                    )

                # === АВТО-ЗАЩИТА + МНОГОЭТАПНЫЙ DEEP CHECK ===
                await dispatch_post_tag_moderation(
                    file_id=file_id,
                    tags=tags,
                    description=description or "",
                    file_type=file_type or "",
                    fname=valid_task.get("fname") or "",
                    resized_bytes=resized_bytes,
                    db_save_ok=db_save_ok,
                )

                if worker_sleep > 0:
                    await asyncio.sleep(worker_sleep)
                    continue

                if not tags and ai_response != "error_api_exhausted":
                    entry = TEMP_FAILED_FILES.get(file_id)
                    fail_cnt = (entry.get("cnt", 0) + 1) if isinstance(entry, dict) else 1
                    if fail_cnt >= 5:
                        logger.warning(f"⛔ [TAGGER] No tags 5 times for {file_id[:15]}. Marking as 'error_no_tags'.")
                        async def _save_no_tags():
                            async with db_transaction(db):
                                async with db.execute("UPDATE FileRegistry SET tags='error_no_tags' WHERE file_id=?", (file_id,)) as cursor:
                                    if cursor.rowcount == 0:
                                        dummy_sha = f"notags_{file_id}"
                                        await db.execute(
                                            "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, ?, 'error_no_tags', ?)",
                                            (dummy_sha, file_id, thumb_id, file_type, time.time()),
                                        )

                        try:
                            await execute_with_retry(_save_no_tags, max_retries=5, base_delay=0.1)
                        except Exception as e:
                            logger.error(f"DB Error saving error_no_tags: {e}")
                        if file_id in TEMP_FAILED_FILES:
                            del TEMP_FAILED_FILES[file_id]
                    else:
                        TEMP_FAILED_FILES[file_id] = {"until": time.time() + 60, "cnt": fail_cnt}

            except Exception as e:
                logger.error(f"💥 Crit fail {file_id}: {e}", exc_info=True)
                entry = TEMP_FAILED_FILES.get(file_id)
                fail_cnt = (entry.get("cnt", 0) + 1) if isinstance(entry, dict) else 1
                if fail_cnt >= 3:
                    logger.warning(f"⛔ [TAGGER] Crit fail 3 times for {file_id[:15]}. Marking as 'error'.")
                    async def _save_crit_fail():
                        async with db_transaction(db):
                            async with db.execute("UPDATE FileRegistry SET tags='error' WHERE file_id=?", (file_id,)) as cursor:
                                if cursor.rowcount == 0:
                                    dummy_sha = f"error_{file_id}"
                                    await db.execute(
                                        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, ?, ?, 'error', ?)",
                                        (dummy_sha, file_id, thumb_id, file_type, time.time()),
                                    )

                    try:
                        await execute_with_retry(_save_crit_fail, max_retries=5, base_delay=0.1)
                    except Exception as db_err:
                        logger.error(f"DB Error saving crit error: {db_err}")
                    if file_id in TEMP_FAILED_FILES:
                        del TEMP_FAILED_FILES[file_id]
                else:
                    TEMP_FAILED_FILES[file_id] = {"until": time.time() + 300, "cnt": fail_cnt}

            # Пауза между файлами (строго >= 5 сек для защиты API-ключей от спама)
            await asyncio.sleep(5.0)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.critical(f"Loop crash: {e}", exc_info=True)
            await asyncio.sleep(30)
