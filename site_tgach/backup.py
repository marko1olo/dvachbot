import asyncio
import logging
import os
import zipfile
import time
from datetime import datetime
from aiogram.types import FSInputFile
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from common.db_pool import get_pool
from common.database import get_system_setting, set_system_setting
from site_tgach.admin_config import ADMIN_IDS
import aiosqlite

logger = logging.getLogger("backup_daemon")

# Интервал: 7 дней (раз в неделю)
BACKUP_INTERVAL = 7 * 24 * 3600
_DISABLED_BACKUP_ADMINS: set[int] = set()


def _is_permanent_delivery_error(exc: Exception) -> bool:
    if isinstance(exc, TelegramForbiddenError):
        return True
    err_str = str(exc).lower()
    if isinstance(exc, TelegramBadRequest) and any(
        marker in err_str for marker in ("chat not found", "user is deactivated", "bot was blocked")
    ):
        return True
    return any(marker in err_str for marker in ("user is deactivated", "bot was blocked by the user"))

def split_file_by_size(file_path: str, chunk_size: int = 25 * 1024 * 1024):
    file_size = os.path.getsize(file_path)
    if file_size <= chunk_size:
        return [file_path]
    parts = []
    part_num = 1
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            part_name = f"{file_path}.{part_num:03d}"
            with open(part_name, "wb") as p:
                p.write(chunk)
            parts.append(part_name)
            part_num += 1
    if os.path.exists(file_path):
        try:
            os.remove(file_path)
        except Exception:
            pass
    return parts

