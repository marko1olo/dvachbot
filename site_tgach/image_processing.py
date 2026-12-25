import asyncio
from common.task_manager import spawn_task
"""
This module provides functionality for processing and uploading images and other media files 
to a specified channel using the Telegram Bot API. It includes various image processing 
techniques such as applying filters, generating thumbnails, and calculating perceptual hashes 
for deduplication purposes.
Key Functions:
- clean_tags_string: Cleans and formats a string by removing extra spaces and commas.
- apply_srgb_to_linear: Converts an sRGB value to linear color space.
- sign_pow: Computes the signed power of a value.
- encode_83: Encodes a value into a base-83 string.
- encode_dc: Encodes the DC component of a blurhash.
- encode_ac: Encodes the AC components of a blurhash.
- encode_blurhash_internal: Generates a blurhash string from an image.
- _grimdark_worker: Processes an image to apply a "grimdark" filter in a separate process.
- apply_grimdark_filter_async: Asynchronous wrapper for the grimdark filter worker.
- process_and_upload_image: Processes an uploaded file, checks for deduplication, 
    generates thumbnails, and uploads the file to the specified Telegram channel.
Constants:
- MIRROR_SEMAPHORE: Limits the number of concurrent uploads.
- THUMBNAIL_SIZE: Defines the size of generated thumbnails.
- TELEGRAM_PHOTO_LIMIT: Maximum size for photos uploaded to Telegram.
- TELEGRAM_DOCUMENT_LIMIT: Maximum size for documents uploaded to Telegram.
Dependencies:
- asyncio: For asynchronous programming.
- logging: For logging messages.
- re: For regular expressions.
- os: For file path manipulations.
- hashlib: For generating file hashes.
- math: For mathematical operations.
- imagehash: For calculating perceptual hashes.
- BytesIO: For handling byte streams.
- FastAPI: For handling file uploads and HTTP exceptions.
- PIL (Pillow): For image processing.
- aiogram: For interacting with the Telegram Bot API.
- common.database: For database operations related to file handling.
- site_tgach.catbox: For uploading files to Catbox.
- site_tgach.huggingface: For uploading files to Hugging Face.
- site_tgach.mtproto_client: For MTProto file uploads.
- common.bot_pool: For managing a pool of Telegram bots.
"""
import logging
import re
import time
import math
import imagehash
from io import BytesIO
from common.database import add_file_mirror, check_file_deduplication, register_new_file, register_file_owner, check_phash_ban, add_to_hf_queue
from common.secret_redaction import install_logging_redaction
from site_tgach.catbox import upload_url_to_catbox, upload_bytes_to_catbox
from site_tgach.huggingface import upload_to_hf
from site_tgach.mirror_health import has_available_hf_repo
from site_tgach.zeroxzero import is_0x0_available, upload_url_to_0x0, upload_bytes_to_0x0
from site_tgach.mtproto_client import upload_file_mtproto
from fastapi import UploadFile, HTTPException
from PIL import Image, ImageOps
from aiogram import Bot
from aiogram.types import BufferedInputFile
from common.board_config import SHADOW_CHANNEL_ID
from aiogram.exceptions import (
    TelegramRetryAfter,
    TelegramNetworkError,
    TelegramBadRequest
)
from concurrent.futures import ThreadPoolExecutor
MIRROR_SEMAPHORE = asyncio.Semaphore(10) # Максимум 10 одновременных заливов
logging.basicConfig(level=logging.INFO)
install_logging_redaction()
logger = logging.getLogger("uploader")
THUMBNAIL_SIZE = (320, 320)
Image.MAX_IMAGE_PIXELS = 16_000_000
TELEGRAM_PHOTO_LIMIT = 10 * 1024 * 1024  # 10 MB
TELEGRAM_DOCUMENT_LIMIT = 50 * 1024 * 1024 # 50 MB

_PERMANENT_CHANNEL_ERROR_PATTERNS = (
    "chat not found",
    "bot was kicked",
    "have no rights",
    "not enough rights",
    "need administrator rights",
    "channel_private",
    "chat_write_forbidden",
    "chat_admin_required",
    "bot is not a member",
)


