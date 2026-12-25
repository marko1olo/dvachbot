from common.task_manager import spawn_task
import hashlib
import logging
import os
import re
from aiogram import Bot
from aiogram.types import BufferedInputFile
from fastapi import UploadFile, HTTPException
from common.database import check_file_deduplication, register_new_file
# Импортируем нашу прокачанную функцию с "Двойным ударом"
from site_tgach.image_processing import _upload_mirrors_task, is_valid_media_magic

logger = logging.getLogger("voice_processing")

ALLOWED_VOICE_EXTENSIONS = frozenset({
    ".ogg", ".oga", ".opus", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".webm",
})
ALLOWED_VOICE_MIME_TYPES = frozenset({
    "",
    "application/octet-stream",
    "audio/ogg",
    "application/ogg",
    "audio/opus",
    "audio/mpeg",
    "audio/mp3",
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/aac",
    "audio/x-aac",
    "audio/flac",
    "audio/x-flac",
    "audio/webm",
    "video/webm",
})


def _sanitize_voice_filename(raw_name: str | None) -> tuple[str, str]:
    base = os.path.basename((raw_name or "voice.ogg").replace("\\", "/")).strip()
    if not base:
        base = "voice.ogg"
    name_part, ext_part = os.path.splitext(base)
    ext = ext_part.lower()
    if ext not in ALLOWED_VOICE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Unsupported audio file extension")
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", name_part)
    safe_stem = re.sub(r"_+", "_", safe_stem).strip("._-")[:50] or "voice"
    return f"{safe_stem}{ext}", ext


async def process_and_upload_voice(
    file: UploadFile,
    max_size_bytes: int,
    bot: Bot,
    channel_id: int
) -> dict:
    """
    Загружает аудиофайл с дедупликацией и надежным зеркалированием.
    """
    filename, ext = _sanitize_voice_filename(file.filename)
    raw_ct = (getattr(file, "content_type", None) or "").split(";", 1)[0].strip().lower()
    if raw_ct not in ALLOWED_VOICE_MIME_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported audio MIME type")

    file_size = 0
    if hasattr(file, 'size') and file.size:
        file_size = file.size
    else:
        file.file.seek(0, 2)
        file_size = file.file.tell()
        await file.seek(0)

    if file_size > max_size_bytes:
        raise HTTPException(status_code=413, detail="File too large")

    file_content = await file.read()
    if len(file_content) > max_size_bytes:
        raise HTTPException(status_code=413, detail="File too large")
    if not is_valid_media_magic(file_content, ext):
        raise HTTPException(status_code=400, detail="Invalid audio file content")

    # 1. Проверка дубликатов (SHA256)
    sha256_hash = hashlib.sha256(file_content).hexdigest()
    dedup = await check_file_deduplication(sha256_hash)

    if dedup:
        if dedup.get("banned"):
            raise HTTPException(status_code=400, detail="Banned file")
        if dedup.get("found"):
            return {
                "type": dedup['type'],
                "original_file_id": dedup['original_file_id'],
                "thumbnail_file_id": None,
                "filename": filename,
                "sha256": sha256_hash,
                "dedup_found": True,
                "owner_bot_id": dedup.get("owner_bot_id"),
                "thumbnail_owner_bot_id": dedup.get("thumbnail_owner_bot_id"),
            }

    # 2. Загрузка в Telegram
    input_file = BufferedInputFile(file_content, filename=filename)
    result_data = {}

    try:
        # Попытка 1: Как голосовое (Voice)
        message = await bot.send_voice(chat_id=channel_id, voice=input_file)
        result_data = {
            'type': 'voice',
            'original_file_id': message.voice.file_id,
            'thumbnail_file_id': None,
            'mime_type': message.voice.mime_type,
            'duration': message.voice.duration,
            'filename': filename
        }
    except Exception:
        # Попытка 2: Как документ (Document)
        input_file_fallback = BufferedInputFile(file_content, filename=filename)
        try:
            message = await bot.send_document(chat_id=channel_id, document=input_file_fallback)
            result_data = {
                'type': 'audio',
                'original_file_id': message.document.file_id,
                'thumbnail_file_id': None,
                'mime_type': message.document.mime_type,
                'filename': filename
            }
        except Exception as e:
            logger.error(f"Voice upload failed (both voice and document): {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Upload failed")

    # 3. Регистрация в БД
    try:
        await register_new_file(
            sha256_hash,
            None, # phash для аудио не считаем
            result_data['original_file_id'],
            None,
            result_data['type'],
            None
        )
    except Exception as e:
        logger.warning(f"DB register error (Voice): {e}")

    # 4. Фоновое зеркалирование (С поддержкой больших файлов >19МБ)
    spawn_task(_upload_mirrors_task(
        bot,
        result_data['original_file_id'],
        file_bytes=file_content,
        filename=filename,
        related_id=None
    ))

    return result_data