def _pack_and_split_sync(backup_db_path: str, zip_name_base: str):
    """
    Синхронная функция для тяжелых операций CPU/Disk.
    Запускается в отдельном потоке.
    """
    created_files = []
    parts_to_send = []

    # 1. Архивирование
    with zipfile.ZipFile(zip_name_base, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.write(backup_db_path, arcname="dvach_bot.db")
    created_files.append(zip_name_base)

    # 2. Разделение
    CHUNK_SIZE = 25 * 1024 * 1024
    file_size = os.path.getsize(zip_name_base)

    if file_size > CHUNK_SIZE:
        part_num = 1
        with open(zip_name_base, 'rb') as f:
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk: break
                part_name = f"{zip_name_base}.{part_num:03d}"
                with open(part_name, 'wb') as p:
                    p.write(chunk)
                parts_to_send.append(part_name)
                created_files.append(part_name)
                part_num += 1

        # Удаляем оригинал большого зипа, чтобы не занимал место,
        # так как мы его уже нарезали
        if os.path.exists(zip_name_base):
            try:
                os.remove(zip_name_base)
            except Exception as e:
                logger.warning(f"⚠️ Could not remove temporary zip file {zip_name_base}: {e}")
    else:
        parts_to_send.append(zip_name_base)

    return parts_to_send, created_files

async def create_db_backup(bot) -> bool:
    if not ADMIN_IDS:
        logger.warning("⚠️ Admin IDs not set, skipping backup.")
        return False

    backup_db_path = f"backup_{int(time.time())}.db"
    zip_name_base = f"TGACH_Backup_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.zip"
    created_files = []

    logger.info("📦 Starting ATOMIC DB backup (Threaded)...")

    try:
        # 1. Создание атомарного бэкапа (IO bound, асинхронно)
        source_db = await get_pool()
        async with aiosqlite.connect(backup_db_path) as backup_db:
            await backup_db.execute("PRAGMA journal_mode=WAL;")
            await backup_db.execute("PRAGMA busy_timeout=60000;")
            await backup_db.execute("PRAGMA synchronous=NORMAL;")
            await source_db.backup(backup_db)
        created_files.append(backup_db_path)

        # 2. Сжатие и нарезка (CPU bound, в отдельном потоке)
        # Это предотвратит фриз сервера на 3-5 секунд
        parts_to_send, packed_files = await asyncio.to_thread(
            _pack_and_split_sync, backup_db_path, zip_name_base
        )
        created_files.extend(packed_files)

        # 3. Отправка админам (Network bound, асинхронно)
        delivered_admins = 0
        for admin_id in ADMIN_IDS:
            if admin_id in _DISABLED_BACKUP_ADMINS:
                continue

            admin_failed_permanently = False
            admin_sent_all_parts = True
            for i, part_path in enumerate(parts_to_send):
                caption = (
                    f"📦 <b>Auto-Backup</b> (Part {i+1}/{len(parts_to_send)})\n"
                    f"📅 {datetime.now().strftime('%d.%m.%Y %H:%M')}"
                )
                max_retries = 3
                part_sent = False
                for attempt in range(1, max_retries + 1):
                    try:
                        input_file = FSInputFile(part_path, filename=os.path.basename(part_path))
                        await bot.send_document(chat_id=admin_id, document=input_file, caption=caption, parse_mode="HTML", request_timeout=300)
                        await asyncio.sleep(2)
                        part_sent = True
                        break
                    except TelegramRetryAfter as e:
                        logger.warning(f"FloodWait sending backup to {admin_id}, waiting {e.retry_after}s...")
                        await asyncio.sleep(e.retry_after + 2)
                    except Exception as e:
                        if _is_permanent_delivery_error(e):
                            _DISABLED_BACKUP_ADMINS.add(admin_id)
                            logger.warning(
                                f"⚠️ Backup skipped for unreachable/deactivated admin {admin_id}: {e}"
                            )
                            admin_failed_permanently = True
                            admin_sent_all_parts = False
                            break
                        if attempt == max_retries:
                            logger.error(f"Failed to send {part_path} to {admin_id} after {max_retries} attempts: {e}", exc_info=True)
                        else:
                            backoff = attempt * 10
                            logger.warning(f"Attempt {attempt} failed to send {part_path} to {admin_id}: {e}. Retrying in {backoff}s...")
                            await asyncio.sleep(backoff)

                if admin_failed_permanently:
                    break
                if not part_sent:
                    admin_sent_all_parts = False

            if admin_sent_all_parts and not admin_failed_permanently:
                delivered_admins += 1

        if delivered_admins == 0:
            logger.warning("⚠️ Backup broadcast finished without reaching any active admin.")
            return False

        logger.info(f"✅ Backup broadcast completed ({delivered_admins} active admin(s)).")
        return True

    except Exception as e:
        logger.error(f"❌ Backup generation failed: {e}", exc_info=True)
        return False

    finally:
        # 4. Очистка временных файлов
        for f in created_files:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception as e:
                    logger.warning("Failed to remove temp backup file %s: %s", f, e)

async def backup_loop(bot):
    """Фоновая задача"""
    logger.info("🛡️ Backup Daemon started (7d interval).")

    last_backup_str = await get_system_setting("last_backup_time")
    try:
        last_backup_ts = float(last_backup_str) if last_backup_str else 0.0
    except ValueError:
        last_backup_ts = 0.0

    now = time.time()
    if last_backup_ts > 0:
        elapsed = now - last_backup_ts
        if elapsed < BACKUP_INTERVAL:
            initial_delay = BACKUP_INTERVAL - elapsed
            logger.info(f"⏳ Last backup was {elapsed/3600:.1f}h ago. Next backup in {initial_delay/3600:.1f}h.")
        else:
            initial_delay = 300
            logger.info(f"⏳ Last backup was {elapsed/3600:.1f}h ago (overdue). Running initial backup in 5 minutes.")
    else:
        initial_delay = 300
        logger.info("⏳ No previous backup timestamp found. Running initial backup in 5 minutes.")

    await asyncio.sleep(initial_delay)

    while True:
        success = await create_db_backup(bot)
        if success:
            await set_system_setting("last_backup_time", str(time.time()))
            await asyncio.sleep(BACKUP_INTERVAL)
        else:
            logger.warning("⚠️ Backup failed, retrying in 1 hour...")
            await asyncio.sleep(3600)