def is_permanent_channel_error(err: Exception | str | None) -> bool:
    """Returns True when Telegram reports a permanent storage channel access/existence failure."""
    if err is None:
        return False
    msg = str(err).lower()
    return any(pattern in msg for pattern in _PERMANENT_CHANNEL_ERROR_PATTERNS)

def is_valid_media_magic(data: bytes, ext: str = "") -> bool:
    """
    Проверяет соответствие содержимого файла реальным медиа-форматам по magic bytes.
    Блокирует SVG, HTML, XML-бомбы, shell-скрипты, PE/ELF исполняемые файлы и zip-архивы.
    """
    if not data or len(data) < 4:
        return False
    # SVG / HTML / XML checks
    prefix_lower = data[:512].lower()
    if (
        b"<html" in prefix_lower
        or b"<!doctype html" in prefix_lower
        or b"<svg" in prefix_lower
        or b"<?xml" in prefix_lower
        or b"<script" in prefix_lower
        or b"<!entity" in prefix_lower
    ):
        return False
    # Executable / Archive checks
    if data[:2] == b"MZ" or data[:4] == b"\x7fELF" or data[:4] == b"PK\x03\x04":
        return False
    # Known magic headers
    # JPEG: \xff\xd8\xff
    if data[:3] == b"\xff\xd8\xff":
        return True
    # PNG: \x89PNG\r\n\x1a\n
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    # GIF: GIF87a, GIF89a
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    # WEBP: RIFF....WEBP
    if data[:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WEBP":
        return True
    # MP4 / MOV / M4V (ISO Base Media): ....ftyp
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return True
    # Matroska / WebM: \x1a\x45\xdf\xa3
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return True
    # OGG: OggS
    if data[:4] == b"OggS":
        return True
    # MP3: ID3 or MPEG sync frame
    if data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return True
    # WAV: RIFF....WAVE
    if data[:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WAVE":
        return True
    # FLAC: fLaC
    if data[:4] == b"fLaC":
        return True
    return False
def clean_tags_string(text: str | None) -> str | None:
    if not text: return None
    cleaned = " ".join(text.split())
    cleaned = cleaned.replace(", ,", ",").replace(",,", ",")
    return cleaned
def apply_srgb_to_linear(value):
    v = value / 255.0
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

def sign_pow(val, exp):
    return math.copysign(abs(val) ** exp, val)

def encode_83(value, length):
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz#$%*+,-.:;=?@[]^_{|}~"
    return "".join(chars[(value // (83 ** (length - i))) % 83] for i in range(1, length + 1))

def encode_dc(value):
    rounded = [int(min(255, max(0, v * 255 + 0.5))) for v in value]
    return encode_83(rounded[0] << 16 | rounded[1] << 8 | rounded[2], 4)

def encode_ac(value, max_val):
    quant = [int(max(0, min(18, math.floor(sign_pow(v / max_val, 0.5) * 9 + 9.5)))) for v in value]
    return encode_83(quant[0] * 19 * 19 + quant[1] * 19 + quant[2], 2)

def encode_blurhash_internal(image: Image.Image, components_x: int, components_y: int):
    if image.mode != "RGB": image = image.convert("RGB")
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
    dc = factors[0]; ac = factors[1:]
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
    for factor in ac: hash_list.append(encode_ac(factor, max_val))
    return "".join(hash_list)

_process_pool = None

MAX_PIXELS = 16_000_000

def _grimdark_worker(image_bytes: bytes) -> bytes:
    """
    Функция-воркер. Запускается в отдельном ПРОЦЕССЕ.
    """
    try:
        from PIL import Image, ImageEnhance, ImageFilter
        import random
        Image.MAX_IMAGE_PIXELS = MAX_PIXELS
        stream = BytesIO(image_bytes)
        with Image.open(stream) as img:
            width, height = img.size
            if width * height > MAX_PIXELS:
                return image_bytes

            if img.mode != 'RGB':
                img = img.convert('RGB')

            # Тяжелая обработка
            enhancer = ImageEnhance.Contrast(img)
            img = enhancer.enhance(1.2)
            enhancer = ImageEnhance.Color(img)
            img = enhancer.enhance(0.6)

            noise = Image.effect_noise((width, height), 15).convert('RGB')
            img = Image.blend(img, noise, 0.15)

            overlay_color = random.choice([(40, 10, 0), (10, 20, 10), (30, 0, 0)])
            overlay = Image.new('RGB', img.size, overlay_color)
            img = Image.blend(img, overlay, 0.2)
            img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))

            output = BytesIO()
            img.save(output, format='JPEG', quality=85)
            return output.getvalue()
    except Exception as e:
        logger.warning(f"Grimdark process error: {e}")
        return image_bytes

async def apply_grimdark_filter_async(image_bytes: bytes) -> bytes:
    """Асинхронная обертка для вызова в процессе"""
    global _process_pool
    if _process_pool is None:
        _process_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="grimdark")

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_process_pool, _grimdark_worker, image_bytes)
async def process_and_upload_image(
    file: UploadFile,
    max_size_bytes: int,
    bot: Bot,
    channel_id: int
) -> dict:
    import os
    import hashlib

    content_type = file.content_type
    original_filename = file.filename or "file"

    ALLOWED_EXTS = {
        '.jpg', '.jpeg', '.png', '.webp', '.gif',
        '.mp4', '.webm', '.mov', '.mkv',
        '.ogg', '.mp3', '.wav', '.opus'
    }
    ext = os.path.splitext(original_filename)[1].lower()
    if ext not in ALLOWED_EXTS:
        raise HTTPException(status_code=400, detail="Unsupported or disallowed file extension")

    ALLOWED_MIME_TYPES = {
        'image/jpeg', 'image/png', 'image/webp', 'image/gif',
        'video/mp4', 'video/webm', 'video/quicktime', 'video/x-matroska',
        'audio/ogg', 'audio/mpeg', 'audio/mp3', 'audio/wav', 'audio/x-wav', 'audio/opus',
        'application/ogg', 'application/octet-stream'
    }
    ct_clean = (content_type or "").lower().split(";")[0].strip()
    if ct_clean and ct_clean not in ALLOWED_MIME_TYPES:
        raise HTTPException(status_code=400, detail="Disallowed MIME type")
    if any(bad in ct_clean for bad in ("svg", "html", "javascript", "script", "xml", "application/x-")):
        raise HTTPException(status_code=400, detail="Disallowed MIME type")

    if hasattr(file, 'size') and isinstance(file.size, int) and file.size > max_size_bytes:
         raise HTTPException(status_code=413, detail="File too large")

    try:
        await file.seek(0)
        contents = await file.read()
    except Exception:
        raise HTTPException(400, "Client disconnected during upload")

    if len(contents) > max_size_bytes:
        raise HTTPException(status_code=413, detail="File too large")

    if not is_valid_media_magic(contents, ext):
        raise HTTPException(status_code=400, detail="Corrupted or disallowed media format")

    HASH_LIMIT = 50 * 1024 * 1024
    is_image_mime = ct_clean.startswith("image/")
    sha256_hash = None
    dedup_result = None

    def _sha256_hex_chunked(data: bytes) -> str:
        hasher = hashlib.sha256()
        view = memoryview(data)
        chunk_size = 1024 * 1024
        for offset in range(0, len(view), chunk_size):
            hasher.update(view[offset : offset + chunk_size])
        return hasher.hexdigest()

    sha256_hash = await asyncio.to_thread(_sha256_hex_chunked, contents)
    dedup_result = await check_file_deduplication(sha256_hash)

    if dedup_result:
        if dedup_result.get("banned"):
            return {"banned": True, "reason": "Banned by SHA256"}
        if dedup_result.get("found"):
            return {
                "type": dedup_result['type'],
                "original_file_id": dedup_result['original_file_id'],
                "thumbnail_file_id": dedup_result['thumbnail_file_id'],
                "filename": original_filename,
                "phash": dedup_result.get('phash'),
                "blurhash": dedup_result.get('blurhash'),
                "sha256": sha256_hash,
                "dedup_found": True,
                "owner_bot_id": dedup_result.get("owner_bot_id"),
                "thumbnail_owner_bot_id": dedup_result.get("thumbnail_owner_bot_id"),
            }

    clean_name = re.sub(r'[^a-zA-Z0-9._-]', '_', original_filename)
    clean_name = re.sub(r'_+', '_', clean_name).strip('_')
    name_part, ext_part = os.path.splitext(clean_name)
    if len(name_part) > 50: name_part = name_part[:50]
    filename = f"{name_part}{ext_part}"
    if not filename or filename == ext_part:
        filename = f"file_{int(time.time())}{ext_part}"

    file_type = "document"
    if (ct_clean.startswith("image/") or filename.lower().endswith(('.jpg', '.jpeg', '.png'))) and ct_clean != "image/gif":
        file_type = "image"
    elif (ct_clean in ["video/mp4", "video/quicktime"] or filename.lower().endswith(('.mp4', '.mov', '.mkv'))) and not filename.lower().endswith('.webm'):
        file_type = "video"
    elif filename.lower().endswith('.webm'):
        file_type = "document"
    elif ct_clean == "image/gif" or filename.lower().endswith(".gif"):
        file_type = "gif"
    elif ct_clean.startswith("audio/") or ct_clean == "application/ogg":
        file_type = "audio"
    if ct_clean == "image/webp" or filename.lower().endswith(".webp"):
        file_type = "sticker"

    phash_str = None
    blurhash_str = None
    thumbnail_bytes = None
    is_image = file_type == "image"

    if is_image:
        try:
            def _validate_and_phash():
                try:
                    with Image.open(BytesIO(contents)) as img:
                        if img.format not in ['JPEG', 'PNG', 'WEBP']: return None
                        if max(img.size) > 128:
                            img.thumbnail((128, 128))
                        return str(imagehash.phash(img))
                except Image.DecompressionBombError:
                    logger.warning("💣 Decompression bomb detected in _validate_and_phash")
                    return None

            try:
                thumbnail_bytes = await create_thumbnail_in_memory(contents)
            except Exception as e:
                logger.debug(f"Thumbnail creation error: {e}")
                thumbnail_bytes = None

            try:
                phash_str = await asyncio.to_thread(_validate_and_phash)
            except Exception as e:
                logger.debug(f"pHash calculation error: {e}")
                phash_str = None

            if phash_str and await check_phash_ban(phash_str):
                return {"banned": True, "reason": "Banned by pHash"}

            if thumbnail_bytes:
                try:
                    def _calc_blur():
                        with Image.open(BytesIO(thumbnail_bytes)) as im:
                            small = im.resize((32, 32))
                            return encode_blurhash_internal(small, 4, 3)
                    blurhash_str = await asyncio.to_thread(_calc_blur)
                except Exception as e:
                    logger.debug(f"Blurhash calculation failed: {e}")
        except Exception as e:
            logger.warning(f"Image processing error: {e}")

    last_error = None
    result_data = None

    for attempt_bot_idx in range(1): # Оптимизация: используем одного бота, чтобы сократить ожидание
        current_bot = bot
        current_bot_id = getattr(current_bot, 'id', 'unknown')

        async def _send_with_retry(method_name, input_file_obj, **kwargs):
            # Для тяжелых файлов (>20MB) сокращаем попытки Bot API, чтобы быстрее уйти в MTProto
            max_attempts = 2 if len(contents) < 20 * 1024 * 1024 else 1
            for attempt in range(1, max_attempts + 1):
                try:
                    method = getattr(current_bot, method_name)
                    # Сокращаем таймаут до 35с (стандарт для веб-запроса)
                    return await method(request_timeout=35, **kwargs)
                except TelegramRetryAfter as e:
                    if e.retry_after > 10: raise # Если флудвейт большой, не ждем
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramBadRequest as e:
                    if "DIMENSIONS" in str(e).upper() and method_name == "send_photo":
                        raise ValueError("FALLBACK_TO_DOC")
                    raise e
                except (TelegramNetworkError, asyncio.TimeoutError, Exception) as send_err:
                    if is_permanent_channel_error(send_err) or attempt == max_attempts:
                        raise
                    await asyncio.sleep(1)

        def get_fid(obj):
            """Универсальный поиск file_id в любом объекте или сообщении."""
            if not obj: return None
            if hasattr(obj, 'file_id'): return obj.file_id
            for attr in ['video', 'document', 'animation', 'sticker', 'audio', 'voice']:
                field = getattr(obj, attr, None)
                if field and hasattr(field, 'file_id'):
                    return field.file_id
            photo = getattr(obj, 'photo', None)
            if photo and isinstance(photo, list) and len(photo) > 0:
                return photo[-1].file_id

            return None

        try:
            input_file = BufferedInputFile(contents, filename=filename)
            result_file_id = None
            thumb_id = None
            final_type = file_type

            if file_type == "image":
                try:
                    is_too_heavy_for_photo = len(contents) > 9 * 1024 * 1024

                    if not is_too_heavy_for_photo:
                        try:
                            sent_original = await _send_with_retry("send_photo", input_file, chat_id=channel_id, photo=input_file)
                            if sent_original and sent_original.photo:
                                result_file_id = get_fid(sent_original.photo[-1])
                                thumb_id = get_fid(sent_original.photo[0])
                        except ValueError:
                            is_too_heavy_for_photo = True

                    if is_too_heavy_for_photo or not result_file_id:
                        sent_original = await _send_with_retry("send_document", input_file, chat_id=channel_id, document=input_file)
                        if sent_original and sent_original.document:
                            result_file_id = get_fid(sent_original.document)
                            if sent_original.document.thumbnail:
                                thumb_id = get_fid(sent_original.document.thumbnail)

                except Exception as e:
                    logger.error(f"Image sub-upload failed: {e}", exc_info=True)
                    raise e

            elif file_type == "video":
                sent_msg = await _send_with_retry("send_video", input_file, chat_id=channel_id, video=input_file)
                result_file_id = get_fid(sent_msg)
                media_obj = getattr(sent_msg, 'video', None) or getattr(sent_msg, 'document', None) or getattr(sent_msg, 'animation', None)
                if media_obj and getattr(media_obj, 'thumbnail', None):
                    thumb_id = get_fid(media_obj.thumbnail)
                final_type = "video"

            elif file_type == "gif":
                sent_msg = await _send_with_retry("send_animation", input_file, chat_id=channel_id, animation=input_file)
                result_file_id = get_fid(sent_msg)

                media_obj = getattr(sent_msg, 'animation', None) or getattr(sent_msg, 'document', None)
                if media_obj and getattr(media_obj, 'thumbnail', None):
                    thumb_id = get_fid(media_obj.thumbnail)
                final_type = "animation"

            elif file_type == "audio":
                kw = "voice" if ("ogg" in ct_clean or "opus" in ct_clean) else "audio"
                method = "send_voice" if kw == "voice" else "send_audio"
                sent_msg = await _send_with_retry(method, input_file, chat_id=channel_id, **{kw: input_file})

                if kw == "voice":
                    voice_obj = getattr(sent_msg, 'voice', None)
                    result_file_id = get_fid(voice_obj)
                else:
                    audio_obj = getattr(sent_msg, 'audio', None)
                    result_file_id = get_fid(audio_obj)
                    if audio_obj and getattr(audio_obj, 'thumbnail', None):
                        thumb_id = get_fid(audio_obj.thumbnail)
                final_type = kw

            elif file_type == "sticker":
                sent_msg = await _send_with_retry("send_sticker", input_file, chat_id=channel_id, sticker=input_file)
                result_file_id = get_fid(getattr(sent_msg, 'sticker', None))
                if getattr(sent_msg, 'sticker', None) and getattr(sent_msg.sticker, 'thumbnail', None):
                    thumb_id = get_fid(sent_msg.sticker.thumbnail)
                final_type = "sticker"

            else:
                sent_msg = await _send_with_retry("send_document", input_file, chat_id=channel_id, document=input_file)
                result_file_id = get_fid(getattr(sent_msg, 'document', None))
                if getattr(sent_msg, 'document', None) and getattr(sent_msg.document, 'thumbnail', None):
                    thumb_id = get_fid(sent_msg.document.thumbnail)
                final_type = "document"

            if not result_file_id:
                logger.info(f"🔄 Bot API failed for {filename}. Trying MTProto Fallback...")
                mt_res = await upload_file_mtproto(current_bot.token, channel_id, contents, filename, file_type)
                if mt_res and mt_res.get('file_id'):
                    result_file_id = mt_res['file_id']
                    thumb_id = mt_res.get('thumb_id')
                    channel_msg_id = mt_res.get('message_id')
                else:
                    raise Exception(f"Both Bot API and MTProto failed for {filename}")
            else:
                channel_msg_id = None
                if 'sent_original' in locals():
                    channel_msg_id = sent_original.message_id
                elif 'sent_msg' in locals():
                    channel_msg_id = sent_msg.message_id

            result_data = {
                "type": final_type,
                "original_file_id": result_file_id,
                "thumbnail_file_id": thumb_id,
                "filename": filename,
                "phash": phash_str,
                "blurhash": blurhash_str,
                "sha256": sha256_hash,
                "channel_message_id": channel_msg_id
            }
            break

        except Exception as e:
            logger.error(f"Bot {current_bot_id} upload failed: {e}", exc_info=True)
            last_error = e
            continue

    if not result_data:
        if last_error and is_permanent_channel_error(last_error):
            status_code = 404 if "chat not found" in str(last_error).lower() else 422
            raise HTTPException(
                status_code=status_code,
                detail=f"Storage channel unavailable: {last_error}",
            )
        raise HTTPException(status_code=500, detail=f"Upload failed: {last_error}")

    try:
        await register_new_file(
            sha256_hash,
            phash_str,
            result_data['original_file_id'],
            result_data['thumbnail_file_id'],
            result_data['type'],
            blurhash_str
        )
        if current_bot_id and str(current_bot_id) not in ('unknown', 'None'):
            if result_data.get('original_file_id'):
                await register_file_owner(result_data['original_file_id'], current_bot_id)
            if result_data.get('thumbnail_file_id'):
                await register_file_owner(result_data['thumbnail_file_id'], current_bot_id)
    except Exception as e:
        logger.error(f"DB Register error: {e}", exc_info=True)

    spawn_task(_upload_mirrors_task(
        current_bot,
        result_data['original_file_id'],
        file_bytes=contents,
        filename=filename,
        related_id=result_data['thumbnail_file_id'],
        thumb_bytes=thumbnail_bytes
    ))

    return result_data
_thumb_process_pool = None

def shutdown_image_executors():
    global _process_pool, _thumb_process_pool
    for executor in (_process_pool, _thumb_process_pool):
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
    _process_pool = None
    _thumb_process_pool = None

async def create_thumbnail_in_memory(image_bytes: bytes) -> bytes | None:
    global _thumb_process_pool
    if _thumb_process_pool is None:
        _thumb_process_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="thumb")

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_thumb_process_pool, _create_thumbnail_sync_in_memory, image_bytes)

