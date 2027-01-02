from common.config import (
    BOT_PRIORITY_PASSIVE_MEDIA_SLICE_SIZE, BOT_PRIORITY_PRESSURE_PASSIVE_MEDIA_SLICE_SIZE,
    BOT_PRIORITY_PASSIVE_SLICE_SIZE, BOT_PRIORITY_PRESSURE_PASSIVE_SLICE_SIZE,
    BOT_PRIORITY_PRESSURE_SLICE_AGE_SEC, BOT_DELIVERY_INITIAL_CHUNK_SIZE,
    BOT_PRIORITY_SPLIT_MIN_PASSIVE, BOT_PASSIVE_MAX_PREEMPTIONS,
    SITE_PUBLIC_BASE_URL,
    SITE_ONLINE,
    BOT_CONTROLLED_STOP_DRAIN_TIMEOUT_SEC,
)

CONTROLLED_STOP_DRAIN_TIMEOUT_SEC: float = max(0.0, float(BOT_CONTROLLED_STOP_DRAIN_TIMEOUT_SEC))

import os
import asyncio
from typing import Any
import aiohttp
import shared_state
from shared_state import (
    BroadcastConfig,
    ENABLE_MULTILANG,
    MAX_MESSAGES_IN_MEMORY,
    PRIORITY_DELIVERY_ENABLED,
    THREAD_BOARDS,
    _trim_messages_storage_unlocked,
    board_data,
    current_deliveries,
    current_media_groups,
    durable_delivery_stats,
    enqueue_board_message,
    locally_created_posts,
    media_group_timers,
    message_queues,
    messages_storage,
    normalize_storage_timestamp,
    pending_edit_lock,
    pending_edit_tasks,
    post_to_messages,
    message_to_post,
    posts_pending_deletion,
    remove_blocked_user_copies,
    runtime_logger,
    sent_media_groups,
    state,
    storage_lock,
    weekly_active_users,
)
from common.database import (
    safe_fromtimestamp,
    upsert_delivery_queue_item, delete_delivery_queue_item, get_post_copies,
    create_post, update_post_content, get_stream_active_users,
    mark_broadcast_posts_sent
)
from common.board_config import BOARD_CONFIG
from post_helpers import format_header, safe_edit_message_text, safe_edit_message_caption, safe_delete_message, safe_truncate_post
from common.thread_manager import get_threads_data, get_thread_info
from thread_texts import thread_messages
from common.bot_helpers import process_new_post, is_ai_slop_content, is_admin
from archive_manager import _site_public_url, _site_file_source, _site_file_send_type, _forward_post_to_realtime_archive
from datetime import timezone, datetime
import html
import sys
if '__main__' in sys.modules and hasattr(sys.modules['__main__'], 'sanitize_html'):
    main = sys.modules['__main__']
elif 'main' in sys.modules and hasattr(sys.modules['main'], 'get_board_activity_last_hours'):
    main = sys.modules['main']
else:
    class _LazyMainModule:
        def _mod(self):
            mod = sys.modules.get('main')
            if mod is None:
                import importlib
                mod = importlib.import_module('main')
            return mod

        def __getattr__(self, name):
            return getattr(self._mod(), name)

        def __setattr__(self, name, value):
            setattr(self._mod(), name, value)

    main = _LazyMainModule()
UTC = timezone.utc

_POST_EDIT_SEMAPHORE = asyncio.Semaphore(10)

# Кратковременный кэш зависающих получателей для предотвращения каскадных таймаутов редактирования:
# user_id -> (consecutive_timeouts, timestamp_monotonic)
_stale_edit_recipients: dict[int, tuple[int, float]] = {}
STALE_EDIT_RECIPIENT_TTL: float = 300.0  # 5 минут TTL
MAX_CONSECUTIVE_EDIT_TIMEOUTS: int = 2   # После 2 таймаутов подряд — мгновенный пропуск


def get_stale_edit_recipients() -> dict[int, tuple[int, float]]:
    return _stale_edit_recipients


def clear_stale_edit_recipients() -> None:
    _stale_edit_recipients.clear()


def is_stale_edit_recipient(user_id: int) -> bool:
    fail_cnt, last_fail = _stale_edit_recipients.get(user_id, (0, 0.0))
    if fail_cnt >= MAX_CONSECUTIVE_EDIT_TIMEOUTS:
        if time.monotonic() - last_fail < STALE_EDIT_RECIPIENT_TTL:
            return True
        else:
            _stale_edit_recipients.pop(user_id, None)
    return False


def mark_stale_edit_recipient(user_id: int, count: int = 1) -> None:
    _stale_edit_recipients[user_id] = (count, time.monotonic())


async def remove_dead_post_copy(post_num: int, user_id: int, message_id: int) -> None:
    """
    Удаляет конкретную мертвую копию (сообщение удалено пользователем или не подлежит редактированию)
    из post_to_messages, message_to_post в RAM и таблицы PostCopies в SQLite.
    """
    async with storage_lock:
        message_to_post.pop((user_id, message_id), None)
        copies = post_to_messages.get(post_num)
        if isinstance(copies, dict):
            mid_val = copies.get(user_id)
            if isinstance(mid_val, list):
                if message_id in mid_val:
                    mid_val.remove(message_id)
                if not mid_val:
                    copies.pop(user_id, None)
            elif mid_val == message_id:
                copies.pop(user_id, None)

    try:
        from common.db_pool import get_pool, db_lock
        db = await get_pool()
        if db is not None:
            async with db_lock:
                await db.execute(
                    "DELETE FROM PostCopies WHERE post_num = ? AND recipient_id = ? AND message_id = ?",
                    (post_num, user_id, message_id)
                )
                await db.commit()
    except Exception as e:
        runtime_logger.debug("Error deleting dead PostCopy (%s, %s, %s): %s", post_num, user_id, message_id, e)

PRIORITY_PASSIVE_MEDIA_SLICE_SIZE = max(10, BOT_PRIORITY_PASSIVE_MEDIA_SLICE_SIZE)

PRIORITY_PRESSURE_PASSIVE_MEDIA_SLICE_SIZE = max(10, int(BOT_PRIORITY_PRESSURE_PASSIVE_MEDIA_SLICE_SIZE))

PRIORITY_PASSIVE_SLICE_SIZE = max(10, BOT_PRIORITY_PASSIVE_SLICE_SIZE)

PRIORITY_PRESSURE_PASSIVE_SLICE_SIZE = max(10, int(BOT_PRIORITY_PRESSURE_PASSIVE_SLICE_SIZE))

PRIORITY_PRESSURE_SLICE_AGE_SEC = max(0.0, float(BOT_PRIORITY_PRESSURE_SLICE_AGE_SEC))