def _create_thumbnail_sync_in_memory(image_bytes: bytes) -> bytes | None:
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            img = ImageOps.exif_transpose(img)

            img.thumbnail(THUMBNAIL_SIZE)
            buffer = BytesIO()
            if img.mode in ("RGBA", "P"): img = img.convert("RGB")

            img.save(buffer, format="JPEG", optimize=True, quality=85)
            buffer.seek(0)
            return buffer.getvalue()
    except Image.DecompressionBombError:
        logger.warning("💣 Detected Decompression Bomb attempt!")
        return None
    except Exception as e:
        logger.error(f"Thumbnail error: {e}", exc_info=True)
        return None
async def _upload_mirrors_task(bot: Bot, file_id: str, file_bytes: bytes, filename: str, related_id: str = None, thumb_bytes: bytes = None):
    # 1. Теневой канал (Shadow)
    try:
        if SHADOW_CHANNEL_ID:
            shadow_fid = None
            shadow_thumb_fid = None
            try:
                msg = None
                # Пробуем разные методы отправки
                methods = [
                    (bot.send_video, {'video': file_id}),
                    (bot.send_document, {'document': file_id}),
                    (bot.send_photo, {'photo': file_id}),
                    (bot.send_animation, {'animation': file_id})
                ]
                for method, kwargs in methods:
                    try:
                        msg = await method(chat_id=SHADOW_CHANNEL_ID, **kwargs)
                        if msg: break
                    except Exception as e:
                        logger.debug(f"Shadow send method failed: {e}")
                        continue

                if msg:
                    # Извлекаем ID из результата
                    if msg.video:
                        shadow_fid = msg.video.file_id
                        if msg.video.thumbnail: shadow_thumb_fid = msg.video.thumbnail.file_id
                    elif msg.document:
                        shadow_fid = msg.document.file_id
                        if msg.document.thumbnail: shadow_thumb_fid = msg.document.thumbnail.file_id
                    elif msg.photo:
                        shadow_fid = msg.photo[-1].file_id
                    elif msg.animation:
                        shadow_fid = msg.animation.file_id
                        if msg.animation.thumbnail: shadow_thumb_fid = msg.animation.thumbnail.file_id
            except Exception:
                logger.error("Shadow upload task failed", exc_info=True)

            if shadow_fid:
                await add_file_mirror(file_id, 'tg_shadow', shadow_fid)
            if related_id and shadow_thumb_fid:
                await add_file_mirror(related_id, 'tg_shadow', shadow_thumb_fid)
    except Exception as e:
        logger.error(f"Shadow task error: {e}", exc_info=True)

    # 2. Логика зеркал (Catbox + HF + 0x0)
    hf_available = has_available_hf_repo()
    if related_id:
        if hf_available:
            await add_to_hf_queue(related_id)

        # Зеркалируем превью (миниатюру) на Catbox
        catbox_thumb_link = None
        if thumb_bytes:
            try:
                catbox_thumb_link = await upload_bytes_to_catbox(thumb_bytes, f"thumb_{related_id}.jpg")
                if catbox_thumb_link:
                    await add_file_mirror(related_id, 'catbox', catbox_thumb_link)
            except Exception as ex:
                logger.error(f"Error direct uploading thumb to catbox: {ex}")

        if not catbox_thumb_link:
            from common.database import add_to_mirror_queue
            await add_to_mirror_queue(related_id, 'catbox')

        # Зеркалируем превью (миниатюру) на 0x0
        zeroxzero_thumb_link = None
        if is_0x0_available():
            if thumb_bytes:
                try:
                    zeroxzero_thumb_link = await upload_bytes_to_0x0(thumb_bytes, f"thumb_{related_id}.jpg")
                    if zeroxzero_thumb_link:
                        await add_file_mirror(related_id, '0x0', zeroxzero_thumb_link)
                except Exception as ex:
                    logger.error(f"Error direct uploading thumb to 0x0: {ex}")

            if not zeroxzero_thumb_link:
                from common.database import add_to_mirror_queue
                await add_to_mirror_queue(related_id, '0x0')

    # Если файл > 19MB, Telegram не отдаст ссылку. Грузим байты напрямую.
    SIZE_LIMIT = 19 * 1024 * 1024

    if len(file_bytes) > SIZE_LIMIT:
        logger.info(f"🐘 Large file ({len(file_bytes)//1024//1024}MB) detected. Using Direct Bytes Upload strategy.")

        async def _catbox_direct():
            link = await upload_bytes_to_catbox(file_bytes, filename)
            if link: await add_file_mirror(file_id, 'catbox', link)

        async def _hf_direct():
            if not hf_available:
                return
            link = await upload_to_hf(file_bytes, filename)
            if link: await add_file_mirror(file_id, 'huggingface', link)

        async def _zeroxzero_direct():
            if not is_0x0_available():
                return
            link = await upload_bytes_to_0x0(file_bytes, filename)
            if link: await add_file_mirror(file_id, '0x0', link)

        await asyncio.gather(_catbox_direct(), _hf_direct(), _zeroxzero_direct())

    else:
        # Файл маленький, идем по стандартному пути (очереди и ссылки)
        if hf_available:
            await add_to_hf_queue(file_id)

        try:
            tg_url = None
            file_info = await bot.get_file(file_id)
            file_path = getattr(file_info, "file_path", None)

            if file_path:
                tg_url = f"https://api.telegram.org/file/bot{bot.token}/{file_path}"
                catbox_link = await upload_url_to_catbox(tg_url)
            else:
                catbox_link = None

            if catbox_link:
                await add_file_mirror(file_id, 'catbox', catbox_link)
            else:
                from common.database import add_to_mirror_queue
                await add_to_mirror_queue(file_id, 'catbox')

            if tg_url and is_0x0_available():
                zeroxzero_link = await upload_url_to_0x0(tg_url)
                if zeroxzero_link:
                    await add_file_mirror(file_id, '0x0', zeroxzero_link)
                elif is_0x0_available():
                    from common.database import add_to_mirror_queue
                    await add_to_mirror_queue(file_id, '0x0')
            elif is_0x0_available():
                from common.database import add_to_mirror_queue
                await add_to_mirror_queue(file_id, '0x0')

        except Exception:
            from common.database import add_to_mirror_queue
            await add_to_mirror_queue(file_id, 'catbox')
            if is_0x0_available():
                await add_to_mirror_queue(file_id, '0x0')