def _durable_content_signature(content: dict | None) -> str | None:
    if not isinstance(content, dict):
        return None
    try:
        return json.dumps(content, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    except Exception:
        return None


def _durable_recipients_from_item(item: dict) -> list[int]:

    recipients = item.get("recipients", [])
    try:
        return sorted({int(uid) for uid in recipients if int(uid) > 0})
    except Exception:
        return []


def _contains_volatile_payload(value, depth: int = 0) -> bool:
    if depth > 8:
        return True
    from aiogram.types import BufferedInputFile, InputFile
    from enum import Enum
    if isinstance(value, (bytes, bytearray, BufferedInputFile, InputFile)):
        return True
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in ("image_bytes", "voice_bytes") and nested:
                return True
            if _contains_volatile_payload(nested, depth + 1):
                return True
        return False
    if isinstance(value, (list, tuple, set)):
        return any(_contains_volatile_payload(item, depth + 1) for item in value)
    if value is None or isinstance(value, (str, int, float, bool, Enum)):
        return False
    return False


def _queue_item_can_be_durable(item: dict) -> bool:
    durable_enabled = getattr(shared_state, "DURABLE_DELIVERY_QUEUE_ENABLED", None)
    if durable_enabled is None:
        durable_enabled = getattr(main, "DURABLE_DELIVERY_QUEUE_ENABLED", True)
    if not durable_enabled:
        return False
    if not isinstance(item, dict):
        return False
    if item.get("keyboard") is not None:
        return False
    if item.get("thread_id"):
        return False
    phase = item.get("delivery_phase")
    if phase not in (None, "full", "priority", "passive", "passive_slice"):
        return False
    content = item.get("content")
    if not isinstance(content, dict):
        return False
    if _contains_volatile_payload(content):
        return False
    try:
        p_num = int(item.get("post_num") or 0)
        if p_num <= 0:
            return False
    except (ValueError, TypeError):
        return False
    return bool(_durable_recipients_from_item(item))







def _board_queue_oldest_age_sec(board_id: str | None) -> float:

    if not board_id:
        return 0.0
    queue = message_queues.get(board_id)
    if not queue:
        return 0.0
    now = time.time()
    oldest = 0.0
    try:
        for item in getattr(queue, "_queue", []):
            if not isinstance(item, dict):
                continue
            enqueued_at = item.get("enqueued_at")
            if enqueued_at is None:
                continue
            try:
                oldest = max(oldest, now - float(enqueued_at))
            except (TypeError, ValueError):
                continue
    except Exception:
        return 0.0
    return max(0.0, oldest)


def _normalize_storage_timestamp(val) -> float:
    return normalize_storage_timestamp(val)


async def get_board_activity_last_hours(board_id: str, hours: int = 2) -> float:
    if hours <= 0:
        return 0.0
    threshold_ts = time.time() - (float(hours) * 3600.0)
    post_count = 0
    consecutive_old = 0
    async with storage_lock:
        for post_data in reversed(messages_storage.values()):
            if not isinstance(post_data, dict):
                continue
            ts = _normalize_storage_timestamp(post_data.get("timestamp"))
            if ts > 0:
                if ts < threshold_ts:
                    consecutive_old += 1
                    if consecutive_old >= 5:
                        break
                    continue
                else:
                    consecutive_old = 0
            if post_data.get("board_id") == board_id:
                post_count += 1
    return float(post_count) / float(hours)

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter, TelegramNetworkError
from collections import defaultdict
import logging

logger = logging.getLogger(__name__)

from common.html_utils import escape_html
from common.task_manager import spawn_task
from broadcaster import (
    _format_message_body, send_message_to_users,
    add_you_to_my_posts_fast
)
from moderation_config import _LIE_IMAGE_EXTS, _LIE_VIDEO_EXTS

# Constants needed by delivery manager
CHUNK_SIZE = BOT_DELIVERY_INITIAL_CHUNK_SIZE
DELAY_BETWEEN_CHUNKS = 1.0
PRIORITY_SPLIT_FANOUT_ENABLED = True
PRIORITY_SPLIT_MIN_PASSIVE = BOT_PRIORITY_SPLIT_MIN_PASSIVE
WORKER_RESTART_DELAY_SEC = 5.0
WORKER_RESTART_MAX_DELAY_SEC = 60.0
PASSIVE_MAX_PREEMPTIONS = BOT_PASSIVE_MAX_PREEMPTIONS
# Cumulative delivery metrics across phases for consolidated post summary printing
cumulative_post_metrics = defaultdict(lambda: {
    'success': 0, 'priority': 0, 'passive': 0, 'errors': 0, 'blocks': 0, 'start_time': 0, 'total': 0
})

def prune_stale_cumulative_post_metrics(max_age_sec: float = 1800.0, max_keep: int = 300) -> int:
    """
    Prunes stale cumulative delivery metrics to prevent memory creep.
    Always cleans entries older than max_age_sec (default 30m) and caps total entries to max_keep.
    """
    now = time.time()
    stale = [
        k for k, v in list(cumulative_post_metrics.items())
        if not v or (now - v.get('start_time', 0) > max_age_sec)
    ]
    removed = 0
    for k in stale:
        cumulative_post_metrics.pop(k, None)
        removed += 1
    if len(cumulative_post_metrics) > max_keep:
        sorted_keys = sorted(
            cumulative_post_metrics.keys(),
            key=lambda k: cumulative_post_metrics[k].get('start_time', 0)
        )
        excess = len(cumulative_post_metrics) - max_keep
        for k in sorted_keys[:excess]:
            cumulative_post_metrics.pop(k, None)
            removed += 1
    return removed


def _extract_collage_parent_post(item: Any) -> int:
    if not isinstance(item, dict):
        return 0
    content = item.get("content")
    if isinstance(content, dict) and content.get("is_collage"):
        try:
            return int(content.get("collage_parent_post") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def purge_deleted_post_from_delivery_queues(post_num: int, board_id: str = None) -> int:
    """
    Instantly removes any pending delivery items for post_num (and its postless collage) from in-memory message_queues.
    Returns the number of purged queue items.
    """
    from collections import deque
    removed_count = 0
    boards = [board_id] if board_id else list(message_queues.keys())
    for b in boards:
        q = message_queues.get(b)
        if not q or not hasattr(q, '_queue'):
            continue
        new_deque = deque()
        while q._queue:
            item = q._queue.popleft()
            if isinstance(item, dict) and (
                item.get("post_num") == post_num or _extract_collage_parent_post(item) == post_num
            ):
                removed_count += 1
            else:
                new_deque.append(item)
        q._queue = new_deque
    if removed_count:
        runtime_logger.info("purge_deleted_post_from_delivery_queues: removed %s items for #%s", removed_count, post_num)
    return removed_count
# ENABLE_MULTILANG is canonical in shared_state.py (imported via *)
RE_YOU_PATTERN = re.compile(r'>>(\d+)')

def _get_random_header_prefix(lang='ru'):
    if lang == 'jp': return "名無し - "
    if lang == 'en': return "Anon - "
    return "Анон - "

@dataclass
class PassiveQueueItemParams:
    source_item: dict
    recipients: set[int]
    post_num: int
    original_recipients: int
    enqueued_at: float | None
    started_at: float


def _build_passive_queue_item(params: PassiveQueueItemParams) -> dict:

    passive_item = params.source_item.copy()
    passive_item["recipients"] = set(params.recipients)
    passive_item["delivery_phase"] = "passive"
    passive_item["original_recipients"] = params.original_recipients
    passive_item["priority_split_from"] = params.post_num
    passive_item["phase_enqueued_at"] = time.time()
    passive_item["board_id"] = params.source_item.get("board_id")
    if "enqueued_at" not in passive_item:
        passive_item["enqueued_at"] = params.enqueued_at or params.started_at
    return passive_item


_DELIVERY_MEDIA_DIR = os.path.join("data", "delivery_media")


def _spool_volatile_media_for_durable(post_num: int, content: dict) -> dict:
    """Atomically persists raw voice_bytes/image_bytes (and media_group binary items) to disk so durable DeliveryQueue survives restarts."""
    if not isinstance(content, dict) or post_num <= 0:
        return content
    ct = str(content.get("type") or "").split(".")[-1].lower()
    if ct == "media_group" and isinstance(content.get("media"), list):
        from aiogram.types import BufferedInputFile, InputFile
        new_media = []
        spooled_any = False
        tmp_path = None
        try:
            for idx, item in enumerate(content["media"]):
                if not isinstance(item, dict):
                    new_media.append(item)
                    continue
                item_fid = item.get("file_id")
                has_item_fid = (
                    isinstance(item_fid, str)
                    and bool(item_fid.strip())
                    and not item_fid.strip().startswith("<")
                )
                if has_item_fid:
                    new_media.append(dict(item))
                    continue
                m_val = item.get("media")
                ib_val = item.get("image_bytes")
                raw_bytes = None
                orig_name = item.get("filename") or ""
                if isinstance(m_val, (BufferedInputFile, InputFile)):
                    m_data = getattr(m_val, "data", None)
                    if isinstance(m_data, (bytes, bytearray)) and m_data:
                        raw_bytes = bytes(m_data)
                        orig_name = getattr(m_val, "filename", "") or orig_name
                elif isinstance(m_val, (bytes, bytearray)) and m_val:
                    raw_bytes = bytes(m_val)
                elif isinstance(ib_val, (bytes, bytearray)) and ib_val:
                    raw_bytes = bytes(ib_val)
                if not raw_bytes:
                    new_media.append(dict(item))
                    continue
                m_type = str(item.get("type") or "photo").split(".")[-1].lower()
                ext_from_name = os.path.splitext(str(orig_name))[1].lstrip(".").lower()
                if ext_from_name and ext_from_name.isalnum() and len(ext_from_name) <= 5:
                    ext = ext_from_name
                else:
                    ext = "mp4" if m_type in ("video", "animation") else ("mp3" if m_type == "audio" else ("ogg" if m_type == "voice" else "jpg"))
                os.makedirs(_DELIVERY_MEDIA_DIR, exist_ok=True)
                target_path = os.path.abspath(os.path.join(_DELIVERY_MEDIA_DIR, f"mg_{post_num}_{idx}.{ext}"))
                if not os.path.isfile(target_path) or os.path.getsize(target_path) != len(raw_bytes):
                    tmp_path = f"{target_path}.tmp.{os.getpid()}"
                    with open(tmp_path, "wb") as f:
                        f.write(raw_bytes)
                    os.replace(tmp_path, target_path)
                    tmp_path = None
                spooled_item = dict(item)
                spooled_item["file_path"] = target_path
                if orig_name and not spooled_item.get("filename"):
                    spooled_item["filename"] = orig_name
                spooled_item.pop("image_bytes", None)
                if isinstance(m_val, (BufferedInputFile, InputFile, bytes, bytearray)):
                    spooled_item.pop("media", None)
                new_media.append(spooled_item)
                spooled_any = True
            if spooled_any:
                spooled = dict(content)
                spooled["media"] = new_media
                spooled.pop("image_bytes", None)
                spooled.pop("voice_bytes", None)
                return spooled
            return content
        except Exception as exc:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            _cleanup_delivery_media(post_num)
            runtime_logger.warning("delivery_media_spool_failed post=%s err=%s", post_num, exc)
            return content

    has_fid_raw = content.get("file_id")
    has_fid = (
        isinstance(has_fid_raw, str)
        and bool(has_fid_raw.strip())
        and not has_fid_raw.strip().startswith("<")
    )
    if has_fid:
        return content
    raw_voice = content.get("voice_bytes")
    raw_image = content.get("image_bytes")
    if isinstance(raw_voice, (bytes, bytearray)) and raw_voice:
        raw_bytes = bytes(raw_voice)
        filename = f"voice_{post_num}.ogg"
        drop_keys = ("voice_bytes",)
    elif isinstance(raw_image, (bytes, bytearray)) and raw_image:
        raw_bytes = bytes(raw_image)
        orig_name = str(content.get("filename") or content.get("banner_filename") or "").strip()
        ext_from_name = os.path.splitext(orig_name)[1].lstrip(".").lower()
        if ext_from_name and ext_from_name.isalnum() and len(ext_from_name) <= 5:
            ext = ext_from_name
        else:
            ext = (
                "ogg" if ct == "voice" else
                ("gif" if ct == "animation" else
                 ("mp4" if ct == "video" else
                  ("png" if ct == "document" else "jpg")))
            )
        filename = f"media_{post_num}.{ext}"
        drop_keys = ("image_bytes",)
    else:
        return content
    tmp_path = None
    try:
        os.makedirs(_DELIVERY_MEDIA_DIR, exist_ok=True)
        target_path = os.path.abspath(os.path.join(_DELIVERY_MEDIA_DIR, filename))
        if not os.path.isfile(target_path) or os.path.getsize(target_path) != len(raw_bytes):
            tmp_path = f"{target_path}.tmp.{os.getpid()}"
            with open(tmp_path, "wb") as f:
                f.write(raw_bytes)
            os.replace(tmp_path, target_path)
            tmp_path = None
        spooled = dict(content)
        spooled["file_path"] = target_path
        for k in drop_keys:
            spooled.pop(k, None)
        return spooled
    except Exception as exc:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        runtime_logger.warning("delivery_media_spool_failed post=%s err=%s", post_num, exc)
        return content


def _cleanup_delivery_media(post_num: int, include_collage: bool = False) -> None:
    if post_num <= 0 or not os.path.isdir(_DELIVERY_MEDIA_DIR):
        return
    prefixes = [f"voice_{post_num}.", f"media_{post_num}.", f"mg_{post_num}_"]
    if include_collage:
        prefixes.append(f"collage_{post_num}.")
    for prefix in prefixes:
        try:
            for name in os.listdir(_DELIVERY_MEDIA_DIR):
                if name.startswith(prefix):
                    fp = os.path.join(_DELIVERY_MEDIA_DIR, name)
                    if os.path.isfile(fp):
                        os.remove(fp)
        except Exception:
            pass


async def _persist_durable_delivery_item(board_id: str, item: dict, reason: str) -> int | None:

    if not isinstance(item, dict):
        return None
    item_for_durable = item
    content = item.get("content")
    created_spool = False
    p_num = 0
    if isinstance(content, dict) and _contains_volatile_payload(content):
        try:
            p_num = int(item.get("post_num") or 0)
        except (ValueError, TypeError):
            p_num = 0
        # Check non-media durability preconditions BEFORE writing bytes to disk
        if p_num <= 0 or item.get("keyboard") is not None or item.get("thread_id"):
            return None
        phase = item.get("delivery_phase")
        if phase not in (None, "full", "priority", "passive", "passive_slice"):
            return None
        if not _durable_recipients_from_item(item):
            return None
        spooled_content = _spool_volatile_media_for_durable(p_num, content)
        if spooled_content is not content:
            item_for_durable = dict(item)
            item_for_durable["content"] = spooled_content
            created_spool = True
    if not _queue_item_can_be_durable(item_for_durable):
        if created_spool and p_num > 0:
            _cleanup_delivery_media(p_num)
        return None
    durable_id = await upsert_delivery_queue_item(
        board_id=board_id,
        post_num=int(item_for_durable["post_num"]),
        recipients=_durable_recipients_from_item(item_for_durable),
        content=item_for_durable["content"],
        delivery_phase=item_for_durable.get("delivery_phase") or "full",
        original_recipients=int(item_for_durable.get("original_recipients") or 0),
        thread_id=item_for_durable.get("thread_id"),
        enqueued_at=float(item_for_durable.get("enqueued_at") or time.time()),
    )
    if not durable_id and created_spool and p_num > 0:
        _cleanup_delivery_media(p_num)
    if durable_id:
        item["durable_delivery_id"] = durable_id
        durable_delivery_stats["persisted"] = durable_delivery_stats.get("persisted", 0) + 1
        runtime_logger.debug(
            "delivery_durable_saved %s",
            json.dumps(
                {
                    "ts": round(time.time(), 3),
                    "id": durable_id,
                    "board_id": board_id,
                    "post_num": item.get("post_num"),
                    "phase": item.get("delivery_phase"),
                    "recipients": len(_durable_recipients_from_item(item)),
                    "reason": reason,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
        return durable_id
    durable_delivery_stats["persist_failed"] = durable_delivery_stats.get("persist_failed", 0) + 1
    return None


async def _delete_durable_delivery_item(item_or_id, reason: str) -> None:

    durable_id = item_or_id
    if isinstance(item_or_id, dict):
        durable_id = item_or_id.get("durable_delivery_id") or item_or_id.get("id")
    if not durable_id:
        return
    if await delete_delivery_queue_item(int(durable_id)):
        durable_delivery_stats["deleted"] = durable_delivery_stats.get("deleted", 0) + 1
        if isinstance(item_or_id, dict) and item_or_id.get("post_num"):
            try:
                _cleanup_delivery_media(int(item_or_id["post_num"]))
            except (ValueError, TypeError):
                pass
        runtime_logger.debug(
            "delivery_durable_deleted %s",
            json.dumps(
                {
                    "ts": round(time.time(), 3),
                    "id": int(durable_id),
                    "reason": reason,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )


async def _remove_already_delivered_recipients(post_num: int, recipients) -> set[int]:

    try:
        candidate_recipients = {int(uid) for uid in recipients if int(uid) > 0}
    except Exception:
        return set()
    if not candidate_recipients:
        return set()
    copies = await get_post_copies(post_num)
    delivered = {int(recipient_id) for recipient_id, _message_id in copies}
    return candidate_recipients - delivered


def _passive_slice_size_for_content(content: dict, board_id: str | None = None) -> int:

    content_type = str((content or {}).get("type", "")).split(".")[-1].lower()
    if content_type in {
        "photo",
        "video",
        "animation",
        "document",
        "audio",
        "voice",
        "sticker",
        "video_note",
        "media_group",
    }:
        base_size = PRIORITY_PASSIVE_MEDIA_SLICE_SIZE
        pressure_size = PRIORITY_PRESSURE_PASSIVE_MEDIA_SLICE_SIZE
    else:
        base_size = PRIORITY_PASSIVE_SLICE_SIZE
        pressure_size = PRIORITY_PRESSURE_PASSIVE_SLICE_SIZE
    if (
        board_id
        and PRIORITY_PRESSURE_SLICE_AGE_SEC > 0
        and _board_queue_oldest_age_sec(board_id) >= PRIORITY_PRESSURE_SLICE_AGE_SEC
    ):
        return min(base_size, pressure_size)
    return base_size


DELIVERY_MAX_CONSECUTIVE_PRIORITY = 5
_PASSIVE_DELIVERY_PHASES = frozenset({"passive", "passive_slice"})
_MAX_SCHEDULER_BOARDS = 256
# Bounded per-board counter of consecutive priority/full dispatches while passive items waited.
_scheduler_consecutive_priority = shared_state.BoundedDict(max_size=_MAX_SCHEDULER_BOARDS)


def _is_passive_delivery_item(item) -> bool:
    if not isinstance(item, dict):
        return False
    phase = item.get("delivery_phase") or "full"
    return phase in _PASSIVE_DELIVERY_PHASES


def _delivery_sort_key(item, fifo_index: int) -> tuple[int, int, int, float, int]:
    """
    Orders items inside a single lane (priority/full or passive):
    strictly ascending by valid positive post_num (and keeps postless collages anchored
    immediately after their collage_parent_post rather than starving behind newer posts),
    then enqueued_at, then FIFO index.
    """
    if not isinstance(item, dict):
        return (1, 0, 0, float("inf"), fifo_index)
    raw_post_num = item.get("post_num")
    try:
        post_num = int(raw_post_num)
    except (TypeError, ValueError):
        post_num = 0
    raw_enqueued_at = item.get("enqueued_at")
    try:
        enqueued_at = float(raw_enqueued_at) if raw_enqueued_at is not None else float("inf")
    except (TypeError, ValueError):
        enqueued_at = float("inf")
    if enqueued_at != enqueued_at:  # NaN guard
        enqueued_at = float("inf")
    if post_num > 0:
        return (0, post_num, 0, enqueued_at, fifo_index)
    collage_parent = _extract_collage_parent_post(item)
    if collage_parent > 0:
        return (0, collage_parent, 1, enqueued_at, fifo_index)
    return (1, 0, 0, enqueued_at, fifo_index)


def _record_scheduler_dispatch(
    board_id: str,
    item,
    *,
    had_passive_waiting: bool,
    anti_starvation: bool = False,
) -> None:
    if not isinstance(item, dict):
        return
    pnum_check = item.get("post_num") or _extract_collage_parent_post(item)
    if pnum_check and pnum_check in posts_pending_deletion:
        return
    if anti_starvation or _is_passive_delivery_item(item):
        _scheduler_consecutive_priority[board_id] = 0
    elif had_passive_waiting:
        prev = int(_scheduler_consecutive_priority.get(board_id, 0) or 0)
        _scheduler_consecutive_priority[board_id] = prev + 1
    else:
        _scheduler_consecutive_priority[board_id] = 0


def _select_next_scheduled_item(board_id: str, queue: asyncio.Queue):
    """
    Pops and returns (item, bypass_preemption) from a non-empty asyncio.Queue.
    All pending items stay inside queue._queue so qsize(), drain shutdown checks,
    pressure metrics, and purge_deleted_post_from_delivery_queues() stay exact.
    """
    raw_deque = getattr(queue, "_queue", None)
    if not raw_deque:
        item = queue.get_nowait()
        _record_scheduler_dispatch(board_id, item, had_passive_waiting=False)
        return item, False

    best_priority_idx = None
    best_priority_key = None
    best_passive_idx = None
    best_passive_key = None
    best_cooling_passive_idx = None
    best_cooling_passive_key = None
    now_mono = time.monotonic()

    for idx, candidate in enumerate(raw_deque):
        key = _delivery_sort_key(candidate, idx)
        if _is_passive_delivery_item(candidate):
            retry_after = float(candidate.get("passive_retry_after") or 0.0) if isinstance(candidate, dict) else 0.0
            if retry_after > now_mono:
                cooling_key = (retry_after, key)
                if best_cooling_passive_key is None or cooling_key < best_cooling_passive_key:
                    best_cooling_passive_key = cooling_key
                    best_cooling_passive_idx = idx
            elif best_passive_key is None or key < best_passive_key:
                best_passive_key = key
                best_passive_idx = idx
        else:
            if best_priority_key is None or key < best_priority_key:
                best_priority_key = key
                best_priority_idx = idx

    had_passive_waiting = best_passive_idx is not None
    consecutive_priority = int(_scheduler_consecutive_priority.get(board_id, 0) or 0)
    anti_starvation = False

    if best_priority_idx is not None and best_passive_idx is not None:
        if consecutive_priority >= DELIVERY_MAX_CONSECUTIVE_PRIORITY:
            chosen_idx = best_passive_idx
            anti_starvation = True
        else:
            chosen_idx = best_priority_idx
    elif best_priority_idx is not None:
        chosen_idx = best_priority_idx
    elif best_passive_idx is not None:
        chosen_idx = best_passive_idx
    elif best_cooling_passive_idx is not None:
        chosen_idx = best_cooling_passive_idx
    else:
        chosen_idx = 0

    if chosen_idx == 0:
        item = raw_deque.popleft()
    elif chosen_idx == len(raw_deque) - 1:
        item = raw_deque.pop()
    else:
        raw_deque.rotate(-chosen_idx)
        item = raw_deque.popleft()
        raw_deque.rotate(chosen_idx)

    if getattr(queue, "_maxsize", 0) > 0 and hasattr(queue, "_wakeup_next") and hasattr(queue, "_putters"):
        queue._wakeup_next(queue._putters)

    _record_scheduler_dispatch(
        board_id,
        item,
        had_passive_waiting=had_passive_waiting,
        anti_starvation=anti_starvation,
    )
    return item, anti_starvation


async def _get_next_scheduled_item(board_id: str, queue: asyncio.Queue):
    """
    Waits until `queue` has at least one item, then picks the next item using
    priority-first + ascending post_num ordering with bounded anti-starvation.
    Preserves asyncio.Queue._unfinished_tasks for exact task_done()/join().
    """
    if queue.empty():
        first_item = await queue.get()
        raw_deque = getattr(queue, "_queue", None)
        if not raw_deque:
            _record_scheduler_dispatch(board_id, first_item, had_passive_waiting=False)
            selected_item, anti_starvation = first_item, False
        else:
            raw_deque.appendleft(first_item)
            selected_item, anti_starvation = _select_next_scheduled_item(board_id, queue)
    else:
        selected_item, anti_starvation = _select_next_scheduled_item(board_id, queue)

    if (
        isinstance(selected_item, dict)
        and _is_passive_delivery_item(selected_item)
        and not shared_state.is_shutting_down
        and not shared_state.drain_shutdown_requested
    ):
        retry_after = float(selected_item.get("passive_retry_after") or 0.0)
        while True:
            if shared_state.is_shutting_down or shared_state.drain_shutdown_requested:
                break
            wait_sec = retry_after - time.monotonic()
            if wait_sec <= 0.0:
                break
            raw_deque = getattr(queue, "_queue", None)
            if raw_deque:
                now_m = time.monotonic()
                has_ready = any(
                    not _is_passive_delivery_item(cand)
                    or (isinstance(cand, dict) and float(cand.get("passive_retry_after") or 0.0) <= now_m)
                    for cand in raw_deque
                )
                if has_ready:
                    raw_deque.append(selected_item)
                    return _select_next_scheduled_item(board_id, queue)
            await asyncio.sleep(min(wait_sec, 0.25))
    return selected_item, anti_starvation


def _queue_has_full_message(queue: asyncio.Queue) -> bool:

    try:
        for item in getattr(queue, "_queue", []):
            if isinstance(item, dict) and not _is_passive_delivery_item(item):
                return True
    except Exception:
        return False
    return False


def _split_recipients_for_delivery(board_id: str, recipients) -> tuple[list[int], list[int]]:
    import random
    recipient_list = list(recipients)
    if not PRIORITY_DELIVERY_ENABLED or not recipient_list:
        random.shuffle(recipient_list)
        return [], recipient_list
    priority_set = weekly_active_users.get(board_id, set())
    if not priority_set:
        random.shuffle(recipient_list)
        return [], recipient_list
    priority = []
    passive = []
    for uid in recipient_list:
        if uid in priority_set:
            priority.append(uid)
        else:
            passive.append(uid)
    random.shuffle(priority)
    random.shuffle(passive)
    return priority, passive


def _lie_media_kind(raw_type: str | None, item: dict | None = None) -> str | None:
    item = item or {}
    ftype = str(raw_type or item.get('type') or '').split('.')[-1].lower()
    mime = str(item.get('mime_type') or item.get('mime') or '').lower()
    filename = str(item.get('filename') or item.get('file_name') or item.get('name') or '').lower()
    if ftype in {'photo', 'image'}:
        return 'image'
    if ftype in {'video', 'animation', 'gif'}:
        return 'video'
    if ftype == 'document':
        if mime.startswith('video/') or filename.endswith(_LIE_VIDEO_EXTS):
            return 'video'
        if mime.startswith('image/') or filename.endswith(_LIE_IMAGE_EXTS):
            return 'image'
    return None


def _lie_archive_send_type(entry: dict, desired_kind: str) -> str | None:
    source_type = str(entry.get('source_type') or entry.get('type') or '').split('.')[-1].lower()
    mime = str(entry.get('mime_type') or entry.get('mime') or '').lower()
    filename = str(entry.get('filename') or entry.get('file_name') or entry.get('name') or '').lower()
    if desired_kind == 'image':
        if source_type in {'photo', 'image'}:
            return 'photo'
        if source_type == 'document' and (mime.startswith('image/') or filename.endswith(_LIE_IMAGE_EXTS)):
            return 'document'
    elif desired_kind == 'video':
        if source_type == 'video':
            return 'video'
        if source_type in {'animation', 'gif'}:
            return 'animation'
        if source_type == 'document' and (mime.startswith('video/') or filename.endswith(_LIE_VIDEO_EXTS)):
            return 'document'
    return None


def _lie_file_from_random_post(
    post: dict | None,
    desired_kind: str,
    allowed_send_types: set[str],
    avoid_post_num: int | None = None,
    exclude_file_ids: set[str] | None = None,
) -> dict | None:
    if not post or not isinstance(post.get('content'), dict):
        return None
    if avoid_post_num is not None:
        try:
            candidate_post_num = int(post.get('post_num') or post.get('id') or 0)
            if candidate_post_num == int(avoid_post_num):
                return None
        except (TypeError, ValueError):
            import traceback; traceback.print_exc()
    files = post['content'].get('files') or []
    if not files:
        return None
    selected_idx = post.get('_selected_file_index', 0)
    if not isinstance(selected_idx, int) or selected_idx < 0 or selected_idx >= len(files):
        selected_idx = 0
    entry = files[selected_idx]
    if not isinstance(entry, dict):
        return None
    file_id = entry.get('original_file_id') or entry.get('file_id') or entry.get('media')
    if not file_id or not isinstance(file_id, str) or file_id.startswith('<'):
        return None
    if exclude_file_ids and file_id in exclude_file_ids:
        return None
    send_type = _lie_archive_send_type(entry, desired_kind)
    if not send_type or send_type not in allowed_send_types:
        return None
    return {
        'type': send_type,
        'file_id': file_id,
        'filename': entry.get('filename') or entry.get('file_name') or entry.get('name'),
        'mime_type': entry.get('mime_type') or entry.get('mime'),
    }


async def _get_lie_archive_media(
    board_id: str,
    desired_kind: str,
    allowed_send_types: set[str],
    avoid_post_num: int | None = None,
    exclude_file_ids: set[str] | None = None,
) -> dict | None:
    getter = main.get_random_video_post if desired_kind == 'video' else main.get_random_image_post
    for _ in range(12):
        post = await getter([board_id])
        media = _lie_file_from_random_post(post, desired_kind, allowed_send_types, avoid_post_num, exclude_file_ids)
        if media:
            return media
    return None


def _lie_allowed_send_types(raw_type: str, media_group: bool = False) -> set[str]:
    ctype = str(raw_type or '').split('.')[-1].lower()
    if media_group:
        if ctype == 'photo':
            return {'photo'}
        if ctype == 'video':
            return {'video'}
        if ctype == 'document':
            return {'document'}
        return set()
    if ctype == 'photo':
        return {'photo'}
    if ctype == 'video':
        return {'video'}
    if ctype == 'animation':
        return {'animation'}
    if ctype == 'document':
        return {'document'}
    return set()


async def edit_post_for_all_recipients(post_num: int, bot_instance: Bot):
    """
    Находит все отправленные копии поста и редактирует их.
    Основной источник данных - база данных.
    Версия 2.2: Добавлена группировка сообщений по юзерам (защита от мульти-эдита альбомов).
    """
    copies_info = await get_post_copies(post_num)
    user_messages_map = defaultdict(list)
    if copies_info:
        for uid, mid in copies_info:
            user_messages_map[uid].append(mid)
    async with storage_lock:
        ram_copies = post_to_messages.get(post_num, {})
        for uid, mid_or_list in ram_copies.items():
            if isinstance(mid_or_list, list):
                for m in mid_or_list:
                    if m not in user_messages_map[uid]:
                        user_messages_map[uid].append(m)
            else:
                if mid_or_list not in user_messages_map[uid]:
                    user_messages_map[uid].append(mid_or_list)

    if not user_messages_map:
        return

    post_data_copy = {}
    content_copy = {}
    reply_author_id = None
    board_id = None
    async with storage_lock:
        post_data = messages_storage.get(post_num)
    if not post_data:
        db_post = await main.get_post_by_num(post_num)
        if db_post:
            content_dict = db_post['content'] if isinstance(db_post['content'], dict) else {}
            reactions_dict = content_dict.get('reactions', {'users': {}})
            async with storage_lock:
                messages_storage[post_num] = {
                    'author_id': db_post['author_id'],
                    'timestamp': safe_fromtimestamp(db_post['timestamp'], tz=UTC) if isinstance(db_post['timestamp'], (int, float)) else db_post['timestamp'],
                    'content': content_dict,
                    'reactions': reactions_dict,
                    'board_id': db_post['board_id'],
                    'thread_id': db_post.get('thread_id')
                }
                if MAX_MESSAGES_IN_MEMORY > 0:
                    _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)
                post_data = messages_storage.get(post_num)

    if not post_data:
        return

    async with storage_lock:
        content_type = post_data.get('content', {}).get('type')
        can_be_edited = content_type in ['text', 'photo', 'video', 'animation', 'document', 'audio', 'voice', 'media_group']
        if not can_be_edited: return
        post_data_copy = post_data.copy()
        content_copy = post_data.get('content', {}).copy()
        if 'reactions' not in post_data_copy and 'reactions' in content_copy:
            post_data_copy['reactions'] = content_copy['reactions']
        board_id = post_data.get('board_id')
        reply_to_post_num = content_copy.get('reply_to_post')
        if reply_to_post_num:
            reply_author_id = messages_storage.get(reply_to_post_num, {}).get('author_id')
    if reply_to_post_num and reply_author_id is None:
        try:
            from common.database import get_post_by_num
            db_reply_post = await get_post_by_num(int(reply_to_post_num))
            if db_reply_post:
                reply_author_id = db_reply_post.get('author_id')
        except Exception:
            pass
    if not board_id: return

    final_keyboard = None
    if content_copy.get('poll_data'):
        poll_options = content_copy.get('poll_data', {}).get('options', [])
        if poll_options:
            buttons = []
            for i, option_text in enumerate(poll_options):
                button_text = option_text[:60]
                buttons.append(
                    InlineKeyboardButton(
                        text=button_text,
                        callback_data=f"poll_vote_{post_num}_{i}"
                    )
                )
            final_keyboard = InlineKeyboardMarkup(inline_keyboard=[[btn] for btn in buttons])

    user_specific_texts = {}
    text_or_caption_base = content_copy.get('text') or content_copy.get('caption')
    text_with_you_links = text_or_caption_base
    if text_or_caption_base and ">>" in text_or_caption_base:
        mentioned_authors = {}
        mentions = RE_YOU_PATTERN.findall(text_or_caption_base)
        if mentions:
            missing_mentions = []
            async with storage_lock:
                for m_num_str in mentions:
                    try:
                        m_num = int(m_num_str)
                        if m_num in messages_storage:
                            mentioned_authors[m_num] = messages_storage[m_num].get("author_id")
                        else:
                            missing_mentions.append(m_num)
                    except ValueError:
                        continue
            if missing_mentions:
                for m_num in missing_mentions:
                    try:
                        from common.database import get_post_by_num
                        db_p = await get_post_by_num(m_num)
                        if db_p:
                            mentioned_authors[m_num] = db_p.get("author_id")
                    except Exception:
                        pass
        text_with_you_links = add_you_to_my_posts_fast(
            text_or_caption_base,
            post_data_copy.get('author_id'),
            mentioned_authors
        )
    b_data = board_data[board_id]
    users_settings = b_data.get('user_settings', {})
    for user_id in user_messages_map.keys():
        header_text = content_copy.get('header', '')
        u_set = users_settings.get(user_id, {'hide': set()})
        should_hide = False
        user_hide = u_set.get('hide')
        if user_hide:
            raw_content_text = content_copy.get('text') or content_copy.get('caption') or ""
            check_text = (str(header_text or '') + " " + str(raw_content_text or '')).lower()
            if any(str(word).strip().lower() in check_text for word in user_hide if str(word).strip()):
                should_hide = True
        head = f"<i>{escape_html(html.unescape(header_text or ''))}</i>"
        if user_id == reply_author_id:
            head = head.replace("Пост", "🔴 Пост").replace("Post", "🔴 Post")
        if should_hide:
            lang_local = 'en' if board_id == 'int' else 'ru'
            placeholder = "🛡 Message hidden" if lang_local == 'en' else "🛡 Сообщение скрыто"
            full_text = f"{head}\n{placeholder}"
        else:
            current_text_or_caption = text_or_caption_base
            if user_id == post_data_copy.get('author_id'):
                current_text_or_caption = text_with_you_links
            content_for_user = content_copy.copy()
            if 'text' in content_for_user: content_for_user['text'] = current_text_or_caption
            elif 'caption' in content_for_user: content_for_user['caption'] = current_text_or_caption
            formatted_body = await _format_message_body(
                content=content_for_user, user_id_for_context=user_id,
                post_data=post_data_copy, reply_to_post_author_id=reply_author_id,
                quote_info=content_for_user.get('quote_info')
            )
            full_text = f"{head}\n\n{formatted_body}" if formatted_body else head
        user_specific_texts[user_id] = full_text

    async def _edit_one(user_id: int, message_id: int):
        # 1. Проверка stale-кэша перед взятием семафора и сетевым вызовом
        fail_cnt, last_fail = _stale_edit_recipients.get(user_id, (0, 0.0))
        now = time.monotonic()
        if fail_cnt >= MAX_CONSECUTIVE_EDIT_TIMEOUTS:
            if now - last_fail < STALE_EDIT_RECIPIENT_TTL:
                runtime_logger.debug(
                    f"⏭️ [EDIT_STALE_SKIP] Пропуск редактирования для user {user_id} (таймаутов: {fail_cnt}, TTL {STALE_EDIT_RECIPIENT_TTL - (now - last_fail):.1f}s)"
                )
                return
            else:
                _stale_edit_recipients.pop(user_id, None)

        max_attempts = 2
        delay = 0.5
        async with _POST_EDIT_SEMAPHORE:
            for attempt in range(max_attempts):
                try:
                    full_text = user_specific_texts.get(user_id, "")
                    content_type = content_copy.get('type')
                    if content_type == 'text':
                        full_text = safe_truncate_post(full_text, 4096)
                        await asyncio.wait_for(
                            safe_edit_message_text(
                                bot=bot_instance,
                                chat_id=user_id,
                                message_id=message_id,
                                text=full_text,
                                parse_mode="HTML",
                                reply_markup=final_keyboard,
                                fallback_to_caption=True,
                                request_timeout=2.0,
                            ),
                            timeout=2.5
                        )
                    else:
                        full_text = safe_truncate_post(full_text, 1024)
                        await asyncio.wait_for(
                            safe_edit_message_caption(
                                bot=bot_instance,
                                chat_id=user_id,
                                message_id=message_id,
                                caption=full_text,
                                parse_mode="HTML",
                                reply_markup=final_keyboard,
                                fallback_to_text=True,
                                request_timeout=2.0,
                            ),
                            timeout=2.5
                        )
                    # Успешное редактирование — сброс счетчика ошибок
                    _stale_edit_recipients.pop(user_id, None)
                    return
                except TelegramRetryAfter as e:
                    wait_sec = e.retry_after + 1
                    if attempt < max_attempts - 1 and wait_sec <= 5:
                        await asyncio.sleep(wait_sec)
                        continue
                    else:
                        return
                except TelegramBadRequest as e:
                    error_message_lower = e.message.lower()
                    # 1. Зачистка мертвых копий (удалено пользователем или не подлежит правке)
                    if (
                        "message to edit not found" in error_message_lower
                        or "message can't be edited" in error_message_lower
                        or "message to delete not found" in error_message_lower
                    ):
                        await remove_dead_post_copy(post_num, user_id, message_id)
                        return
                    # 2. Блокировка или удаление чата пользователя
                    if (
                        "chat not found" in error_message_lower
                        or "user not found" in error_message_lower
                        or "user is deactivated" in error_message_lower
                        or "bot was blocked by the user" in error_message_lower
                    ):
                        _stale_edit_recipients.pop(user_id, None)
                        await remove_blocked_user_copies(user_id)
                        b_users = board_data.get(board_id, {}).get('users', {}).get('active')
                        if isinstance(b_users, set):
                            b_users.discard(user_id)
                        return
                    ignored_errors = (
                        "message is not modified",
                        "there is no text in the message to edit",
                        "there is no caption in the message to edit",
                        "voice_messages_forbidden",
                        "voices_forbidden",
                        "voice_messages_restricted",
                        "video_notes_forbidden",
                        "video_note_forbidden",
                        "video_notes_restricted",
                        "stickers_forbidden",
                        "sticker_forbidden",
                    )
                    if any(err in error_message_lower for err in ignored_errors):
                        return
                    if "flood control" in error_message_lower or "retry after" in error_message_lower:
                        wait_sec = 3
                        match = re.search(r'retry after (\d+)', error_message_lower)
                        if match:
                            wait_sec = int(match.group(1)) + 1
                        if attempt < max_attempts - 1 and wait_sec <= 5:
                            await asyncio.sleep(wait_sec)
                            continue
                        else:
                            return
                    return
                except asyncio.TimeoutError:
                    fail_cnt, _ = _stale_edit_recipients.get(user_id, (0, 0.0))
                    _stale_edit_recipients[user_id] = (fail_cnt + 1, time.monotonic())
                    runtime_logger.debug(
                        f"Timeout (2.5s) editing post copy for user {user_id} (consecutive timeouts: {fail_cnt + 1})"
                    )
                    return
                except (TelegramNetworkError, aiohttp.ClientError):
                    fail_cnt, _ = _stale_edit_recipients.get(user_id, (0, 0.0))
                    _stale_edit_recipients[user_id] = (fail_cnt + 1, time.monotonic())
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(delay)
                        continue
                    return
                except TelegramForbiddenError:
                    _stale_edit_recipients.pop(user_id, None)
                    await remove_blocked_user_copies(user_id)
                    b_users = board_data.get(board_id, {}).get('users', {}).get('active')
                    if isinstance(b_users, set):
                        b_users.discard(user_id)
                    return
                except Exception as e:
                    runtime_logger.warning(f"⚠️ Непредвиденная ошибка в _edit_one: {e}")
                    return

    # Собираем список (uid, mid) с фильтрацией stale-юзеров — чтобы не создавать мертвые таски
    now = time.monotonic()
    active_recipients = []
    for uid, msgs in user_messages_map.items():
        if not msgs:
            continue
        fail_cnt, last_fail = _stale_edit_recipients.get(uid, (0, 0.0))
        if fail_cnt >= MAX_CONSECUTIVE_EDIT_TIMEOUTS:
            if now - last_fail < STALE_EDIT_RECIPIENT_TTL:
                runtime_logger.debug(
                    "⏭️ [EDIT_STALE_SKIP] Пропуск юзера %s из recipients_list (таймаутов: %d)",
                    uid, fail_cnt
                )
                continue
            else:
                _stale_edit_recipients.pop(uid, None)
        active_recipients.append((uid, sorted(msgs)[0]))

    recipients_list = active_recipients

    CHUNK_SIZE = 10
    DELAY_BETWEEN_CHUNKS = 0.25
    for i in range(0, len(recipients_list), CHUNK_SIZE):
        chunk = recipients_list[i:i + CHUNK_SIZE]
        # Передаём голые корутины — gather запускает их сам, строго в пределах чанка
        await asyncio.gather(*[_edit_one(uid, mid) for uid, mid in chunk], return_exceptions=True)
        if i + CHUNK_SIZE < len(recipients_list):
            await asyncio.sleep(DELAY_BETWEEN_CHUNKS)


async def execute_delayed_edit(
    post_num: int,
    bot_instance: Bot,
    author_id: int | None,
    notify_text: str | None,
    reply_to_message_id: int | None = None,
    delay: float = 3.0
):
    """
    Ждет задержку, отправляет уведомление (если оно есть) в виде ответа, а затем редактирует пост.
    """
    try:
        await asyncio.sleep(delay)
        if author_id and notify_text:
            sent_ok = False
            if reply_to_message_id:
                try:
                    await bot_instance.send_message(
                        author_id,
                        notify_text,
                        reply_to_message_id=reply_to_message_id
                    )
                    sent_ok = True
                except TelegramBadRequest:
                    pass
                except TelegramRetryAfter as flood:
                    runtime_logger.warning(
                        f"⏳ [delayed_edit] FloodWait {flood.retry_after}s при отправке уведомления автору {author_id} для #{post_num}"
                    )
                    if flood.retry_after <= 15:
                        try:
                            await asyncio.sleep(flood.retry_after + 0.5)
                            await bot_instance.send_message(
                                author_id,
                                notify_text,
                                reply_to_message_id=reply_to_message_id
                            )
                            sent_ok = True
                        except Exception as retry_err:
                            runtime_logger.warning(f"⚠️ [delayed_edit] Повторное уведомление автора {author_id} не удалось: {retry_err}")
                except TelegramForbiddenError:
                    sent_ok = True
                except Exception as notify_err:
                    runtime_logger.warning(f"⚠️ [delayed_edit] Не удалось уведомить автора {author_id}: {notify_err}")

            if not sent_ok:
                try:
                    await bot_instance.send_message(
                        author_id,
                        notify_text
                    )
                except TelegramRetryAfter as flood:
                    runtime_logger.warning(
                        f"⏳ [delayed_edit] FloodWait {flood.retry_after}s при прямом уведомлении автору {author_id} для #{post_num}"
                    )
                    if flood.retry_after <= 15:
                        try:
                            await asyncio.sleep(flood.retry_after + 0.5)
                            await bot_instance.send_message(
                                author_id,
                                notify_text
                            )
                        except Exception as retry_err:
                            runtime_logger.warning(f"⚠️ [delayed_edit] Повторное прямое уведомление автора {author_id} не удалось: {retry_err}")
                except (TelegramForbiddenError, TelegramBadRequest):
                    pass
                except Exception as notify_err:
                    runtime_logger.warning(f"⚠️ [delayed_edit] Не удалось прямо уведомить автора {author_id}: {notify_err}")

        # Гарантированное редактирование поста у всех получателей независимо от статуса уведомления автора
        try:
            await edit_post_for_all_recipients(post_num, bot_instance)
        except TelegramRetryAfter as flood:
            runtime_logger.warning(
                f"⏳ [delayed_edit] FloodWait {flood.retry_after}s в edit_post_for_all_recipients для #{post_num}. Retrying after delay..."
            )
            await asyncio.sleep(flood.retry_after + 0.5)
            try:
                await edit_post_for_all_recipients(post_num, bot_instance)
            except Exception as retry_edit_err:
                runtime_logger.error(
                    f"❌ [delayed_edit] Повторная ошибка в edit_post_for_all_recipients для #{post_num}: {retry_edit_err}"
                )
        except Exception as edit_err:
            runtime_logger.error(f"❌ [delayed_edit] Ошибка в edit_post_for_all_recipients для #{post_num}: {edit_err}")
    except asyncio.CancelledError:
        raise  # нормальная отмена таски — не логируем, propagate вверх
    except Exception as e:
        runtime_logger.error(f"❌ Ошибка в execute_delayed_edit для поста #{post_num}: {e}")
    finally:
        async with pending_edit_lock:
            current_task = asyncio.current_task()
            if pending_edit_tasks.get(post_num) is current_task:
                pending_edit_tasks.pop(post_num, None)


async def _supervise_message_worker(worker_name: str, board_id: str, bot_instance: Bot) -> None:
    """
    Держит воркер доски живым.

    Раньше воркер, вышедший из цикла (например по 'closed database'), исчезал
    молча: message_broadcaster висел в gather до смерти ВСЕХ воркеров, поэтому
    рестарта не происходило и доска переставала доставлять сообщения до
    перезапуска процесса. Теперь каждый воркер поднимается отдельно.
    """
    delay = WORKER_RESTART_DELAY_SEC
    while not (shared_state.is_shutting_down or shared_state.drain_shutdown_requested):
        start_time = time.time()
        try:
            await message_worker(worker_name, board_id, bot_instance)
            if shared_state.is_shutting_down or shared_state.drain_shutdown_requested:
                return
            runtime_logger.warning(f"⚠️ {worker_name} завершился без запроса остановки. Перезапуск через {delay:.0f} с.")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if shared_state.is_shutting_down or shared_state.drain_shutdown_requested:
                return
            runtime_logger.error(f"⛔ {worker_name} упал: {type(e).__name__}: {str(e)[:200]}. Перезапуск через {delay:.0f} с.")
            runtime_logger.exception("message_worker_crashed board=%s", board_id)

        if shared_state.is_shutting_down or shared_state.drain_shutdown_requested:
            return

        if time.time() - start_time >= 120:
            delay = WORKER_RESTART_DELAY_SEC
        else:
            delay = min(delay * 2, WORKER_RESTART_MAX_DELAY_SEC)
        await asyncio.sleep(delay)


async def message_broadcaster(bots: dict[str, Bot]):
    from common.board_config import BOARD_CONFIG
    main_bot = bots.get('b')
    all_boards = set(BOARD_CONFIG.keys()) | set(bots.keys())
    tasks = []
    for board_id in all_boards:
        # If board has a dedicated configured token, it MUST strictly use its own bot instance.
        # NEVER substitute another board's bot (e.g. using @tgchan_chatbot for /b/),
        # because Telegram Bot API will return 100% 403 Forbidden and wipe subscribers!
        has_dedicated_token = bool(BOARD_CONFIG.get(board_id, {}).get('token'))
        if has_dedicated_token:
            bot_inst = bots.get(board_id)
            if not bot_inst:
                runtime_logger.warning(
                    f"⚠️ [delivery_manager] Dedicated bot for board '{board_id}' is not active in bot pool. "
                    f"Worker-{board_id} will NOT be started with a foreign bot to prevent 403 cross-bot bans."
                )
                continue
        else:
            # Boards without dedicated tokens share the main bot 'b'
            bot_inst = main_bot
            if not bot_inst:
                runtime_logger.warning(
                    f"⚠️ [delivery_manager] Main bot 'b' is not active. Worker-{board_id} will NOT be started."
                )
                continue

        tasks.append(spawn_task(_supervise_message_worker(f"Worker-{board_id}", board_id, bot_inst)))
    # return_exceptions: падение одного супервизора не должно ронять
    # message_broadcaster целиком (иначе _run_background_task поднимет ВТОРОЙ
    # комплект воркеров поверх ещё живых первых).
    await asyncio.gather(*tasks, return_exceptions=True)


class MessageDeliveryTask:
    """
    Класс для обработки доставки одного сообщения.
    Инкапсулирует логику, ранее находившуюся в монолитной функции message_worker.
    """
    def __init__(self, worker_name, board_id, bot_instance, queue, msg_data):
        self.worker_name = worker_name
        self.board_id = board_id
        self.bot_instance = bot_instance
        self.queue = queue
        self.msg_data = msg_data

        self.b_data = board_data.get(self.board_id, {})
        self.post_num = self.msg_data.get('post_num') if isinstance(self.msg_data, dict) else None
        self.content = self.msg_data.get('content', {}) if isinstance(self.msg_data, dict) else {}
        self.keyboard = self.msg_data.get('keyboard') if isinstance(self.msg_data, dict) else None
        self.thread_id = self.msg_data.get('thread_id') if isinstance(self.msg_data, dict) else None
        self.delivery_phase = self.msg_data.get("delivery_phase", "full") if isinstance(self.msg_data, dict) else "full"
        self.initial_recipients = self.msg_data.get('recipients', set()) if isinstance(self.msg_data, dict) else set()
        self.enqueued_at = self.msg_data.get("enqueued_at") if isinstance(self.msg_data, dict) else None
        self._bypass_preemption = False

    async def process(self):
        """Основной метод оркестрации обработки сообщения."""
        if not await validate_message_format(self.msg_data):
            return

        # Delayed initialization to ensure msg_data is valid
        self.post_num = self.msg_data['post_num']
        self.content = self.msg_data['content']
        if isinstance(self.content, dict):
            self.content['post_num'] = self.post_num
        self.keyboard = self.msg_data.get('keyboard')
        self.thread_id = self.msg_data.get('thread_id')
        self.delivery_phase = self.msg_data.get("delivery_phase", "full")
        self.initial_recipients = self.msg_data['recipients']

        self.enqueued_at = self.msg_data.get("enqueued_at")
        self.started_at = time.time()
        self.queue_wait_sec = None
        if self.enqueued_at is not None:
            try:
                self.queue_wait_sec = max(0.0, self.started_at - float(self.enqueued_at))
            except (TypeError, ValueError):
                import traceback; traceback.print_exc()

        self.passive_slice_size = _passive_slice_size_for_content(self.content, self.board_id)

        parent_collage_pnum = 0
        if isinstance(self.content, dict) and self.content.get("is_collage"):
            try:
                parent_collage_pnum = int(self.content.get("collage_parent_post") or 0)
            except (TypeError, ValueError):
                parent_collage_pnum = 0
        if (self.post_num and self.post_num in posts_pending_deletion) or (
            parent_collage_pnum and parent_collage_pnum in posts_pending_deletion
        ):
            runtime_logger.info(f"[{self.board_id}] Worker пропустил пост #{self.post_num or parent_collage_pnum}, т.к. он помечен на удаление.")
            if self.msg_data.get("durable_delivery_id"):
                await _delete_durable_delivery_item(self.msg_data, "post_pending_deletion")
            return

        if self.msg_data.get("durable_delivery_id"):
            self.initial_recipients = await _remove_already_delivered_recipients(self.post_num, self.initial_recipients)
            self.msg_data["recipients"] = self.initial_recipients
            if not self.initial_recipients:
                await _delete_durable_delivery_item(self.msg_data, "already_delivered")
                return

        if await self._handle_preemption():
            return

        active_recipients = self._resolve_active_recipients()
        if not active_recipients:
            if self.post_num and (self.content.get('archive_allowed') or not self.content.get('archive_skip')) and not self.content.get('is_shadow_muted') and not self.msg_data.get('durable_delivery_id'):
                from archive_manager import _forward_post_to_realtime_archive
                from common.task_manager import spawn_task
                spawn_task(_forward_post_to_realtime_archive(
                    bot_instance=self.bot_instance,
                    board_id=self.board_id,
                    post_num=self.post_num,
                    content=self.content,
                    is_shadow_muted=False
                ))
            if self.msg_data.get("durable_delivery_id"):
                await _delete_durable_delivery_item(self.msg_data, "no_active_recipients")
            return

        try:
            original_recipients_for_post = int(self.msg_data.get("original_recipients") or len(active_recipients))
        except (TypeError, ValueError):
            original_recipients_for_post = len(active_recipients)

        recipients_to_send, passive_recipients_for_later, delivery_phase_for_send, deferred_reason = self._determine_delivery_phases(active_recipients)

        reply_info_copy = {}
        async with storage_lock:
            if self.post_num in post_to_messages:
                reply_info_copy = post_to_messages[self.post_num].copy()

        planned_passive_durable_id = None
        planned_passive_item = None
        planned_content_sig = None
        if passive_recipients_for_later and not self.msg_data.get("durable_delivery_id"):
            planned_passive_item = _build_passive_queue_item(
                PassiveQueueItemParams(
                    source_item=self.msg_data,
                    recipients=passive_recipients_for_later,
                    post_num=self.post_num,
                    original_recipients=original_recipients_for_post,
                    enqueued_at=self.enqueued_at,
                    started_at=self.started_at,
                )
            )
            planned_passive_durable_id = await _persist_durable_delivery_item(
                self.board_id,
                planned_passive_item,
                "planned_before_send",
            )
            if planned_passive_durable_id:
                planned_content_sig = _durable_content_signature(self.content)

        budget_deferred_count = 0
        delivered_now_count = 0
        # Initialize cumulative delivery metrics before send to accurately account for durable restore prior deliveries
        prune_stale_cumulative_post_metrics()
        metric_post_key_id = self.post_num if self.post_num is not None else f"collage:{parent_collage_pnum or id(self.msg_data)}"
        post_key = (self.board_id, metric_post_key_id)
        cum = cumulative_post_metrics[post_key]
        if not cum['start_time']:
            cum['start_time'] = self.started_at or time.time()
            cum['total'] = original_recipients_for_post or len(recipients_to_send)
            if (self.msg_data.get("durable_delivery_id") or self.msg_data.get("original_recipients")) and self.post_num:
                try:
                    prior_copies = await get_post_copies(self.post_num)
                    if prior_copies:
                        priority_set = weekly_active_users.get(self.board_id, set())
                        prior_prio = sum(1 for rec_id, _ in prior_copies if rec_id in priority_set)
                        prior_pass = len(prior_copies) - prior_prio
                        cum['success'] = len(prior_copies)
                        cum['priority'] = prior_prio
                        cum['passive'] = prior_pass
                        cum['restored_prior'] = len(prior_copies)
                except Exception as e:
                    runtime_logger.warning("Error fetching prior copies for durable restore post %s: %s", self.post_num, e)
        try:
            current_deliveries[self.board_id] = {
                "post_num": self.post_num,
                "started_at": self.started_at,
                "enqueued_at": self.enqueued_at,
                "queue_wait_sec": round(self.queue_wait_sec, 3) if self.queue_wait_sec is not None else None,
                "recipients": len(recipients_to_send),
                "original_recipients": original_recipients_for_post,
                "passive_deferred": len(passive_recipients_for_later),
                "passive_slice_size": self.passive_slice_size,
                "phase": delivery_phase_for_send,
                "thread_id": self.thread_id,
            }
            delivery_results = await send_message_to_users(BroadcastConfig(
                bot_instance=self.bot_instance,
                board_id=self.board_id,
                recipients=recipients_to_send,
                content=self.content,
                reply_info=reply_info_copy,
                keyboard=self.keyboard,
                verbose=True,
                queue_enqueued_at=self.enqueued_at,
                queue_wait_sec=self.queue_wait_sec,
                delivery_phase=delivery_phase_for_send,
                delivery_original_recipients=original_recipients_for_post,
                delivery_deferred_recipients=len(passive_recipients_for_later),
            ))
            delivered_now_count = len(delivery_results)
            if (
                (self.post_num and self.post_num in posts_pending_deletion)
                or (parent_collage_pnum and parent_collage_pnum in posts_pending_deletion)
                or getattr(delivery_results, "interrupted_reason", None) == "post_deleted_pending_deletion"
            ):
                passive_recipients_for_later.clear()
                if self.msg_data.get("durable_delivery_id"):
                    await _delete_durable_delivery_item(self.msg_data, "post_pending_deletion")
                if planned_passive_durable_id and planned_passive_durable_id != self.msg_data.get("durable_delivery_id"):
                    await _delete_durable_delivery_item(
                        {"durable_delivery_id": planned_passive_durable_id, "post_num": self.post_num},
                        "post_pending_deletion_planned",
                    )
                _cleanup_delivery_media(int(self.post_num or parent_collage_pnum or 0), include_collage=True)
                cumulative_post_metrics.pop(post_key, None)
                runtime_logger.info(f"[{self.board_id}] Доставка поста #{self.post_num} отменена: пост удален.")
                return

            budget_deferred = getattr(delivery_results, "remaining_recipients", set())
            if budget_deferred:
                budget_deferred_count = len(budget_deferred)
                passive_recipients_for_later.update(budget_deferred)
                budget_reason = getattr(delivery_results, "interrupted_reason", None) or "phase_budget"
                deferred_reason = f"{deferred_reason}+{budget_reason}" if deferred_reason else budget_reason

            # Track cumulative delivery metrics for single consolidated summary
            d_stats = getattr(delivery_results, "stats", {})
            cum['success'] += d_stats.get('success', len(delivery_results))
            cum['priority'] += d_stats.get('priority_recipients', 0)
            cum['passive'] += d_stats.get('passive_recipients', 0)
            cum['errors'] += d_stats.get('errors', 0)
            cum['blocks'] += d_stats.get('blocks', 0)

            # Stage 2 milestone: Log when priority / active recipients phase completes
            if delivery_phase_for_send == "priority" and not cum.get('priority_logged'):
                cum['priority_logged'] = True
                p_num = self.post_num if self.post_num is not None else "sys"
                prio_elapsed = max(0.05, time.time() - cum['start_time'])
                prio_success = d_stats.get('priority_recipients', len(delivery_results))
                prio_total = len(recipients_to_send)
                try:
                    runtime_logger.info(f"⚡ Пост #{p_num} [/{self.board_id}/] разослан активным: {prio_success}/{prio_total} | Время: {prio_elapsed:.1f}с")
                except Exception:
                    pass

            if self.post_num and (self.content.get('archive_allowed') or not self.content.get('archive_skip')) and not self.content.get('is_shadow_muted') and not self.msg_data.get('durable_delivery_id'):
                from archive_manager import _forward_post_to_realtime_archive
                from common.task_manager import spawn_task
                spawn_task(_forward_post_to_realtime_archive(
                    bot_instance=self.bot_instance,
                    board_id=self.board_id,
                    post_num=self.post_num,
                    content=self.content,
                    is_shadow_muted=False
                ))
        except Exception:
            if planned_passive_durable_id and passive_recipients_for_later:
                planned_passive_item["durable_delivery_id"] = planned_passive_durable_id
                await self.queue.put(planned_passive_item)
                runtime_logger.warning(
                    "delivery_durable_requeued_after_send_error %s",
                    json.dumps(
                        {
                            "ts": round(time.time(), 3),
                            "id": planned_passive_durable_id,
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "deferred": len(passive_recipients_for_later),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            raise
        finally:
            current_delivery = current_deliveries.get(self.board_id)
            if current_delivery and current_delivery.get("post_num") == self.post_num:
                current_deliveries.pop(self.board_id, None)

        if passive_recipients_for_later:
            old_durable_id = self.msg_data.get("durable_delivery_id")
            interrupted_reason_val = getattr(delivery_results, "interrupted_reason", None)
            is_shutdown_defer = (
                interrupted_reason_val == "shutdown_drain"
                or shared_state.is_shutting_down
                or shared_state.drain_shutdown_requested
            )
            passive_item = _build_passive_queue_item(
                PassiveQueueItemParams(
                    source_item=self.msg_data,
                    recipients=passive_recipients_for_later,
                    post_num=self.post_num,
                    original_recipients=original_recipients_for_post,
                    enqueued_at=self.enqueued_at,
                    started_at=self.started_at,
                )
            )
            if planned_passive_durable_id:
                passive_item["durable_delivery_id"] = planned_passive_durable_id

            zero_progress_backoff = 0.0
            if not is_shutdown_defer and delivered_now_count == 0 and budget_deferred_count > 0:
                zp_attempts = int(self.msg_data.get("passive_zero_progress_attempts", 0) or 0) + 1
                zero_progress_backoff = min(120.0, 5.0 * (2 ** min(zp_attempts - 1, 5)))
                passive_item["passive_zero_progress_attempts"] = zp_attempts
                passive_item["passive_retry_after"] = time.monotonic() + zero_progress_backoff
                runtime_logger.warning(
                    "delivery_passive_zero_progress %s",
                    json.dumps(
                        {
                            "ts": round(time.time(), 3),
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "phase": delivery_phase_for_send,
                            "reason": deferred_reason,
                            "remaining": len(passive_recipients_for_later),
                            "attempts": zp_attempts,
                            "backoff_sec": zero_progress_backoff,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            elif delivered_now_count > 0:
                passive_item.pop("passive_zero_progress_attempts", None)
                passive_item.pop("passive_retry_after", None)

            reuse_planned_durable = (
                bool(planned_passive_durable_id)
                and not old_durable_id
                and budget_deferred_count == 0
                and planned_content_sig is not None
                and _durable_content_signature(self.content) == planned_content_sig
            )
            persisted_ok = bool(reuse_planned_durable)
            if not reuse_planned_durable:
                persist_reason = "shutdown_drain_deferred" if is_shutdown_defer else "deferred_after_send"
                new_id = await _persist_durable_delivery_item(self.board_id, passive_item, persist_reason)
                persisted_ok = bool(new_id)
                if old_durable_id and old_durable_id != new_id and old_durable_id != planned_passive_durable_id:
                    await _delete_durable_delivery_item(old_durable_id, "replaced_by_passive")
            if is_shutdown_defer:
                if not persisted_ok and not shared_state.is_shutting_down:
                    await self.queue.put(passive_item)
                log_fn = runtime_logger.info if persisted_ok else runtime_logger.warning
                log_evt = "delivery_shutdown_defer_persisted" if persisted_ok else "delivery_shutdown_defer_skipped"
                log_fn(
                    f"{log_evt} %s",
                    json.dumps(
                        {
                            "ts": round(time.time(), 3),
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "phase": delivery_phase_for_send,
                            "remaining": len(passive_recipients_for_later),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            else:
                await self.queue.put(passive_item)
            runtime_logger.debug(
                "delivery_passive_deferred %s",
                json.dumps(
                    {
                        "ts": round(time.time(), 3),
                        "board_id": self.board_id,
                        "post_num": self.post_num,
                        "phase": delivery_phase_for_send,
                        "reason": deferred_reason,
                        "requested_now": len(recipients_to_send),
                        "sent_now": delivered_now_count,
                        "deferred": len(passive_recipients_for_later),
                        "budget_deferred": budget_deferred_count,
                        "queue_size": self.queue.qsize(),
                        "passive_slice_size": self.passive_slice_size,
                        "content_type": str(self.content.get("type")),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
        else:
            if self.msg_data.get("durable_delivery_id"):
                await _delete_durable_delivery_item(self.msg_data, "completed")
            # Stage 3 milestone: Post delivery is completely finished for all recipients!
            post_key_done = (self.board_id, metric_post_key_id)
            cum = cumulative_post_metrics.pop(post_key_done, None)
            if cum:
                elapsed = max(0.1, time.time() - cum['start_time'])
                p_num = self.post_num if self.post_num is not None else (f"collage->{parent_collage_pnum}" if parent_collage_pnum else "sys")
                p_total = cum['total'] or (cum['success'] + cum['errors'] + cum['blocks'])
                log_msg = f"📊 Пост #{p_num} [/{self.board_id}/] разослан всем: {cum['success']}/{p_total} (прио: {cum['priority']}, пасс: {cum['passive']}) | Ошибок: {cum['errors']} | Блоков: {cum['blocks']} | Время: {elapsed:.1f}с"
                try:
                    runtime_logger.info(log_msg)
                except Exception:
                    pass

    async def _handle_preemption(self):
        """Обрабатывает логику прерывания для пассивной фазы."""
        if self._bypass_preemption:
            self._bypass_preemption = False
            return False
        if (
            PRIORITY_SPLIT_FANOUT_ENABLED
            and self.delivery_phase in ("passive", "passive_slice")
            and not self.thread_id
            and PASSIVE_MAX_PREEMPTIONS > 0
            and _queue_has_full_message(self.queue)
        ):
            preemptions = int(self.msg_data.get("passive_preemptions", 0) or 0)
            if preemptions < PASSIVE_MAX_PREEMPTIONS:
                self.msg_data["passive_preemptions"] = preemptions + 1
                await self.queue.put(self.msg_data)
                runtime_logger.debug(
                    "delivery_passive_preempted %s",
                    json.dumps(
                        {
                            "ts": round(time.time(), 3),
                            "board_id": self.board_id,
                            "post_num": self.post_num,
                            "preemptions": self.msg_data["passive_preemptions"],
                            "max_preemptions": PASSIVE_MAX_PREEMPTIONS,
                            "queue_size": self.queue.qsize(),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
                return True
        return False

    def _resolve_active_recipients(self):
        """Определяет список активных получателей."""
        active_recipients = set()
        banned_users = self.b_data.get('users', {}).get('banned', set())
        if self.thread_id:
            active_recipients = {
                uid for uid in self.initial_recipients
                if uid > 0 and uid not in banned_users
            }
        else:
            user_states = self.b_data.get('user_state', {})
            recipients_on_main = {
                uid for uid in self.initial_recipients
                if uid > 0 and user_states.get(uid, {}).get('location', 'main') == 'main'
            }
            active_recipients = {uid for uid in recipients_on_main if uid not in banned_users}
        if is_ai_slop_content(self.content):
            users_settings = self.b_data.get('user_settings', {})
            active_recipients = {
                uid for uid in active_recipients
                if not (users_settings.get(uid, {}).get('disable_ai_roasts') or users_settings.get(uid, {}).get('hide_ai_slop'))
            }
        return active_recipients

    def _determine_delivery_phases(self, active_recipients):
        """Определяет фазы доставки (recipients_to_send, passive_recipients_for_later, phase, reason)."""
        recipients_to_send = active_recipients
        passive_recipients_for_later = set()
        delivery_phase_for_send = self.delivery_phase
        deferred_reason = None

        if (
            self.delivery_phase == "full"
            and PRIORITY_SPLIT_FANOUT_ENABLED
            and not self.thread_id
        ):
            priority_recipients, passive_recipients = _split_recipients_for_delivery(self.board_id, active_recipients)
            if priority_recipients and len(passive_recipients) >= PRIORITY_SPLIT_MIN_PASSIVE:
                recipients_to_send = set(priority_recipients)
                passive_recipients_for_later = set(passive_recipients)
                delivery_phase_for_send = "priority"
                deferred_reason = "split_priority_first"
        elif (
            self.delivery_phase in ("passive", "passive_slice")
            and PRIORITY_SPLIT_FANOUT_ENABLED
            and not self.thread_id
            and len(active_recipients) > self.passive_slice_size
        ):
            ordered_passive = list(active_recipients)
            recipients_to_send = set(ordered_passive[:self.passive_slice_size])
            passive_recipients_for_later = set(ordered_passive[self.passive_slice_size:])
            delivery_phase_for_send = "passive_slice"
            deferred_reason = "passive_slice"

        return recipients_to_send, passive_recipients_for_later, delivery_phase_for_send, deferred_reason


async def message_worker(worker_name: str, board_id: str, bot_instance: Bot):
    """
    Воркер обработки очереди сообщений.
    Исправлено: queue.get() вынесен из try-блока, чтобы избежать ошибки task_done() при отмене задачи.
    Рефакторинг: Использован паттерн Method Object (MessageDeliveryTask) для инкапсуляции логики обработки сообщения.
    Улучшено: Добавлена обработка ошибок с экспоненциальным повтором и сохранением в надежное хранилище.
    """
    queue = message_queues[board_id]
    while True:
        msg_data, bypass_preemption = await _get_next_scheduled_item(board_id, queue)
        try:
            if not msg_data:
                await asyncio.sleep(0.05)
                continue

            task = MessageDeliveryTask(worker_name, board_id, bot_instance, queue, msg_data)
            task._bypass_preemption = bypass_preemption
            await task.process()

        except asyncio.CancelledError:
            break
        except Exception as e:
            if shared_state.is_shutting_down:
                break
            if shared_state.drain_shutdown_requested:
                runtime_logger.warning(
                    f"{worker_name} | ⚠️ Ошибка при дренаже поста #{msg_data.get('post_num')}: {e}. Сохраняю в durable storage и продолжаю разгребать очередь."
                )
                try:
                    await _persist_durable_delivery_item(board_id, msg_data, "drain_error_persisted")
                except Exception as save_err:
                    runtime_logger.error(f"{worker_name} | Не удалось сохранить durable item при дренаже: {save_err}")
                continue
            # 'closed database' раньше означал break, то есть тихую смерть воркера
            # доски навсегда. Ошибка восстановимая: get_pool() переподключается
            # сам, поэтому ждём чуть дольше и продолжаем разгребать очередь.
            if "closed database" in str(e).lower():
                runtime_logger.warning("message_worker_db_closed board=%s", board_id)
                await asyncio.sleep(5)
                try:
                    await queue.put(msg_data)
                except Exception as put_err:
                    runtime_logger.critical(
                        f"{worker_name} | 🚨 Не удалось вернуть пост #{msg_data.get('post_num')} в очередь после closed database: {put_err}",
                        exc_info=True,
                    )
                    try:
                        await _persist_durable_delivery_item(board_id, msg_data, "requeue_failed")
                    except Exception as persist_err:
                        runtime_logger.critical(f"{worker_name} | 🚨 Потеря durable item #{msg_data.get('post_num')}: {persist_err}", exc_info=True)
                continue
            runtime_logger.error(f"{worker_name} | ⛔ Ошибка обработки элемента: {str(e)[:200]}", exc_info=True)

            retries = msg_data.get("_retry_count", 0)
            max_retries = 3
            if retries < max_retries:
                msg_data["_retry_count"] = retries + 1
                backoff = 2 ** retries
                runtime_logger.info(f"{worker_name} | 🔄 Повторная попытка ({retries + 1}/{max_retries}) для поста #{msg_data.get('post_num')} через {backoff}с...")
                await asyncio.sleep(backoff)
                try:
                    await queue.put(msg_data)
                except Exception as put_err:
                    runtime_logger.warning(f"{worker_name} | ⚠️ Не удалось повторно добавить элемент в очередь: {put_err}")
                    await _persist_durable_delivery_item(board_id, msg_data, "worker_retry_put_failed")
            else:
                runtime_logger.error(f"{worker_name} | ❌ Превышен лимит попыток для поста #{msg_data.get('post_num')}. Сохраняю в надежное хранилище.")
                await _persist_durable_delivery_item(board_id, msg_data, "worker_max_retries_exceeded")

            await asyncio.sleep(1)
        finally:
            queue.task_done()


async def send_missed_messages(bot: Bot, board_id: str, user_id: int, target_location: str, stream: str = 'ru') -> tuple[bool, bool]:
    """
    Отправляет пользователю пропущенные сообщения. Гарантирует, что ОП-пост
    треда будет показан первым. ОПТИМИЗИРОВАННАЯ ВЕРСИЯ.
    Возвращает кортеж (были ли отправлены сообщения, нужно ли показать кнопку "Вся летопись" - всегда False).
    """
    b_data = board_data[board_id]
    user_s = b_data['user_state'].setdefault(user_id, {})
    missed_post_nums_full = []
    op_post_num = None
    posts_to_send_data = [] # Здесь будем хранить полные данные постов
    async with storage_lock:
        if target_location == 'main':
            last_seen_post = user_s.get('last_seen_main', 0)
            all_main_posts = sorted([
                p_num for p_num, p_data in messages_storage.items()
                if p_data.get('board_id') == board_id and not p_data.get('thread_id')
            ])
            missed_post_nums_full = [p_num for p_num in all_main_posts if p_num > last_seen_post]
            if len(missed_post_nums_full) > 20:
                missed_post_nums_full = missed_post_nums_full[-20:]
        else: # Загрузка для треда
            thread_id = target_location
            thread_info = b_data.get('threads_data', {}).get(thread_id)
            if not thread_info: return False, False
            all_thread_posts = sorted(thread_info.get('posts', []))
            if all_thread_posts:
                op_post_num = all_thread_posts[0]
            missed_post_nums_full = all_thread_posts
        if not missed_post_nums_full:
            return False, False
        for post_num in missed_post_nums_full:
            post_data = messages_storage.get(post_num)
            if post_data:
                posts_to_send_data.append({
                    'content': post_data.get('content', {}).copy(),
                    'reply_info': post_to_messages.get(post_num, {}).copy()
                })
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if target_location != 'main':
        try:
            if lang == 'en':
                loading_text = "🔴🔴🔴🔴🔴🔴🔴🔴🔴🔴\n<b>THREAD LOADED</b>\n🔴🔴🔴🔴🔴🔴🔴🔴🔴🔴"
            elif lang == 'jp':
                loading_text = "🔴🔴🔴🔴🔴🔴🔴🔴🔴🔴\n<b>スレッド読み込み完了</b>\n🔴🔴🔴🔴🔴🔴🔴🔴🔴🔴"
            else:
                loading_text = "🔴🔴🔴🔴🔴🔴🔴🔴🔴🔴\n<b>ТРЕД ЗАГРУЖЕН</b>\n🔴🔴🔴🔴🔴🔴🔴🔴🔴🔴"
            await bot.send_message(user_id, loading_text, parse_mode="HTML")
            await asyncio.sleep(0.5)
        except (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter):
            import traceback; traceback.print_exc()
    if op_post_num:
        op_post_data = next((p for p in posts_to_send_data if p['content'].get('post_num') == op_post_num), None)
        if op_post_data:
            try:
                await send_message_to_users(BroadcastConfig(bot_instance=bot, board_id=board_id, recipients={user_id}, content=op_post_data['content'], reply_info=op_post_data['reply_info']))
                await asyncio.sleep(0.1)
            except Exception as e:
                runtime_logger.error(f"Ошибка отправки ОП-поста #{op_post_num} юзеру {user_id}: {e}")
    for post_bundle in posts_to_send_data:
        if post_bundle['content'].get('post_num') != op_post_num:
            try:
                await send_message_to_users(BroadcastConfig(bot_instance=bot, board_id=board_id, recipients={user_id}, content=post_bundle['content'], reply_info=post_bundle['reply_info']))
                await asyncio.sleep(0.1)
            except Exception as e:
                runtime_logger.error(f"Ошибка отправки пропущенного сообщения #{post_bundle['content'].get('post_num')} юзеру {user_id}: {e}")
    if lang == 'en':
        final_text = "All new messages loaded."
    elif lang == 'jp':
        final_text = "新着メッセージを読み込みました。"
    else:
        final_text = "Все новые сообщения загружены."
    entry_keyboard = _get_thread_entry_keyboard(board_id, stream=stream)
    try:
        await bot.send_message(user_id, final_text, reply_markup=entry_keyboard, parse_mode="HTML")
    except (TelegramForbiddenError, TelegramBadRequest):
        import traceback; traceback.print_exc()
    if missed_post_nums_full:
        new_last_seen = missed_post_nums_full[-1]
        if target_location == 'main':
            user_s['last_seen_main'] = new_last_seen
        else:
            user_s.setdefault('last_seen_threads', {})[target_location] = new_last_seen
    return True, False


_HELP_BROADCAST_STATE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "help_broadcast_state.json"
)
_HELP_DEFAULT_STATE_FILE = _HELP_BROADCAST_STATE_FILE


def _help_state_io_enabled() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") and _HELP_BROADCAST_STATE_FILE == _HELP_DEFAULT_STATE_FILE:
        return False
    return True


def _load_help_broadcast_state() -> dict:
    if not _help_state_io_enabled():
        return {}
    try:
        if os.path.exists(_HELP_BROADCAST_STATE_FILE):
            with open(_HELP_BROADCAST_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception as exc:
        runtime_logger.warning(f"Failed to load help broadcast state: {exc}")
    return {}


def _save_help_broadcast_state(state: dict) -> None:
    if not _help_state_io_enabled():
        return
    try:
        state_dir = os.path.dirname(_HELP_BROADCAST_STATE_FILE)
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)
        tmp_path = f"{_HELP_BROADCAST_STATE_FILE}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp_path, _HELP_BROADCAST_STATE_FILE)
    except Exception as exc:
        runtime_logger.warning(f"Failed to save help broadcast state: {exc}")


async def board_help_worker(board_id: str, extended_interval: bool = False):
    """
    Индивидуальный воркер регулярной рассылки помощи и советов.
    Интервал: 8–12ч для primary досок (/b/, /sex/), 16–24ч для secondary (/a/, /int/), без ночного спама 00:00–09:00 MSK.
    Переживает рестарты (сохраняет last_sent_ts в data/help_broadcast_state.json)
    и не сбрасывает 8–12ч сон при backpressure.
    """
    # Размазываем начальный запуск по доскам (4 воркера вместо 26 — флуд не страшен)
    initial_stagger = (abs(hash(board_id)) % 4) * 120 + random.randint(30, 180)
    await asyncio.sleep(initial_stagger)
    pending_due = False
    while True:
        try:
            now_ts = time.time()
            min_interval = 57600 if extended_interval else 28800
            max_interval = 86400 if extended_interval else 43200
            state = _load_help_broadcast_state()
            b_state = state.get(board_id, {}) if isinstance(state.get(board_id), dict) else {}
            last_sent_ts = float(b_state.get("last_sent_ts", 0.0) or 0.0)

            if not pending_due:
                target_delay = float(random.randint(min_interval, max_interval))
                if last_sent_ts > 0.0:
                    remaining = (last_sent_ts + target_delay) - now_ts
                    delay = max(0.0, remaining)
                else:
                    delay = target_delay
                delay = shared_state.adjust_delay_for_msk_night(delay, now_ts=now_ts)
                if delay > 0.0:
                    await asyncio.sleep(delay)
                else:
                    await asyncio.sleep(0)

            # Повторная проверка ночных тихих часов перед отправкой без потери due-окна
            night_wait = shared_state.adjust_delay_for_msk_night(0.0, now_ts=time.time())
            if night_wait > 0.0:
                pending_due = True
                await asyncio.sleep(max(60.0, night_wait))
                continue

            # Проверка бэкпрешера: НЕ сбрасываем 8–12ч таймер, ждём короткий retry!
            queue = message_queues.get(board_id)
            if queue and queue.qsize() > 0:
                pending_due = True
                runtime_logger.info(f"⏳ [{board_id}] Очередь занята ({queue.qsize()} сообщений), рассылка помощи отложена на 5 мин.")
                await asyncio.sleep(300)
                continue

            if len(current_deliveries) > 3:
                pending_due = True
                runtime_logger.info(f"⏳ [{board_id}] Высокая нагрузка системы ({len(current_deliveries)} активных доставок), помощь отложена на 3 мин.")
                await asyncio.sleep(180)
                continue

            activity = await main.get_board_activity_last_hours(board_id, hours=24)
            if activity < 1: # Пропускаем только если за сутки не было ни одного поста
                pending_due = True
                runtime_logger.info(f"💀 [{board_id}] Доска неактивна (акт: {activity}), пропускаем рассылку помощи на 1ч.")
                await asyncio.sleep(3600)
                continue
            pending_due = False
            b_data = board_data[board_id]
            streams_to_process = ['ru']
            if board_id == 'int':
                streams_to_process = ['en']
            elif ENABLE_MULTILANG:
                streams_to_process = ['ru', 'en', 'jp']
            for stream in streams_to_process:
                if board_id == 'int':
                    recipients = b_data['users']['active'] - b_data['users']['banned']
                else:
                    if ENABLE_MULTILANG:
                        stream_users = await get_stream_active_users(board_id, stream)
                        recipients = stream_users.intersection(b_data['users']['active']) - b_data['users']['banned']
                    else:
                        if stream != 'ru': continue
                        recipients = b_data['users']['active'] - b_data['users']['banned']
                if not recipients:
                    continue
                message_text = ""
                last_choice = int(b_state.get("last_choice", 0) or 0)
                choice = random.randint(1, 8)
                if choice == last_choice and _help_state_io_enabled():
                    alt = random.randint(1, 8)
                    if alt != last_choice:
                        choice = alt
                if stream == 'en':
                    if choice == 1: message_text = random.choice(main.HELP_TEXT_EN_COMMANDS)
                    elif choice == 2: message_text = main.generate_boards_list(BOARD_CONFIG, 'en')
                    elif choice == 3: message_text = random.choice(main.THREAD_PROMO_TEXT_EN)
                    elif choice == 4: message_text = random.choice(main.MODE_INFO_TEXT_EN)
                    elif choice == 5: message_text = random.choice(main.CHANNEL_PROMO_TEXT_EN)
                    elif choice == 6: message_text = random.choice(main.MECHANICS_INFO_TEXT_EN)
                    elif choice == 7: message_text = random.choice(main.HENTAI_INFO_TEXT_EN)
                    else: message_text = random.choice(main.CRIME_INFO_TEXT_EN)
                elif stream == 'jp':
                    if choice == 1: message_text = random.choice(main.HELP_TEXT_JP_COMMANDS)
                    elif choice == 2: message_text = main.generate_boards_list(BOARD_CONFIG, 'jp')
                    elif choice == 3: message_text = random.choice(main.THREAD_PROMO_TEXT_JP)
                    elif choice == 4: message_text = random.choice(main.MODE_INFO_TEXT_JP)
                    elif choice == 5: message_text = random.choice(main.CHANNEL_PROMO_TEXT_JP)
                    elif choice == 6: message_text = random.choice(main.MECHANICS_INFO_TEXT_JP)
                    elif choice == 7: message_text = random.choice(main.HENTAI_INFO_TEXT_JP)
                    else: message_text = random.choice(main.CRIME_INFO_TEXT_JP)
                else: # ru
                    if choice == 1: message_text = random.choice(main.HELP_TEXT_COMMANDS)
                    elif choice == 2: message_text = main.generate_boards_list(BOARD_CONFIG, 'ru')
                    elif choice == 3: message_text = random.choice(main.THREAD_PROMO_TEXT_RU)
                    elif choice == 4: message_text = random.choice(main.MODE_INFO_TEXT_RU)
                    elif choice == 5: message_text = random.choice(main.CHANNEL_PROMO_TEXT_RU)
                    elif choice == 6: message_text = random.choice(main.MECHANICS_INFO_TEXT_RU)
                    elif choice == 7: message_text = random.choice(main.HENTAI_INFO_TEXT_RU)
                    else: message_text = random.choice(main.CRIME_INFO_TEXT_RU)
                now_dt = datetime.now(UTC)
                from banner_manager import get_banner_delivery_payload_async, is_video_banner, resolve_banner_path
                import banner_manager
                cat_map = {
                    1: ["summary", "stats", "newspaper"],
                    2: ["newspaper", "digest", "retro"],
                    3: ["night", "gothic", "calm", "cyberpunk"],
                    4: ["schizo", "matrix", "cyberpunk"],
                    5: ["digest", "summary", "anime", "chill"],
                    6: ["shop", "market", "duel", "wallet"],
                    7: ["hentai", "spicy", "maid"],
                    8: ["crime", "gothic", "duel", "night"],
                }
                banner_cat = cat_map.get(choice, "start")
                g_bots = getattr(shared_state, 'GLOBAL_BOTS', {}) or {}
                target_bot = g_bots.get(board_id) or g_bots.get('b')
                b_bot_id = getattr(target_bot, 'id', None)
                fname, fid, img_bytes = await get_banner_delivery_payload_async(category=banner_cat, bot_id=b_bot_id)
                # Ensure fid isn't a foreign bot's cached file_id from _CACHE_BY_FILENAME
                if fid and b_bot_id and fname:
                    scoped_fid = (
                        banner_manager._BANNER_CACHE.get(f"{b_bot_id}:{fname}")
                        or banner_manager._BANNER_CACHE.get(f"{b_bot_id}_{fname}")
                    )
                    if scoped_fid:
                        fid = scoped_fid
                    else:
                        local_p = resolve_banner_path(fname) or (banner_manager.BANNERS_DIR / fname)
                        if local_p.exists():
                            try:
                                def _read_banner_bytes(p_obj) -> bytes:
                                    with open(p_obj, 'rb') as bf:
                                        return bf.read()
                                img_bytes = await asyncio.to_thread(_read_banner_bytes, local_p)
                                fid = None
                            except Exception:
                                pass

                # Интерактивные кнопки под каждый тематический блок рассылки
                if stream == 'en':
                    kb_by_choice = {
                        1: [[InlineKeyboardButton(text="📚 Help Hub", callback_data="help:main"), InlineKeyboardButton(text="⚡ Quick Menu", callback_data="menu_main")]],
                        2: (
                            [[InlineKeyboardButton(text="🌐 Boards Hub", callback_data="help:boards"), InlineKeyboardButton(text="🌐 tgach.top", url="https://tgach.top")]]
                            if SITE_ONLINE else
                            [
                                [InlineKeyboardButton(text="🌐 Boards Hub", callback_data="help:boards"), InlineKeyboardButton(text="🧵 Threads", callback_data="menu_threads")],
                                [InlineKeyboardButton(text="🎰 Bets", callback_data="bet:hub"), InlineKeyboardButton(text="⚖️ Court", callback_data="court:info")],
                            ]
                        ),
                        3: [[InlineKeyboardButton(text="⚡ Quick Menu", callback_data="menu_main"), InlineKeyboardButton(text="🖼 Banner Gallery", callback_data="menu_banners")]],
                        4: [[InlineKeyboardButton(text="🎭 Speech Modes", callback_data="help:modes"), InlineKeyboardButton(text="⚡ Quick Menu", callback_data="menu_main")]],
                        5: [[InlineKeyboardButton(text="📢 @tgach_bot", url="https://t.me/tgach_bot"), InlineKeyboardButton(text="🗄 Archive", url="https://t.me/tgchan_archive")]],
                        6: [[InlineKeyboardButton(text="💰 Economy", callback_data="help:economy"), InlineKeyboardButton(text="⚔️ PvP & Actions", callback_data="help:actions")]],
                        7: [
                            [InlineKeyboardButton(text="🔞 Hentai (/fap)", callback_data="menu_hent"), InlineKeyboardButton(text="🐱 Neko / Waifu", callback_data="menu_neko")],
                            [InlineKeyboardButton(text="🍭 Loli (/loli)", callback_data="menu_loli"), InlineKeyboardButton(text="📖 18+ Guide", callback_data="help:hentai")],
                        ],
                        8: [[InlineKeyboardButton(text="🕵️ Crime", callback_data="help:crime"), InlineKeyboardButton(text="🏴‍☠️ Darknet", callback_data="help:darknet"), InlineKeyboardButton(text="🦹 Heist", callback_data="help:heist")]],
                    }
                elif stream == 'jp':
                    kb_by_choice = {
                        1: [[InlineKeyboardButton(text="📚 ヘルプ一覧", callback_data="help:main"), InlineKeyboardButton(text="⚡ メニュー", callback_data="menu_main")]],
                        2: (
                            [[InlineKeyboardButton(text="🌐 板＆リンク", callback_data="help:boards"), InlineKeyboardButton(text="🌐 tgach.top", url="https://tgach.top")]]
                            if SITE_ONLINE else
                            [
                                [InlineKeyboardButton(text="🌐 板＆リンク", callback_data="help:boards"), InlineKeyboardButton(text="🧵 スレ一覧", callback_data="menu_threads")],
                                [InlineKeyboardButton(text="🎰 予想", callback_data="bet:hub"), InlineKeyboardButton(text="⚖️ 裁判", callback_data="court:info")],
                            ]
                        ),
                        3: [[InlineKeyboardButton(text="⚡ メニュー", callback_data="menu_main"), InlineKeyboardButton(text="🖼 バナーギャラリー", callback_data="menu_banners")]],
                        4: [[InlineKeyboardButton(text="🎭 会話モード", callback_data="help:modes"), InlineKeyboardButton(text="⚡ メニュー", callback_data="menu_main")]],
                        5: [[InlineKeyboardButton(text="📢 @tgach_bot", url="https://t.me/tgach_bot"), InlineKeyboardButton(text="🗄 アーカイブ", url="https://t.me/tgchan_archive")]],
                        6: [[InlineKeyboardButton(text="💰 経済・稼ぎ", callback_data="help:economy"), InlineKeyboardButton(text="⚔️ PvP・対戦", callback_data="help:actions")]],
                        7: [
                            [InlineKeyboardButton(text="🔞 ヘンタイ (/fap)", callback_data="menu_hent"), InlineKeyboardButton(text="🐱 ネコ / 嫁", callback_data="menu_neko")],
                            [InlineKeyboardButton(text="🍭 ロリ (/loli)", callback_data="menu_loli"), InlineKeyboardButton(text="📖 18+ガイド", callback_data="help:hentai")],
                        ],
                        8: [[InlineKeyboardButton(text="🕵️ 犯罪", callback_data="help:crime"), InlineKeyboardButton(text="🏴‍☠️ 闇ネット", callback_data="help:darknet"), InlineKeyboardButton(text="🦹 強盗", callback_data="help:heist")]],
                    }
                else:
                    kb_by_choice = {
                        1: [[InlineKeyboardButton(text="📚 Справка /help", callback_data="help:main"), InlineKeyboardButton(text="⚡ Быстрое меню", callback_data="menu_main")]],
                        2: (
                            [[InlineKeyboardButton(text="🌐 Доски & Каналы", callback_data="help:boards"), InlineKeyboardButton(text="🌐 tgach.top", url="https://tgach.top")]]
                            if SITE_ONLINE else
                            [
                                [InlineKeyboardButton(text="🌐 Доски & Каналы", callback_data="help:boards"), InlineKeyboardButton(text="🧵 Треды", callback_data="menu_threads")],
                                [InlineKeyboardButton(text="🎰 Пари", callback_data="bet:hub"), InlineKeyboardButton(text="⚖️ Суд", callback_data="court:info")],
                            ]
                        ),
                        3: [[InlineKeyboardButton(text="⚡ Быстрое меню", callback_data="menu_main"), InlineKeyboardButton(text="🖼 Галерея баннеров", callback_data="menu_banners")]],
                        4: [[InlineKeyboardButton(text="🎭 Шизо-Режимы", callback_data="help:modes"), InlineKeyboardButton(text="⚡ Быстрое меню", callback_data="menu_main")]],
                        5: [[InlineKeyboardButton(text="📢 @tgach_bot", url="https://t.me/tgach_bot"), InlineKeyboardButton(text="🗄 Архив", url="https://t.me/tgchan_archive")]],
                        6: [[InlineKeyboardButton(text="💰 Экономика", callback_data="help:economy"), InlineKeyboardButton(text="⚔️ PvP & Разборки", callback_data="help:actions")]],
                        7: [
                            [InlineKeyboardButton(text="🔞 Хентай (/fap)", callback_data="menu_hent"), InlineKeyboardButton(text="🐱 Нэко / Вайфу", callback_data="menu_neko")],
                            [InlineKeyboardButton(text="🍭 Лоли (/loli)", callback_data="menu_loli"), InlineKeyboardButton(text="📖 Гайд 18+", callback_data="help:hentai")],
                        ],
                        8: [[InlineKeyboardButton(text="🕵️ Криминал", callback_data="help:crime"), InlineKeyboardButton(text="🏴‍☠️ Даркнет", callback_data="help:darknet"), InlineKeyboardButton(text="🦹 Налёт", callback_data="help:heist")]],
                    }
                help_kb = InlineKeyboardMarkup(inline_keyboard=kb_by_choice.get(choice, kb_by_choice[1]))

                is_photo = bool(fid or img_bytes)
                media_type = ('video' if is_video_banner(fname) else 'photo') if is_photo else 'text'
                content = {
                    'type': media_type,
                    'file_id': fid,
                    'image_bytes': img_bytes,
                    'banner_filename': fname,
                    'caption': message_text if is_photo else None,
                    'text': None if is_photo else message_text,
                    'is_system_message': True,
                    'is_sage': True,
                    'archive_allowed': True
                }
                post_num = await create_post(
                    board_id=board_id, author_id=0, content=content,
                    timestamp=now_dt.timestamp(), is_from_site=False, stream=stream
                )
                if not post_num: continue
                header = await format_header(board_id, post_num, stream=stream, is_system=True)
                content['header'] = header
                await update_post_content(post_num, content)
                async with storage_lock:
                    messages_storage[post_num] = {
                        'author_id': 0, 'timestamp': now_dt,
                        'content': content, 'board_id': board_id
                    }
                    if MAX_MESSAGES_IN_MEMORY > 0:
                        _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)
                await enqueue_board_message(board_id, {
                    'recipients': recipients, 'content': content,
                    'post_num': post_num, 'board_id': board_id,
                    'keyboard': help_kb,
                })
                sent_ts = time.time()
                new_state = _load_help_broadcast_state()
                prev_b = new_state.get(board_id, {}) if isinstance(new_state.get(board_id), dict) else {}
                new_state[board_id] = {
                    "last_sent_ts": sent_ts,
                    "last_choice": int(choice),
                }
                _save_help_broadcast_state(new_state)
                runtime_logger.info(f"✅ [{board_id}] Помощь ({stream}, topic={choice}) #{post_num} отправлена в очередь.")
        except asyncio.CancelledError:
            runtime_logger.info(f"ℹ️ Воркер помощи для [{board_id}] остановлен.")
            break
        except Exception as e:
            runtime_logger.error(f"❌ [{board_id}] Ошибка в board_help_worker: {e}")
            await asyncio.sleep(120)


async def validate_message_format(msg_data: dict) -> bool:

    if not isinstance(msg_data, dict):
        return False
    required = ['recipients', 'content', 'post_num']
    if any(key not in msg_data for key in required):
        return False
    if not isinstance(msg_data['recipients'], (set, list)):
        return False
    if not isinstance(msg_data['content'], dict):
        return False
    if (msg_data['content'].get('type') == 'media_group' and
        not isinstance(msg_data['content'].get('media'), list)):
        return False
    return True


def _get_thread_entry_keyboard(board_id: str, show_history_button: bool = False, stream: str = 'ru') -> InlineKeyboardMarkup:
    """
    Создает и возвращает инлайн-клавиатуру для сообщения о входе в тред.
    """
    lang = stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
    if lang == 'en':
        button_good_thread_text = "👍 Good Thread"
        button_leave_text = "Leave Thread"
    elif lang == 'jp':
        button_good_thread_text = "👍 良スレ"
        button_leave_text = "スレッドを出る"
    else:
        button_good_thread_text = "👍 Годный тред"
        button_leave_text = "Выйти из треда"
    keyboard_layout = [
        [
            InlineKeyboardButton(text=button_good_thread_text, callback_data="thread_like_placeholder"),
            InlineKeyboardButton(text=button_leave_text, callback_data="leave_thread")
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard_layout)


# --- Media Group and Broadcaster Logic ---
# current_media_groups and media_group_timers come from shared_state (imported via *)
# DO NOT redefine them here — that would create local shadows disconnected from message_router.py


def _release_media_group_timer(media_group_key: str) -> None:
    """
    Снимает запись таймера альбома, ТОЛЬКО если она принадлежит текущей задаче.

    Каждое новое сообщение альбома отменяет предыдущий таймер и кладёт на его
    место новый. Отменённая задача не должна снести чужую запись, иначе
    недособранный альбом останется без таймера и не будет опубликован.
    Тот же приём, что и для pending_edit_tasks.
    """
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    if media_group_timers.get(media_group_key) is current:
        media_group_timers.pop(media_group_key, None)

async def complete_media_group_after_delay(media_group_key: str, bot_instance: Bot, delay: float = 1.5):
    """
    (ИСПРАВЛЕННАЯ ВЕРСИЯ)
    Обеспечивает сбор альбома и защиту от краша при очистке очереди.
    """
    try:
        await asyncio.sleep(delay)
        group = current_media_groups.get(media_group_key)
        if not group:
            runtime_logger.warning(f"⚠️ [MEDIAGRP] {media_group_key}: group уже удалена (race/duplicate timer), пропускаем.")
            return
        if media_group_key in sent_media_groups or group.get('status') == 'processing':
            runtime_logger.info(f"ℹ️ [MEDIAGRP] {media_group_key}: уже обработана (dedup), пропускаем.")
            return
        group['status'] = 'processing'
        raw_messages = group.get('raw_messages', [])
        if not raw_messages:
            runtime_logger.warning(f"⚠️ [MEDIAGRP] {media_group_key}: raw_messages пустой! board={group.get('board_id')} author={group.get('author_id')} — альбом потерян.")
            current_media_groups.pop(media_group_key, None)
            return
        raw_messages.sort(key=lambda m: m.message_id)
        existing_caption = group.get('caption') or ""
        found_caption = ""
        found_caption_raw = ""
        for msg in raw_messages:
            if msg.caption:
                cap_plain = msg.caption if isinstance(msg.caption, str) else str(msg.caption or "")
                raw_html = getattr(msg, 'html_text', None)
                raw_caption_html = raw_html if isinstance(raw_html, str) and raw_html else cap_plain
                found_caption_raw = cap_plain
                sanitize_fn = getattr(main, 'sanitize_html', None)
                if sanitize_fn:
                    found_caption = sanitize_fn(raw_caption_html)
                else:
                    found_caption = html.escape(raw_caption_html)
                break

        if existing_caption:
            # Preserve pre-processed caption from handle_media_group_init (with archive reply stripping / forward quote)
            group['caption'] = existing_caption
        elif found_caption:
            # Late-arriving caption from non-leader message: run forward quote & archive/inline reply resolution
            resolved_caption = found_caption
            try:
                from common.forward_utils import is_forward_message, is_forwarded_from_bot, contains_board_post_header, format_forwarded_quote
                from handlers.message_router import resolve_archive_or_inline_reply
                caption_msg = next((m for m in raw_messages if m.caption), None)
                is_fwd = bool(caption_msg and (is_forwarded_from_bot(caption_msg, bot_instance) or is_forward_message(caption_msg)))
                if not group.get('reply_to_post') and found_caption_raw:
                    res_pnum, cleaned_cap = await resolve_archive_or_inline_reply(found_caption_raw)
                    if res_pnum:
                        group['reply_to_post'] = res_pnum
                        sanitize_fn = getattr(main, 'sanitize_html', None)
                        resolved_caption = sanitize_fn(cleaned_cap) if sanitize_fn else html.escape(cleaned_cap)
                if resolved_caption and (is_fwd or contains_board_post_header(resolved_caption)):
                    resolved_caption = format_forwarded_quote(resolved_caption, is_forward=is_fwd)
            except Exception as cap_err:
                runtime_logger.warning(f"[MEDIAGRP] Late caption resolution failed for {media_group_key}: {cap_err}", exc_info=True)
            group['caption'] = resolved_caption
        else:
            group['caption'] = ""
        final_media_list = []
        # Личность альбома для определения баяна. file_unique_id Telegram отдаёт
        # прямо в апдейте, поэтому ничего не качаем и не хешируем — как и для
        # одиночных медиа. Одиночный путь (@dp.message(~F.media_group_id))
        # альбомы исключает, поэтому они оставались без проверки.
        album_unique_ids = []
        for msg in raw_messages:
            c_type = str(msg.content_type).split('.')[-1].lower() if getattr(msg, 'content_type', None) else ''
            media_obj = None
            p_val = getattr(msg, 'photo', None)
            v_val = getattr(msg, 'video', None)
            d_val = getattr(msg, 'document', None)
            a_val = getattr(msg, 'audio', None)
            if c_type == 'photo' or (not c_type and isinstance(p_val, (list, tuple)) and p_val):
                c_type = 'photo'
                media_obj = p_val[-1] if isinstance(p_val, (list, tuple)) and p_val else None
            elif c_type == 'video' or (not c_type and v_val and type(v_val).__name__ != 'MagicMock'):
                c_type = 'video'
                media_obj = v_val
            elif c_type == 'document' or (not c_type and d_val and type(d_val).__name__ != 'MagicMock'):
                c_type = 'document'
                media_obj = d_val
            elif c_type == 'audio' or (not c_type and a_val and type(a_val).__name__ != 'MagicMock'):
                c_type = 'audio'
                media_obj = a_val
            else:
                if isinstance(p_val, (list, tuple)) and p_val:
                    c_type = 'photo'
                    media_obj = p_val[-1]
                elif v_val and type(v_val).__name__ != 'MagicMock':
                    c_type = 'video'
                    media_obj = v_val
                elif d_val and type(d_val).__name__ != 'MagicMock':
                    c_type = 'document'
                    media_obj = d_val
                elif a_val and type(a_val).__name__ != 'MagicMock':
                    c_type = 'audio'
                    media_obj = a_val
                else:
                    c_type = c_type or 'photo'
            media_data = {'type': c_type, 'file_id': getattr(media_obj, 'file_id', None) if media_obj else None}
            if media_obj:
                f_uid = getattr(media_obj, 'file_unique_id', None)
                if isinstance(f_uid, str) and f_uid.strip():
                    media_data['file_unique_id'] = f_uid.strip()
                t_obj = getattr(media_obj, 'thumbnail', None) or getattr(media_obj, 'thumb', None)
                if t_obj:
                    t_fid = getattr(t_obj, 'file_id', None)
                    t_uid = getattr(t_obj, 'file_unique_id', None)
                    if isinstance(t_fid, str) and t_fid.strip() and t_fid.strip() != media_data.get('file_id'):
                        media_data['thumbnail_file_id'] = t_fid.strip()
                    if isinstance(t_uid, str) and t_uid.strip() and t_uid.strip() != media_data.get('file_unique_id'):
                        media_data['thumbnail_file_unique_id'] = t_uid.strip()
                file_name = getattr(media_obj, 'file_name', None)
                mime_type = getattr(media_obj, 'mime_type', None)
                if file_name:
                    media_data['filename'] = file_name
                if mime_type:
                    media_data['mime_type'] = mime_type
            if media_data['file_id']:
                final_media_list.append(media_data)
                uid = getattr(media_obj, 'file_unique_id', None)
                if uid:
                    album_unique_ids.append(uid)
        group['media'] = final_media_list
        # Считаем баян по альбому ЦЕЛИКОМ: ключ — отсортированный набор
        # file_unique_id. Так «БАЯН» означает «этот же набор картинок уже
        # постили», без ложных срабатываний на свежий альбом, куда попала одна
        # старая картинка. И это одна строка в БД на альбом, а не N.
        if album_unique_ids:
            import hashlib
            group['album_unique_ids'] = list(dict.fromkeys(album_unique_ids))
            group['album_unique_key'] = hashlib.sha256(
                "|".join(sorted(album_unique_ids)).encode('utf-8')
            ).hexdigest()
        await process_complete_media_group(media_group_key, group, bot_instance)
        current_media_groups.pop(media_group_key, None)
        # --- ИЗМЕНЕНИЕ: Удалена опасная строка sent_media_groups.remove ---
        # Объекты в sent_media_groups (deque с maxlen) удаляются сами при переполнении.
        # Попытка удалить их вручную вызывала ValueError, если ID уже вытеснен.
    except asyncio.CancelledError:
        # Таймер заменён более свежим сообщением альбома: current_media_groups
        # НЕ трогаем — группу продолжает собирать новая задача.
        pass
    except Exception as e:
        runtime_logger.error(f"❌ [MEDIAGRP] Ошибка в complete_media_group_after_delay для {media_group_key}: {e}", exc_info=True)
        try:
            _mg_uid = int((group or {}).get('author_id') or 0)
            _mg_bid = str((group or {}).get('board_id') or '')
            if _mg_uid > 0:
                from common.user_action_log import log_user_action_bg
                log_user_action_bg(_mg_uid, "post_fail", board_id=_mg_bid, status="failed", target_ref=f"mg:{media_group_key}", detail=f"media_group_error: {type(e).__name__}: {e}")
        except Exception:
            pass
        current_media_groups.pop(media_group_key, None)
    finally:
        _release_media_group_timer(media_group_key)

async def _roast_album_tracks_in_batches(bot, audio_msgs, board_id, stream, post_num):
    """
    Батчинг треков медиагруппы: объединяет до 5 треков за один мультимодальный вызов Gemini API.
    Если пришло больше 5 треков (например 10), разбивает на чанки по 5 файлов плюс остаток,
    каждый чанк отправляется отдельным сообщением с интервалом между пачками.
    """
    if not audio_msgs:
        return
    from ai_manager import handle_music_roast_batch, MUSIC_ROASTS_ENABLED
    if not MUSIC_ROASTS_ENABLED:
        return
    CHUNK_SIZE = 5
    chunks = [audio_msgs[i:i + CHUNK_SIZE] for i in range(0, len(audio_msgs), CHUNK_SIZE)]
    for idx, chunk in enumerate(chunks):
        try:
            await handle_music_roast_batch(bot, chunk, board_id=board_id, stream=stream, post_num=post_num)
        except Exception as e:
            logger.warning(f"⚠️ [Music Roast Batch] Ошибка роаста пачки треков из альбома: {e}")
        if idx < len(chunks) - 1:
            await asyncio.sleep(2.0)


async def _roast_album_tracks_sequentially(bot, audio_msgs, board_id, stream, post_num):
    from ai_manager import handle_music_roast, MUSIC_ROASTS_ENABLED
    if not MUSIC_ROASTS_ENABLED:
        return
    for msg in audio_msgs:
        try:
            await handle_music_roast(bot, msg, board_id, stream=stream, post_num=post_num)
        except Exception as e:
            logger.warning(f"⚠️ [Music Roast] Ошибка роаста трека из альбома: {e}")
        await asyncio.sleep(2.0) # пауза между треками


async def process_complete_media_group(media_group_key: str, group: dict, bot_instance: Bot):
    if not group or not group.get('media'):
        current_media_groups.pop(media_group_key, None)
        return
    if hasattr(main, 'sent_media_groups') and getattr(main, 'sent_media_groups') is not None:
        try:
            main.sent_media_groups.append(media_group_key)
        except Exception:
            pass
    sent_media_groups.append(media_group_key)  # shared_state deque — read by message_router for dedup
    user_id = group['author_id']
    board_id = group['board_id']
    stream = group.get('stream', 'ru')
    b_data = board_data.get(board_id, {})
    from common.database import is_shadow_muted as check_db_shadow_muted
    is_shadow_muted = (not is_admin(user_id, board_id) and
                       ((user_id in b_data.get('shadow_mutes', {}) and
                         b_data['shadow_mutes'][user_id] > datetime.now(UTC)) or
                        await check_db_shadow_muted(user_id, board_id)))
    user_settings = b_data.get('user_settings', {}).get(user_id, {})
    all_media = group.get('media',[])
    if not is_admin(user_id, board_id):
        if user_settings.get('shadow_media'):
            is_shadow_muted = True
        elif user_settings.get('shadow_gif') and any(
            isinstance(item, dict) and (
                item.get('type') == 'animation'
                or (
                    item.get('type') == 'document'
                    and (
                        str(item.get('mime_type') or '').lower().strip() == 'image/gif'
                        or str(item.get('filename') or '').lower().strip().endswith('.gif')
                    )
                )
            )
            for item in all_media
        ):
            is_shadow_muted = True
    CHUNK_SIZE = 10
    CAPTION_LENGTH_LIMIT = 900
    media_chunks = [all_media[i:i + CHUNK_SIZE] for i in range(0, len(all_media), CHUNK_SIZE)]
    is_large_group = len(media_chunks) > 1
    original_caption = group.get('caption')
    if not is_shadow_muted and original_caption and not is_admin(user_id, board_id):
        from common.spam_filter import is_spam_filtered, evaluate_message_for_autoshadowmute, get_user_total_posts
        if board_id != 'trash':
            try:
                mg_posts_count = await get_user_total_posts(user_id)
                should_mute, mute_reason, mute_exp = await evaluate_message_for_autoshadowmute(
                    user_id=user_id,
                    board_id=board_id,
                    content=original_caption,
                    msg_type="text",
                    raw_content_type="media_group",
                    now_ts=time.time(),
                    is_reply=bool(group.get('reply_to_post')),
                    posts_count=mg_posts_count,
                    media_group_id=media_group_key,
                    is_forward=bool(group.get('is_forward', False)),
                )
                if should_mute:
                    is_shadow_muted = True
                    runtime_logger.warning(f"🛡️ [MEDIAGRP] Autoshadowmute caption from {user_id}: {mute_reason}")
                    if mute_exp and mute_reason != "double_tap_drop":
                        try:
                            from extreme_defense_engine import send_auto_snitch_alert
                            exp_str = f"Истекает: {datetime.fromtimestamp(mute_exp, tz=UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}"
                            spawn_task(send_auto_snitch_alert(
                                bot=bot_instance,
                                user_id=user_id,
                                board_id=board_id,
                                post_num=None,
                                reason=f"Авто-шедоумут спам-фильтра (альбом): {mute_reason}",
                                details=original_caption[:250],
                                extra_info=exp_str,
                            ))
                        except Exception as alert_err:
                            runtime_logger.warning(f"[MEDIAGRP] send_auto_snitch_alert failed for user={user_id} board={board_id}: {alert_err}", exc_info=True)
            except Exception as mg_spam_err:
                runtime_logger.debug(f"[MEDIAGRP] evaluate_message_for_autoshadowmute error: {mg_spam_err}")
        if not is_shadow_muted and is_spam_filtered(original_caption, board_id, user_id):
            is_shadow_muted = True
            runtime_logger.warning(f"🛡️ [MEDIAGRP] Spam/Dox detected in media group caption from {user_id}. Shadow muting album.")
    is_long_caption = original_caption and len(original_caption) > CAPTION_LENGTH_LIMIT
    send_caption_separately = is_large_group or is_long_caption
    first_post_num = None

    # Баян по альбому. Шэдоу-мут не считаем: пост никто не увидит, счётчик врал бы.
    album_repost_count = 0
    album_key = group.get('album_unique_key')
    album_unique_ids = group.get('album_unique_ids') or []
    if album_key and not is_shadow_muted:
        from common.database import register_media_repost
        album_repost_count = await register_media_repost(board_id, album_key)

    if is_large_group:
        runtime_logger.info(
            "📦 [MEDIAGRP] Splitting album %s (%d items) into %d ordered chunks (board=%s, user=%s)",
            media_group_key, len(all_media), len(media_chunks), board_id, user_id,
        )

    for i, chunk in enumerate(media_chunks):
        if not chunk: continue
        reply_to_post = group.get('reply_to_post')
        caption_for_chunk = original_caption if not send_caption_separately else None
        content = {
            'type': 'media_group',
            'media': chunk,
            'caption': caption_for_chunk
        }
        # Метка только на первый чанк: большой альбом режется на посты по 10,
        # дублировать «БАЯН» на каждом смысла нет.
        if i == 0 and album_repost_count > 1:
            content['repost_count'] = album_repost_count

        # --- НАЧАЛО ИЗМЕНЕНИЙ (Добавлена Быстрая цитата для альбомов) ---
        from handlers.message_router import process_shadow_reject, build_quick_quote_info
        quote_info = await build_quick_quote_info(reply_to_post)
        if quote_info:
            content['quote_info'] = quote_info
        # --- КОНЕЦ ИЗМЕНЕНИЙ ---

        if is_shadow_muted:
            await process_shadow_reject(shared_state.ShadowRejectContext(
                bot=bot_instance,
                board_id=board_id,
                user_id=user_id,
                content=content,
                reply_to_post=reply_to_post,
                stream=stream
            ))
            if is_large_group and i < len(media_chunks) - 1:
                await asyncio.sleep(1.5)
            continue
        post_num = await process_new_post(shared_state.NewPostParams(
            bot_instance=bot_instance,
            board_id=board_id,
            user_id=user_id,
            content=content,
            reply_to_post=reply_to_post,
            is_shadow_muted=False,
            stream=stream,
            reply_to_message_id=group.get('reply_to_message_id')
        ))
        if i == 0:
            first_post_num = post_num
            if first_post_num and not is_shadow_muted:
                if album_key:
                    from common.database import register_media_repost
                    await register_media_repost(board_id, album_key, post_num=first_post_num, increment=False)
                if album_unique_ids:
                    from common.database import register_media_reposts_batch
                    await register_media_reposts_batch(board_id, album_unique_ids, post_num=first_post_num)
        if is_large_group and i < len(media_chunks) - 1:
            runtime_logger.debug(
                "📦 [MEDIAGRP] Sent chunk %d/%d (post_num=%s) for album %s",
                i + 1, len(media_chunks), post_num, media_group_key,
            )
            await asyncio.sleep(1.5)

    if send_caption_separately and original_caption:
        text_content = {'type': 'text', 'text': original_caption}
        if is_shadow_muted:
            await process_shadow_reject(shared_state.ShadowRejectContext(
                bot=bot_instance,
                board_id=board_id,
                user_id=user_id,
                content=text_content,
                reply_to_post=None,
                stream=stream
            ))
        elif first_post_num:
            await process_new_post(shared_state.NewPostParams(
                bot_instance=bot_instance,
                board_id=board_id,
                user_id=user_id,
                content=text_content,
                reply_to_post=first_post_num,
                is_shadow_muted=False, stream=stream
            ))

    if first_post_num:
        raw_msgs = group.get('raw_messages') or []
        from ai_manager import is_music_document, MUSIC_ROASTS_ENABLED
        audio_msgs = [
            m for m in raw_msgs
            if getattr(m, 'audio', None) or (getattr(m, 'document', None) and is_music_document(m.document))
        ]
        is_user_bot = (user_id <= 0) or any(getattr(getattr(m, 'from_user', None), 'is_bot', False) is True for m in raw_msgs)
        if audio_msgs and not is_user_bot and board_id != 'trash' and MUSIC_ROASTS_ENABLED:
            spawn_task(_roast_album_tracks_in_batches(bot_instance, audio_msgs, board_id, stream, first_post_num))

        first_photo_id = None
        for m in all_media:
            if m.get('type') == 'photo' and m.get('file_id'):
                first_photo_id = m['file_id']
                break
        from common.cyberchad_coordinator import (
            can_fire_spontaneous,
            is_ai_authored_post,
            is_target_worthy_for_spontaneous,
        )

        reply_to_post_num = group.get('reply_to_post')
        is_reply_to_bot = False
        if reply_to_post_num:
            parent_data = None
            async with storage_lock:
                parent_data = messages_storage.get(reply_to_post_num)
            if not parent_data:
                try:
                    from common.database import get_post_by_num
                    parent_data = await get_post_by_num(reply_to_post_num)
                except Exception as _parent_err:
                    runtime_logger.debug(
                        "Failed to resolve album parent post %s for AI-author check: %s",
                        reply_to_post_num, _parent_err,
                    )
            is_reply_to_bot = is_ai_authored_post(parent_data)

        is_pure_audio_album = bool(audio_msgs and len(audio_msgs) == len(raw_msgs))
        is_music_album_roast = bool(audio_msgs and not is_user_bot and board_id != 'trash' and MUSIC_ROASTS_ENABLED)
        direct_album_text = (original_caption or "").strip()
        has_direct_album_call = False
        if not is_user_bot and board_id != 'trash' and not is_music_album_roast and (not is_pure_audio_album or direct_album_text or is_reply_to_bot):
            from handlers.message_router import _is_direct_cyberchad_trigger, trigger_cyberchad_with_rate_limit
            has_direct_album_call = await _is_direct_cyberchad_trigger(direct_album_text or None, reply_to_post_num)
            if has_direct_album_call:
                trigger_text = direct_album_text or "[альбом изображений]"
                spawn_task(trigger_cyberchad_with_rate_limit(
                    bot_instance,
                    board_id,
                    user_id,
                    trigger_text,
                    post_num=first_post_num,
                    reply_to_post=reply_to_post_num,
                    stream=stream,
                    has_media=bool(all_media),
                ))

        should_reply = False
        if not has_direct_album_call and is_reply_to_bot:
            now_t = time.time()
            dialogue_dict = getattr(main, '_last_persona_dialogue_user_ts', None)
            if dialogue_dict is not None:
                last_user_t = dialogue_dict.get(user_id, 0)
                if (now_t - last_user_t >= 45.0) and (random.random() < 0.35):
                    should_reply = True
                    dialogue_dict[user_id] = now_t
        elif not has_direct_album_call and not is_user_bot and (not is_pure_audio_album or original_caption):
            album_worthy, _ = is_target_worthy_for_spontaneous(original_caption, has_media_desc=False)
            if album_worthy and can_fire_spontaneous(board_id, user_id)[0]:
                if user_id in b_data.get('persona_favorites', {}):
                    now_t_fav = time.time()
                    board_ts_dict = getattr(main, '_last_persona_board_ts', None)
                    # Фавориты Чеда (альбом): 3%
                    if board_ts_dict is not None and (now_t_fav - board_ts_dict.get(board_id, 0) >= 90.0) and random.random() < 0.03:
                        should_reply = True
                else:
                    # Глобальный пассивный тригер (альбом): 1.8%
                    now_t_glob = time.time()
                    board_ts_dict = getattr(main, '_last_persona_board_ts', None)
                    if board_ts_dict is not None and (now_t_glob - board_ts_dict.get(board_id, 0) >= 120.0) and random.random() < 0.018:
                        should_reply = True

        if should_reply and not (is_pure_audio_album and not original_caption):
            if hasattr(main, '_last_persona_board_ts'):
                main._last_persona_board_ts[board_id] = time.time()  # заблокировать до spawn чтобы не было race condition
            text_chunk = original_caption or "[альбом изображений]"
            if hasattr(main, 'schedule_persona_reply'):
                spawn_task(main.schedule_persona_reply(bot_instance, board_id, first_post_num, text_chunk, stream, is_admin_trigger=False, photo_file_id=first_photo_id, is_dialogue=is_reply_to_bot))
        # --- THE ANCHOR (Мудрый Чед) ---
        from anchor_bot import anchor_tick, trigger_anchor_post
        if board_id != 'trash' and anchor_tick(board_id):
            spawn_task(trigger_anchor_post(bot_instance, board_id, stream))

async def thread_notifier():
    """
    Фоновая задача для уведомления пользователей в общем чате об активности в тредах.
    """
    global last_checked_post_counter_for_notify
    await asyncio.sleep(45)
    state = shared_state.state
    last_checked_post_counter_for_notify = state.get('post_counter', 0)
    while True:
        await asyncio.sleep(300) # Проверка каждые 5 минут
        now_dt = datetime.now(UTC) # Определяем время один раз
        current_post_counter = state.get('post_counter', 0)
        if current_post_counter > last_checked_post_counter_for_notify:
            new_thread_posts_count = defaultdict(lambda: defaultdict(int))
            async with storage_lock: # Безопасно читаем данные
                posts_slice = {k: v for k, v in messages_storage.items() if k > last_checked_post_counter_for_notify}
            for p_num, post_data in posts_slice.items():
                b_id = post_data.get('board_id')
                if b_id in THREAD_BOARDS:
                    t_id = post_data.get('thread_id')
                    if t_id: new_thread_posts_count[b_id][t_id] += 1
            last_checked_post_counter_for_notify = current_post_counter
            for board_id, threads in new_thread_posts_count.items():
                b_data = board_data[board_id]
                threads_data = get_threads_data(board_id)
                users_on_main = {
                    uid for uid, u_state in b_data.get('user_state', {}).items()
                    if u_state.get('location', 'main') == 'main'
                }
                for thread_id, count in threads.items():
                    if count >= main.THREAD_NOTIFY_THRESHOLD:
                        thread_info = threads_data.get(thread_id)
                        if not thread_info or thread_info.get('is_archived'): continue
                        thread_stream = thread_info.get('stream', 'ru')
                        if ENABLE_MULTILANG and board_id != 'int':
                            stream_users = await get_stream_active_users(board_id, thread_stream)
                            recipients = users_on_main.intersection(stream_users)
                        else:
                            recipients = users_on_main
                        if not recipients: continue
                        lang = thread_stream if ENABLE_MULTILANG else ('en' if board_id == 'int' else 'ru')
                        title = escape_html(str(thread_info.get('title', '...')))
                        phrases = thread_messages.get(lang, {}).get('thread_activity_notification', ["High activity."])
                        notification_text = random.choice(phrases).format(title=title, count=count)
                        bot_username = BOARD_CONFIG[board_id]['username'].lstrip('@')
                        deeplink_url = f"https://t.me/{bot_username}?start=thread_{thread_id}"
                        button_text = "Зайти в тред" if lang == 'ru' else "Enter Thread"
                        keyboard = InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text=button_text, url=deeplink_url)]
                        ])
                        content = {'type': 'text', 'text': notification_text, 'is_system_message': True, 'is_sage': True}
                        pnum = await create_post(
                            board_id=board_id, author_id=0, content=content,
                            timestamp=now_dt.timestamp(), is_from_site=False, stream='ru'
                        )
                        if not pnum:
                            runtime_logger.warning(f"⛔ [{board_id}] Не удалось создать пост в БД для уведомления об активности треда {thread_id}.")
                            continue
                        header = await format_header(board_id, pnum, is_system=True)
                        content['header'] = header
                        await update_post_content(pnum, content)
                        async with storage_lock:
                            messages_storage[pnum] = {'author_id': 0, 'timestamp': now_dt, 'content': content, 'board_id': board_id}
                            if MAX_MESSAGES_IN_MEMORY > 0:
                                _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)
                        await enqueue_board_message(board_id, {
                            'recipients': recipients, 'content': content, 'post_num': pnum, 'board_id': board_id, 'keyboard': keyboard
                        })
        for board_id in THREAD_BOARDS:
            b_data = board_data[board_id]
            lang = 'en' if board_id == 'int' else 'ru'
            threads_data = get_threads_data(board_id)
            recipients_in_main = {
                uid for uid, u_state in b_data.get('user_state', {}).items()
                if u_state.get('location', 'main') == 'main'
            }
            if not recipients_in_main: continue
            for thread_id, thread_info in threads_data.items():
                if thread_info.get('is_archived') or thread_info.get('bump_limit_notified'):
                    continue
                current_posts = len(thread_info.get('posts', []))
                remaining = main.MAX_POSTS_PER_THREAD - current_posts
                if 0 < remaining <= main.THREAD_BUMP_LIMIT_WARNING_THRESHOLD:
                    thread_info['bump_limit_notified'] = True
                    title = escape_html(str(thread_info.get('title', '...')))
                    notification_text = random.choice(thread_messages[lang]['thread_reaching_bump_limit']).format(title=title, remaining=remaining)
                    bot_username = BOARD_CONFIG[board_id]['username'].lstrip('@')
                    deeplink_url = f"https://t.me/{bot_username}?start=thread_{thread_id}"
                    button_text = "Зайти в тред" if lang == 'ru' else "Enter Thread"
                    keyboard = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text=button_text, url=deeplink_url)]
                    ])
                    content = {'type': 'text', 'text': notification_text, 'is_system_message': True, 'is_sage': True}
                    pnum = await create_post(
                        board_id=board_id, author_id=0, content=content,
                        timestamp=now_dt.timestamp(), is_from_site=False
                    )
                    if not pnum:
                        runtime_logger.warning(f"⛔ [{board_id}] Не удалось создать пост в БД для уведомления о бамп-лимите треда {thread_id}.")
                        continue
                    header = await format_header(board_id, pnum, is_system=True)
                    content['header'] = header
                    await update_post_content(pnum, content)
                    async with storage_lock:
                        messages_storage[pnum] = {'author_id': 0, 'timestamp': now_dt, 'content': content, 'board_id': board_id}
                        if MAX_MESSAGES_IN_MEMORY > 0:
                            _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)
                    await enqueue_board_message(board_id, {
                        'recipients': recipients_in_main, 'content': content, 'post_num': pnum, 'board_id': board_id, 'keyboard': keyboard
                    })

async def site_posts_broadcaster():
    """
    Фоновая задача, которая извлекает посты, созданные на сайте, из очереди в БД
    и транслирует их в Telegram. Реализована логика уведомлений о новых тредах.
    """
    await asyncio.sleep(15)  # Начальная задержка при запуске бота
    while True:
        try:
            if shared_state.is_shutting_down:
                break
            if shared_state.drain_shutdown_requested:
                await asyncio.sleep(2)
                continue
            import common.database
            new_posts = await common.database.get_and_clear_broadcast_queue()
            if new_posts:
                new_posts.sort(key=lambda p: p.get('timestamp', 0))
                for post in new_posts:
                    try:
                        post_num = post.get('post_num')
                        if not post_num:
                            continue
                        if post.get('_broadcast_decode_failed'):
                            await common.database.mark_broadcast_posts_sent([post_num])
                            continue
                        if post_num in messages_storage or post_num in locally_created_posts:
                            await common.database.mark_broadcast_posts_sent([post_num])
                            continue
                        board_id = post.get('board_id')
                        author_id = post.get('author_id')
                        post_stream = post.get('stream', 'ru')
                        post_mode = post.get('post_mode')
                        thread_id = post.get('thread_id')
                        is_new_thread = (
                            post_mode == 'new_thread'
                            or bool(post.get('is_op_post'))
                            or (thread_id is not None and str(thread_id) == str(post_num))
                        )
                        if not board_id or board_id not in BOARD_CONFIG:
                            await mark_broadcast_posts_sent([post_num])
                            continue
                        b_data = board_data[board_id]
                        content = post.get('content', {})
                        # Check shadow flag and DB shadow mute outside storage_lock to avoid holding lock across await.
                        post_is_shadow = bool(post.get('is_shadow'))
                        db_is_shadow_muted = False
                        if not post_is_shadow and author_id:
                            try:
                                if isinstance(author_id, int) or (
                                    isinstance(author_id, str) and author_id.lstrip('-').isdigit()
                                ):
                                    db_is_shadow_muted = bool(
                                        await common.database.is_shadow_muted(int(author_id), board_id)
                                    )
                            except Exception:
                                db_is_shadow_muted = False

                        skip_broadcast = False
                        # Под локом только решение и обновление счётчика постов.
                        # format_header ниже — обращение к БД, и раньше оно
                        # выполнялось УДЕРЖИВАЯ storage_lock: фоновый цикл трансляции
                        # постов с сайта подвешивал доставку и реакции на всех
                        # досках на время запроса к базе, на каждый пост из очереди.
                        async with storage_lock:
                            now_dt = datetime.now(UTC)
                            now_ts = now_dt.timestamp()
                            is_banned = author_id in b_data.get('users', {}).get('banned', set())
                            m_until = b_data.get('mutes', {}).get(author_id)
                            is_muted = bool(
                                m_until and (
                                    (isinstance(m_until, datetime) and m_until > now_dt)
                                    or (isinstance(m_until, (int, float)) and m_until > now_ts)
                                )
                            )
                            sm_until = b_data.get('shadow_mutes', {}).get(author_id)
                            is_shadow_muted = bool(
                                post_is_shadow
                                or db_is_shadow_muted
                                or (
                                    sm_until and (
                                        (isinstance(sm_until, datetime) and sm_until > now_dt)
                                        or (isinstance(sm_until, (int, float)) and sm_until > now_ts)
                                    )
                                )
                            )
                            if is_banned or is_muted or is_shadow_muted:
                                skip_broadcast = True
                            else:
                                state['post_counter'] = max(state.get('post_counter', 0), post_num)
                        if not skip_broadcast:
                                header = await format_header(board_id, post_num, stream=post_stream)
                                source_content = content
                                real_content = _attach_site_media_for_delivery(dict(source_content))
                                real_content['header'] = header
                                real_content['post_num'] = post_num
                                if post.get('reply_to_post_num'):
                                    real_content['reply_to_post'] = post['reply_to_post_num']

                                if is_new_thread:
                                    raw_text = source_content.get('text', '') or source_content.get('caption', '')
                                    clean_text_no_tags = re.sub(r'<[^>]+>', '', raw_text)
                                    decoded_text = html.unescape(clean_text_no_tags)
                                    title_preview = (decoded_text[:120] + '...') if len(decoded_text) > 120 else decoded_text
                                    if not title_preview.strip():
                                        title_preview = "Новый тред (медиа-контент)"
                                    base_url = getattr(main, 'SITE_PUBLIC_BASE_URL', None) or SITE_PUBLIC_BASE_URL
                                    site_url = f"{base_url}/{board_id}/res/{post_num}.html"
                                    if post_stream == 'en':
                                        link_line = f"🔗 <a href='{site_url}'>Open on Website</a>" if SITE_ONLINE else "👇 Open in bot below"
                                        notify_text = (
                                            f"🌱 <b>New thread on website!</b>\n\n"
                                            f"📝 {html.escape(title_preview)}\n\n"
                                            f"{link_line}"
                                        )
                                    elif post_stream == 'jp':
                                        link_line = f"🔗 <a href='{site_url}'>サイトで開く</a>" if SITE_ONLINE else "👇 下のボタンからボットで開く"
                                        notify_text = (
                                            f"🌱 <b>サイトで新しいスレが作成されました！</b>\n\n"
                                            f"📝 {html.escape(title_preview)}\n\n"
                                            f"{link_line}"
                                        )
                                    else:
                                        link_line = f"🔗 <a href='{site_url}'>Читать на сайте</a>" if SITE_ONLINE else "👇 Открыть тред кнопкой ниже"
                                        notify_text = (
                                            f"🌱 <b>На сайте создан новый тред!</b>\n\n"
                                            f"📝 {html.escape(title_preview)}\n\n"
                                            f"{link_line}"
                                        )
                                    broadcast_content = {
                                        'type': 'text',
                                        'text': notify_text,
                                        'is_system_message': True,
                                        'header': header,
                                        'post_num': post_num,
                                    }
                                    broadcast_content = _attach_site_media_for_delivery(broadcast_content, source_content)
                                    if post.get('reply_to_post_num'):
                                        broadcast_content['reply_to_post'] = post['reply_to_post_num']
                                    bot_username = BOARD_CONFIG.get(board_id, {}).get('username', '').lstrip('@')
                                    if SITE_ONLINE:
                                        new_thread_buttons = [InlineKeyboardButton(text="🌐 Читать на tgach.top", url=site_url)]
                                        if bot_username and board_id in THREAD_BOARDS:
                                            new_thread_buttons.append(InlineKeyboardButton(text="🚀 Войти в тред", url=f"https://t.me/{bot_username}?start=thread_{post_num}"))
                                        broadcast_keyboard = InlineKeyboardMarkup(inline_keyboard=[new_thread_buttons])
                                    else:
                                        row_top = [InlineKeyboardButton(text="🧵 Треды", callback_data="menu_threads")]
                                        if bot_username and board_id in THREAD_BOARDS:
                                            row_top.append(InlineKeyboardButton(text="🚀 Войти в тред", url=f"https://t.me/{bot_username}?start=thread_{post_num}"))
                                        row_bottom = [
                                            InlineKeyboardButton(text="🎰 Пари", callback_data="bet:hub"),
                                            InlineKeyboardButton(text="⚖️ Суд", callback_data="court:info"),
                                        ]
                                        broadcast_keyboard = InlineKeyboardMarkup(inline_keyboard=[row_top, row_bottom])
                                else:
                                    broadcast_content = real_content
                                    broadcast_keyboard = None

                                # Запись в messages_storage — единственное, что здесь
                                # действительно требует storage_lock. Короткий блок,
                                # без обращений к БД и сети. В хранилище кладется реальный пост,
                                # а не временное сервисное уведомление о создании треда.
                                async with storage_lock:
                                    messages_storage[post_num] = {
                                        'author_id': author_id,
                                        'timestamp': safe_fromtimestamp(post['timestamp'], tz=UTC),
                                        'content': real_content,
                                        'board_id': board_id,
                                        'thread_id': post.get('thread_id'),
                                    }
                                    if MAX_MESSAGES_IN_MEMORY > 0:
                                        _trim_messages_storage_unlocked(MAX_MESSAGES_IN_MEMORY)

                                # Fire reply notifications for site posts mentioning TG users or quoting posts
                                raw_site_text = source_content.get('text', '') or source_content.get('caption', '') or ''
                                reply_to_site = post.get('reply_to_post_num')
                                if not is_shadow_muted and (raw_site_text or reply_to_site):
                                    from common.database import process_mentions_and_notify
                                    from common.task_manager import spawn_task
                                    spawn_task(process_mentions_and_notify(
                                        source_post_num=post_num,
                                        board_id=board_id,
                                        text=raw_site_text,
                                        author_id=author_id,
                                        reply_to_ui=reply_to_site,
                                        is_from_site=True
                                    ))
                        if skip_broadcast:
                            await mark_broadcast_posts_sent([post_num])
                            continue
                        base_recipients = b_data['users']['active'] - b_data['users']['banned']
                        if ENABLE_MULTILANG and board_id != 'int':
                            stream_users = await get_stream_active_users(board_id, post_stream)
                            base_recipients = base_recipients.intersection(stream_users)

                        g_bots = getattr(main, 'GLOBAL_BOTS', None) or getattr(shared_state, 'GLOBAL_BOTS', {})
                        has_worker = bool(g_bots.get(board_id) or board_id in board_data)

                        if is_new_thread or not thread_id:
                            recipients = base_recipients
                            if recipients and has_worker:
                                enqueued = await enqueue_board_message(board_id, {
                                    'recipients': recipients,
                                    'content': broadcast_content,
                                    'post_num': post_num,
                                    'board_id': board_id,
                                    'thread_id': None,
                                    'keyboard': broadcast_keyboard
                                })
                                if enqueued:
                                    await mark_broadcast_posts_sent([post_num])
                                else:
                                    runtime_logger.warning(
                                        f"[site_posts_broadcaster] enqueue FAILED for #{post_num} board={board_id} "
                                        f"(no active worker queue) — marking sent, post is in messages_storage"
                                    )
                                    await mark_broadcast_posts_sent([post_num])
                            else:
                                await mark_broadcast_posts_sent([post_num])
                        else:
                            # Thread reply post from website
                            thread_info = get_thread_info(board_id, str(thread_id))
                            subs = thread_info.get('subscribers', set()) if thread_info else set()
                            thread_recipients = subs.intersection(base_recipients)
                            board_recipients = base_recipients - subs

                            # 1. Deliver to thread subscribers inside thread
                            if thread_recipients and has_worker:
                                await enqueue_board_message(board_id, {
                                    'recipients': thread_recipients,
                                    'content': broadcast_content,
                                    'post_num': post_num,
                                    'board_id': board_id,
                                    'thread_id': thread_id
                                })

                            # 2. Broadcast to active board users without fanfare, with thread hyperlink and web button
                            if board_recipients and has_worker:
                                base_url = getattr(main, 'SITE_PUBLIC_BASE_URL', None) or SITE_PUBLIC_BASE_URL
                                site_url = f"{base_url}/{board_id}/res/{thread_id}.html#{post_num}"
                                t_title = thread_info.get('title') if thread_info else None
                                safe_title = html.escape(t_title or f"Тред #{thread_id}")

                                board_content = dict(broadcast_content)
                                thread_link_line = f"\n\n🧵 <a href=\"{site_url}\">[Тред: {safe_title}]</a>"
                                if board_content.get('text'):
                                    board_content['text'] = board_content['text'] + thread_link_line
                                elif board_content.get('caption') is not None:
                                    board_content['caption'] = (board_content.get('caption') or '') + thread_link_line
                                else:
                                    board_content['caption'] = f"🧵 <a href=\"{site_url}\">[Тред: {safe_title}]</a>"

                                board_btn_text = "Open on Website 🌐" if post_stream == 'en' else ("サイトで開く 🌐" if post_stream == 'jp' else "🌐 Открыть тред на сайте")
                                board_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                                    [InlineKeyboardButton(text=board_btn_text, url=site_url)]
                                ])

                                await enqueue_board_message(board_id, {
                                    'recipients': board_recipients,
                                    'content': board_content,
                                    'post_num': post_num,
                                    'board_id': board_id,
                                    'thread_id': None,
                                    'keyboard': board_keyboard
                                })

                            await mark_broadcast_posts_sent([post_num])

                        if (real_content.get('archive_allowed') or not real_content.get('archive_skip')) and not is_shadow_muted:
                            bot_to_use = g_bots.get(board_id) or g_bots.get('b')
                            if bot_to_use:
                                spawn_task(_forward_post_to_realtime_archive(
                                    bot_instance=bot_to_use,
                                    board_id=board_id,
                                    post_num=post_num,
                                    content=real_content,
                                    is_shadow_muted=is_shadow_muted
                                ))
                    except Exception as item_err:
                        runtime_logger.error(f"[site_posts_broadcaster] Error processing broadcast item {post}: {item_err}", exc_info=True)
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            break
        except Exception as e:
            runtime_logger.error(f"⛔ ОШИБКА в site_posts_broadcaster: {e}", exc_info=True)
            await asyncio.sleep(10)


def _site_media_item(file_info: dict) -> dict | None:
    send_type = _site_file_send_type(file_info) if callable(globals().get('_site_file_send_type')) else (getattr(main, '_site_file_send_type', lambda f: None)(file_info))
    source = _site_file_source(file_info) if callable(globals().get('_site_file_source')) else (getattr(main, '_site_file_source', lambda f: None)(file_info))
    if not send_type or not source:
        return None
    return {
        "type": send_type,
        "media": source,
        "file_id": source,
        "mime_type": file_info.get("mime_type"),
        "filename": file_info.get("filename"),
    }


def _attach_site_media_for_delivery(content: dict, source_content: dict | None = None) -> dict:
    files = (source_content or content).get("files")
    if not isinstance(files, list) or not files:
        return content

    media_items = [
        item for item in (_site_media_item(file_info) for file_info in files if isinstance(file_info, dict))
        if item
    ]
    if not media_items:
        return content

    delivery_content = content.copy()
    delivery_content["caption"] = delivery_content.get("caption") or delivery_content.get("text") or ""
    delivery_content["files"] = files

    album_supported = {"photo", "video", "document", "audio"}
    album_items = [item for item in media_items if item["type"] in album_supported]
    if len(album_items) > 1:
        delivery_content["type"] = "media_group"
        delivery_content["media"] = album_items[:10]
        delivery_content.pop("file_id", None)
        delivery_content.pop("image_url", None)
        return delivery_content

    first_item = media_items[0]
    delivery_content["type"] = first_item["type"]
    delivery_content["file_id"] = first_item["file_id"]
    first_file = files[0] if isinstance(files[0], dict) else {}
    public_url = _site_public_url(first_file.get("original_url") or first_file.get("thumbnail_url"))
    if public_url:
        delivery_content["image_url"] = public_url
    return delivery_content

