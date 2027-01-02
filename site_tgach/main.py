import urllib.parse
from urllib.parse import urljoin, urlparse
from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError, TelegramBadRequest
from common.database import update_thread_last_updated, create_board, approve_board, delete_board
import sys
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

"""
main.py
This module serves as the main entry point for the FastAPI application, handling various functionalities 
related to a web service that interacts with users and processes requests. 
Key Features:
- Implements a FastAPI application with various endpoints for user interactions.
- Integrates with external services for image processing, translation, and database management.
- Provides middleware for security, logging, and request handling.
- Implements rate limiting and IP address filtering to prevent abuse.
- Supports background tasks for processing and updating data asynchronously.
- Utilizes caching mechanisms to optimize performance.
- Handles file uploads and interactions with external APIs.
Modules and Functions:
- get_real_ip: Extracts the real IP address from the request headers.
- get_country_by_ip: Determines the country associated with a given IP address.
- is_ip_restricted: Checks if an IP address is from a banned subnet or a Tor exit node.
- is_bot_by_headers: Detects if a request is made by a bot based on headers.
- update_tor_nodes_task: Background task to update the list of Tor exit nodes.
- Various database interaction functions for managing posts, threads, and user data.
- Logging setup for tracking application events and user interactions.
Constants:
- PROXY_URL: URL for the proxy server.
- SECRET_KEY: Secret key for hashing and security purposes.
- BANNED_SUBNETS: List of IP subnets that are restricted from accessing the service.
- TOR_EXIT_NODES: Set of known Tor exit nodes to block.
Classes:
- NewPost: Pydantic model for validating new post data.
- BytesUploadFile: Wrapper class for handling byte data as file uploads.
This module is designed to be extensible and maintainable, allowing for future enhancements and integrations.
    """
import os
import asyncio
from common.task_manager import spawn_task
import json
import time
import re
import faulthandler

import hashlib
import io
import mimetypes
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
import random
import secrets

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.locales import TRANSLATIONS
from common.async_file_io import (
    copy_fileobj_to_temp_async,
    read_file_bytes_async,
    remove_files_best_effort_async,
)
from common.async_process import AsyncProcessError, run_process_checked
from common.audio_effects import get_audio_filter
from common.secret_redaction import (
    add_secret_redaction_filter,
    install_logging_redaction,
)
from site_tgach.mirror_worker import close_internal_file_bots, process_mirror_queue
_VIDEO_THUMB_SEMAPHORE = asyncio.Semaphore(2)
from site_tgach.tagging_worker import tagging_loop
import logging
from collections import OrderedDict, defaultdict
from fastapi.responses import StreamingResponse
import orjson
import uuid
import html
import ipaddress
import socket
import ssl

_NO_VERIFY_SSL = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_NO_VERIFY_SSL.check_hostname = False
_NO_VERIFY_SSL.verify_mode = ssl.CERT_NONE
from fastapi import BackgroundTasks
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi import Form
import httpx
from httpx import AsyncHTTPTransport
from site_tgach.security import (
    get_pow_challenge_data,
    verify_pow,
    check_ddos,
    DEFAULT_POW_DIFFICULTY,
    verify_telegram_webapp_data,
    is_safe_url,
    ALLOWED_IMPORT_DOMAINS,
    WHITELISTED_WELL_KNOWN,
    is_whitelisted_well_known,
    is_legitimate_crawler,
    should_trap_bot,
)
from warhammer_mode import warhammer_transform
from site_tgach.image_processing import (
    is_permanent_channel_error,
    shutdown_image_executors,
)
from site_tgach.catbox import is_catbox_available
from site_tgach.mtproto_client import _cleanup_idle_clients, close_all_mtproto_clients

try:
    from japanese_translator import (
        get_random_anime_image,
        get_monogatari_image,
        get_nsfw_anime_image,
        get_furry_image,
        get_neko_nsfw_image,
        get_yuri_image,
        get_ahegao_image,
        get_oppai_image,
        get_ass_thigh_image,
        get_maid_bikini_image,
        get_milf_image,
        get_femboy_image,
        get_succubus_image,
    )
except ImportError:
    print(
        "⚠️ Не удалось импортировать japanese_translator. Проверь наличие файла в корне."
    )
from common.database import initialize_database
from bs4 import BeautifulSoup
from site_tgach.rss import generate_rss
from slowapi.util import get_remote_address
from common.config import ENABLE_MULTILANG
from common.database import (
    create_report,
    get_active_reports,
    set_user_stream,
    resolve_report,
    get_detailed_statistics,
    get_all_feedback,
    get_board_media_posts,
    get_updates_since,
    get_activity_history,
    get_poll_results,
)
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional, List, Dict, Union, Any
from async_lru import alru_cache
from functools import lru_cache
from pydantic import BaseModel, Field
from common.locales import get_t
from common.database import (
    set_system_setting,
    get_system_setting,
    create_import_request,
    get_pending_import_requests,
    update_import_request_status,
    cleanup_shadow_posts_db,
    get_thread_type_and_unlock_status,
    cleanup_broadcast_queue,
)
from fastapi.middleware.gzip import GZipMiddleware


@alru_cache(maxsize=32, ttl=60)
async def get_setting_cached(key: str) -> str:
    return await get_system_setting(key)


import uvicorn
import aiohttp
from fastapi import (
    FastAPI,
    Request,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
    File,
    UploadFile,
    Depends,
    Body,
    Query,
)
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import (
    RedirectResponse,
    Response,
    FileResponse,
    HTMLResponse,
    JSONResponse,
)

class XMLResponse(Response):
    media_type = "application/xml"
from starlette.background import BackgroundTask
from fastapi_cache import FastAPICache
from fastapi_cache.backends.inmemory import InMemoryBackend
from fastapi_cache.decorator import cache
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

faulthandler.enable()


def sanitize_header_filename(filename: str | None) -> str:
    """
    Sanitize filename parameter for Content-Disposition header values to strip quotes,
    newlines, carriage returns, null bytes, and invalid header characters.
    """
    if not filename:
        return "file"
    filename = str(filename)
    filename = re.sub(r'[\r\n\x00\'"]+', '', filename)
    filename = "".join(c for c in filename if ord(c) >= 32 and ord(c) != 127)
    filename = filename.strip()
    return filename or "file"


def format_content_disposition(disposition_type: str, filename: str | None) -> str:
    """
    Format Content-Disposition header in compliance with RFC 6266 and RFC 5987.
    Ensures ASCII-only in filename="..." to prevent Starlette latin-1 UnicodeEncodeError,
    while preserving Unicode/Cyrillic via filename*=UTF-8''<encoded>.
    """
    clean_name = sanitize_header_filename(filename)
    ascii_name = clean_name.encode("ascii", "replace").decode("ascii").replace("?", "_").strip()
    if not ascii_name:
        ascii_name = "file"
    encoded_utf8 = urllib.parse.quote(clean_name, encoding="utf-8")
    if clean_name == ascii_name:
        return f'{disposition_type}; filename="{ascii_name}"'
    return f'{disposition_type}; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_utf8}'


def _is_trusted_proxy(ip: str | None) -> bool:
    if not ip:
        return False
    if ip in ("127.0.0.1", "::1", "localhost", "testclient"):
        return True
    try:
        import ipaddress
        addr = ipaddress.ip_address(ip)
        return addr.is_loopback or addr.is_private
    except ValueError:
        return False


def get_real_ip(request: Union[Request, WebSocket]) -> str:
    client_host = getattr(request.client, "host", None) if getattr(request, "client", None) else None
    if _is_trusted_proxy(client_host):
        # 1. Cloudflare header (if behind Cloudflare)
        cf_ip = request.headers.get("cf-connecting-ip")
        if cf_ip:
            candidate = cf_ip.strip()
            try:
                import ipaddress
                ipaddress.ip_address(candidate)
                return candidate
            except ValueError:
                pass
        # 2. X-Real-IP
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            candidate = real_ip.strip()
            try:
                import ipaddress
                ipaddress.ip_address(candidate)
                return candidate
            except ValueError:
                pass
        # 3. X-Forwarded-For (evaluated right-to-left to prevent client-controlled leftmost spoofing)
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            parts = [p.strip() for p in forwarded.split(",") if p.strip()]
            for candidate in reversed(parts):
                try:
                    import ipaddress
                    addr = ipaddress.ip_address(candidate)
                    if not (addr.is_loopback or addr.is_private):
                        return candidate
                except ValueError:
                    continue
            if parts:
                return parts[0]
    if client_host:
        return client_host
    return "127.0.0.1"


GEOIP_READER = None

_geoip_init_lock = asyncio.Lock()


@alru_cache(maxsize=10000, ttl=3600)
async def get_country_by_ip(ip: str) -> str:
    global GEOIP_READER
    try:
        ip_obj = ipaddress.ip_address(ip)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_reserved or ip_obj.is_link_local:
            return "XX"
    except Exception:
        return "XX"

    if GEOIP_READER is None:
        try:
            import geoip2.database

            db_full_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "GeoLite2-Country.mmdb"
            )
            if os.path.exists(db_full_path):
                async with _geoip_init_lock:
                    if GEOIP_READER is None:
                        GEOIP_READER = await asyncio.to_thread(
                            geoip2.database.Reader, db_full_path
                        )
        except Exception:
            pass

    if GEOIP_READER:
        try:
            response = await asyncio.to_thread(GEOIP_READER.country, ip)
            return response.country.iso_code or "XX"
        except Exception:
            pass

    return "XX"

limiter = Limiter(key_func=get_real_ip, config_filename=os.devnull)
from starlette.middleware.sessions import SessionMiddleware
from aiogram import Bot
from itsdangerous import TimestampSigner, BadSignature
from common.bot_pool import global_bot_pool

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)
import unicodedata
from common.board_config import (
    BOARD_CONFIG,
    BOT_USERNAME,
    FILE_STORAGE_CHANNEL_ID,
    FILE_UPLOADER_BOT_TOKEN,
)
from site_tgach.security import IP_BAN_LIST
from fastapi.responses import ORJSONResponse
from common.database import (
    get_op_posts_for_board,
    create_post,
    get_thread_by_op_post,
    get_banned_users,
    get_shadow_muted_users,
    lift_ban,
    lift_shadow_ban,
    process_mentions_and_notify,
    get_post_by_num,
    update_post_content,
    get_post_for_broadcast,
    create_bottle,
    get_unread_bottle_count,
    read_and_delete_bottle,
    get_posts_from_broadcast_queue,
    get_user_status,
    get_shadow_mute_status,
    get_user_media_bans,
    get_thread_op_by_post_num,
    apply_regular_mute,
    get_user_by_token,
    toggle_op_hidden,
    get_user_posts_from_list,
    create_thread_entry,
    get_post_count_in_thread,
    is_thread_archived,
    archive_thread_in_db,
    search_posts,
    delete_post_by_num,
    ban_user_on_board,
    get_chat_posts_for_board,
    get_global_chat_posts,
    log_global_event,
    get_all_media_from_thread,
    sync_boards_with_config,
    get_thread_ids_for_posts,
    create_alert,
    get_pending_alerts,
    mark_alert_read,
    get_all_boards_for_admin,
    set_user_role,
    get_user_role,
    get_all_alerts_for_admin,
    register_file_owner,
    get_file_owner_id,
    create_feedback,
    process_cross_links,
    get_unread_feedback_count,
    mark_feedback_read,
    get_file_mirrors,
    get_banned_files_list,
    unban_hash,
    get_blurhashes_batch,
    get_duplicate_counts,
    cleanup_old_posts_from_db,
    get_random_image_post,
    get_random_active_thread,
    refresh_random_indexes,
    add_post_to_random_cache,
    get_recent_posts_global,
    get_full_user_info,
    get_global_feed_posts,
    process_backlinks,
    add_to_mirror_queue,
    get_mod_queue,
    resolve_mod_queue,
    get_unread_replies_count,
    get_user_replies,
    mark_replies_read,
    toggle_post_censorship,
    get_recent_tags_summary,
    get_file_tags,
    search_files_by_tags,
    get_posts_by_file_ids,
    get_newspaper_data,
)
from site_tgach.backup import backup_loop
from site_tgach.importer import process_import_queue
from site_tgach.neuro_scanner import scanner_loop, SCANNER_TRIGGER
import asyncio
from common.db_pool import create_pool, close_pool, get_pool, wal_checkpoint_truncate, db_lock


class PooledConnectionContext:
    """
    Высокопроизводительный пул-адаптер соединения для site_tgach.
    Вместо создания нового aiosqlite.connect() и исполнения 8 PRAGMA-запросов на каждый HTTP-вызов,
    переиспользует активное соединение из common.db_pool.get_pool().
    Гарантирует автоматический откат (ROLLBACK) зависшей транзакции при исключениях,
    а при отказе первичного пула обеспечивает read-only SQLite fallback.
    """
    __slots__ = ("_conn", "_is_ro_fallback")

    def __init__(self):
        self._conn = None
        self._is_ro_fallback = False

    async def __aenter__(self):
        try:
            self._conn = await get_pool()
            return self._conn
        except Exception as pool_err:
            logger.warning(f"Primary DB pool unavailable ({pool_err}), engaging read-only SQLite fallback...")
            try:
                import aiosqlite
                from common.config import DB_NAME
                abs_path = os.path.abspath(DB_NAME).replace("\\", "/")
                uri = f"file:///{abs_path}?mode=ro"
                self._conn = await aiosqlite.connect(uri, uri=True, timeout=5.0)
                await self._conn.execute("PRAGMA query_only = ON;")
                self._is_ro_fallback = True
                logger.info("Read-only SQLite fallback connection active.")
                return self._conn
            except Exception as ro_err:
                logger.error(f"Read-only SQLite fallback failed: {ro_err}", exc_info=True)
                raise pool_err

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._is_ro_fallback and self._conn is not None:
            try:
                await self._conn.close()
            except Exception:
                pass
            self._conn = None
            return

        if exc_type is not None and self._conn is not None:
            try:
                in_tx = getattr(self._conn, "in_transaction", False)
                if not in_tx:
                    raw_conn = getattr(self._conn, "_conn", None)
                    if raw_conn:
                        in_tx = getattr(raw_conn, "in_transaction", False)
                if in_tx:
                    await self._conn.execute("ROLLBACK")
            except Exception:
                pass
        self._conn = None

    def __await__(self):
        return get_pool().__await__()


def get_db_connection():
    return PooledConnectionContext()


class ReadOnlyConnectionContext:
    __slots__ = ("_conn",)

    def __init__(self):
        self._conn = None

    async def __aenter__(self):
        try:
            import aiosqlite
            from common.config import DB_NAME
            abs_path = os.path.abspath(DB_NAME).replace("\\", "/")
            uri = f"file:///{abs_path}?mode=ro"
            self._conn = await aiosqlite.connect(uri, uri=True, timeout=5.0)
            await self._conn.execute("PRAGMA query_only = ON;")
            return self._conn
        except Exception as ro_err:
            logger.warning(f"Dedicated read-only connection failed ({ro_err}), using pooled connection...")
            self._conn = await get_pool()
            return self._conn

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._conn is not None:
            try:
                import common.db_pool as dbp
                if self._conn is not getattr(dbp, "_db_connection", None):
                    await self._conn.close()
            except Exception:
                pass
        self._conn = None


def get_readonly_db_connection():
    return ReadOnlyConnectionContext()
from site_tgach.admin_config import ADMIN_IDS
from site_tgach.image_processing import process_and_upload_image
from site_tgach.mirror_health import is_hf_link_allowed
from site_tgach.voice_processing import process_and_upload_voice
from PIL import Image as PilImage

PilImage.MAX_IMAGE_PIXELS = 49_000_000

# --- БЛОК ЗАЩИТЫ ОТ TOR И ПЛОХИХ ПОДСЕТЕЙ ---
TOR_EXIT_NODES = set()
BANNED_SUBNETS = [
    ipaddress.ip_network("185.220.101.0/24"),  # Сетка Tor (брутфорсеры)
    ipaddress.ip_network("185.243.218.0/24"),  # Подозрительная сетка из логов
]


async def update_tor_nodes_task():
    """Фоновая задача обновления списка Tor."""
    global TOR_EXIT_NODES
    url = "https://check.torproject.org/exit-addresses"
    while True:
        sleep_duration = 3600
        try:
            transport = AsyncHTTPTransport(local_address="0.0.0.0")
            async with httpx.AsyncClient(
                transport=transport, timeout=30.0, verify=False
            ) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    new_nodes = set(
                        re.findall(r"ExitAddress\s+(\d+\.\d+\.\d+\.\d+)", resp.text or "")
                    )
                    if new_nodes:
                        TOR_EXIT_NODES = new_nodes
                        logger.info(
                            f"🛡️ TOR BLOCKER: Loaded {len(TOR_EXIT_NODES)} exit nodes."
                        )
        except (httpx.TransportError, httpx.TimeoutException, httpx.HTTPError) as e:
            logger.warning(f"Failed to update Tor nodes (network/DNS unavailable): {e}")
            sleep_duration = 300
        except Exception as e:
            logger.error(f"Failed to update Tor nodes: {e}", exc_info=True)
            sleep_duration = 300
        await asyncio.sleep(sleep_duration)


def is_ip_restricted(ip_str: str) -> bool:
    """Проверка IP на Тор или бан-сетку."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        if ip_str in TOR_EXIT_NODES:
            return True
        for subnet in BANNED_SUBNETS:
            if ip_obj in subnet:
                return True
    except Exception:
        pass
    return False


async def is_request_from_ru(request: Request) -> bool:
    cookie_country = request.cookies.get("user_country")
    if cookie_country and cookie_country != "XX":
        return cookie_country == "RU"
    client_ip = get_real_ip(request)
    country = await get_country_by_ip(client_ip)
    if country and country != "XX":
        return country == "RU"
    if client_ip in ("127.0.0.1", "localhost", "::1") or not country or country == "XX":
        accept_lang = request.headers.get("accept-language", "").lower()
        if "ru" in accept_lang or not accept_lang:
            return True
        return False
    return False


from logging.handlers import RotatingFileHandler


class SafeRotatingFileHandler(RotatingFileHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._rollover_retry_after = 0.0

    def shouldRollover(self, record):
        if self._rollover_retry_after and time.time() < self._rollover_retry_after:
            return 0
        return super().shouldRollover(record)

    def doRollover(self):
        try:
            super().doRollover()
            self._rollover_retry_after = 0.0
        except (PermissionError, OSError):
            self._rollover_retry_after = time.time() + 300.0
            if self.stream is None:
                self.stream = self._open()


class _RequestIdDefaultFilter(logging.Filter):
    def filter(self, record):
        if not hasattr(record, "request_id"):
            record.request_id = "SYSTEM"
        return True


def _add_request_id_filter(handler: logging.Handler) -> logging.Handler:
    handler.addFilter(_RequestIdDefaultFilter())
    return handler


file_handler = _add_request_id_filter(
    SafeRotatingFileHandler(
        "site.log", maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
)
stream_handler = _add_request_id_filter(logging.StreamHandler(sys.stdout))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - [%(request_id)s] - %(message)s",
    handlers=[file_handler, stream_handler],
    force=True,
)
install_logging_redaction()
logger = logging.getLogger(__name__)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


class RequestIdAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        extra = self.extra.copy()
        if "extra" in kwargs:
            extra.update(kwargs["extra"])
        extra.setdefault("request_id", "SYSTEM")
        kwargs["extra"] = extra
        return msg, kwargs


logger = RequestIdAdapter(logger, {})

VALID_HF_REPOS = set()
try:
    _hf_accs = os.getenv("HF_ACCOUNTS", "")
    if _hf_accs:
        for _acc in _hf_accs.split(","):
            if ":" in _acc:
                _parts = _acc.split(":")
                if len(_parts) >= 2:
                    VALID_HF_REPOS.add(_parts[1].strip())
    logger.info(f"Loaded {len(VALID_HF_REPOS)} valid HF repos for link filtering.")
except Exception as e:
    logger.warning(f"Error parsing HF_ACCOUNTS for filtering: {e}")


# Настройка компактного логгера посетителей
visitor_fh = SafeRotatingFileHandler(
    "visitors.log", maxBytes=3 * 1024 * 1024, backupCount=2, encoding="utf-8"
)
visitor_fh.setFormatter(logging.Formatter("%(asctime)s | %(message)s"))
add_secret_redaction_filter(visitor_fh)
v_logger = logging.getLogger("visitor_tracker")
v_logger.addHandler(visitor_fh)
v_logger.setLevel(logging.INFO)
v_logger.propagate = False  # Не дублировать в основную консоль

# Реестр IP для отслеживания новых входов (сбрасывается при рестарте)
KNOWN_IPS = set()
# Ручной список троллинга: { "ip": "mode" }
IP_TROLL_CONFIG = {}

TELEGRAM_FILE_SEMAPHORE = asyncio.Semaphore(250)
UPLOAD_SEMAPHORE = asyncio.Semaphore(4)
POST_RATE_LIMITER = deque()
SITE_CACHE_CLEANUP_INTERVAL_SEC = int(
    os.getenv("SITE_CACHE_CLEANUP_INTERVAL_SEC", "300")
)
SITE_FASTAPI_CACHE_MAX_KEYS = int(os.getenv("SITE_FASTAPI_CACHE_MAX_KEYS", "800"))
SITE_THREAD_VERSION_TTL_SEC = int(os.getenv("SITE_THREAD_VERSION_TTL_SEC", "86400"))
SITE_THREAD_VERSION_MAX_KEYS = int(os.getenv("SITE_THREAD_VERSION_MAX_KEYS", "5000"))
SITE_FLOOD_TRACKER_TTL_SEC = int(os.getenv("SITE_FLOOD_TRACKER_TTL_SEC", "60"))
SITE_SECURITY_MAP_MAX_KEYS = int(os.getenv("SITE_SECURITY_MAP_MAX_KEYS", "10000"))
SITE_DB_MAINTENANCE_ENABLED = os.getenv(
    "SITE_DB_MAINTENANCE_ENABLED", "0"
).strip().lower() in {"1", "true", "yes", "on"}
SITE_TAGGING_WORKER_ENABLED = os.getenv(
    "SITE_TAGGING_WORKER_ENABLED", "false"
).strip().lower() in {"1", "true", "yes", "on"}
RANDOM_DEAD_FILE_TTL_SEC = int(os.getenv("SITE_RANDOM_DEAD_FILE_TTL_SEC", "300"))
RANDOM_DEAD_FILE_MAX_KEYS = int(os.getenv("SITE_RANDOM_DEAD_FILE_MAX_KEYS", "5000"))
RANDOM_API_DEADLINE_SEC = float(os.getenv("SITE_RANDOM_API_DEADLINE_SEC", "6.0"))
RANDOM_AVAILABILITY_TIMEOUT_SEC = float(
    os.getenv("SITE_RANDOM_AVAILABILITY_TIMEOUT_SEC", "2.5")
)
RANDOM_DEAD_FILE_IDS: dict[str, float] = {}
SHORT_DEAD_FILE_TTL_SEC = 120
_SHORT_DEAD_FILE_IDS: dict[str, float] = {}


def _mark_short_dead_file(file_id: str | None) -> None:
    if not file_id:
        return
    now = time.time()
    if len(_SHORT_DEAD_FILE_IDS) >= RANDOM_DEAD_FILE_MAX_KEYS:
        cutoff = now - SHORT_DEAD_FILE_TTL_SEC
        for key, ts in list(_SHORT_DEAD_FILE_IDS.items()):
            if ts < cutoff:
                _SHORT_DEAD_FILE_IDS.pop(key, None)
        while len(_SHORT_DEAD_FILE_IDS) >= RANDOM_DEAD_FILE_MAX_KEYS:
            _SHORT_DEAD_FILE_IDS.pop(next(iter(_SHORT_DEAD_FILE_IDS)), None)
    _SHORT_DEAD_FILE_IDS[str(file_id)] = now
    try:
        backend = _get_cache_backend_safe()
        if backend:
            async def _cache_short_dead():
                try:
                    await backend.set(
                        f"dead_file:short:{file_id}",
                        "1",
                        expire=SHORT_DEAD_FILE_TTL_SEC,
                    )
                except Exception:
                    pass
            spawn_task(_cache_short_dead(), name=f"short_dead_file_{file_id}")
    except Exception as exc:
        logger.debug("Failed to cache short dead file %s: %s", str(file_id)[:16], exc)


def _is_short_dead_file(file_id: str | None) -> bool:
    if not file_id:
        return False
    ts = _SHORT_DEAD_FILE_IDS.get(str(file_id))
    if not ts:
        return False
    if time.time() - ts > SHORT_DEAD_FILE_TTL_SEC:
        _SHORT_DEAD_FILE_IDS.pop(str(file_id), None)
        return False
    return True


def _get_cache_backend_safe():
    """Returns FastAPICache backend if initialized, else None."""
    try:
        return FastAPICache.get_backend()
    except AssertionError:
        return None


def _mark_random_dead_file(file_id: str | None):
    if not file_id:
        return
    now = time.time()
    if len(RANDOM_DEAD_FILE_IDS) >= RANDOM_DEAD_FILE_MAX_KEYS:
        cutoff = now - RANDOM_DEAD_FILE_TTL_SEC
        for key, ts in list(RANDOM_DEAD_FILE_IDS.items()):
            if ts < cutoff:
                RANDOM_DEAD_FILE_IDS.pop(key, None)
        while len(RANDOM_DEAD_FILE_IDS) >= RANDOM_DEAD_FILE_MAX_KEYS:
            RANDOM_DEAD_FILE_IDS.pop(next(iter(RANDOM_DEAD_FILE_IDS)), None)
    RANDOM_DEAD_FILE_IDS[str(file_id)] = now

    try:
        backend = _get_cache_backend_safe()
        if backend:
            async def _cache_dead_keys():
                try:
                    await backend.set(f"dead_file:public:{file_id}", "1", expire=RANDOM_DEAD_FILE_TTL_SEC)
                    await backend.set(f"dead_file:protected:{file_id}", "1", expire=RANDOM_DEAD_FILE_TTL_SEC)
                except Exception:
                    pass
            spawn_task(_cache_dead_keys(), name=f"dead_file_{file_id}")
    except Exception:
        import traceback; traceback.print_exc()



def _is_random_dead_file(file_id: str | None) -> bool:
    if not file_id:
        return False
    ts = RANDOM_DEAD_FILE_IDS.get(str(file_id))
    if not ts:
        return False
    if time.time() - ts > RANDOM_DEAD_FILE_TTL_SEC:
        RANDOM_DEAD_FILE_IDS.pop(str(file_id), None)
        return False
    return True


_SAFE_INLINE_MEDIA_TYPES = {
    "image/jpeg", "image/pjpeg", "image/png", "image/webp", "image/gif",
    "video/mp4", "video/webm", "video/quicktime", "video/ogg",
    "audio/ogg", "audio/mpeg", "audio/mp3", "audio/wav", "audio/opus", "audio/webm",
}

_SAFE_INLINE_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif",
    ".mp4", ".webm", ".mov", ".ogv",
    ".ogg", ".mp3", ".wav", ".opus",
}

_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/pjpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/ogg": ".ogv",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/opus": ".opus",
    "audio/webm": ".webm",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
}

_EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".opus": "audio/opus",
}

_BROWSER_UNPLAYABLE_VIDEO_EXTS = {
    ".mkv", ".avi", ".wmv", ".flv", ".ts", ".m2ts", ".3gp", ".vob", ".rmvb",
}

_BROWSER_UNPLAYABLE_VIDEO_MIMES = {
    "video/x-matroska", "application/x-matroska", "video/x-msvideo",
    "video/x-ms-wmv", "video/x-flv", "video/mp2t", "video/3gpp",
}

_STATIC_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
_VIDEO_MEDIA_EXTS = (".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v", ".gif")


def _sniff_media_mime_from_bytes(head: bytes | bytearray | None) -> str | None:
    """Detect common media MIME types from leading magic bytes."""
    if not head:
        return None
    raw = bytes(head[:32])
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"BM"):
        return "image/bmp"
    if len(raw) >= 8 and raw[4:8] == b"ftyp":
        return "video/mp4"
    if raw.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if raw.startswith(b"%PDF-"):
        return "application/pdf"
    if raw.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "application/zip"
    return None


def _extract_post_file_metadata(
    content_raw: Any, file_id: str
) -> tuple[str | None, str | None, bool, str | None]:
    """Extract (filename, mime_type, is_collage, media_type) for file_id from Posts.content."""
    content = content_raw
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except Exception:
            return None, None, False, None
    if not isinstance(content, dict):
        return None, None, False, None

    post_is_collage = bool(content.get("is_collage"))
    ctype = str(content.get("type") or "").split(".")[-1].lower()
    single_obj = content.get(ctype) if isinstance(content.get(ctype), dict) else None
    single_fid = (single_obj.get("file_id") if single_obj else None) or content.get("file_id")
    if single_fid == file_id:
        fname = (
            (single_obj.get("filename") if single_obj else None)
            or content.get("filename")
        )
        mime = (
            (single_obj.get("mime_type") if single_obj else None)
            or content.get("mime_type")
        )
        return (
            str(fname).strip() if fname else None,
            str(mime).strip().lower() if mime else None,
            post_is_collage,
            ctype or None,
        )

    for key in ("files", "media"):
        items = content.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            item_fid = item.get("original_file_id") or item.get("file_id") or item.get("media")
            if item_fid == file_id:
                fname = item.get("filename") or content.get("filename")
                mime = item.get("mime_type") or content.get("mime_type")
                itype = str(item.get("type") or ctype or "").split(".")[-1].lower()
                return (
                    str(fname).strip() if fname else None,
                    str(mime).strip().lower() if mime else None,
                    bool(item.get("is_collage") or post_is_collage),
                    itype or None,
                )

    collage_obj = content.get("collage")
    if isinstance(collage_obj, dict):
        col_fid = collage_obj.get("original_file_id") or collage_obj.get("file_id")
        col_prev = collage_obj.get("preview_file_id")
        if col_fid == file_id or col_prev == file_id:
            fname = collage_obj.get("filename") or content.get("filename")
            mime = collage_obj.get("mime_type") or content.get("mime_type")
            itype = (
                "photo"
                if (col_prev == file_id and col_fid != file_id)
                else str(collage_obj.get("type") or "document").split(".")[-1].lower()
            )
            return (
                str(fname).strip() if fname else None,
                str(mime).strip().lower() if mime else None,
                True,
                itype or "document",
            )

    return None, None, False, None


async def _lookup_telegram_file_db_meta(
    file_id: str,
) -> tuple[str | None, str | None, str | None, bool]:
    """Lookup (thumbnail_id, filename, mime_type, is_static_image) in DB safely."""
    thumb_fid: str | None = None
    db_filename: str | None = None
    db_mime: str | None = None
    is_static_image = False
    pf_url: str | None = None
    pf_post_num: Any = None
    file_types: list[str] = []

    try:
        async with get_db_connection() as conn:
            async with conn.execute(
                "SELECT thumbnail_id, file_type FROM FileRegistry WHERE file_id = ? LIMIT 1",
                (file_id,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    if row[0]:
                        thumb_fid = row[0]
                    if len(row) > 1 and row[1]:
                        file_types.append(str(row[1]).lower())

            async with conn.execute(
                "SELECT thumbnail_file_id, file_type, original_url, post_num FROM PostFiles WHERE original_file_id = ? LIMIT 1",
                (file_id,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    if not thumb_fid and row[0]:
                        thumb_fid = row[0]
                    if len(row) > 1 and row[1]:
                        file_types.append(str(row[1]).lower())
                    if len(row) > 2 and row[2]:
                        pf_url = str(row[2])
                    if len(row) > 3 and row[3]:
                        pf_post_num = row[3]

            if pf_post_num:
                async with conn.execute(
                    "SELECT content FROM Posts WHERE post_num = ? LIMIT 1",
                    (pf_post_num,),
                ) as cursor:
                    prow = await cursor.fetchone()
                    if prow and prow[0]:
                        p_fname, p_mime, p_collage, p_type = _extract_post_file_metadata(
                            prow[0], file_id
                        )
                        if p_fname:
                            db_filename = p_fname
                        if p_mime:
                            db_mime = p_mime
                        if p_type:
                            file_types.append(p_type)
                        if p_collage:
                            is_static_image = True
    except Exception as e:
        logger.debug("Error querying file metadata for %s: %s", file_id[:16], e)

    if not db_filename and pf_url and "/files/" in pf_url:
        tail = pf_url.split("/files/", 1)[1].split("?", 1)[0].strip("/")
        if "/" in tail:
            db_filename = tail.split("/", 1)[1].rsplit("/", 1)[-1] or None

    ext_source = (db_filename or pf_url or "").split("?", 1)[0].lower()
    if ext_source.endswith(_STATIC_IMAGE_EXTS):
        is_static_image = True
    if db_mime and db_mime.startswith("image/"):
        is_static_image = True
    if any(ft in ("photo", "image") for ft in file_types) and not ext_source.endswith(_VIDEO_MEDIA_EXTS):
        is_static_image = True
    if ext_source.endswith(_VIDEO_MEDIA_EXTS) or (db_mime and db_mime.startswith("video/")):
        is_static_image = False

    return thumb_fid, db_filename, db_mime, is_static_image


def _normalize_media_type(raw_type: str | None) -> str:
    if not raw_type:
        return ""
    return raw_type.split(";", 1)[0].strip().lower()


def _infer_media_type(
    file_id: str | None,
    file_path: str | None,
    filename: str | None,
    header_type: str | None,
    default_type: str = "application/octet-stream",
    magic_bytes: bytes | bytearray | None = None,
    mime_hint: str | None = None,
) -> str:
    """Resolve canonical browser-safe Content-Type from upstream header, path/filename extension, magic bytes, or Telegram file_id prefix."""
    normalized_header = _normalize_media_type(header_type)
    clean_path = (file_path or "").split("?", 1)[0].strip()
    clean_name = (filename or "").split("?", 1)[0].strip()

    for candidate in (clean_path, clean_name):
        if not candidate:
            continue
        ext = os.path.splitext(candidate)[1].lower()
        if ext in _EXT_TO_MIME:
            guessed = _EXT_TO_MIME[ext]
            if not normalized_header or normalized_header in ("application/octet-stream", "binary/octet-stream"):
                return guessed
            if normalized_header in _SAFE_INLINE_MEDIA_TYPES:
                return normalized_header
            return guessed

    guessed_mime = mimetypes.guess_type(clean_path or clean_name)[0]
    if guessed_mime:
        guessed_mime = _normalize_media_type(guessed_mime)
        if guessed_mime in ("application/octet-stream", "binary/octet-stream"):
            guessed_mime = ""

    if normalized_header and normalized_header not in ("application/octet-stream", "binary/octet-stream"):
        return normalized_header
    if guessed_mime:
        return guessed_mime

    sniffed_mime = _sniff_media_mime_from_bytes(magic_bytes)
    if sniffed_mime:
        return sniffed_mime

    normalized_hint = _normalize_media_type(mime_hint)
    if normalized_hint and normalized_hint not in ("application/octet-stream", "binary/octet-stream"):
        return normalized_hint

    fid = file_id or ""
    if fid.startswith(("AgAC", "AAMC")):
        return "image/jpeg"
    if fid.startswith(("BAAC", "CQAC", "CgAC")):
        return "video/mp4"
    return default_type


def _build_proxy_media_headers_and_disposition(
    resp,
    fallback_path: str,
    filename: str | None,
    media_type: str,
    cache_control: str,
) -> dict[str, str]:
    """Build CORS, Range/206, caching, and Content-Disposition headers shared by file proxies."""
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Accept-Ranges": resp.headers.get("Accept-Ranges", "bytes"),
        "Cache-Control": cache_control,
        "X-Content-Type-Options": "nosniff",
    }
    for header_name in ("Last-Modified", "ETag"):
        value = resp.headers.get(header_name)
        if value:
            headers[header_name] = value
    if resp.status == 206:
        for header_name in ("Content-Range", "Content-Length"):
            value = resp.headers.get(header_name)
            if value:
                headers[header_name] = value
    elif resp.status == 200:
        value = resp.headers.get("Content-Length")
        if value:
            headers["Content-Length"] = value

    base_fallback = os.path.basename((fallback_path or "").split("?", 1)[0])
    safe_filename = sanitize_header_filename(filename or base_fallback)
    file_ext = os.path.splitext(safe_filename)[1].lower()
    norm_type = _normalize_media_type(media_type)
    if not file_ext and norm_type:
        inferred_ext = _MIME_TO_EXT.get(norm_type, "")
        if inferred_ext:
            safe_filename += inferred_ext
            file_ext = inferred_ext

    is_safe_mime = norm_type in _SAFE_INLINE_MEDIA_TYPES
    disposition = "inline" if is_safe_mime else "attachment"
    headers["Content-Disposition"] = format_content_disposition(disposition, safe_filename)
    return headers


def _is_playable_random_media_file(file_obj: dict, media_kind: str = "video") -> bool:
    """Reject broken, empty, failed, or browser-unplayable media files before sending to roulette/feed."""
    if not isinstance(file_obj, dict):
        return False
    if file_obj.get("is_broken") or file_obj.get("download_failed"):
        return False
    if file_obj.get("tags") in ("download_failed", "error"):
        return False
    fid = file_obj.get("original_file_id")
    if not fid or _is_random_dead_file(fid):
        return False
    if file_obj.get("type") == "text":
        return False

    fname = str(file_obj.get("filename") or "").lower()
    mime = _normalize_media_type(file_obj.get("mime_type"))
    if media_kind == "video":
        ext = os.path.splitext(fname.split("?", 1)[0])[1].lower()
        if ext in _BROWSER_UNPLAYABLE_VIDEO_EXTS or mime in _BROWSER_UNPLAYABLE_VIDEO_MIMES:
            return False
    return True


def _collect_random_media_sources(
    primary_url: str | None,
    file_id: str | None,
    mirrors: dict | None,
    is_ru: bool = False,
    media_kind: str = "video",
) -> list[str]:
    """Assemble deduplicated, ordered playback fallback URLs for video and image roulettes."""
    sources: list[str] = []
    seen: set[str] = set()

    def _add(url: str | None):
        if not url or not isinstance(url, str):
            return
        clean = url.strip()
        if not clean or clean in seen:
            return
        if clean.startswith(("http://", "https://")) and not is_safe_url(clean):
            return
        seen.add(clean)
        sources.append(clean)

    _add(primary_url)
    m = mirrors if isinstance(mirrors, dict) else {}
    _add(m.get("r2") or m.get("r2_url"))

    if media_kind == "image":
        _add(m.get("freeimage"))
        _add(m.get("imgbb"))
        _add(m.get("pixhost"))
        _add(m.get("telegraph"))

    hf_source = m.get("huggingface")
    if is_hf_link_allowed(hf_source, VALID_HF_REPOS):
        _add(hf_source)

    if not is_ru:
        _add(m.get("zeroxzero") or m.get("0x0"))
        _add(m.get("catbox"))

    if file_id:
        _add(f"/files/{file_id}")
        # Allow bypassing a broken primary external or Telegram route if needed
        _add(f"/files/{file_id}?skip=telegram" if not is_ru else None)

    return sources


def _upload_bot_attempt_count(stream: str) -> int:
    if not global_bot_pool:
        return 0
    try:
        global_bot_pool.init_stream(stream)
        target_stream = stream if stream in global_bot_pool.iterators else "ru"
        if target_stream not in global_bot_pool.iterators:
            global_bot_pool.init_stream("ru")
            target_stream = "ru"
        bots = global_bot_pool.bots_map.get(target_stream) or {}
        return min(max(len(bots), 1), 4)
    except Exception:
        return 1


async def _get_fallback_storage_channels(exclude_ids: set[int]) -> list[int]:
    """Returns active private/standby ArchiveChannels IDs from DB as storage fallbacks."""
    try:
        from common.database import get_active_archive_channels

        rows = await get_active_archive_channels()
    except Exception:
        return []
    role_rank = {"private_storage": 0, "standby_private": 1}
    candidates = []
    for row in rows or []:
        role = row.get("role")
        cid = row.get("channel_id")
        if role not in role_rank or not cid:
            continue
        cid_int = int(cid)
        if cid_int in exclude_ids:
            continue
        candidates.append((role_rank[role], row.get("priority", 999), cid_int))
    candidates.sort()
    seen = set()
    result = []
    for _, _, cid_int in candidates:
        if cid_int not in seen:
            seen.add(cid_int)
            result.append(cid_int)
    return result


async def upload_with_bot_pool(
    file_obj, stream: str, channel_id: int, max_size_bytes: int, log
) -> tuple:
    if not global_bot_pool:
        log.error("Upload error: bot pool is unavailable")
        return (None, None)

    content_type = file_obj.content_type or "application/octet-stream"
    func = (
        process_and_upload_voice
        if content_type.startswith("audio/")
        else process_and_upload_image
    )
    attempts = _upload_bot_attempt_count(stream)
    last_error = None
    channels_to_try = [channel_id]
    tried_channel_ids: set[int] = set()
    db_fallbacks_loaded = False

    idx = 0
    while idx < len(channels_to_try):
        active_channel_id = channels_to_try[idx]
        idx += 1
        if active_channel_id in tried_channel_ids:
            continue
        tried_channel_ids.add(active_channel_id)
        tried_bot_ids = set()
        channel_dead = False

        for _ in range(attempts):
            try:
                bot_id, bot_inst = global_bot_pool.get_next_bot(stream)
            except Exception as e:
                last_error = e
                break

            if bot_id in tried_bot_ids:
                continue
            tried_bot_ids.add(bot_id)

            try:
                await file_obj.seek(0)
            except Exception:
                import traceback; traceback.print_exc()

            try:
                res = await func(file_obj, max_size_bytes, bot_inst, active_channel_id)
                return (res, bot_id)
            except HTTPException as e:
                last_error = e
                detail_str = str(e.detail)
                if (
                    (e.status_code in (404, 422) and "storage channel" in detail_str.lower())
                    or is_permanent_channel_error(detail_str)
                ):
                    channel_dead = True
                    log.error(
                        f"Storage channel {active_channel_id} permanently unavailable on bot {bot_id}: {detail_str}"
                    )
                    break
                if e.status_code < 500:
                    return (None, None)
                log.warning(f"Upload retryable error on bot {bot_id}: {e.detail}")
            except Exception as e:
                last_error = e
                if is_permanent_channel_error(e):
                    channel_dead = True
                    log.error(
                        f"Storage channel {active_channel_id} permanently unavailable on bot {bot_id}: {e}"
                    )
                    break
                log.warning(f"Upload retryable error on bot {bot_id}: {e}")

        if channel_dead and not db_fallbacks_loaded:
            db_fallbacks_loaded = True
            fallback_channels = await _get_fallback_storage_channels(tried_channel_ids)
            if fallback_channels:
                log.warning(
                    f"Trying {len(fallback_channels)} ArchiveChannels fallback(s) after dead storage channel {active_channel_id}"
                )
                channels_to_try.extend(fallback_channels)

    log.error(f"Upload failed after bot pool retries: {last_error}")
    return (None, None)


def _file_owner_pairs_for_upload_result(
    res_data: dict, uploader_bot_id: int | None
) -> list[tuple[str, int]]:
    pairs = []
    if not isinstance(res_data, dict):
        return pairs

    is_dedup = bool(res_data.get("dedup_found"))
    owner_bot_id = res_data.get("owner_bot_id")
    if owner_bot_id is None and not is_dedup:
        owner_bot_id = uploader_bot_id

    original_file_id = res_data.get("original_file_id")
    if original_file_id and owner_bot_id:
        pairs.append((original_file_id, owner_bot_id))

    thumbnail_owner_bot_id = res_data.get("thumbnail_owner_bot_id")
    if thumbnail_owner_bot_id is None and not is_dedup:
        thumbnail_owner_bot_id = owner_bot_id or uploader_bot_id

    thumbnail_file_id = res_data.get("thumbnail_file_id")
    if thumbnail_file_id and thumbnail_owner_bot_id:
        pairs.append((thumbnail_file_id, thumbnail_owner_bot_id))

    return pairs


# Лимиты для удержания ботов в ловушках (защита слотов соединений сервера)
ACTIVE_TROLL_CONNS = 0
MAX_TROLL_CONNS = 128
from common.database import get_archived_threads
from common.database import restore_thread_from_archive
from common.database import toggle_thread_pin
from common.database import add_spam_word, remove_spam_word

try:
    import psutil
except ImportError:
    psutil = None
if sys.platform == "win32":
    if "pytest" not in sys.modules and not os.environ.get("PYTEST_CURRENT_TEST"):
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    sys.stdout.reconfigure(encoding="utf-8")
SITE_ACCESS_MODE = "PUBLIC"
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise ValueError("Необходимо установить SECRET_KEY в вашем .env файле.")


def get_user_hash(user_id: Union[int, str]) -> str:

    if not user_id:
        return "system"
    return hashlib.sha256((str(user_id) + SECRET_KEY).encode()).hexdigest()[:12]


def safe_user_hash(val: Union[int, str, None]) -> str:
    """Безопасное получение 12-символьного хеша. Идемпотентно: если уже 12-символьный hex-хеш — не перехеширует."""
    if not val:
        return "system"
    s = str(val).strip()
    if len(s) == 12 and re.fullmatch(r"[0-9a-f]{12}", s):
        return s
    return get_user_hash(val)


# --- Анонимные подписи постов (без раскрытия/трекинга ID) ---
def _plain_anon_label(stream: str = "ru") -> str:
    if stream in ("en", "int"):
        return "Anonymous"
    if stream == "jp":
        return "名無し"
    return "Аноним"


def nick_from_hash(author_id: Union[str, int, None], stream: str = "ru") -> str:
    """Анонимное отображаемое имя автора на сайте без раскрытия/трекинга ID."""
    _ = author_id
    return _plain_anon_label(stream=stream)


def iso_ephemeral_author_hash(post_id: Union[int, str, None], base_author_hash: str) -> str:
    """Compute per-post unlinkable author hash for incognito (is_isolated) users."""
    return hashlib.sha256(f"iso:{post_id or 0}:{base_author_hash}:{SECRET_KEY}".encode()).hexdigest()[:12]


async def get_isolated_user_hashes() -> set[str]:
    """Return 12-char author hashes of users with site/bot incognito (is_isolated=1) enabled."""
    try:
        db = await get_pool()
        async with db.execute("SELECT DISTINCT user_id FROM Users WHERE is_isolated = 1") as cursor:
            rows = await cursor.fetchall()
        return {get_user_hash(row[0]) for row in rows if row and row[0]}
    except Exception:
        return set()


async def is_user_isolated(user_id: Union[int, str, None]) -> bool:
    """Check whether a Telegram user has incognito (is_isolated=1) enabled."""
    if not user_id:
        return False
    try:
        uid = int(user_id)
        db = await get_pool()
        async with db.execute(
            "SELECT 1 FROM Users WHERE user_id = ? AND is_isolated = 1 LIMIT 1",
            (uid,),
        ) as cursor:
            return (await cursor.fetchone()) is not None
    except Exception:
        return False


async def set_user_incognito_status(user_id: int, enabled: bool) -> bool:
    """Persist incognito (is_isolated) flag for a user across all board profiles."""
    from common.db_pool import safe_begin_immediate, safe_commit, safe_rollback

    val = 1 if enabled else 0
    now_ts = time.time()
    async with db_lock:
        db = await get_pool()
        started = await safe_begin_immediate(db)
        try:
            # safe_begin_immediate may recycle the shared pooled connection on
            # interrupted/orphaned transaction recovery; always re-fetch live pool.
            db = await get_pool()
            cursor = await db.execute(
                "UPDATE Users SET is_isolated = ?, isolation_last_toggle = ? WHERE user_id = ?",
                (val, now_ts, user_id),
            )
            if cursor.rowcount == 0:
                async with db.execute(
                    "SELECT board_id FROM Boards ORDER BY CASE WHEN board_id = 'b' THEN 0 ELSE 1 END LIMIT 1"
                ) as b_cur:
                    b_row = await b_cur.fetchone()
                target_board = b_row[0] if b_row and b_row[0] else "b"
                await db.execute(
                    """
                    INSERT OR IGNORE INTO Users (user_id, board_id, is_isolated, isolation_last_toggle)
                    VALUES (?, ?, ?, ?)
                    """,
                    (user_id, target_board, val, now_ts),
                )
            await safe_commit(db, started)
        except BaseException:
            await safe_rollback(db, started)
            raise

    try:
        import shared_state
        if enabled:
            shared_state.ISOLATED_USERS.add(user_id)
        else:
            shared_state.ISOLATED_USERS.discard(user_id)
    except Exception:
        pass
    return bool(val)


async def apply_incognito_masking(
    posts: List[dict],
    viewer_id: Union[int, str, None] = None,
    isolated_hashes: set[str] | None = None,
) -> List[dict]:
    """Mask persistent anon identity and OP badge on posts authored by incognito (is_isolated) users."""
    if not posts:
        return posts
    if isolated_hashes is None:
        isolated_hashes = await get_isolated_user_hashes()

    viewer_hash = get_user_hash(viewer_id) if viewer_id else None

    def _mask_single(post_obj: dict):
        if not isinstance(post_obj, dict):
            return
        raw_aid = post_obj.get("author_id")
        if raw_aid and raw_aid != "system":
            base_hash = safe_user_hash(raw_aid)
        else:
            base_hash = ""
        if (base_hash and base_hash in isolated_hashes) or post_obj.get("is_isolated"):
            pid = post_obj.get("id") or post_obj.get("post_num") or 0
            post_obj["author_id"] = iso_ephemeral_author_hash(pid, base_hash or "anon")
            stream = post_obj.get("stream") or "ru"
            post_obj["anon_name"] = (
                "Anonymous" if stream == "en" else ("名無し" if stream == "jp" else "Аноним")
            )
            post_obj["is_by_op"] = False
            if viewer_hash and base_hash == viewer_hash:
                post_obj["is_yours"] = True

    for p in posts:
        _mask_single(p)
        if isinstance(p, dict) and p.get("latest_replies"):
            for r in p["latest_replies"]:
                _mask_single(r)
    return posts


class NoParsingFilter(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        if (
            "Data should not be empty" in msg
            or "_SelectorSocketTransport" in msg
            or "_ProactorBasePipeTransport" in msg
            or "WinError 10054" in msg
            or "socket.send() raised exception." in msg
        ):
            return False
        return True


PROXY_URL = os.getenv("PROXY_URL") or os.getenv("HTTPS_PROXY") or None
BOT_VIOLATIONS = defaultdict(int)
IP_WHITELIST = set()  # Сюда можно будет добавлять IP через админку (или пока вручную)
GEO_IP_CLIENT = httpx.AsyncClient(
    timeout=3.0,
    verify=False,
    transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=5),
)
# Применяем фильтр к asyncio
logging.getLogger("asyncio").addFilter(NoParsingFilter())
logging.getLogger("uvicorn.error").addFilter(NoParsingFilter())
BUMP_LIMIT = 600
CAPTCHA_SESSIONS = {}


def verify_captcha_solution(session: dict, captcha_value: str | None, captcha_x: float | None = None, captcha_y: float | None = None) -> bool:
    """Validates user captcha solution against session data. Returns True if valid, False otherwise."""
    if not session or not isinstance(session, dict):
        return False
    mode = session.get("mode")
    if not mode:
        return False
    try:
        if mode == "monkey":
            if captcha_x is None or captcha_y is None:
                return False
            return abs(captcha_x - session["target_x"]) <= 25 and abs(captcha_y - session["target_y"]) <= 25
        elif mode == "bottle":
            val = int(captcha_value or -999)
            final_angle = (session["start_angle"] + val) % 360
            return final_angle < 15 or final_angle > 345
        elif mode == "math":
            return str(session.get("answer")) == str(captcha_value).strip()
        elif mode == "word":
            return str(session.get("word")).strip() == str(captcha_value).strip()
        elif mode in ("escobar", "fan", "spank"):
            return str(captcha_value).strip().lower() == "success"
        elif mode == "find_odd":
            return str(captcha_value).strip() == str(session.get("trap_index")).strip()
        elif mode == "humiliation":
            required = session.get("phrase", "").strip().lower()
            given = (captcha_value or "").strip().lower()
            return bool(required and required == given)
        elif mode == "clock":
            if not captcha_value:
                return False
            user_h, user_m = map(float, str(captcha_value).split(":"))
            target_h = session["target_h"]
            target_m = session["target_m"]
            def angle_diff(a, b):
                diff = abs(a - b) % 360
                return min(diff, 360 - diff)
            return angle_diff(user_h, target_h) <= 15 and angle_diff(user_m, target_m) <= 15
        elif mode == "major":
            return str(captcha_value).strip().lower() == "denounced"
        elif mode == "protocol":
            return str(captcha_value).strip().lower() in ("confessed", "silent_consent")
        elif mode == "can":
            return str(captcha_value).strip().lower() == "opened"
        return False
    except Exception:
        return False
SPAM_WORDS_CACHE: Dict[str, set] = defaultdict(set)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)
URL_PATTERN = re.compile(r'(?<!["\'=])(https?://[^\s<>"\'`\]]+)', re.IGNORECASE)


def _clean_url_and_suffix(full: str):
    delim_match = re.search(
        r"&(?:amp;)?(?:quot|gt|lt|apos|#0*39|#0*38|#x0*27|#X0*27);", full, flags=re.IGNORECASE
    )
    if delim_match:
        url_part = full[: delim_match.start()]
        suffix = full[delim_match.start() :]
    else:
        url_part = full
        suffix = ""

    while url_part:
        if url_part.endswith("&amp;"):
            suffix = "&amp;" + suffix
            url_part = url_part[:-5]
        elif url_part[-1] in ".,;:!?)]}" and not (
            url_part.endswith(")") and "(" in url_part
        ):
            suffix = url_part[-1] + suffix
            url_part = url_part[:-1]
        else:
            break

    return url_part, suffix

XSS_REPLACEMENTS = [
    (re.compile(r"(s)(c)(r)(i)(p)(t)", re.IGNORECASE), r"\1\2\3l\5\6"),
    (re.compile(r"(i)(f)(r)(a)(m)(e)", re.IGNORECASE), r"l\2\3\4\5\6"),
    (
        re.compile(r"(e)(x)(p)(r)(e)(s)(s)(i)(o)(n)", re.IGNORECASE),
        r"\1\2\3l\5\6\7\8\9\10",
    ),
    (re.compile(r"(s)(t)(y)(l)(e)", re.IGNORECASE), r"\1\2\3\4e"),
    (
        re.compile(
            r"\bon(load|error|click|mouse|key|focus|blur|change|submit)",
            re.IGNORECASE,
        ),
        r"0n\1",
    ),
]
BBCODE_REPLACEMENTS = [
    (re.compile(r"\[b\](.*?)\[/b\]", re.DOTALL), r"<b>\1</b>"),
    (re.compile(r"\[i\](.*?)\[/i\]", re.DOTALL), r"<i>\1</i>"),
    (
        re.compile(r"\[h1\](.*?)\[/h1\]", re.DOTALL),
        r'<h3 class="post-heading">\1</h3>',
    ),
    (re.compile(r"\[s\](.*?)\[/s\]", re.DOTALL), r"<s>\1</s>"),
    (re.compile(r"\[u\](.*?)\[/u\]", re.DOTALL), r"<u>\1</u>"),
    (re.compile(r"\[code\](.*?)\[/code\]", re.DOTALL), r"<code>\1</code>"),
    (
        re.compile(r"\[shake\](.*?)\[/shake\]", re.DOTALL),
        r'<span class="effect-shake">\1</span>',
    ),
    (
        re.compile(r"\[rainbow\](.*?)\[/rainbow\]", re.DOTALL),
        r'<span class="effect-rainbow">\1</span>',
    ),
    (
        re.compile(r"\[blur\](.*?)\[/blur\]", re.DOTALL),
        r'<span class="effect-blur">\1</span>',
    ),
]
POST_LINK_PATTERN_CROSS = re.compile(r"&gt;&gt;/([a-z0-9]+)/(\d+)")
POST_LINK_PATTERN = re.compile(r"&gt;&gt;(\d+)")
BTN_PATTERN = re.compile(r"\[btn=([^\]]+)\](.*?)\[/btn\]", re.DOTALL | re.IGNORECASE)
SIZE_PATTERN = re.compile(r"\[size=(\d+)\](.*?)\[/size\]", re.DOTALL)
GLITCH_PATTERN = re.compile(r"\[glitch\](.*?)\[/glitch\]", re.DOTALL)
NEWLINE_PATTERN = re.compile(r"&lt;br\s*/?&gt;", re.IGNORECASE)
CROSS_LINK_PATTERN = re.compile(r">>/([a-z0-9]+)/(\d+)")
REF_LINK_PATTERN = re.compile(r"(>>(\d+))")
SPOILER_PATTERN = re.compile(r"\|\|(.+?)\|\|")
SCRIPT_TAG_PATTERN = re.compile(
    r"<\s*script\b[^>]*>.*?<\s*/\s*script\s*>", flags=re.IGNORECASE | re.DOTALL
)
SCRIPT_SINGLE_TAG_PATTERN = re.compile(r"<\s*script\b[^>]*>", flags=re.IGNORECASE)
EVENT_HANDLER_PATTERN_DOUBLE = re.compile(r'\s+on\w+\s*=\s*".*?"', flags=re.IGNORECASE)
EVENT_HANDLER_PATTERN_SINGLE = re.compile(r"\s+on\w+\s*=\s*'.*?'", flags=re.IGNORECASE)
DANGEROUS_TAGS = ["iframe", "svg", "form", "object", "embed", "link", "a", "style"]
ARCHIVE_LOCKS = defaultdict(asyncio.Lock)
DANGEROUS_TAG_PATTERNS = [
    (
        re.compile(
            rf"<\s*{tag}\b[^>]*>.*?<\s*/\s*{tag}\s*>", flags=re.IGNORECASE | re.DOTALL
        ),
        re.compile(rf"<\s*{tag}\b[^>]*>", flags=re.IGNORECASE),
    )
    for tag in DANGEROUS_TAGS
]


class NewPost(BaseModel):
    text: str = Field(..., max_length=20000)
    reply_to: Optional[int] = None


class BytesUploadFile:
    """Обертка для байтов, имитирующая UploadFile для функции process_and_upload."""

    def __init__(self, data: bytes, filename: str, content_type: str):
        self.file = io.BytesIO(data)
        self.filename = filename
        self.content_type = content_type
        self.size = len(data)

    async def read(self, size: int = -1) -> bytes:
        return self.file.read(size)

    async def seek(self, offset: int):
        self.file.seek(offset)

    async def close(self):
        pass


ANIME_COMMAND_MAP = {
    "fap": get_nsfw_anime_image,
    "hent": get_nsfw_anime_image,
    "hentai": get_nsfw_anime_image,
    "hentay": get_nsfw_anime_image,
    "nsfw": get_nsfw_anime_image,
    "ecchi": get_nsfw_anime_image,
    "ero": get_nsfw_anime_image,
    "lewd": get_nsfw_anime_image,
    "neko": get_neko_nsfw_image,
    "hneko": get_neko_nsfw_image,
    "неко": get_neko_nsfw_image,
    "yuri": get_yuri_image,
    "юри": get_yuri_image,
    "ahegao": get_ahegao_image,
    "ахегао": get_ahegao_image,
    "oppai": get_oppai_image,
    "оппай": get_oppai_image,
    "boobs": get_oppai_image,
    "сиськи": get_oppai_image,
    "paizuri": get_oppai_image,
    "ass": get_ass_thigh_image,
    "жопа": get_ass_thigh_image,
    "thigh": get_ass_thigh_image,
    "чулки": get_ass_thigh_image,
    "pantsu": get_ass_thigh_image,
    "панцу": get_ass_thigh_image,
    "maid": get_maid_bikini_image,
    "горничная": get_maid_bikini_image,
    "bikini": get_maid_bikini_image,
    "бикини": get_maid_bikini_image,
    "milf": get_milf_image,
    "милфа": get_milf_image,
    "trap": get_femboy_image,
    "трап": get_femboy_image,
    "femboy": get_femboy_image,
    "фембой": get_femboy_image,
    "succubus": get_succubus_image,
    "суккуб": get_succubus_image,
    "gatari": get_monogatari_image,
    "monogatari": get_monogatari_image,
    "furry": get_furry_image,
    "furri": get_furry_image,
    "fure": get_furry_image,
    "фурри": get_furry_image,
    "фуре": get_furry_image,
    "фурре": get_furry_image,
    "фури": get_furry_image,
    "waifu": get_random_anime_image,
    "вайфу": get_random_anime_image,
    "art": get_random_anime_image,
    "арт": get_random_anime_image,
    "animepic": get_random_anime_image,
    "анимепик": get_random_anime_image,
}

_ANIME_KEYS_SORTED = sorted(ANIME_COMMAND_MAP.keys(), key=len, reverse=True)
_ANIME_CMDS_PATTERN = "|".join(re.escape(k) for k in _ANIME_KEYS_SORTED)
RE_ANIME_STACK = re.compile(
    rf"(?<![A-Za-z0-9_.:/\-])/({_ANIME_CMDS_PATTERN})(?:@\w+)?(?:(\d+)|(?:\s+(\d+)))?(?=\s|$)", re.IGNORECASE
)


def _resize_image_if_needed(image_bytes: bytes) -> bytes:
    MAX_DIMENSION_SUM = 10000
    MAX_ASPECT_RATIO = 20.0
    MAX_FILE_SIZE_BYTES = 9.5 * 1024 * 1024
    if not image_bytes:
        return image_bytes
    header = image_bytes[:12]
    is_media_format = (
        b"ftyp" in header
        or header.startswith(b"\x1a\x45\xdf\xa3")
        or header.startswith(b"GIF8")
    )
    if is_media_format:
        return image_bytes
    try:
        input_size = len(image_bytes)
        with PilImage.open(io.BytesIO(image_bytes)) as img:
            width, height = img.size
            format_original = img.format
            if getattr(img, "is_animated", False):
                return image_bytes

            needs_resize_dims = (
                (width + height > MAX_DIMENSION_SUM)
                or (width / height > MAX_ASPECT_RATIO)
                or (height / width > MAX_ASPECT_RATIO)
            )
            if not needs_resize_dims and input_size <= MAX_FILE_SIZE_BYTES:
                if format_original == "PNG" and input_size > 5 * 1024 * 1024:
                    pass
                else:
                    if format_original in ["JPEG", "PNG", "WEBP"]:
                        return image_bytes
                    output_buffer = io.BytesIO()
                    save_fmt = "JPEG"
                    save_img = img
                    if img.mode in ("RGBA", "LA", "P"):
                        save_img = img.convert("RGB")
                    save_img.save(output_buffer, format=save_fmt, quality=95)
                    return output_buffer.getvalue()

            img = img.convert("RGB")
            new_width, new_height = width, height
            if width + height > MAX_DIMENSION_SUM:
                scale_factor = MAX_DIMENSION_SUM / (width + height)
                new_width = int(width * scale_factor)
                new_height = int(height * scale_factor)
            if new_width / new_height > MAX_ASPECT_RATIO:
                new_width = int(new_height * MAX_ASPECT_RATIO)
            elif new_height / new_width > MAX_ASPECT_RATIO:
                new_height = int(new_width * MAX_ASPECT_RATIO)
            if new_width != width or new_height != height:
                img = img.resize(
                    (max(1, new_width), max(1, new_height)), PilImage.LANCZOS
                )
            quality = 95
            output_buffer = io.BytesIO()
            img.save(output_buffer, format="JPEG", quality=quality)
            current_size = output_buffer.tell()
            while current_size > MAX_FILE_SIZE_BYTES and quality > 10:
                output_buffer.seek(0)
                output_buffer.truncate(0)
                if quality < 60:
                    img = img.resize(
                        (int(img.width * 0.85), int(img.height * 0.85)),
                        PilImage.LANCZOS,
                    )
                quality -= 10
                img.save(output_buffer, format="JPEG", quality=quality)
                current_size = output_buffer.tell()
            return output_buffer.getvalue()
    except Exception:
        return image_bytes


async def _fetch_image_safe_redirects(
    session: Any,
    start_url: str,
    proxy: str | None,
    max_redirects: int = 5,
) -> tuple[bytes, int] | int | str | None:
    """Fetch image bytes with SSRF validation on every redirect hop and response safety checks."""
    current_url = start_url
    for _ in range(max_redirects + 1):
        if not await asyncio.to_thread(is_safe_url, current_url):
            return "UNSAFE_URL"
        async with session.get(
            current_url, allow_redirects=False, proxy=proxy
        ) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location") or response.headers.get("location")
                if not location:
                    return None
                next_url = urljoin(current_url, location)
                if not await asyncio.to_thread(is_safe_url, next_url):
                    return "UNSAFE_URL"
                current_url = next_url
                continue
            if response.status == 200:
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type or "application/json" in content_type:
                    return "ABORT"
                data = await response.read()
                if data.strip().startswith(b"<") and b"<html" in data[:200].lower():
                    return "ABORT"
                if len(data) > 49.5 * 1024 * 1024:
                    return "ABORT"
                if len(data) > 0:
                    return data, len(data)
                return None
            if response.status in (403, 406):
                return response.status
            return None
    return None


async def _download_image_with_proxy(
    url: str, timeout: int = 90, depth: int = 0
) -> tuple[bytes, int] | None:
    if depth > 3:
        return None
    if not url or not isinstance(url, str) or not await asyncio.to_thread(is_safe_url, url):
        return None
    import socket
    from urllib.parse import urlparse
    import aiohttp

    current_proxy = None
    try:
        from japanese_translator import get_dynamic_proxy_url

        current_proxy = await asyncio.to_thread(get_dynamic_proxy_url)
    except ImportError:
        import traceback; traceback.print_exc()
    timeout_config = aiohttp.ClientTimeout(
        total=timeout, connect=30, sock_connect=30, sock_read=timeout
    )
    parsed = urlparse(url)
    domain_l = (parsed.netloc or "").lower()
    scheme = parsed.scheme or "https"
    if "gelbooru" in domain_l:
        referer = "https://gelbooru.com/"
    elif "konachan.net" in domain_l:
        referer = "https://konachan.net/"
    elif "konachan" in domain_l:
        referer = "https://konachan.com/"
    elif "yande.re" in domain_l:
        referer = "https://yande.re/"
    elif "danbooru" in domain_l or "donmai.us" in domain_l:
        referer = "https://danbooru.donmai.us/"
    elif "aibooru" in domain_l:
        referer = "https://aibooru.online/"
    elif "safebooru" in domain_l:
        referer = "https://safebooru.org/"
    elif "nekobot" in domain_l:
        referer = "https://nekobot.xyz/"
    elif "nekos.best" in domain_l:
        referer = "https://nekos.best/"
    elif "pic.re" in domain_l:
        referer = "https://pic.re/"
    elif "e621" in domain_l or "e926" in domain_l:
        referer = "https://e621.net/"
    else:
        referer = f"{scheme}://{parsed.netloc}/"

    bot_headers = {
        "User-Agent": "DvachBot/2.0 (imageboard telegram bot; contact: admin@tgach.top)",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Referer": referer,
    }
    browser_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Referer": referer,
    }
    use_browser = False
    for attempt in range(2):
        headers = browser_headers if use_browser else bot_headers
        connector = aiohttp.TCPConnector(
            family=socket.AF_INET, ssl=_NO_VERIFY_SSL, force_close=True
        )
        try:
            async with aiohttp.ClientSession(
                timeout=timeout_config,
                headers=headers,
                connector=connector,
                trust_env=False,
            ) as session:
                try:
                    result = await _fetch_image_safe_redirects(session, url, current_proxy)
                    if isinstance(result, tuple):
                        return result
                    if result in ("UNSAFE_URL", "ABORT"):
                        return None
                    if result in (403, 406) and not use_browser and attempt == 0:
                        use_browser = True
                        continue
                except (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError, asyncio.TimeoutError, OSError):
                    if current_proxy:
                        result = await _fetch_image_safe_redirects(session, url, None)
                        if isinstance(result, tuple):
                            return result
                        if result in ("UNSAFE_URL", "ABORT"):
                            return None
        except Exception:
            continue
    return None



class TMAAuthRequest(BaseModel):
    initData: str

class BottleSendRequest(BaseModel):
    post_num: int
    text: str


class HardBanRequest(BaseModel):
    post_num: int
    scope: str = "current"


class HardWipeRequest(BaseModel):
    post_num: int


class LockdownRequest(BaseModel):
    enabled: bool


class OpModRequest(BaseModel):
    post_num: int
    action: str


class ReactionRequest(BaseModel):
    post_num: int
    emoji: str


class SpamWordRequest(BaseModel):
    board_id: str
    word: str


class NeuroToggleRequest(BaseModel):
    enabled: bool


class NeuroScannerConfigRequest(BaseModel):
    enabled: bool
    interval: int


class NeuroForceRequest(BaseModel):
    board_id: str
    mode: str
    stream: str = "ru"


class SystemAnnouncementRequest(BaseModel):
    text: str


class SystemSettingRequest(BaseModel):
    key: str
    value: str


class StreamChangeRequest(BaseModel):
    stream: str


class ReportPost(BaseModel):
    post_num: int
    reason: str
    category: str


class AdminAction(BaseModel):
    post_num: int


class PollVote(BaseModel):
    post_num: int
    option_index: int


class PostNumsRequest(BaseModel):
    post_nums: List[int]


class TokenAuth(BaseModel):
    token: str


class FavouriteThreads(BaseModel):
    thread_ids: List[int]


class ShadowBanRequest(BaseModel):
    target: str
    post_num: int
    duration: int
    scope: str = "current"


class LiftBanRequest(BaseModel):
    user_id: int
    board_id: str
    ban_type: str


class AdminEndlessRequest(BaseModel):
    thread_id: str
    endless: bool


class BoardBannerRequest(BaseModel):
    board_id: str
    image_url: str
    link_url: str


class AdminInspectRequest(BaseModel):
    post_num: int


class AdminPinRequest(BaseModel):
    thread_id: str
    pinned: bool


class AdminTrollRequest(BaseModel):
    ip: str
    mode: str = "gzip"  # gzip, html, xml, js, slow
    duration: int = 8640000  # По дефолту сутки


class AdminRestoreRequest(BaseModel):
    thread_id: str


class MoveThreadRequest(BaseModel):
    thread_id: str
    target_board: str


class ImportRequestModel(BaseModel):
    url: str = Field(..., max_length=500)
    board_id: str = Field(..., max_length=20)
    comment: str = Field(..., max_length=500)


class FeedbackRequestModel(BaseModel):
    category: str = Field(..., max_length=50)
    contact: Optional[str] = Field("", max_length=100)
    message: str = Field(..., max_length=3000)


SYSTEM_LOGS = deque(maxlen=100)
import asyncio
import logging

SITE_SPAM_RULES = {
    "text": {
        "max_repeats": 4,
        "window_sec": 15,
        "max_per_window": 7,
        "penalty_seconds": 300,
    },
    "files": {
        "max_repeats": 3,
        "window_sec": 60,
        "max_per_window": 12,
        "penalty_seconds": 600,
    },
}
BOARD_VERSIONS = defaultdict(lambda: time.time())
THREAD_VERSIONS = defaultdict(lambda: time.time())
site_spam_tracker = defaultdict(
    lambda: defaultdict(lambda: {"last_texts": deque(maxlen=5), "timestamps": []})
)
ROLE_HIERARCHY = {
    "user": 0,  # Обычный анон (постинг)
    "janitor": 1,  # Дворник (удаление постов, закрытие репортов)
    "mod": 2,  # Модератор (баны, теневые баны, закреп тредов)
    "admin": 3,  # Админ (вайп, смена ролей, настройки, полный доступ)
}


def check_perm(user: dict, required_role: str) -> bool:
    """
    Проверяет, достаточно ли прав у пользователя для действия.
    Возвращает True/False.
    """
    if not user:
        return False
    if user.get("id") in ADMIN_IDS:
        return True
    user_role = user.get("role", "user")
    # Неизвестная роль ПОЛЬЗОВАТЕЛЯ -> уровень 0, самый низкий. Это верно:
    # неопознанная роль не должна давать прав.
    user_level = ROLE_HIERARCHY.get(user_role, 0)
    # А вот неизвестная ТРЕБУЕМАЯ роль раньше тоже давала 0, и условие
    # user_level >= 0 выполнялось для кого угодно. То есть опечатка в имени
    # роли на любом из 18 вызовов молча ОТКЛЮЧАЛА бы проверку, пропуская
    # обычных пользователей в админское действие. Отказ по умолчанию.
    # Сегодня это ничего не меняет: все запрашиваемые роли (janitor, mod,
    # admin) в ROLE_HIERARCHY есть, проверено по всем вызовам.
    if required_role not in ROLE_HIERARCHY:
        logger.error(
            "check_perm: неизвестная роль %r, доступ запрещён. "
            "Известные роли: %s", required_role, sorted(ROLE_HIERARCHY)
        )
        return False
    return user_level >= ROLE_HIERARCHY[required_role]


async def check_and_punish_site_spam(
    board_id: str, user_id: int, text: str, files: list, t
):
    clean_text = text.strip()
    if clean_text in {"🎲", "🎰", "🏀", "⚽", "🎯", "🎳"}:
        await apply_regular_mute(user_id, board_id, 60)
        log_system_event(
            f"🎲 AUTO-MUTE (Site): User {user_id} muted for 1 min (Casino spam) on /{board_id}/"
        )

        phrases = t("casino_phrases", ["No casino allowed."])
        if not isinstance(phrases, list):
            phrases = [phrases]
        phrase = random.choice(phrases)

        raise HTTPException(
            status_code=400, detail=t("casino_ban_message").format(phrase)
        )
    user_history = site_spam_tracker[board_id][user_id]
    now = time.time()

    # 1. Text Spam check
    text_violation = False
    if clean_text:
        window = SITE_SPAM_RULES["text"]["window_sec"]
        user_history["timestamps"] = [
            t_val
            for t_val in user_history.get("timestamps", [])
            if t_val > now - window
        ]
        user_history["timestamps"].append(now)
        user_history["last_texts"].append(clean_text)

        if len(user_history["timestamps"]) >= SITE_SPAM_RULES["text"]["max_per_window"]:
            text_violation = True
        elif len(user_history["last_texts"]) >= SITE_SPAM_RULES["text"]["max_repeats"]:
            if len(set(user_history["last_texts"])) == 1:
                text_violation = True

    if text_violation:
        user_history["timestamps"] = []
        user_history["last_texts"].clear()
        penalty = SITE_SPAM_RULES["text"]["penalty_seconds"]
        await apply_regular_mute(user_id, board_id, penalty)
        raise HTTPException(
            status_code=429,
            detail=f"🚫 Обнаружен спам! Вы получили мут на {penalty // 60} минут.",
        )

    # 2. Files/Images Spam check
    if files:
        if "last_file_hashes" not in user_history:
            from collections import deque

            user_history["last_file_hashes"] = deque(maxlen=10)
            user_history["file_timestamps"] = []

        file_hashes = []
        import hashlib

        for img in files:
            try:
                await img.seek(0)
                content = await img.read()
                await img.seek(0)
                if content:
                    h = hashlib.sha256(content).hexdigest()
                    file_hashes.append(h)
            except Exception:
                import traceback; traceback.print_exc()

        if file_hashes:
            file_window = SITE_SPAM_RULES.get("files", {}).get("window_sec", 60)
            user_history["file_timestamps"] = [
                t_val
                for t_val in user_history["file_timestamps"]
                if t_val > now - file_window
            ]

            file_violation = False
            for h in file_hashes:
                user_history["file_timestamps"].append(now)
                user_history["last_file_hashes"].append(h)

            max_files = SITE_SPAM_RULES.get("files", {}).get("max_per_window", 12)
            max_repeats = SITE_SPAM_RULES.get("files", {}).get("max_repeats", 3)

            if len(user_history["file_timestamps"]) >= max_files:
                file_violation = True
            elif len(user_history["last_file_hashes"]) >= max_repeats:
                last_hashes = list(user_history["last_file_hashes"])[-max_repeats:]
                if len(set(last_hashes)) == 1:
                    file_violation = True

            if file_violation:
                user_history["file_timestamps"] = []
                user_history["last_file_hashes"].clear()
                penalty = SITE_SPAM_RULES.get("files", {}).get("penalty_seconds", 600)
                await apply_regular_mute(user_id, board_id, penalty)
                raise HTTPException(
                    status_code=429,
                    detail=f"🚫 Обнаружен спам картинками! Вы получили мут на {penalty // 60} минут.",
                )


async def captcha_cleanup_task():
    while True:
        await asyncio.sleep(600)
        try:
            now = time.time()
            expired = [k for k, v in CAPTCHA_SESSIONS.items() if v["expires"] < now]
            for k in expired:
                del CAPTCHA_SESSIONS[k]
            if expired:
                logger.info(f"🧹 [Captcha] Cleaned {len(expired)} expired sessions.")
        except Exception as e:
            logger.error(f"⚠️ Captcha cleanup error: {e}", exc_info=True)


async def site_spam_cleanup_task():
    while True:
        await asyncio.sleep(3600)
        try:
            logger.info("🧹 [Site] Cleaning spam tracker memory...")
            now = time.time()
            for board_id in list(site_spam_tracker.keys()):
                board_data = site_spam_tracker[board_id]
                inactive_users = [
                    uid
                    for uid, hist in board_data.items()
                    if not hist["timestamps"] or (now - hist["timestamps"][-1] > 3600)
                ]
                for uid in inactive_users:
                    del board_data[uid]
                if not board_data:
                    del site_spam_tracker[board_id]
            logger.info("✅ [Site] Spam tracker cleaned.")
        except Exception as e:
            logger.error(f"⚠️ Error cleaning site spam tracker: {e}", exc_info=True)


async def shadow_cleanup_task():
    while True:
        await asyncio.sleep(3600)
        try:
            if int(time.time()) % 21600 < 3700:
                logger.info("🧹 [Shadow] Cleaning old shadow posts...")
                await cleanup_shadow_posts_db(hours=24)
            if len(KNOWN_IPS) > 10000:
                KNOWN_IPS.clear()
            if len(BOT_VIOLATIONS) > 5000:
                logger.info(
                    f"🧹 [Firewall] Pruning memory... (Tracking {len(BOT_VIOLATIONS)} IPs)"
                )
                BOT_VIOLATIONS.clear()
                now = time.time()
                expired_bans = [ip for ip, exp in IP_BAN_LIST.items() if exp < now]
                for ip in expired_bans:
                    del IP_BAN_LIST[ip]
                logger.info("✅ [Firewall] Memory cleaned.")
        except Exception as e:
            logger.error(f"⚠️ Maintenance task error: {e}", exc_info=True)


def get_user_id_from_session(request: Request) -> str:
    user = request.session.get("user")
    if user and user.get("id"):
        return str(user["id"])
    return get_real_ip(request)


async def notify_admins(bot: Bot, text: str):
    """
    Рассылает уведомления админам.
    Устойчива к блокировкам и лимитам (FloodWait).
    """
    blocked_admins = []
    for admin_id in list(ADMIN_IDS):
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
            await asyncio.sleep(0.05)
        except TelegramRetryAfter as e:
            delay = float(getattr(e, "retry_after", 5) or 5) + 1.0
            logger.warning(
                f"⏳ FloodWait {delay}s при отправке админу {admin_id}"
            )
            await asyncio.sleep(delay)
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
            except TelegramForbiddenError:
                logger.warning(f"❌ Админ {admin_id} заблокировал бота при повторе!")
                blocked_admins.append(admin_id)
            except TelegramBadRequest as e:
                logger.warning(f"⚠️ TelegramBadRequest при повторной отправке админу {admin_id}: {e}")
            except Exception as e:
                logger.error(f"⚠️ Ошибка повторной доставки админу {admin_id}: {e}", exc_info=True)
        except TelegramForbiddenError:
            logger.warning(
                f"❌ Админ {admin_id} заблокировал бота! Сообщение не доставлено."
            )
            blocked_admins.append(admin_id)
        except TelegramBadRequest as e:
            logger.warning(f"⚠️ TelegramBadRequest при отправке админу {admin_id}: {e}")
        except Exception as e:
            logger.error(f"⚠️ Ошибка доставки админу {admin_id}: {e}", exc_info=True)

    # Never mutate global ADMIN_IDS on transient telegram send failures
    for b_admin in blocked_admins:
        logger.warning(f"Admin {b_admin} has blocked bot or was unreachable via Telegram.")


limiter = Limiter(key_func=get_user_id_from_session, config_filename=os.devnull)
signer = TimestampSigner(SECRET_KEY)


def generate_negative_id(token: str) -> int:
    hash_val = hashlib.sha256(token.encode()).hexdigest()
    val = int(hash_val[:8], 16)
    return -(val % 2147483647) - 1


class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, set[WebSocket]] = defaultdict(set)
        self.ip_counts: Dict[str, int] = defaultdict(int)

    async def connect(
        self, websocket: WebSocket, board_id: str, mode: str, stream: str
    ):
        client_ip = get_real_ip(websocket)

        self.ip_counts[client_ip] += 1

        if self.ip_counts[client_ip] > 20:
            self.ip_counts[client_ip] -= 1
            if self.ip_counts[client_ip] <= 0:
                self.ip_counts.pop(client_ip, None)
            logger.warning(f"⛔ WS Limit Reached for {client_ip}")
            try:
                await websocket.close(code=1008)
            except Exception:
                pass
            return

        try:
            await websocket.accept()
        except Exception:
            self.ip_counts[client_ip] -= 1
            if self.ip_counts[client_ip] <= 0:
                self.ip_counts.pop(client_ip, None)
            try:
                await websocket.close()
            except Exception:
                pass
            return

        logger.info(f"🔌 WS Connect: {client_ip} | Board: {board_id}")
        key = f"{board_id}/{mode}/{stream}"
        self.active_connections[key].add(websocket)

        if self.ip_counts[client_ip] == 1:
            v_logger.info(f"[LIVE] {client_ip} | Started session")

        websocket.state_client_ip = client_ip

    def disconnect(self, websocket: WebSocket, board_id: str, mode: str, stream: str):
        key = f"{board_id}/{mode}/{stream}"
        if key in self.active_connections:
            self.active_connections[key].discard(websocket)
            if not self.active_connections[key]:
                del self.active_connections[key]

        if hasattr(websocket, "state_client_ip"):
            ip = getattr(websocket, "state_client_ip")
            try:
                del websocket.state_client_ip
            except AttributeError:
                pass
            if self.ip_counts.get(ip, 0) > 0:
                self.ip_counts[ip] -= 1
            if self.ip_counts.get(ip, 0) <= 0:
                v_logger.info(f"[EXIT] {ip}")
                self.ip_counts.pop(ip, None)

    async def broadcast_post_update(self, post_data: dict):
        enriched_list = _convert_and_enrich_posts([post_data])
        try:
            await enrich_extra_data(enriched_list, is_ru=True)
        except Exception as enrich_err:
            logger.debug(f"broadcast_post_update enrich skipped: {enrich_err}")
            await apply_incognito_masking(enriched_list)
        _strip_public_author_ids(enriched_list)
        enriched = enriched_list[0]

        message = orjson.dumps({"event_type": "update", "post": enriched}).decode(
            "utf-8"
        )

        board_id = post_data.get("board_id")
        targets = [
            f"{board_id}/threads/ru",
            f"{board_id}/threads/en",
            f"{board_id}/threads/jp",
            f"{board_id}/chat/ru",
            f"{board_id}/chat/en",
            f"{board_id}/chat/jp",
            "overboard/threads/ru",
            "overboard/threads/en",
            "overboard/threads/jp",
            "overboard/chat/ru",
            "overboard/chat/en",
            "overboard/chat/jp",
        ]

        tasks = [
            self._safe_send(conn, message, key)
            for key in targets
            if key in self.active_connections
            for conn in self.active_connections[key]
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def broadcast_system_event(
        self, event_type: str, post_num: int, board_id: str
    ):
        message = orjson.dumps(
            {"event_type": event_type, "post_num": post_num, "board_id": board_id}
        ).decode("utf-8")

        targets = [
            f"{board_id}/threads/ru",
            f"{board_id}/threads/en",
            f"{board_id}/threads/jp",
            f"{board_id}/chat/ru",
            f"{board_id}/chat/en",
            f"{board_id}/chat/jp",
            "overboard/threads/ru",
            "overboard/threads/en",
            "overboard/threads/jp",
            "overboard/chat/ru",
            "overboard/chat/en",
            "overboard/chat/jp",
        ]

        tasks = []
        for key in targets:
            if key in self.active_connections:
                for conn in self.active_connections[key]:
                    tasks.append(self._safe_send(conn, message, key))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _safe_send(self, connection: WebSocket, message: str, key: str):
        try:
            await asyncio.wait_for(connection.send_text(message), timeout=2.0)
        except Exception:
            try:
                parts = key.split("/", 2)
                if len(parts) == 3:
                    self.disconnect(connection, parts[0], parts[1], parts[2])
                else:
                    if key in self.active_connections:
                        self.active_connections[key].discard(connection)
                        if not self.active_connections[key]:
                            del self.active_connections[key]
                    if hasattr(connection, "state_client_ip"):
                        ip = getattr(connection, "state_client_ip")
                        try:
                            del connection.state_client_ip
                        except AttributeError:
                            pass
                        if self.ip_counts.get(ip, 0) > 0:
                            self.ip_counts[ip] -= 1
                        if self.ip_counts.get(ip, 0) <= 0:
                            v_logger.info(f"[EXIT] {ip}")
                            self.ip_counts.pop(ip, None)
            except Exception:
                pass
            try:
                await connection.close()
            except Exception:
                pass

    async def broadcast_post(self, post_data: dict, board_id: str, pre_enriched: bool = False):
        if post_data.get("is_shadow"):
            return
        stream = post_data.get("stream", "ru")
        is_thread = post_data.get("thread_id") is not None
        if pre_enriched:
            enriched_list = [post_data]
        else:
            enriched_list = _convert_and_enrich_posts([post_data])
            try:
                await enrich_extra_data(enriched_list, is_ru=True)
            except Exception as enrich_err:
                logger.debug(f"broadcast_post enrich skipped: {enrich_err}")
                await apply_incognito_masking(enriched_list)
        _strip_public_author_ids(enriched_list)
        enriched_post = enriched_list[0]

        if "content" not in enriched_post or not isinstance(
            enriched_post["content"], dict
        ):
            enriched_post["content"] = {}

        if "post_num" in enriched_post:
            enriched_post["id"] = enriched_post.pop("post_num")
        pid = enriched_post.get("id")
        tid = enriched_post.get("thread_id")
        enriched_post["is_op_post"] = bool(pid and tid and pid == tid)
        message_bytes = orjson.dumps(enriched_post)
        message_str = message_bytes.decode("utf-8")
        if not message_str:
            return
        target_mode = "threads" if is_thread else "chat"
        key = f"{board_id}/{target_mode}/{stream}"
        overboard_key = f"overboard/{target_mode}/{stream}"
        targets = [key, overboard_key]
        for k in targets:
            if k in self.active_connections:
                connections = list(self.active_connections[k])
                if not connections:
                    continue
                chunk_size = 50
                connections_list = list(connections)
                for i in range(0, len(connections_list), chunk_size):
                    chunk = connections_list[i : i + chunk_size]
                    tasks = []
                    for connection in chunk:
                        tasks.append(self._safe_send(connection, message_str, k))
                    await asyncio.gather(*tasks)
                    await asyncio.sleep(0.01)
        if "admin_feed/feed/ru" in self.active_connections:
            admin_conns = list(self.active_connections["admin_feed/feed/ru"])
            admin_tasks = [
                self._safe_send(ac, message_str, "admin_feed/feed/ru")
                for ac in admin_conns
            ]
            if admin_tasks:
                await asyncio.gather(*admin_tasks, return_exceptions=True)


manager = ConnectionManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = []

    def startup_mark(label: str, started_at: float | None = None) -> float:
        now = time.perf_counter()
        if started_at is None:
            print(f"[site-startup] {label}", flush=True)
        else:
            print(
                f"[site-startup] {label} ({(now - started_at) * 1000:.0f}ms)",
                flush=True,
            )
        return now

    startup_mark("lifespan begin")
    step_started = startup_mark("create_pool begin")
    await create_pool()
    startup_mark("create_pool done", step_started)
    step_started = startup_mark("initialize_database begin")
    await initialize_database()
    startup_mark("initialize_database done", step_started)
    step_started = startup_mark("sync_boards begin")
    await sync_boards_with_config(BOARD_CONFIG)
    startup_mark("sync_boards done", step_started)
    step_started = startup_mark("load approved boards begin")
    async with get_db_connection() as conn:
        async with conn.execute(
            "SELECT board_id, name, description FROM Boards WHERE is_approved = 1"
        ) as cursor:
            async for row in cursor:
                bid, bname, bdesc = row
                if bid not in BOARD_CONFIG:
                    BOARD_CONFIG[bid] = {"name": bname, "description": bdesc}
    startup_mark("load approved boards done", step_started)
    step_started = startup_mark("load board banners begin")
    async with get_db_connection() as conn:
        async with conn.execute("SELECT board_id, banner_data FROM Boards") as cursor:
            async for row in cursor:
                bid, bdata = row
                if bid in BOARD_CONFIG and bdata:
                    try:
                        BOARD_CONFIG[bid]["banner_data"] = json.loads(bdata)
                    except Exception:
                        pass
    startup_mark("load board banners done", step_started)
    if not FILE_UPLOADER_BOT_TOKEN or not FILE_STORAGE_CHANNEL_ID:
        raise ValueError(
            "Missing FILE_UPLOADER_BOT_TOKEN or FILE_STORAGE_CHANNEL_ID in .env"
        )
    try:
        step_started = startup_mark("file uploader bot begin")
        from aiogram.client.session.aiohttp import AiohttpSession
        file_uploader_bot = (
            Bot(token=FILE_UPLOADER_BOT_TOKEN, session=AiohttpSession(proxy=PROXY_URL))
            if PROXY_URL
            else Bot(token=FILE_UPLOADER_BOT_TOKEN)
        )
        app.state.file_uploader_bot = file_uploader_bot
        startup_mark("file uploader bot done", step_started)

        # Инициализируем пул ботов заранее (улучшение UX).
        # Это предотвратит задержку при обработке первого поста пользователем.
        if global_bot_pool:
            step_started = startup_mark("global bot pool init begin")
            logger.info("INFO:     Preloading Bot Pool...")
            global_bot_pool.init_pool()
            startup_mark("global bot pool init done", step_started)

    except Exception as e:
        logger.critical(f"🔥 BOT INIT FAILED: {e}. Uploads will fail!")
        app.state.file_uploader_bot = None
    step_started = startup_mark("background tasks begin")
    FastAPICache.init(InMemoryBackend(), prefix="fastapi-cache")
    app.state.broadcast_queue = asyncio.Queue(maxsize=1000)
    db_task = spawn_task(queue_listener(manager))
    ws_task = spawn_task(websocket_broadcaster(app.state.broadcast_queue, manager))
    spam_task = spawn_task(site_spam_cleanup_task())
    cache_cleanup_task = spawn_task(site_cache_cleanup_task())
    mtproto_task = spawn_task(mtproto_cleanup_task())
    shadow_task = spawn_task(shadow_cleanup_task())
    captcha_task = spawn_task(captcha_cleanup_task())
    tagging_task = None
    if SITE_TAGGING_WORKER_ENABLED:
        tagging_task = spawn_task(tagging_loop())
    else:
        logger.info(
            "INFO:     Site tagging worker disabled (SITE_TAGGING_WORKER_ENABLED=false); bot tagging_loop remains authoritative."
        )
    maintenance_task = None
    if SITE_DB_MAINTENANCE_ENABLED:
        maintenance_task = spawn_task(db_maintenance_task())
    else:
        logger.info(
            "INFO:     Site DB maintenance disabled; bot/database maintenance remains authoritative."
        )
    # hf_batch_loop disabled (HF mirroring retired)
    batcher_task = None
    from site_tgach.neuro_poster import NeuroManager

    neuro_manager = NeuroManager(app.state.file_uploader_bot)
    random_index_task = spawn_task(refresh_random_indexes())
    app.state.neuro_manager = neuro_manager

    async def neuro_loop():
        from site_tgach.neuro_poster import POSTING_INTERVALS

        await asyncio.sleep(30)
        while True:
            try:
                val = await get_system_setting("neuro_enabled")
                is_enabled = val == "true"
                if not is_enabled:
                    await asyncio.sleep(60)
                    continue
                min_wait = POSTING_INTERVALS.get("min", 120)
                max_wait = POSTING_INTERVALS.get("max", 300)
                wait_time = random.randint(min_wait, max_wait)
                await asyncio.sleep(wait_time)
                val_now = await get_system_setting("neuro_enabled")
                if val_now == "true":
                    await neuro_manager.run_cycle()
            except Exception as e:
                logger.error(f"Neuro loop crash: {e}", exc_info=True)
                await asyncio.sleep(60)

    if app.state.file_uploader_bot:
        backup_task = spawn_task(backup_loop(app.state.file_uploader_bot))
    else:
        backup_task = None
    neuro_task = spawn_task(neuro_loop())
    mirror_task = spawn_task(process_mirror_queue())
    sim_task = spawn_task(process_import_queue(app.state.broadcast_queue))
    scanner_task = spawn_task(scanner_loop(app.state))
    tor_task = spawn_task(update_tor_nodes_task())
    startup_mark("background tasks done", step_started)
    try:
        tasks = [
            task
            for task in (
                db_task,
                ws_task,
                spam_task,
                cache_cleanup_task,
                shadow_task,
                maintenance_task,
                neuro_task,
                batcher_task,
                backup_task,
                mirror_task,
                captcha_task,
                tagging_task,
                sim_task,
                scanner_task,
                mtproto_task,
                random_index_task,
                tor_task,
            )
            if task is not None
        ]
    except UnboundLocalError:
        import traceback; traceback.print_exc()
    logger.info("INFO:     System started.")
    startup_mark("lifespan ready")
    try:
        yield
    finally:
        logger.info("INFO:     Shutting down...")
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if global_bot_pool:
            await global_bot_pool.close_all()
        try:
            await app.state.file_uploader_bot.session.close()
        except Exception:
            import traceback; traceback.print_exc()
        shutdown_image_executors()
        await close_internal_file_bots()
        await close_all_mtproto_clients()
        if GLOBAL_HTTP_SESSION and not GLOBAL_HTTP_SESSION.closed:
            await GLOBAL_HTTP_SESSION.close()
        if GLOBAL_PROXY_HTTP_SESSION and not GLOBAL_PROXY_HTTP_SESSION.closed:
            await GLOBAL_PROXY_HTTP_SESSION.close()

        if not GEO_IP_CLIENT.is_closed:
            await GEO_IP_CLIENT.aclose()
        if GEOIP_READER:
            try:
                await asyncio.to_thread(GEOIP_READER.close)
            except Exception:
                import traceback; traceback.print_exc()

        logger.info("💾 Сброс данных из WAL на диск (TRUNCATE)...")
        try:
            await wal_checkpoint_truncate()
            logger.info("✅ WAL успешно сброшен и усечен.")
        except Exception as e:
            logger.warning(f"⚠️ Ошибка при сбросе WAL: {e}")

        await close_pool()


app = FastAPI(
    lifespan=lifespan,
    default_response_class=ORJSONResponse,
    docs_url=None,
    redoc_url=None,
)
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.responses import PlainTextResponse, Response


@app.middleware("http")
async def country_cookie_middleware(request: Request, call_next):
    if request.url.path.startswith(("/static", "/files", "/ws", "/api")):
        return await call_next(request)

    response = await call_next(request)

    if "user_country" not in request.cookies:
        try:
            client_ip = get_real_ip(request)
            country = await get_country_by_ip(client_ip)
            response.set_cookie(
                key="user_country",
                value=country,
                max_age=3600,
                httponly=False,
                samesite="lax",
            )
        except Exception:
            pass

    return response


class BlockBadBots:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.blocked_agents = [
            "bytespider",
            "claudebot",
            "semrushbot",
            "dotbot",
            "mj12bot",
            "ahrefsbot",
            "gptbot",
            "ccbot",
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        user_agent = headers.get(b"user-agent", b"").decode("latin-1").lower()
        if any(bot in user_agent for bot in self.blocked_agents):
            response = Response("Go away, bot.", status_code=403)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


app.add_middleware(BlockBadBots)


class LimitUploadSize:
    def __init__(self, app: ASGIApp, max_upload_size: int) -> None:
        self.app = app
        self.max_upload_size = max_upload_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = scope.get("headers", [])
        content_length = dict(content_length).get(b"content-length")
        if content_length is not None:
            try:
                if int(content_length) > self.max_upload_size:
                    response = Response(
                        "File too large (Request Entity Too Large)", status_code=413
                    )
                    await response(scope, receive, send)
                    return
            except (ValueError, TypeError):
                import traceback; traceback.print_exc()

        await self.app(scope, receive, send)


app.add_middleware(LimitUploadSize, max_upload_size=250 * 1024 * 1024)


@app.middleware("http")
async def custom_access_log_middleware(request: Request, call_next):
    IGNORED_PREFIXES = [
        "/api/server/pulse",
        "/api/updates/",
        "/api/captcha/status",
        "/api/global_announcement",
        "/api/bottle/count",
        "/static/img/mascot",
        "/static/",
        "/favicon.ico",
        "/logger/",
    ]

    path = request.url.path
    if any(path.startswith(prefix) for prefix in IGNORED_PREFIXES) or any(
        x in path for x in ["wp-", ".php", ".xml"]
    ):
        return await call_next(request)

    client_ip = get_real_ip(request)

    # 1. Фиксация нового посетителя (Вход)
    if client_ip not in KNOWN_IPS:
        KNOWN_IPS.add(client_ip)
        try:
            country = await get_country_by_ip(client_ip)
        except Exception:
            country = "XX"
        v_logger.info(f"[ENTER] {client_ip} ({country})")

    # 2. Определение человекочитаемого действия
    action = f"{request.method} {path}"  # Дефолт

    if path == "/":
        action = "Main page"
    elif "/res/" in path:
        match = re.search(r"/([a-z0-9]+)/res/(\d+)", path)
        if match:
            action = f"Reading /{match.group(1)}/ #{match.group(2)}"
    elif path.endswith("/threads/"):
        board = path.split("/")[1]
        action = f"Browsing /{board}/"
    elif path.startswith("/overboard/"):
        action = "Overboard"
    elif path.startswith("/api/post/"):
        target = path.rsplit("/", 1)[-1]
        if request.method == "POST":
            action = f"POST /api/post/{target}"
        else:
            action = f"{request.method} post API /{target}/"

    start_time = time.time()
    try:
        response = await call_next(request)
    except Exception:
        v_logger.info(f"[DO] {client_ip} | {action} -> 500")
        if request.method == "POST" and path.startswith("/api/post/"):
            logger.exception(
                "site_post_unhandled_exception method=%s path=%s content_length=%s",
                request.method,
                path,
                request.headers.get("content-length", "-"),
            )
        raise
    v_logger.info(f"[DO] {client_ip} | {action} -> {response.status_code}")
    if response.status_code == 403:
        logger.warning(
            f"🚫 403 FORBIDDEN: IP={client_ip} Path={request.url.path} UA={request.headers.get('user-agent')}"
        )
    process_time = (time.time() - start_time) * 1000
    if request.method == "POST" and path.startswith("/api/post/"):
        logger.info(
            "site_post_http method=%s path=%s status=%s duration_ms=%.0f content_length=%s",
            request.method,
            path,
            response.status_code,
            process_time,
            request.headers.get("content-length", "-"),
        )
    client_ip = get_real_ip(request)

    status_code = response.status_code
    if path.startswith("/files/") and status_code < 400:
        return response
    if status_code >= 400:
        logger.info(f"[{client_ip}] {request.method} {request.url.path} -> {status_code} ({process_time:.0f}ms)")
    elif logger.isEnabledFor(logging.DEBUG):
        logger.debug(f"[{client_ip}] {request.method} {request.url.path} -> {status_code} ({process_time:.0f}ms)")
    return response


def clean_zalgo(text: str) -> str:
    """
    Удаляет чрезмерное количество комбинируемых символов (Zalgo),
    чтобы текст не ломал верстку.
    """
    if not text:
        return ""
    count = 0
    clean_chars = []
    for char in text:
        if unicodedata.category(char) == "Mn":
            count += 1
            if count > 4:
                continue
        else:
            count = 0
        clean_chars.append(char)
    return "".join(clean_chars)


REQUEST_FLOOD_TRACKER = defaultdict(list)
LOCAL_DIAGNOSTIC_IPS = {"127.0.0.1", "::1", "localhost"}
SITE_HEALTH_PATHS = {"/health", "/healthz", "/site_healthz"}


def is_bot_by_headers(request: Request) -> bool:
    """
    Анализирует заголовки, чтобы отличить живого анона от скрейпера.
    Возвращает True, если запрос похож на автоматизированный скрипт.
    """
    ua = request.headers.get("user-agent", "").lower()
    referer = request.headers.get("referer", "")
    accept_lang = request.headers.get("accept-language", "")
    path = request.url.path

    # 0. Легитимные поисковые краулеры (Googlebot, Applebot, YandexBot и т.д.)
    if is_legitimate_crawler(ua):
        return False

    # 1. Список явных библиотек для автоматизации
    bot_uas = [
        "python-requests",
        "aiohttp",
        "httpx",
        "curl",
        "wget",
        "go-http-client",
        "libwww-perl",
        "python-urllib",
        "art-grabber",
    ]
    if any(bot in ua for bot in bot_uas):
        return True

    # 3. Самая эффективная проверка для API (рулетки и прочее)
    # Когда человек нажимает на кнопку на сайте, браузер ВСЕГДА шлет заголовок 'Referer'.
    # Боты-скрейперы обычно запрашивают /api/ напрямую без этого заголовка.
    # Мы не трогаем /static/, но проверяем /api/
    if path.startswith("/api/") and not referer:
        sec_fetch_site = request.headers.get("sec-fetch-site", "").lower()
        if sec_fetch_site not in ("same-origin", "same-site"):
            return True

    # 4. Проверка на 'живого человека'
    # Браузер любого анона (даже с включенным VPN) передает язык (accept-language).
    # Простые скрипты его не передают.
    if not accept_lang and not path.startswith(("/static/", "/favicon.ico")):
        return True

    return False


_BLACKLIST_SET: set[str] = set()
_BLACKLIST_RAW_PREV: str = ""
_WHITELIST_SET: set[str] = set()
_WHITELIST_RAW_PREV: str = ""

def get_blacklist_set(raw: str) -> set[str]:
    global _BLACKLIST_SET, _BLACKLIST_RAW_PREV
    if raw != _BLACKLIST_RAW_PREV:
        _BLACKLIST_SET = {x.strip() for x in raw.split(",") if x.strip()}
        _BLACKLIST_RAW_PREV = raw
    return _BLACKLIST_SET

def get_whitelist_set(raw: str) -> set[str]:
    global _WHITELIST_SET, _WHITELIST_RAW_PREV
    if raw != _WHITELIST_RAW_PREV:
        _WHITELIST_SET = {x.strip() for x in raw.split(",") if x.strip()}
        _WHITELIST_RAW_PREV = raw
    return _WHITELIST_SET

@app.middleware("http")
async def ddos_guard_middleware(request: Request, call_next):
    # 1. Сначала получаем IP
    client_ip = get_real_ip(request)
    path = request.url.path
    request.state.client_ip = client_ip

    if path in SITE_HEALTH_PATHS or client_ip in LOCAL_DIAGNOSTIC_IPS:
        return await call_next(request)

    # 2. Потом проверяем черный список
    blacklist_raw = await get_setting_cached("ip_blacklist") or ""
    if blacklist_raw and client_ip in get_blacklist_set(blacklist_raw):
        return Response("Banned by AI security", status_code=403)

    # 1. Проверка белого списка (кэшированная настройка из БД)
    whitelist_raw = await get_setting_cached("ip_whitelist") or ""
    if whitelist_raw and client_ip in get_whitelist_set(whitelist_raw):
        return await call_next(request)

    # 2. Ручной троллинг (если ты добавил IP в список через админку)
    if client_ip in IP_TROLL_CONFIG:
        ua = request.headers.get("user-agent", "")
        if is_legitimate_crawler(ua) or is_whitelisted_well_known(path):
            del IP_TROLL_CONFIG[client_ip]
        elif IP_TROLL_CONFIG[client_ip]["expires"] > time.time():
            cfg = IP_TROLL_CONFIG[client_ip]
            # ПРОВЕРКА ЛИМИТА: Если ловушки полные, просто блокируем
            if ACTIVE_TROLL_CONNS >= MAX_TROLL_CONNS:
                return Response("Too many requests", status_code=429)

            m = cfg["mode"]
            if m == "gzip":
                return StreamingResponse(
                    managed_troll_generator(gzip_bomb_generator()),
                    media_type="application/x-gzip",
                    headers={"Content-Encoding": "gzip"},
                )
            if m == "html":
                return StreamingResponse(
                    managed_troll_generator(html_depth_charge_generator()),
                    media_type="text/html",
                )
            if m == "xml":
                return StreamingResponse(
                    managed_troll_generator(xml_tarpit_generator()),
                    media_type="application/xml",
                )
            if m == "js":
                return StreamingResponse(
                    managed_troll_generator(js_infinite_stream_generator()),
                    media_type="application/javascript",
                )
            if m == "slow":
                return StreamingResponse(
                    managed_troll_generator(slow_death_generator()),
                    media_type="text/plain",
                )
        else:
            del IP_TROLL_CONFIG[client_ip]

    # 3. Проверка существующего бана в памяти (IP_BAN_LIST)
    if client_ip in IP_BAN_LIST:
        if IP_BAN_LIST[client_ip] > time.time():
            if ACTIVE_TROLL_CONNS >= MAX_TROLL_CONNS:
                return Response("Banned", status_code=403)
            return StreamingResponse(
                managed_troll_generator(slow_death_generator()),
                media_type="text/plain",
                status_code=200,
            )
        else:
            del IP_BAN_LIST[client_ip]

    # 4. Умная фильтрация ботов и флуда
    # Не проверяем флуд для статических файлов, чтобы не банить анонов за загрузку стилей/картинок
    if not path.startswith(("/static/", "/files/", "/favicon.ico")):
        now = time.time()

        # Разделяем логику лимитов: для ботов — жестко, для людей — мягко.
        is_suspicious = is_bot_by_headers(request)

        flood_key = f"{client_ip}|{request.method}|{path}"

        # Авто-очистка трекера при переполнении (защита RAM)
        if len(REQUEST_FLOOD_TRACKER) > 10000:
            expired_keys = [
                k for k, ts_list in list(REQUEST_FLOOD_TRACKER.items())
                if not ts_list or now - ts_list[-1] >= 5
            ]
            for k in expired_keys:
                REQUEST_FLOOD_TRACKER.pop(k, None)
            if len(REQUEST_FLOOD_TRACKER) > 10000:
                oldest_keys = sorted(
                    REQUEST_FLOOD_TRACKER.keys(),
                    key=lambda k: REQUEST_FLOOD_TRACKER[k][-1] if REQUEST_FLOOD_TRACKER[k] else 0.0,
                )
                for k in oldest_keys[: len(oldest_keys) // 5]:
                    REQUEST_FLOOD_TRACKER.pop(k, None)

        history = REQUEST_FLOOD_TRACKER[flood_key]
        REQUEST_FLOOD_TRACKER[flood_key] = [t for t in history if now - t < 5]
        REQUEST_FLOOD_TRACKER[flood_key].append(now)

        # ЛОГИКА НАКАЗАНИЯ:
        # Если это выявленный БОТ (по заголовкам) -> лимит 3 запроса за 5 секунд.
        # Если это АНОН (нормальные заголовки) -> лимит 15 запросов за 5 секунд.

        limit_count = 3 if is_suspicious else 30

        if len(REQUEST_FLOOD_TRACKER[flood_key]) > limit_count:
            # Наказываем: Бан на 12 часов + Gzip-бомба
            IP_BAN_LIST[client_ip] = now + 43200

            reason = "Header pattern match" if is_suspicious else "Flood detected"
            log_system_event(f"🔨 AUTO-BAN: {client_ip} ({reason} on {path})")

            del REQUEST_FLOOD_TRACKER[flood_key]

            # Скармливаем боту Gzip-бомбу (10МБ нулей, сжатых до 10КБ).
            # При распаковке скрипты на Python/JS часто вылетают по памяти.
            filename = f"error_log_{secrets.token_hex(4)}.gz"
            if ACTIVE_TROLL_CONNS >= MAX_TROLL_CONNS:
                return Response("Flood detected", status_code=429)
            return StreamingResponse(
                managed_troll_generator(gzip_bomb_generator()),
                media_type="application/x-gzip",
                headers={
                    "Content-Encoding": "gzip",
                    "Content-Disposition": format_content_disposition("attachment", filename),
                },
            )

    # 5. Проверка через внешнюю функцию безопасности (check_ddos)
    if check_ddos(client_ip):
        logger.warning(f"⛔ DDOS BLACKLISTED: {client_ip}")
        return Response("Forbidden", status_code=403)

    # Если всё хорошо — пропускаем запрос дальше
    response = await call_next(request)
    return response


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    req_proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
    is_https = req_proto == "https"

    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    if is_https:
        response.headers["Strict-Transport-Security"] = (
            "max-age=63072000; includeSubDomains; preload"
        )
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    csp_parts = [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' https://www.youtube.com https://cdn.jsdelivr.net",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: https: blob:",
        "media-src 'self' https: blob:",
        "connect-src 'self' https: wss:" if is_https else "connect-src 'self' http: https: ws: wss:",
        "frame-src 'self' https://www.youtube.com",
    ]
    if is_https:
        csp_parts.append("upgrade-insecure-requests")
    response.headers["Content-Security-Policy"] = "; ".join(csp_parts) + ";"

    return response


app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
site_root = os.path.dirname(os.path.abspath(__file__))


class CachedStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        clean_path = path.split("?")[0]
        resp = await super().get_response(clean_path, scope)
        if clean_path.lstrip("/").lower() == "sw.js":
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
        return resp

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
        return resp


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    fav_path = os.path.join(site_root, "static", "favicon.ico")
    if os.path.exists(fav_path):
        return FileResponse(
            fav_path,
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )
    return Response(status_code=404)


@app.get("/{path:path}/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon.png", include_in_schema=False)
async def apple_touch_icon_proxy(path: str = ""):
    icon_path = os.path.join(site_root, "static", "icons", "icon-192.png")
    if os.path.exists(icon_path):
        return FileResponse(
            icon_path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )
    return Response(status_code=404)


class AdminDeleteAfterRequest(BaseModel):
    thread_id: str
    post_num: int


class ToggleBlurRequest(BaseModel):
    post_num: int


app.mount(
    "/static",
    CachedStaticFiles(directory=os.path.join(site_root, "static")),
    name="static",
)
templates = Jinja2Templates(directory=os.path.join(site_root, "templates"))
templates.env.globals["static_version"] = "10.14"
# Wave 10: Active-vs-quiet board nav ordering (30d activity); quiet boards stay 100% accessible by URL.
ACTIVE_BOARD_ORDER = (
    "b",
    "sex",
    "a",
    "po",
    "int",
    "vg",
    "v",
    "ai",
    "news",
    "meta",
    "thread",
)
QUIET_BOARD_KEYS = frozenset({
    "au",
    "biz",
    "bunker",
    "fa",
    "fit",
    "h",
    "me",
    "mu",
    "sci",
    "soc",
    "tech",
    "tv",
    "vt",
    "wh40k",
    "x",
})
templates.env.globals["active_board_order"] = ACTIVE_BOARD_ORDER
templates.env.globals["quiet_board_keys"] = tuple(sorted(QUIET_BOARD_KEYS))
app.state.templates = templates

from site_tgach.stats_api import router as stats_v2_router
app.include_router(stats_v2_router)


@app.get("/robots.txt", response_class=Response)
async def robots_txt(request: Request):
    from common.config import SITE_PUBLIC_BASE_URL
    base_url = (SITE_PUBLIC_BASE_URL or str(request.base_url)).rstrip("/")
    parsed_host = (urlparse(base_url).hostname or request.url.hostname or "tgach.top")
    content = rf"""#
#  _______  ___    _   ___ _  _ 
# |_   _| \/  _\  /_\ / __| || |
#   | | | |/ _ \ / _ \ (__| __ |
#   |_| |_/_/ \_/_/ \_\___|_||_|
#
#  HUMANS ALLOWED. ROBOTS CONTROLLED.
#

# --- GLOBAL RULES ---
User-agent: *
Allow: /
Disallow: /admin/
Disallow: /api/
Disallow: /auth/
Disallow: /login
Disallow: /my/
Disallow: /favourites/
Disallow: /history/
Disallow: /search
Disallow: /tv/random
Disallow: /img/random
Disallow: /*?*

# --- YANDEX ---
User-agent: Yandex
Allow: /
Disallow: /admin/
Disallow: /api/
Disallow: /search
Clean-param: sort /
Clean-param: boards /
Crawl-delay: 5

# --- GOOGLE ---
User-agent: Googlebot
Allow: /
Disallow: /*?sort=
Disallow: /*?boards=
Crawl-delay: 5

# --- OTHER GOOD BOTS ---
User-agent: Bingbot
Allow: /
User-agent: DuckDuckBot
Allow: /
User-agent: Applebot
Allow: /
User-agent: Amazonbot
Allow: /

# --- BAD BOTS ---
User-agent: GPTBot
Disallow: /
User-agent: ChatGPT-User
Disallow: /
User-agent: CCBot
Disallow: /
User-agent: anthropic-ai
Disallow: /
User-agent: Claude-Web
Disallow: /
User-agent: Google-Extended
Disallow: /
User-agent: FacebookBot
Disallow: /
User-agent: Bytespider
Disallow: /
User-agent: MJ12bot
Disallow: /
User-agent: AhrefsBot
Disallow: /
User-agent: SemrushBot
Disallow: /
User-agent: DotBot
Disallow: /

Sitemap: {base_url}/sitemap.xml
Host: {parsed_host}
"""
    return Response(content=content, media_type="text/plain")


def _is_direct_loopback_request(request: Request | None) -> bool:
    if request is None:
        return False
    headers = request.headers
    if (
        headers.get("x-forwarded-for")
        or headers.get("cf-connecting-ip")
        or headers.get("x-real-ip")
    ):
        return False
    client_host = getattr(request.client, "host", None) if getattr(request, "client", None) else None
    return client_host in ("127.0.0.1", "::1")


@app.get("/health", include_in_schema=False)
@app.get("/healthz", include_in_schema=False)
@app.get("/site_healthz", include_in_schema=False)
async def site_healthz(request: Request = None):
    db_ok = False
    db_error = None
    try:
        db = await get_pool()
        if db:
            async with db.execute("SELECT 1") as cursor:
                await cursor.fetchone()
            db_ok = True
    except Exception as exc:
        db_error = str(exc)

    status_code = 200 if db_ok else 503

    if not _is_direct_loopback_request(request):
        return JSONResponse(
            {
                "status": "ok" if db_ok else "error",
                "db_ok": db_ok,
            },
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

    process_data = {"pid": os.getpid()}
    if psutil:
        try:
            proc = psutil.Process(os.getpid())
            mem = proc.memory_info()
            process_data.update(
                {
                    "rss_mb": round(getattr(mem, "rss", 0) / 1024 / 1024, 2),
                    "vms_mb": round(getattr(mem, "vms", 0) / 1024 / 1024, 2),
                    "threads": proc.num_threads(),
                }
            )
        except Exception as exc:
            process_data["error"] = str(exc)
    if db_error is not None:
        process_data["db_error"] = db_error

    status_str = "ok" if db_ok else "degraded"

    return JSONResponse(
        {
            "status": status_str,
            "db_ok": db_ok,
            "pid": os.getpid(),
            "ts": round(time.time(), 3),
            "process": process_data,
            "runtime": {
                "active_connections": sum(
                    len(s) for s in manager.active_connections.values()
                ),
                "connection_keys": len(manager.active_connections),
                "request_flood_tracker": len(REQUEST_FLOOD_TRACKER),
                "ip_bans": len(IP_BAN_LIST),
                "known_ips": len(KNOWN_IPS),
            },
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/sitemap.xml", response_class=XMLResponse)
@cache(expire=3600)
async def sitemap_xml(request: Request):
    from xml.sax.saxutils import escape as xml_escape
    from common.config import SITE_PUBLIC_BASE_URL

    base_url = (SITE_PUBLIC_BASE_URL or "https://tgach.top").rstrip("/")
    # Статичные страницы
    static_pages = [
        "",
        "/rules/",
        "/about/",
        "/faq/",
        "/archive/threads/",
        "/archive/chat/",
        "/useful/",
        "/tags/",
    ]

    now_date = datetime.now().strftime("%Y-%m-%d")
    xml_content = ['<?xml version="1.0" encoding="UTF-8"?>']
    xml_content.append('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">')

    # 1. Добавляем статику
    for page in static_pages:
        loc = xml_escape(f"{base_url}{page}")
        xml_content.append(
            f"  <url><loc>{loc}</loc><lastmod>{now_date}</lastmod><changefreq>daily</changefreq></url>"
        )

    # 2. Добавляем индексы досок
    for board_id in BOARD_CONFIG:
        bid_q = urllib.parse.quote(str(board_id), safe="")
        xml_content.append(
            f"  <url><loc>{xml_escape(f'{base_url}/{bid_q}/')}</loc><lastmod>{now_date}</lastmod><changefreq>always</changefreq></url>"
        )
        xml_content.append(
            f"  <url><loc>{xml_escape(f'{base_url}/{bid_q}/catalog/')}</loc><lastmod>{now_date}</lastmod><changefreq>hourly</changefreq></url>"
        )

    # 3. Добавляем живые треды (последние 15 000) — JOIN по thread_id/post_num, а не op_id (author_id)!
    db = await get_pool()
    try:
        query = """
            SELECT t.board_id, t.thread_id, t.last_updated_at, p.content
            FROM Threads t
            LEFT JOIN Posts p ON p.post_num = CAST(t.thread_id AS INTEGER)
            WHERE COALESCE(p.is_shadow, 0) = 0 AND COALESCE(t.is_archived, 0) = 0
            ORDER BY t.last_updated_at DESC LIMIT 15000
        """
        async with db.execute(query) as cursor:
            async for row in cursor:
                bid, tid, ts, content_json = row
                try:
                    mod_date = datetime.fromtimestamp(float(ts or 0)).strftime("%Y-%m-%d")
                except (ValueError, TypeError, OSError):
                    mod_date = now_date
                bid_q = urllib.parse.quote(str(bid or ""), safe="")
                tid_q = urllib.parse.quote(str(tid or ""), safe="")
                if not bid_q or not tid_q:
                    continue
                loc = xml_escape(f"{base_url}/{bid_q}/res/{tid_q}.html")
                url_str = f"  <url>\n    <loc>{loc}</loc>\n    <lastmod>{mod_date}</lastmod>\n    <changefreq>hourly</changefreq>"

                if content_json:
                    try:
                        content = json.loads(content_json)
                        if isinstance(content, dict) and "files" in content and not content.get("is_censored"):
                            for f in content["files"][:2]:
                                if isinstance(f, dict) and f.get("type") in ["image", "photo", "sticker"]:
                                    orig_fid = str(f.get("original_file_id") or "").strip()
                                    if not orig_fid:
                                        continue
                                    file_url = xml_escape(f"{base_url}/files/{urllib.parse.quote(orig_fid, safe='')}")
                                    url_str += f"\n    <image:image><image:loc>{file_url}</image:loc></image:image>"
                    except Exception as parse_err:
                        logger.debug("Sitemap post content parse skipped for %s/%s: %s", bid, tid, parse_err)

                url_str += "\n  </url>"
                xml_content.append(url_str)
    except Exception as e:
        logger.error(f"Sitemap threads error: {e}", exc_info=True)

    # 4. Добавляем популярные теги (для SEO трафика по запросам картинок)
    try:
        popular_tags = await get_recent_tags_summary(limit_files=5000, top_n=500)
        for tag_name, _ in popular_tags:
            raw_tag = re.sub(r"[\r\n\t]+", " ", str(tag_name or "")).strip()
            if not raw_tag or len(raw_tag) > 100:
                continue
            safe_tag = urllib.parse.quote(raw_tag.replace(" ", "-"), safe="-_~")
            if not safe_tag:
                continue
            loc = xml_escape(f"{base_url}/tags/{safe_tag}")
            xml_content.append(
                f"  <url><loc>{loc}</loc><lastmod>{now_date}</lastmod><changefreq>weekly</changefreq></url>"
            )
    except Exception as e:
        logger.error(f"Sitemap tags error: {e}", exc_info=True)

    # 5. Добавляем архив газеты (последние 90 дней)
    from datetime import timedelta

    for d_offset in range(90):
        d = (datetime.now() - timedelta(days=d_offset)).strftime("%Y-%m-%d")
        xml_content.append(
            f"  <url><loc>{xml_escape(f'{base_url}/newspaper/{d}')}</loc><lastmod>{d}</lastmod><changefreq>daily</changefreq></url>"
        )

    xml_content.append("</urlset>")
    return "\n".join(xml_content)


@app.get("/ads.txt", include_in_schema=False)
async def ads_txt():
    return Response(content="# No ads here. Go away.", media_type="text/plain")


@app.middleware("http")
async def global_data_middleware(request: Request, call_next):
    if not request.url.path.startswith(("/static", "/ws", "/api")):
        try:
            announcement = await get_setting_cached("global_announcement")
            request.state.global_announcement = announcement
        except Exception:
            request.state.global_announcement = ""
        try:
            lock = await get_setting_cached("lockdown_enabled")
            request.state.is_lockdown = lock == "true"
        except Exception:
            request.state.is_lockdown = False
        user = request.session.get("user")
        if user:
            request.state.user_hash = get_user_hash(user["id"])
        else:
            guest_id = getattr(request.state, "guest_id", 0)
            if not guest_id:
                raw_token = request.cookies.get("guest_token")
                if raw_token:
                    try:
                        token_uns = signer.unsign(raw_token, max_age=31536000).decode()
                        guest_id = generate_negative_id(token_uns)
                    except Exception:
                        pass
            request.state.user_hash = get_user_hash(guest_id) if guest_id else ""
    return await call_next(request)


@app.get("/.env", include_in_schema=False)
@app.get("/wp-login.php", include_in_schema=False)
@app.get("/admin/phpmyadmin", include_in_schema=False)
@app.get("/autodiscover/autodiscover.json", include_in_schema=False)
@app.get("/owa/auth/logon.aspx", include_in_schema=False)
async def bot_trap(request: Request):
    """Ловушка для мамкиных хакеров."""
    ip = get_real_ip(request)
    IP_BAN_LIST[ip] = time.time() + 86400
    logger.warning(f"🪤 BOT TRAPPED: {ip} tried to access sensitive paths. Banned.")
    return Response("Nice try, script kiddie.", status_code=418)


@app.middleware("http")
async def guest_identification_middleware(request: Request, call_next):
    if request.url.path.startswith("/ws/") or request.url.path.startswith("/static"):
        return await call_next(request)
    raw_token = request.cookies.get("guest_token")
    token = None
    is_new = False
    if raw_token:
        try:
            token = signer.unsign(raw_token, max_age=31536000).decode()
        except BadSignature:
            token = None
    if not token:
        token = secrets.token_hex(32)
        is_new = True
    request.state.guest_id = generate_negative_id(token)
    request.state.guest_token = token
    response = await call_next(request)
    if is_new:
        signed_token = signer.sign(token).decode()
        response.set_cookie(
            key="guest_token",
            value=signed_token,
            max_age=31536000,
            httponly=True,
            samesite="lax",
        )
    return response


@app.middleware("http")
async def access_control_middleware(request: Request, call_next):
    if request.url.path.startswith("/ws/"):
        return await call_next(request)
    allowed_prefixes = ("/login", "/auth/token", "/api/tma_auth", "/static", "/favicon.ico")
    if request.url.path.startswith(allowed_prefixes):
        return await call_next(request)
    user = request.session.get("user")
    if SITE_ACCESS_MODE == "PRIVATE" and not user:
        return RedirectResponse(url="/login", status_code=303)
    return await call_next(request)


@app.middleware("http")
async def language_middleware(request: Request, call_next):
    try:
        host = request.headers.get("host", "").lower()

        # Жесткая привязка домена к языку/потоку
        forced_stream = None

        if "tgchan.top" in host:
            domain_lang = "en"
            site_name = "TGCHAN"
            forced_stream = "en"
        elif "tgach.top" in host:
            domain_lang = "ru"
            site_name = "ТГАЧ"
            forced_stream = "ru"
        # Сохраняем старую логику для других доменов/localhost
        elif "tgchan.jp" in host:
            domain_lang = "jp"
            site_name = "TGCHAN (JP)"
        else:
            domain_lang = "ru"
            site_name = "ТГАЧ"

        # Если домен жестко задает поток - используем его, иначе смотрим куки
        if forced_stream:
            lang = forced_stream
            stream = forced_stream
            # Форсируем stream в запросе, чтобы БД-фильтры сработали автоматически
            request.state.stream = forced_stream
        else:
            user_lang_cookie = request.cookies.get("stream")
            lang = (
                user_lang_cookie
                if user_lang_cookie in ["ru", "en", "jp"]
                else domain_lang
            )
            if ENABLE_MULTILANG:
                stream = lang
            else:
                stream = "ru"

        request.state.lang = lang
        request.state.site_name = site_name
        request.state.t = get_t(lang)
        request.state.stream = stream

        protocol = (
            "https"
            if request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto") == "https"
            else "http"
        )
        request.state.canonical_url = f"{protocol}://{host}{request.url.path}"

        request.state.host_ru = "tgach.top"
        request.state.host_en = "tgchan.top"

    except Exception:
        request.state.lang = "ru"
        request.state.t = get_t("ru")
        request.state.stream = "ru"
        request.state.site_name = "ТГАЧ"
    if request.url.path.startswith("/static/"):
        try:
            return await call_next(request)
        except Exception as e:
            logger.warning("⚠️ Static request exception", exc_info=e)
            return PlainTextResponse("Internal Server Error", status_code=500)
    if request.url.path.startswith("/ws/"):
        try:
            return await call_next(request)
        except Exception as e:
            logger.warning("⚠️ WebSocket request exception", exc_info=e)
            return PlainTextResponse("Internal Server Error", status_code=500)
    try:
        response = await call_next(request)
        return response
    except (Exception, getattr(__builtins__, "BaseExceptionGroup", Exception)) as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        err_msg = str(e)
        err_type = type(e).__name__
        if (
            isinstance(e, asyncio.CancelledError)
            or "No response returned" in err_msg
            or "connection closed" in err_msg.lower()
            or "clientdisconnect" in err_msg.lower()
            or "taskgroup" in err_msg.lower()
            or "exceptiongroup" in err_type.lower()
            or "cancelled" in err_msg.lower()
        ):
            return Response("OK", status_code=200)
        logger.warning(f"⚠️ Handled request exception: {err_type}: {err_msg[:100]}", exc_info=e)
        return Response("Request processing error", status_code=500)


async def custom_rate_limit_handler(request: Request, exc: RateLimitExceeded):
    msg = "Анон, чет хуйню ты написал, подумай секунд 10 и попробуй еще раз."
    return ORJSONResponse(status_code=429, content={"detail": msg})


app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, custom_rate_limit_handler)
def _is_https_request(scope: Scope) -> tuple[bool, bool]:
    """Return (is_https, has_x_forwarded_proto) for HTTP/WebSocket scopes."""
    headers = scope.get("headers") or ()
    has_xfp = False
    xfp_https = False
    for key, value in headers:
        if key.lower() == b"x-forwarded-proto":
            has_xfp = True
            proto = value.decode("latin-1").split(",", 1)[0].strip().lower()
            if proto == "https":
                xfp_https = True
            break
    is_https = scope.get("scheme") == "https" or xfp_https
    return is_https, has_xfp


class ProxyAwareSessionMiddleware(SessionMiddleware):
    """Align session cookie Secure flag with actual HTTPS / X-Forwarded-Proto."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await super().__call__(scope, receive, send)
            return

        is_https, _has_xfp = _is_https_request(scope)
        cookie_prefix = f"{self.session_cookie}=".encode("latin-1")

        async def _send_with_proto_secure(message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", ()))
                updated = False
                for idx, (k, v) in enumerate(raw_headers):
                    if k.lower() == b"set-cookie" and v.lstrip().startswith(cookie_prefix):
                        has_secure = bool(re.search(rb";\s*secure\b", v, re.IGNORECASE))
                        if is_https and not has_secure:
                            raw_headers[idx] = (k, v + b"; secure")
                            updated = True
                        elif not is_https and has_secure:
                            cleaned = re.sub(rb";\s*secure\b", b"", v, flags=re.IGNORECASE)
                            raw_headers[idx] = (k, cleaned)
                            updated = True
                if updated:
                    message = {**message, "headers": raw_headers}
            await send(message)

        await super().__call__(scope, receive, _send_with_proto_secure)


IS_PRODUCTION = os.getenv("SITE_URL", "").startswith("https")
app.add_middleware(
    ProxyAwareSessionMiddleware,
    secret_key=SECRET_KEY,
    same_site="lax",
    https_only=IS_PRODUCTION,
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["*"])


@app.exception_handler(404)
async def custom_404_handler(request: Request, exc):
    path = request.url.path.lower()
    client_ip = get_real_ip(request)
    user_agent = request.headers.get("user-agent", "")

    # 0. СЛУЖЕБНЫЕ RFC-ПУТИ (WHITELISTED_WELL_KNOWN)
    # robots.txt, sitemap.xml, /.well-known/(apple-app-site-association|assetlinks.json|security.txt)
    # НИ ПРИ КАКИХ УСЛОВИЯХ не должны триггерить бот-ловушку!
    if is_whitelisted_well_known(path):
        if "apple-app-site-association" in path or "assetlinks.json" in path:
            return JSONResponse({}, status_code=404)
        return templates.TemplateResponse(
            request=request,
            name="error.jinja2",
            context={
                "request": request,
                "status_code": 404,
                "detail": "Страница не найдена",
            },
            status_code=404,
        )

    # 1. БЕЛЫЙ СПИСОК (Файлы и треды) - для предотвращения ложных срабатываний
    is_safe_path = (
        path.endswith(
            (
                ".png",
                ".jpg",
                ".jpeg",
                ".webp",
                ".gif",
                ".mp4",
                ".webm",
                ".mov",
                ".mkv",
                ".css",
                ".js",
                ".map",
                ".ico",
                ".svg",
                ".woff",
                ".woff2",
                ".ttf",
                ".json",
                ".html",
            )
        )
        or "/res/" in path
        or "/img/" in path
        or "/files/" in path
        or "/static/" in path
    )

    if is_safe_path:
        return Response(status_code=404)

    # 2. ПРОВЕРКА НА БОТА-СКАНЕРА ЧЕРЕЗ SECURITY ENGINE
    is_bot = should_trap_bot(path, user_agent=user_agent)

    if is_bot:
        # Loopback probes (local QA/healthchecks) must never slow-ban the tunnel or poison trap registries
        _norm_ip = str(client_ip or "").strip().lower()
        if _norm_ip.startswith("[") and _norm_ip.endswith("]"):
            _norm_ip = _norm_ip[1:-1]
        _is_loopback = _norm_ip in ("127.0.0.1", "::1", "localhost")
        if not _is_loopback and _norm_ip:
            try:
                import ipaddress as _ipaddress
                _is_loopback = _ipaddress.ip_address(_norm_ip).is_loopback
            except ValueError:
                _is_loopback = False
        if _is_loopback:
            return Response(status_code=404)

        BOT_VIOLATIONS[client_ip] += 1

        # АВТО-ЗАХВАТ: Регистрация в реестре троллинга на 24 часа
        troll_mode = "gzip" if (".env" in path or "config" in path) else "slow"
        IP_TROLL_CONFIG[client_ip] = {
            "mode": troll_mode,
            "expires": time.time() + 86400,
        }

        log_system_event(
            f"🪤 AUTO-TRAP: {client_ip} triggered bot-filter on {path}. Penalty: {troll_mode.upper()} for 24h"
        )
        return await honey_pot_troll(request)

    return templates.TemplateResponse(
        request=request,
        name="error.jinja2",
        context={
            "request": request,
            "status_code": 404,
            "detail": "Страница не найдена",
        },
        status_code=404,
    )


@app.exception_handler(500)
async def custom_500_handler(request: Request, exc):
    exc_name = type(exc).__name__
    exc_str = str(exc)
    is_client_abort = any(
        err in exc_name or err in exc_str
        for err in ("LocalProtocolError", "CancelledError", "ClientDisconnect", "ConnectionResetError")
    )
    if is_client_abort:
        logger.info(
            "Stream or client connection closed normally (%s) on %s %s",
            exc_name,
            request.method,
            request.url.path,
        )
        return Response(status_code=499 if "Client" in exc_name else 200)

    logger.exception(
        "site_error_500 method=%s path=%s content_length=%s",
        request.method,
        request.url.path,
        request.headers.get("content-length", "-"),
        exc_info=exc,
    )
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"status": "error", "error": "Internal Server Error", "detail": "Internal Server Error"},
            status_code=500,
        )
    return templates.TemplateResponse(
        request=request,
        name="error.jinja2",
        context={
            "request": request,
            "status_code": 500,
            "detail": "Внутренняя ошибка сервера",
        },
        status_code=500,
    )


@app.exception_handler(HTTPException)
async def custom_http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 400 and request.url.path.startswith(
        ("/files/", "/file/", "/thumb/", "/i/", "/preview/")
    ):
        logger.debug(
            "HTTP 400 on media route %s %s: %s",
            request.method,
            request.url.path,
            exc.detail,
        )
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"status": "error", "error": exc.detail, "detail": exc.detail},
            status_code=exc.status_code,
            headers=exc.headers,
        )
    return templates.TemplateResponse(
        request=request,
        name="error.jinja2",
        context={
            "request": request,
            "status_code": exc.status_code,
            "detail": exc.detail,
        },
        status_code=exc.status_code,
    )


@app.exception_handler(RequestValidationError)
async def custom_validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    if request.url.path.startswith("/api/post/"):
        logger.warning(
            "site_post_validation_failed method=%s path=%s errors=%s",
            request.method,
            request.url.path,
            exc.errors(),
        )
    return await request_validation_exception_handler(request, exc)


async def get_current_user_or_guest(request: Request) -> dict:
    user = request.session.get("user")
    if user:
        user["is_guest"] = False
        return user
    if SITE_ACCESS_MODE == "PRIVATE":
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    guest_id = getattr(request.state, "guest_id", 0)
    if guest_id == 0:
        guest_id = generate_negative_id(get_real_ip(request))
    return {"id": guest_id, "is_admin": False, "is_guest": True}


async def get_optional_user(request: Request) -> Optional[dict]:
    return request.session.get("user")


async def get_required_user(user: Optional[dict] = Depends(get_optional_user)) -> dict:
    if not user:
        raise HTTPException(status_code=401, detail="Authorization required")
    return user


async def mtproto_cleanup_task():
    while True:
        await asyncio.sleep(600)  # Раз в 10 минут
        try:
            await _cleanup_idle_clients()
        except Exception as e:
            logger.error(f"MTProto cleanup error: {e}", exc_info=True)


async def check_post_cooldown(request: Request, user: dict):
    is_guest = user.get("is_guest", False)
    user_id = user["id"]
    limit_seconds = 25 if is_guest else 5
    key = f"cooldown_{'guest' if is_guest else 'user'}_{user_id}"
    backend = _get_cache_backend_safe()
    if backend:
        last_post_time = await backend.get(key)
        if last_post_time:
            try:
                elapsed = time.time() - float(last_post_time)
                if elapsed < limit_seconds:
                    raise HTTPException(
                        status_code=429,
                        detail=f"Подожди {int(limit_seconds - elapsed) + 1} сек.",
                    )
            except (ValueError, TypeError):
                logger.warning("Corrupt last_post_time in rate limiter, resetting")
        await backend.set(key, str(time.time()), expire=limit_seconds)


def to_makaba_post(post_data: dict, board_id: str) -> dict:
    files_makaba = []
    content = post_data.get("content", {})
    if content and content.get("files"):
        for f in content["files"]:
            files_makaba.append(
                {
                    "displayname": f.get("filename", "file.ext"),
                    "fullname": f.get("filename", "file.ext"),
                    "height": 0,
                    "width": 0,
                    "md5": "dummy",
                    "name": f.get("filename", "file.ext"),
                    "nsfw": 1 if content.get("is_censored") else 0,
                    "path": f.get("original_url", ""),
                    "size": 0,
                    "thumbnail": f.get("thumbnail_url", ""),
                    "tn_height": 0,
                    "tn_width": 0,
                    "type": 1 if f.get("type") in ["image", "photo"] else 6,
                }
            )
    comment = content.get("text") or ""
    dt = datetime.fromtimestamp(post_data["timestamp"])
    date_str = dt.strftime("%d/%m/%y %a %H:%M:%S")
    return {
        "num": int(post_data["id"]),
        "parent": int(post_data.get("thread_id", 0) or 0),
        "date": date_str,
        "lasthit": int(post_data["timestamp"]),
        "comment": comment,
        "files": files_makaba,
        "name": (
            post_data.get("anon_name")
            or nick_from_hash(post_data.get("author_id"))
            if post_data.get("author_id")
            else "Аноним"
        ),
        "email": "sage" if post_data.get("sage") else "",
        "op": 1 if post_data.get("is_op_post") else 0,
        "trip": "",
        "banned": 0,
        "closed": 1 if post_data.get("is_archived") else 0,
        "sticky": 1 if post_data.get("is_pinned") else 0,
        "endless": 1 if post_data.get("is_endless") else 0,
        "is_censored": bool(content.get("is_censored", False)),
    }


def log_system_event(message: str):
    spawn_task(log_global_event("site", message))
    timestamp = datetime.now().strftime("%H:%M:%S")
    SYSTEM_LOGS.appendleft(f"[{timestamp}] {message}")


def _apply_xss_protection(text: str) -> str:
    # Note: html.escape(text, quote=True) is called immediately afterwards in format_post_text,
    # safely neutralizing all HTML tags without destructively mangling words like 'description' or 'lifestyle'.
    return text


def _format_lines_and_greentext(text: str) -> str:
    text = NEWLINE_PATTERN.sub("\n", text)

    _existing_a_or_url = re.compile(
        r'(<a\b[^>]*>.*?</a>)|(?<!["\'=])(https?://[^\s<>"\'`\]]+)',
        re.IGNORECASE | re.DOTALL,
    )

    def replace_url(match):
        if match.group(1) is not None:
            return match.group(1)
        full = match.group(2)
        url_part, suffix = _clean_url_and_suffix(full)
        if not url_part:
            return full
        return f'<a href="{url_part}" target="_blank" rel="noopener noreferrer">{url_part}</a>{suffix}'

    text = _existing_a_or_url.sub(replace_url, text)

    lines = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("&gt;") and not stripped.startswith("&gt;&gt;"):
            lines.append(f'<span class="greentext">{line}</span>')
        elif stripped.startswith(">"):
            lines.append(f'<span class="greentext">{line}</span>')
        else:
            lines.append(line)
    return "<br>".join(lines)


def _apply_bbcode_and_effects(text: str) -> str:
    text = POST_LINK_PATTERN_CROSS.sub(
        r'<a href="/\1/#post-\2" class="post-link cross-board-link" '
        r'data-board-id="\1" data-post-num="\2">&gt;&gt;/\1/\2</a>',
        text,
    )
    text = POST_LINK_PATTERN.sub(
        r'<a href="#post-\1" class="post-link" data-post-num="\1">&gt;&gt;\1</a>',
        text,
    )

    for pattern, replacement in BBCODE_REPLACEMENTS:
        text = pattern.sub(replacement, text)

    # Restore safe Telegram / system markup (hyperlinks and basic tags)
    lt = chr(38) + "lt;"
    gt = chr(38) + "gt;"
    quot = chr(38) + "quot;"

    def _sanitize_markup_url(raw_val: str) -> str | None:
        raw_url = raw_val.strip()
        for _ in range(5):
            unescaped = html.unescape(raw_url)
            if unescaped == raw_url:
                break
            raw_url = unescaped
        clean_url = "".join(c for c in raw_url if ord(c) >= 32 and ord(c) != 127).strip()
        scheme_prefix = clean_url.split(":", 1)[0].lower() if ":" in clean_url else ""
        if scheme_prefix in ("javascript", "data", "vbscript", "blob", "file", "about"):
            return None
        if (
            re.match(r'^https?://', clean_url, re.IGNORECASE)
            or (clean_url.startswith("/") and not clean_url.startswith(("//", "/\\")))
        ):
            return html.escape(clean_url, quote=True)
        return None

    def _safe_a_replacer(match):
        anchor_text = match.group(2)
        safe_url = _sanitize_markup_url(match.group(1))
        if not safe_url:
            return anchor_text
        return f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" class="post-inline-link">{anchor_text}</a>'

    safe_a_pattern = re.compile(
        lt + r'a\s+href=' + quot + r'((?:(?!&quot;).)*?)' + quot + r'(?:(?!&gt;).)*?' + gt + r'(.*?)' + lt + r'/a' + gt,
        re.IGNORECASE | re.DOTALL
    )
    text = safe_a_pattern.sub(_safe_a_replacer, text)
    text = re.sub(lt + r'b' + gt + r'(.*?)' + lt + r'/b' + gt, r'<b>\1</b>', text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(lt + r'i' + gt + r'(.*?)' + lt + r'/i' + gt, r'<i>\1</i>', text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(lt + r's' + gt + r'(.*?)' + lt + r'/s' + gt, r'<s>\1</s>', text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(lt + r'blockquote' + gt + r'(.*?)' + lt + r'/blockquote' + gt, r'<blockquote class="post-quote">\1</blockquote>', text, flags=re.IGNORECASE | re.DOTALL)

    def btn_replacer(match):
        safe_url = _sanitize_markup_url(match.group(1)) or "#"
        btn_text = match.group(2)
        return (
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" '
            f'class="btn btn-primary btn-small post-btn">{btn_text}</a>'
        )

    text = BTN_PATTERN.sub(btn_replacer, text)

    def size_replacer(match):
        try:
            s = int(match.group(1))
            s = max(10, min(30, s))
            return f'<span style="font-size: {s}px;">{match.group(2)}</span>'
        except Exception:
            return match.group(2)

    text = SIZE_PATTERN.sub(size_replacer, text)

    def _glitch_replacer(match):
        content = match.group(1)
        safe_attr = html.escape(html.unescape(content), quote=True)
        return (
            f'<span class="effect-glitch" data-text="{safe_attr}">'
            f'{content}</span>'
        )

    text = GLITCH_PATTERN.sub(_glitch_replacer, text)
    text = SPOILER_PATTERN.sub(r'<span class="spoiler">\1</span>', text)

    return text


def format_post_text(text: str) -> str:
    if not isinstance(text, str):
        return ""

    text = re.sub(r'(?:\r?\n)*🧵\s*(?:<|&lt;)a\s+href=[^>]+(?:>|&gt;).*?(?:<|&lt;)/a(?:>|&gt;)', '', text, flags=re.IGNORECASE)
    text = _apply_xss_protection(text)
    text = html.escape(text, quote=True)
    text = _apply_bbcode_and_effects(text)
    text = _format_lines_and_greentext(text)

    return text


# sanitize_html жила здесь копией, вторая копия — в Dubsite_tgach/main.py, и они
# разошлись (там не экранировался '&'). Теперь реализация одна, в
# site_tgach/html_sanitizer.py, оба сайта её импортируют. Поведение для строк
# прежнее: html.escape(text, quote=False).
# Импорт стоит на месте прежнего def, а не в шапке файла, чтобы имя появлялось в
# модуле в той же точке — порядок определений в этом файле длиной 385 КБ уже
# используется как есть.
from site_tgach.html_sanitizer import sanitize_html


def _extract_post_file_ids(post: dict) -> list[str]:
    """Collects file_id candidates from a post dict for media/voice context lookups."""
    if not isinstance(post, dict):
        return []
    content = post.get("content") or {}
    if not isinstance(content, dict):
        return []
    fids: list[str] = []
    for key in ("original_file_id", "file_id", "voice_file_id", "audio_file_id"):
        val = content.get(key)
        if val:
            fids.append(str(val))
    voice_obj = content.get("voice")
    if isinstance(voice_obj, dict):
        for key in ("file_id", "original_file_id"):
            val = voice_obj.get(key)
            if val:
                fids.append(str(val))
    files = content.get("files")
    if isinstance(files, list):
        for f_obj in files:
            if not isinstance(f_obj, dict):
                continue
            for key in ("original_file_id", "file_id"):
                val = f_obj.get(key)
                if val:
                    fids.append(str(val))
    collage_obj = content.get("collage")
    if isinstance(collage_obj, dict):
        for key in ("original_file_id", "file_id", "preview_file_id"):
            val = collage_obj.get(key)
            if isinstance(val, str) and val.strip() and not val.strip().startswith("<"):
                fids.append(val.strip())
    return list(dict.fromkeys(fids))


def optimize_thread_context(
    op_post: dict,
    replies: list,
    max_posts: int = 40,
    media_descriptions: dict[str, str] | None = None,
    voice_transcriptions: dict[str, str] | None = None,
) -> str:
    """
    Превращает тред в компактную строку для нейронки.
    Экономит токены: убирает HTML, обрезает длинные тексты, склеивает через разделитель.
    При наличии метаданных добавляет >>post_num, короткий anon-hash, reply_to,
    описания медиа из FileRegistry и расшифровки голосовых из VoiceTranscriptions.
    """

    def clean(text, limit: int = 200):
        if not text:
            return ""
        text = re.sub(r"\[ContentType\.[A-Za-z0-9_]+\]\s*", "", str(text), flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"http\S+", "[link]", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:limit]

    thread_salt = str(op_post.get("post_num") or op_post.get("id") or "thread") if isinstance(op_post, dict) else "thread"

    def _short_anon(post: dict) -> str:
        raw_author = (
            post.get("anon_hash")
            or post.get("author_hash")
            or post.get("poster_id")
            or post.get("author_id")
        )
        if not raw_author:
            return ""
        return hashlib.sha256(f"ctx:{thread_salt}:{raw_author}:{SECRET_KEY}".encode("utf-8")).hexdigest()[:6]

    def _attachments_note(post: dict) -> list[str]:
        notes: list[str] = []
        seen: set[str] = set()
        content = post.get("content") or {}
        if not isinstance(content, dict):
            return notes

        def _add_note(kind: str, raw_val):
            cleaned_val = clean(raw_val, limit=120)
            if not cleaned_val:
                return
            tag = f"[{kind}: {cleaned_val}]"
            if tag not in seen:
                seen.add(tag)
                notes.append(tag)

        for key in ("media_description", "description"):
            if content.get(key):
                _add_note("media", content.get(key))
        for key in ("voice_transcription", "transcription"):
            if content.get(key):
                _add_note("voice", content.get(key))
        voice_obj = content.get("voice")
        if isinstance(voice_obj, dict) and voice_obj.get("transcription"):
            _add_note("voice", voice_obj.get("transcription"))
        files = content.get("files")
        if isinstance(files, list):
            for f_obj in files:
                if not isinstance(f_obj, dict):
                    continue
                if f_obj.get("description"):
                    _add_note("media", f_obj.get("description"))
                if f_obj.get("voice_transcription") or f_obj.get("transcription"):
                    _add_note("voice", f_obj.get("voice_transcription") or f_obj.get("transcription"))

        if media_descriptions or voice_transcriptions:
            for fid in _extract_post_file_ids(post):
                if media_descriptions and media_descriptions.get(fid):
                    _add_note("media", media_descriptions[fid])
                if voice_transcriptions and voice_transcriptions.get(fid):
                    _add_note("voice", voice_transcriptions[fid])
        return notes

    def _format_entry(post: dict, is_op: bool = False) -> str:
        if not isinstance(post, dict):
            return ""
        content = post.get("content") or {}
        raw_text = content.get("text") if isinstance(content, dict) else ""
        cleaned_text = clean(raw_text, limit=200)
        attach_notes = _attachments_note(post)
        if not cleaned_text and not attach_notes:
            return ""
        body_parts = [p for p in ([cleaned_text] + attach_notes) if p]
        body = " ".join(body_parts)

        post_num = post.get("post_num") or post.get("id")
        anon_tag = _short_anon(post)
        reply_to = post.get("reply_to_post_num") or post.get("reply_to")

        meta: list[str] = []
        if is_op:
            meta.append("OP")
        if post_num:
            meta.append(f">>{post_num}")
        if anon_tag:
            meta.append(f"[{anon_tag}]")
        if not is_op and reply_to:
            meta.append(f"-> >>{reply_to}")

        if meta:
            return f"{' '.join(meta)}: {body}"
        return body

    buffer = []
    op_entry = _format_entry(op_post, is_op=True)
    if op_entry:
        buffer.append(op_entry)
    target_replies = replies[-max_posts:]
    for r in target_replies:
        entry = _format_entry(r, is_op=False)
        if entry:
            buffer.append(entry)
    return " | ".join(buffer)


def pluralize_russian(count, one, few, many):
    try:
        n = abs(int(count))
        if n % 10 == 1 and n % 100 != 11:
            return one
        elif 2 <= n % 10 <= 4 and (n % 100 < 10 or n % 100 >= 20):
            return few
        else:
            return many
    except (ValueError, TypeError, OverflowError):
        return many


def format_bayan_label(count: int, lang: str = "ru") -> str:

    if not count or count <= 1:
        return ""
    tr = TRANSLATIONS.get(lang, TRANSLATIONS["ru"])
    key = "bayan_low"
    if count > 10:
        key = "bayan_high"
    elif count > 3:
        key = "bayan_mid"
    phrases = tr.get(key, ["Баян"])
    return f"♻️ {random.choice(phrases)} ({count})"


def format_iso_time(ts: float) -> str:

    try:
        return datetime.fromtimestamp(ts).isoformat()
    except Exception:
        return ""


def format_timestamp(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M:%S")
    except (ValueError, TypeError):
        return ""


def format_poll_for_html(poll_data: dict) -> str:
    if not poll_data or "question" not in poll_data:
        return ""
    question = html.escape(poll_data["question"], quote=True)
    options = [html.escape(opt, quote=True) for opt in poll_data.get("options", [])]
    votes = poll_data.get("votes", {})
    total_votes = sum(len(v) for v in votes.values())

    html_parts = [f'<div class="poll-display"><h4>📊 {question}</h4>']
    for i, option_text in enumerate(options):
        vote_count = len(votes.get(str(i), []))
        percentage = (vote_count / total_votes * 100) if total_votes > 0 else 0
        html_parts.append(f"""
            <div class="poll-option-display" data-option-index="{i}">
                <div class="poll-option-text">{option_text} ({vote_count})</div>
                <div class="poll-bar-container">
                    <div class="poll-bar" style="width: {percentage:.1f}%;"></div>
                </div>
            </div>
        """)
    html_parts.append("</div>")
    return "".join(html_parts)


def _select_mirror_strategically(
    file_info: dict, mirrors: dict, thumb_mirrors: dict, is_ru: bool
) -> tuple[str, str]:
    """
    Выбирает URL для файла и его превью на основе приоритетов региона.
    """
    base_original_url = file_info.get("original_url", "") or ""
    base_thumbnail_url = file_info.get("thumbnail_url", "") or ""

    if "ibb.co" in base_original_url or "imgbb" in base_original_url:
        base_original_url = ""
    if "ibb.co" in base_thumbnail_url or "imgbb" in base_thumbnail_url:
        base_thumbnail_url = ""

    fid = file_info.get("original_file_id")
    safe_name = file_info.get("filename") or file_info.get("name")
    if not base_original_url and fid:
        base_original_url = f"/files/{fid}/{safe_name}" if safe_name else f"/files/{fid}"
    tid = file_info.get("thumbnail_file_id")
    if not base_thumbnail_url:
        if tid:
            base_thumbnail_url = f"/files/{tid}/{safe_name}" if safe_name else f"/files/{tid}"
        elif base_original_url:
            base_thumbnail_url = base_original_url

    # Проверка R2 CDN и circuit-breaker для catbox
    r2_candidate = mirrors.get("r2") or mirrors.get("r2_url")
    hf_candidate = mirrors.get("huggingface")
    hf_valid = is_hf_link_allowed(hf_candidate, VALID_HF_REPOS)
    zeroxzero_candidate = mirrors.get("0x0")
    catbox_candidate = mirrors.get("catbox")
    catbox_ok = bool(catbox_candidate) and not _is_catbox_circuit_open()
    pixhost_candidate = mirrors.get("pixhost")
    pixhost_full = (
        pixhost_candidate
        if (pixhost_candidate and "/images/" in pixhost_candidate and "/thumbs/" not in pixhost_candidate)
        else None
    )

    # --- ВЫБОР ОРИГИНАЛА ---
    if r2_candidate:
        selected_original = r2_candidate
    elif not is_ru:
        if pixhost_full:
            selected_original = pixhost_full
        elif hf_valid:
            selected_original = hf_candidate
        elif zeroxzero_candidate:
            selected_original = zeroxzero_candidate
        elif catbox_ok:
            selected_original = catbox_candidate
        else:
            selected_original = base_original_url
    else:
        # Для RU-IP: Приоритет HF или локальный прокси Telegram/сервера
        if hf_valid:
            selected_original = hf_candidate
        else:
            selected_original = base_original_url

    # --- ВЫБОР ПРЕВЬЮ (Thumbnail) ---
    r2_thumb = thumb_mirrors.get("r2") or thumb_mirrors.get("r2_url")
    if r2_thumb:
        selected_thumbnail = r2_thumb
    elif "telegraph" in thumb_mirrors:
        selected_thumbnail = thumb_mirrors["telegraph"]
    else:
        hf_thumb = thumb_mirrors.get("huggingface")
        hf_thumb_valid = is_hf_link_allowed(hf_thumb, VALID_HF_REPOS)
        zeroxzero_thumb = thumb_mirrors.get("0x0")
        catbox_thumb_ok = ("catbox" in thumb_mirrors) and not _is_catbox_circuit_open()

        if not is_ru:
            if catbox_thumb_ok:
                selected_thumbnail = thumb_mirrors["catbox"]
            elif hf_thumb_valid:
                selected_thumbnail = hf_thumb
            elif zeroxzero_thumb:
                selected_thumbnail = zeroxzero_thumb
            else:
                selected_thumbnail = base_thumbnail_url
        else:
            if hf_thumb_valid:
                selected_thumbnail = hf_thumb
            else:
                selected_thumbnail = base_thumbnail_url

    return selected_original, selected_thumbnail


async def enrich_extra_data(
    posts: List[dict], is_ru: bool = True, viewer_id: Union[int, str, None] = None
):
    if not posts:
        return
    all_fids = []
    poll_post_ids = []
    all_post_ids = []

    for p in posts:
        all_post_ids.append(p["id"])
        files = p.get("content", {}).get("files", [])
        for f in files:
            fid = f.get("original_file_id")
            if fid:
                all_fids.append(fid)
            tid = f.get("thumbnail_file_id")
            if tid:
                all_fids.append(tid)

        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                all_post_ids.append(r["id"])
                r_files = r.get("content", {}).get("files", [])
                for rf in r_files:
                    rfid = rf.get("original_file_id")
                    if rfid:
                        all_fids.append(rfid)
                    rtid = rf.get("thumbnail_file_id")
                    if rtid:
                        all_fids.append(rtid)

        if "poll_data" in p.get("content", {}):
            poll_post_ids.append(p["id"])

        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                if "poll_data" in r.get("content", {}):
                    poll_post_ids.append(r["id"])

    dupe_map, blur_map, mirror_map = {}, {}, {}
    failed_set = set()
    backlinks_map = defaultdict(list)
    tasks = []

    if all_fids:
        from common.database import get_mirrors_batch, get_failed_files_batch

        tasks.append(get_duplicate_counts(all_fids))
        tasks.append(get_blurhashes_batch(all_fids))
        tasks.append(get_mirrors_batch(all_fids))
        tasks.append(get_failed_files_batch(all_fids))

    if poll_post_ids:
        for pid in poll_post_ids:
            tasks.append(get_poll_results(pid))

    results = await asyncio.gather(*tasks, return_exceptions=True)

    res_idx = 0
    if all_fids:
        dupe_map = (
            results[res_idx] if not isinstance(results[res_idx], Exception) else {}
        )
        res_idx += 1
        blur_map = (
            results[res_idx] if not isinstance(results[res_idx], Exception) else {}
        )
        res_idx += 1
        mirror_map = (
            results[res_idx] if not isinstance(results[res_idx], Exception) else {}
        )
        res_idx += 1
        failed_set = (
            results[res_idx]
            if not isinstance(results[res_idx], Exception)
            and isinstance(results[res_idx], (set, list, tuple))
            else set()
        )
        res_idx += 1

    poll_results_map = {}
    if poll_post_ids:
        for i, pid in enumerate(poll_post_ids):
            val = results[res_idx + i]
            if not isinstance(val, Exception):
                poll_results_map[pid] = val

    if all_post_ids:
        try:
            db = await get_pool()
            placeholders = ",".join("?" for _ in all_post_ids)
            query = f"SELECT target_post_num, source_post_num FROM Backlinks WHERE target_post_num IN ({placeholders})"
            async with db.execute(query, all_post_ids) as cursor:
                async for row in cursor:
                    target, source = row
                    backlinks_map[target].append(source)
        except Exception as e:
            logger.warning(f"Backlinks fetch error: {e}", exc_info=True)

    for p in posts:
        db_bl = backlinks_map.get(p["id"], [])
        mem_bl = p.get("backlinks", [])
        p["backlinks"] = sorted(list(set(mem_bl) | set(db_bl)))

        def update_files(file_list):
            for f in file_list:
                fid = f.get("original_file_id")
                if not fid:
                    continue
                f["blurhash"] = blur_map.get(fid)
                f["dupe_count"] = dupe_map.get(fid, 0)

                tid = f.get("thumbnail_file_id")
                is_orig_failed = (
                    (fid in failed_set)
                    or f.get("is_broken")
                    or (f.get("tags") in ("download_failed", "error"))
                )
                is_thumb_failed = (tid in failed_set) if tid else False

                if is_orig_failed:
                    f["is_broken"] = True
                    f["download_failed"] = True
                    f["original_url"] = ""
                    f["thumbnail_url"] = ""
                else:
                    mirrors = mirror_map.get(fid, {})
                    thumb_mirrors = mirror_map.get(tid, {}) if tid else {}
                    sel_orig, sel_thumb = _select_mirror_strategically(
                        f, mirrors, thumb_mirrors, is_ru
                    )
                    if not sel_orig and fid:
                        sel_orig = f"/files/{fid}"
                    if not sel_thumb or is_thumb_failed:
                        sel_thumb = sel_orig or (f"/files/{fid}" if fid else "")
                    f["original_url"] = sel_orig
                    f["thumbnail_url"] = sel_thumb
                    if is_thumb_failed:
                        f["thumbnail_download_failed"] = True

        if p.get("content", {}).get("files"):
            update_files(p["content"]["files"])
        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                r_db_bl = backlinks_map.get(r["id"], [])
                r_mem_bl = r.get("backlinks", [])
                r["backlinks"] = sorted(list(set(r_mem_bl) | set(r_db_bl)))
                if r.get("content", {}).get("files"):
                    update_files(r["content"]["files"])

        def apply_votes(post_obj):
            if "poll_data" in post_obj.get("content", {}):
                real_votes = poll_results_map.get(post_obj["id"], {})
                frontend_votes = {}
                if real_votes:
                    for opt_idx, count in real_votes.items():
                        frontend_votes[str(opt_idx)] = [0] * count
                post_obj["content"]["poll_data"]["votes"] = frontend_votes

        apply_votes(p)
        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                apply_votes(r)

    await apply_incognito_masking(posts, viewer_id=viewer_id)


def _process_media_group(content: dict) -> None:
    file_list = []
    found_caption = None
    for item in content.get("media", []):
        f_type = item.get("type")
        f_id = item.get("file_id") or item.get("media")
        if not found_caption and item.get("caption"):
            found_caption = item.get("caption")
        if f_id and isinstance(f_id, str) and not f_id.startswith("<"):
            clean_type = "image" if f_type == "photo" else f_type
            entry = {
                "type": clean_type,
                "original_file_id": f_id,
                "thumbnail_file_id": item.get("thumbnail_file_id") or item.get("thumbnail_id") or f_id,
                "filename": item.get("filename") or (
                    f"media_{f_id[:8]}.jpg"
                    if clean_type == "image"
                    else f"media_{f_id[:8]}.mp4"
                ),
            }
            if item.get("file_unique_id"):
                entry["file_unique_id"] = item.get("file_unique_id")
            if item.get("thumbnail_file_unique_id"):
                entry["thumbnail_file_unique_id"] = item.get("thumbnail_file_unique_id")
            if item.get("mime_type"):
                entry["mime_type"] = item.get("mime_type")
            if item.get("is_collage"):
                entry["is_collage"] = True
            file_list.append(entry)
    content["files"] = file_list
    if not content.get("text") and found_caption:
        content["text"] = found_caption


_SITE_THEATRICAL_CAPTION_RE = re.compile(
    r"(?i)(?:"
    r"разъ[её]б\s+(?:плейлиста\s+)?от\s+киберчеда|"
    r"приговор\s+киберчеда|"
    r"похороны\s+шиза\s+от\s+киберчеда|"
    r"выжигание\s+бреда\s+от\s+киберчеда|"
    r"голосовой\s+пропиздон\s+от\s+киберчеда|"
    r"карательный\s+войс\s+от\s+киберчеда|"
    r"голосовой\s+разбор\s+говнотрека\s+от\s+киберчеда|"
    r"прожарка\s+треклиста\s+от\s+киберчеда|"
    r"благоговение\s+киберчеда|"
    r"салют\s+киберчеда|"
    r"поч[её]тный\s+залп\s+киберчеда|"
    r"защита\s+владыки\s+от\s+киберчеда|"
    r"карательный\s+щит\s+киберчеда|"
    r"встречный\s+залп\s+киберчеда|"
    r"киберчед\s+(?:сн[её]с\s+ебало|обоссал\s+тейк|проехался\s+по|вытер\s+ноги|втащил\s+по|накрыл\s+тред|похоронил\s+твой|вырвал\s+наушники|прикрывает\s+тыл|зачистил\s+быканувшего)|"
    r"дежурн\w*\s+по\s+5[gг]|"
    r"дежурн\w*\s+из\s+бункера|"
    r"олдфаг\w*[\s-]*(?:с\s+)?2007|"
    r"бат[яиь]-?дознавател|"
    r"разнос\s+по\s+уставу\s+от\s+бати|"
    r"ночн\w*\s+думер\w*|"
    r"т[её]мн\w*\s+владык|"
    r"сводка\s+из\s+бункера|"
    r"перехват\s+дежурного|"
    r"архивный\s+пропиздон|"
    r"брюзжание\s+олдфага|"
    r"допрос\s+бат|"
    r"протокол\s+бат|"
    r"выдох\s+ночного|"
    r"прокуренный\s+голос|"
    r"хроника\s+бессонницы|"
    r"ночной\s+сеанс"
    r")"
)


def _sanitize_voice_caption_for_site(raw_caption: object) -> str:
    if not isinstance(raw_caption, str) or not raw_caption.strip():
        return ""
    cleaned = raw_caption.strip()
    cleaned = re.sub(
        r"\s*<tg-spoiler>.*?</tg-spoiler>",
        "",
        cleaned,
        flags=re.DOTALL | re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(?:\r?\n)*🧵\s*(?:<|&lt;)a\s+href=[^>]+(?:>|&gt;).*?(?:<|&lt;)/a(?:>|&gt;)",
        "",
        cleaned,
        flags=re.DOTALL | re.IGNORECASE,
    )
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = html.unescape(cleaned).strip()
    cleaned = re.sub(r"\s*\((?:>>\d+(?:\s*\(You\))?)\)\s*$", "", cleaned).strip()
    if not cleaned or re.fullmatch(r">>\d+(?:\s*\(You\))?", cleaned):
        return ""
    if _SITE_THEATRICAL_CAPTION_RE.search(cleaned):
        return ""
    if re.match(r"^[🔥📻📼🪖🚬⚡💀💣🧿📡🔋💾🖥️📋🎖️🌧️🕯️🎧🔊]\s+", cleaned) and len(cleaned) <= 80:
        return ""
    return cleaned


def _process_single_media(content: dict) -> None:
    file_info = {"type": content["type"]}
    ctype = content["type"]
    if ctype == "photo" and content.get("photo") and isinstance(content["photo"], list):
        try:
            file_info["original_file_id"] = content["photo"][-1].get("file_id")
            file_info["thumbnail_file_id"] = content["photo"][0].get("file_id")
            file_info["type"] = "image"
        except Exception:
            pass
    else:
        f_obj = content.get(ctype) or content
        f_id = f_obj.get("file_id")
        thumb_source = f_obj.get("thumb") or f_obj.get("thumbnail")
        if thumb_source and isinstance(thumb_source, dict):
            file_info["thumbnail_file_id"] = thumb_source.get("file_id")
        elif isinstance(f_obj, dict) and (f_obj.get("thumbnail_file_id") or f_obj.get("thumbnail_id")):
            file_info["thumbnail_file_id"] = f_obj.get("thumbnail_file_id") or f_obj.get("thumbnail_id")
        elif content.get("thumbnail_file_id") or content.get("thumbnail_id"):
            file_info["thumbnail_file_id"] = content.get("thumbnail_file_id") or content.get("thumbnail_id")
        mime = str(f_obj.get("mime_type") or content.get("mime_type") or "").lower()
        doc_fname = str(f_obj.get("filename") or content.get("filename") or "").strip()
        if doc_fname and not file_info.get("filename"):
            file_info["filename"] = doc_fname
        if mime and not file_info.get("mime_type"):
            file_info["mime_type"] = mime
        if content.get("is_collage"):
            file_info["is_collage"] = True
        if ctype == "document":
            if mime.startswith("video/"):
                file_info["type"] = "video"
            elif (
                bool(file_info.get("is_collage"))
                or mime.startswith("image/")
                or doc_fname.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
            ):
                file_info["type"] = "image"
                file_info["original_type"] = "document"
        if f_id:
            file_info["original_file_id"] = f_id
    if ctype == "voice" and not str(content.get("text") or "").strip():
        voice_text = content.get("roast_text")
        if not (isinstance(voice_text, str) and voice_text.strip()):
            voice_text = _sanitize_voice_caption_for_site(content.get("caption"))
        if isinstance(voice_text, str) and voice_text.strip():
            content["text"] = voice_text.strip()
    if file_info.get("original_file_id"):
        content["files"] = [file_info]


def _append_attached_collage_to_files(content: dict) -> None:
    """Appends valid nested content['collage'] media into content['files'] idempotently."""
    col = content.get("collage")
    if not isinstance(col, dict):
        return

    def _clean_ref(val: Any) -> str | None:
        if not isinstance(val, str):
            return None
        s = val.strip()
        if not s or s.startswith("<"):
            return None
        return s

    clean_fid = _clean_ref(col.get("file_id")) or _clean_ref(col.get("original_file_id"))
    clean_url = _clean_ref(col.get("original_url")) or _clean_ref(col.get("url"))
    clean_prev = _clean_ref(col.get("preview_file_id"))
    clean_thumb = _clean_ref(col.get("thumbnail_file_id")) or _clean_ref(col.get("thumbnail_id"))

    fname = _clean_ref(col.get("filename"))
    mime = (_clean_ref(col.get("mime_type")) or "").lower()

    oid: str | None = clean_fid
    using_preview_only = False
    if not oid and clean_url:
        if clean_url.startswith(("http://", "https://")):
            oid = clean_url
            if not fname:
                base = os.path.basename(urlparse(clean_url).path.rstrip("/"))
                if base and "." in base:
                    fname = base
        elif "local_file://" in clean_url:
            oid = clean_url.split("local_file://", 1)[1].strip("/") or None
        elif clean_url.startswith("/files/"):
            tail = clean_url.split("/files/", 1)[1].split("?", 1)[0].strip("/")
            if "/" in tail:
                oid_part, name_part = tail.split("/", 1)
                oid = oid_part.strip() or None
                if not fname:
                    fname = name_part.rsplit("/", 1)[-1] or None
            elif tail:
                oid = tail

    if not oid and clean_prev:
        oid = clean_prev
        using_preview_only = True

    if not oid:
        return

    files_list = content.get("files")
    if not isinstance(files_list, list):
        files_list = []

    existing_fids = {
        str(f.get("original_file_id") or "").strip()
        for f in files_list
        if isinstance(f, dict)
    }
    existing_urls = {
        str(f.get("original_url") or "").strip()
        for f in files_list
        if isinstance(f, dict)
    }
    if oid in existing_fids or (clean_url and clean_url in existing_urls):
        return

    ctype_col = "photo" if using_preview_only else str(col.get("type") or "document").split(".")[-1].lower()
    if ctype_col not in ("document", "photo", "image"):
        ctype_col = "document"
    entry: dict[str, Any] = {
        "type": "image" if ctype_col == "photo" else ctype_col,
        "original_file_id": oid,
        "is_collage": True,
    }
    thumb_fid = clean_thumb or (clean_prev if clean_prev and not using_preview_only else None)
    if using_preview_only:
        if fname:
            stem, ext_cur = os.path.splitext(fname)
            entry["filename"] = fname if ext_cur.lower() in (".jpg", ".jpeg") else f"{stem}.jpg"
        else:
            entry["filename"] = f"collage_{oid[:8]}.jpg"
        entry["mime_type"] = "image/jpeg"
    else:
        if thumb_fid:
            entry["thumbnail_file_id"] = thumb_fid
        if fname:
            entry["filename"] = fname
        if mime:
            entry["mime_type"] = mime

    files_list.append(entry)
    content["files"] = files_list


def _process_files_list(content: dict) -> None:
    from urllib.parse import quote
    import time

    valid_files = []
    for file_info in content["files"]:
        file_info.setdefault("dupe_count", 0)
        orig_url = file_info.get("original_url", "")
        if orig_url and "local_file://" in orig_url:
            clean_id = orig_url.split("local_file://")[1]
            file_info["original_file_id"] = clean_id
            file_info["original_url"] = f"/files/{clean_id}"
        oid = file_info.get("original_file_id")
        if not oid or oid.startswith("<"):
            continue
        fname = file_info.get("filename", "").lower()
        mime_type = str(file_info.get("mime_type") or "").lower()
        if fname.endswith((".mp4", ".webm", ".mov", ".mkv")) and file_info.get(
            "type"
        ) not in ["voice", "audio"]:
            file_info["type"] = "video"
        elif file_info.get("type") == "document" and (
            file_info.get("is_collage")
            or mime_type.startswith("image/")
            or fname.endswith((".png", ".jpg", ".jpeg", ".webp"))
        ):
            file_info["type"] = "image"
            file_info.setdefault("original_type", "document")
        if fname.endswith(".webm") and file_info.get("type") == "sticker":
            file_info["type"] = "video"
        ftype = file_info.get("type", "file")
        ext_map = {
            "video": "mp4",
            "photo": "jpg",
            "image": "jpg",
            "audio": "mp3",
            "voice": "ogg",
            "sticker": "webp",
            "video_note": "mp4",
            "animation": "mp4",
            "gif": "mp4",
            "document": "bin",
        }

        if not fname or fname.startswith(".") or fname == "file" or "." not in fname:
            clean_mime = mime_type.split(";", 1)[0].strip()
            mime_ext = _MIME_TO_EXT.get(clean_mime, "").lstrip(".")
            ext = mime_ext or ext_map.get(ftype, "dat")
            prefix = (
                "vid"
                if ftype in ["video", "animation", "video_note", "gif"]
                else (
                    "voice"
                    if ftype == "voice"
                    else ("aud" if ftype == "audio" else "img")
                )
            )
            short_id = oid[:8] if oid else str(int(time.time()))
            file_info["filename"] = f"{prefix}_{short_id}.{ext}"
        elif "." not in fname and ftype in ext_map:
            file_info["filename"] = f"{fname}.{ext_map[ftype]}"

        safe_name = quote(str(file_info.get("filename", "file")).strip("/"))

        oid_str = str(oid) if oid else ""
        if file_info.get("is_broken") or file_info.get("download_failed"):
            file_info["is_broken"] = True
            file_info["original_url"] = ""
            file_info["thumbnail_url"] = ""
        else:
            if oid_str.startswith(("http://", "https://")):
                file_info["original_url"] = oid_str
            else:
                clean_oid = oid_str.strip("/")
                if clean_oid:
                    file_info["original_url"] = f"/files/{clean_oid}/{safe_name}"
                else:
                    file_info["original_url"] = f"/files/{safe_name}"

            tid = file_info.get("thumbnail_file_id")
            if tid:
                tid_str = str(tid)
                if tid_str.startswith(("http://", "https://")):
                    file_info["thumbnail_url"] = tid_str
                else:
                    thumb_safe_name = safe_name
                    if (
                        file_info.get("is_collage")
                        and tid_str.strip("/") != clean_oid
                        and str(file_info.get("filename") or "").lower().endswith((".png", ".webp", ".bmp"))
                    ):
                        thumb_base = os.path.splitext(str(file_info.get("filename") or "collage").strip("/"))[0]
                        thumb_safe_name = quote(f"{thumb_base}.jpg")
                    file_info["thumbnail_url"] = f"/files/{tid_str.strip('/')}/{thumb_safe_name}"
            else:
                file_info["thumbnail_url"] = ""
        valid_files.append(file_info)
    content["files"] = valid_files


def _convert_and_enrich_posts(posts: List[dict]) -> List[dict]:
    if not posts:
        return []
    for post in posts:
        if not post:
            continue
        if "post_num" in post:
            post["id"] = post.pop("post_num")
        if isinstance(post.get("content"), str):
            try:
                post["content"] = json.loads(post["content"])
            except Exception:
                post["content"] = {"text": str(post.get("content", "")), "type": "text"}

        if not isinstance(post.get("content"), dict):
            post["content"] = {"text": "", "type": "text"}
        if post.get("latest_replies"):
            post["latest_replies"] = _convert_and_enrich_posts(post["latest_replies"])

        content = post["content"]
        if content.get("type") == "media_group" and "media" in content:
            _process_media_group(content)
        elif (
            content.get("type")
            in {
                "photo",
                "video",
                "animation",
                "document",
                "audio",
                "voice",
                "sticker",
                "video_note",
            }
            and "files" not in content
        ):
            _process_single_media(content)

        _append_attached_collage_to_files(content)

        if "files" in content and isinstance(content["files"], list):
            _process_files_list(content)

        current_type = content.get("type")
        raw_text = content.get("text")
        if raw_text is None:
            raw_text = ""
            content["text"] = ""
        is_voice_post = current_type == "voice" or any(
            isinstance(f, dict) and f.get("type") == "voice"
            for f in (content.get("files") or [])
        )
        if is_voice_post and not str(raw_text).strip():
            voice_text = content.get("roast_text")
            if not (isinstance(voice_text, str) and voice_text.strip()):
                voice_text = _sanitize_voice_caption_for_site(content.get("caption"))
            if isinstance(voice_text, str) and voice_text.strip():
                raw_text = voice_text.strip()
                content["text"] = raw_text
        if raw_text:
            raw_text = re.sub(r'(?:\r?\n)*🧵\s*(?:<|&lt;)a\s+href=[^>]+(?:>|&gt;).*?(?:<|&lt;)/a(?:>|&gt;)', '', raw_text, flags=re.IGNORECASE)
            content["text"] = raw_text
        has_files = bool(content.get("files"))
        if current_type != "poll":
            if has_files:
                content["type"] = "files"
            else:
                content["type"] = "text"
        post["report_count"] = post.get("report_count", 0)
        if "author_id" in post:
            raw_author_id = post["author_id"]
            stream = post.get("stream", "ru")
            is_system_author = (
                (raw_author_id in (0, "0") and not isinstance(raw_author_id, bool))
                or raw_author_id in ("system", None)
            )
            is_ai_content = bool(
                content.get("is_cyberchad")
                or content.get("is_ai_roast")
                or content.get("is_ai")
                or content.get("persona_id")
                or content.get("persona_title")
                or content.get("is_anchor")
            )
            if is_system_author and is_ai_content:
                post["is_ai"] = True
                post["anon_name"] = "Cyberchad" if stream in ["en", "int"] else "Киберчед"
                for f_item in content.get("files") or []:
                    if not isinstance(f_item, dict):
                        continue
                    f_name_low = str(f_item.get("filename") or "").lower()
                    f_url_low = str(f_item.get("original_url") or "").lower().split("?", 1)[0]
                    if (
                        f_item.get("type") == "voice"
                        or f_name_low.endswith(".ogg")
                        or f_url_low.endswith(".ogg")
                    ):
                        f_item["type"] = "voice"
                        f_item["is_ai_voice"] = True
            else:
                post["anon_name"] = _plain_anon_label(stream=stream)
            masked_author_id = safe_user_hash(raw_author_id)
            post["author_id"] = masked_author_id
        if "user_id" in post:
            post["user_id"] = safe_user_hash(post["user_id"])
    return posts


def clean_title_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[[^\]]+\]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


templates.env.filters.update(
    {
        "pluralize": pluralize_russian,
        "format_post_text": format_post_text,
        "format_timestamp": format_timestamp,
        "format_poll": format_poll_for_html,
        "format_iso_time": format_iso_time,
        "bayan_label": format_bayan_label,
        "clean_title": clean_title_text,
        "nick_from_hash": nick_from_hash,
        "anon_name": nick_from_hash,
        "user_hash": safe_user_hash,
        "get_user_hash": safe_user_hash,
    }
)


async def get_posts_from_broadcast_queue_by_post_num(last_post_num: int) -> tuple[list[dict], int]:
    """
    Извлекает новые посты из BroadcastQueue со строгой монотонностью post_num > ? (ORDER BY post_num ASC).
    Предотвращает потерю постов из-за немонотонных float-таймстемпов.
    """
    db = await get_pool()
    try:
        query = (
            "SELECT b.post_num AS b_post_num, p.* "
            "FROM BroadcastQueue b "
            "LEFT JOIN Posts p ON b.post_num = p.post_num "
            "WHERE b.post_num > ? AND p.post_num IS NOT NULL AND IFNULL(p.is_shadow, 0) = 0 "
            "ORDER BY b.post_num ASC"
        )
        async with db.execute(query, (last_post_num,)) as cursor:
            columns = [description[0] for description in cursor.description]
            rows = await cursor.fetchall()
        if not rows:
            return [], last_post_num

        max_post_num = last_post_num
        processed_posts = []
        for row in rows:
            post_dict = dict(zip(columns, row))
            b_pnum = post_dict.pop("b_post_num", None)
            if b_pnum is not None and b_pnum > max_post_num:
                max_post_num = b_pnum
            p_num = post_dict.get("post_num")
            if p_num is None:
                continue
            try:
                if isinstance(post_dict.get("content"), str):
                    post_dict["content"] = json.loads(post_dict["content"])
                processed_posts.append(post_dict)
            except (json.JSONDecodeError, TypeError):
                continue

        return processed_posts, max_post_num
    except Exception as e:
        logger.error(f"Queue listener DB fetch error: {e}", exc_info=True)
        return [], last_post_num


def _extract_collage_signature(content: Any) -> tuple[str, str, str, str] | None:
    """Extracts a compact change-detection signature for nested content['collage']."""
    if not isinstance(content, dict):
        return None
    col = content.get("collage")
    if not isinstance(col, dict):
        return None

    def _clean(val: Any) -> str:
        if not isinstance(val, str):
            return ""
        s = val.strip()
        return "" if not s or s.startswith("<") else s

    fid = _clean(col.get("file_id")) or _clean(col.get("original_file_id"))
    prev = _clean(col.get("preview_file_id"))
    thumb = _clean(col.get("thumbnail_file_id")) or _clean(col.get("thumbnail_id"))
    url = _clean(col.get("original_url")) or _clean(col.get("url"))
    if not (fid or prev or url):
        return None
    return (fid, prev, thumb, url)


async def _invalidate_post_caches(
    board_id: str | None,
    thread_id: str | int | None,
    post_num: str | int | None = None,
    *,
    bump_versions: bool = True,
) -> None:
    """Bumps board/thread cache versions and safely clears cached HTML/post keys."""
    if bump_versions:
        now = time.time()
        if board_id:
            BOARD_VERSIONS[board_id] = now
        BOARD_VERSIONS["overboard"] = now
        if thread_id:
            THREAD_VERSIONS[str(thread_id)] = now

    backend = _get_cache_backend_safe()
    if not backend:
        return

    store = getattr(backend, "_store", None)
    lock = getattr(backend, "_lock", None)
    if isinstance(store, dict):
        prefixes = []
        if post_num:
            prefixes.append(f"api_get_post:{post_num}")
        if board_id and thread_id:
            prefixes.append(f"thread_html:{board_id}:{thread_id}:")
            prefixes.append(f"gallery_html:{board_id}:{thread_id}")
        if board_id:
            prefixes.append(f"bot_board_html:{board_id}:")
        prefixes.append("bot_overboard_html:")

        async def _purge_matching() -> None:
            for key in list(store.keys()):
                if any(
                    key == prefix or key.startswith(prefix) or f":{prefix}" in key
                    for prefix in prefixes
                ):
                    store.pop(key, None)

        if lock:
            async with lock:
                await _purge_matching()
        else:
            await _purge_matching()
        return

    try:
        if post_num:
            await FastAPICache.clear(namespace="main", key=f"api_get_post:{post_num}")
        if board_id and thread_id:
            await FastAPICache.clear(
                namespace="main", key=f"gallery_html:{board_id}:{thread_id}"
            )
            for stream in ("ru", "en", "jp"):
                await FastAPICache.clear(
                    namespace="main", key=f"thread_html:{board_id}:{thread_id}:{stream}"
                )
    except Exception:
        pass


async def _seed_recent_collage_signatures(
    min_post_num: int,
    max_post_num: int,
    seen_sigs: OrderedDict[int, tuple[str, str, str, str]],
    max_tracked: int = 500,
) -> None:
    """Seeds initial collage signatures at listener startup so restarts do not re-broadcast old posts."""
    if max_post_num <= 0:
        return
    db = await get_pool()
    try:
        query = (
            "SELECT post_num, content FROM Posts "
            "WHERE post_num > ? AND post_num <= ? AND IFNULL(is_shadow, 0) = 0 "
            "AND content LIKE '%\"collage\"%' "
            "ORDER BY post_num DESC LIMIT 200"
        )
        async with db.execute(query, (max(0, min_post_num), max_post_num)) as cursor:
            rows = await cursor.fetchall()
        for p_num, raw_content in reversed(rows):
            if p_num is None:
                continue
            try:
                content = json.loads(raw_content) if isinstance(raw_content, str) else raw_content
            except (json.JSONDecodeError, TypeError):
                continue
            sig = _extract_collage_signature(content)
            if sig:
                seen_sigs[int(p_num)] = sig
                seen_sigs.move_to_end(int(p_num))
        while len(seen_sigs) > max_tracked:
            seen_sigs.popitem(last=False)
    except Exception as e:
        logger.debug(f"Seed collage signatures skipped: {e}")


async def _get_recent_collage_updated_posts(
    min_post_num: int,
    max_post_num: int,
    seen_sigs: OrderedDict[int, tuple[str, str, str, str]],
    max_tracked: int = 500,
) -> list[dict]:
    """Finds already-delivered recent posts whose nested content['collage'] was attached or upgraded."""
    if max_post_num <= 0:
        return []
    db = await get_pool()
    try:
        query = (
            "SELECT * FROM Posts "
            "WHERE post_num > ? AND post_num <= ? AND IFNULL(is_shadow, 0) = 0 "
            "AND content LIKE '%\"collage\"%' "
            "ORDER BY post_num ASC"
        )
        async with db.execute(query, (max(0, min_post_num), max_post_num)) as cursor:
            columns = [description[0] for description in cursor.description]
            rows = await cursor.fetchall()
        if not rows:
            return []

        updated_posts: list[dict] = []
        for row in rows:
            post_dict = dict(zip(columns, row))
            p_num = post_dict.get("post_num")
            if p_num is None:
                continue
            try:
                if isinstance(post_dict.get("content"), str):
                    post_dict["content"] = json.loads(post_dict["content"])
            except (json.JSONDecodeError, TypeError):
                continue
            sig = _extract_collage_signature(post_dict.get("content"))
            if not sig:
                continue
            p_int = int(p_num)
            if seen_sigs.get(p_int) == sig:
                continue
            seen_sigs[p_int] = sig
            seen_sigs.move_to_end(p_int)
            post_dict["id"] = p_int
            updated_posts.append(post_dict)

        while len(seen_sigs) > max_tracked:
            seen_sigs.popitem(last=False)
        return updated_posts
    except Exception as e:
        logger.debug(f"Recent collage watcher query error: {e}")
        return []


async def queue_listener(manager: "ConnectionManager"):
    last_post_num = 0
    seen_collage_sigs: OrderedDict[int, tuple[str, str, str, str]] = OrderedDict()
    try:
        db = await get_pool()
        async with db.execute("SELECT COALESCE(MAX(post_num), 0) FROM Posts") as cursor:
            row = await cursor.fetchone()
            last_post_num = row[0] if row else 0
        async with db.execute("SELECT COALESCE(MAX(post_num), 0) FROM BroadcastQueue") as cursor:
            row = await cursor.fetchone()
            bq_max = row[0] if row else 0
            if bq_max > last_post_num:
                last_post_num = bq_max
        await _seed_recent_collage_signatures(
            max(0, last_post_num - 500), last_post_num, seen_collage_sigs
        )
    except Exception as e:
        logger.warning(f"Could not initialize last_post_num from DB: {e}")

    logger.info(f"INFO:     DB Queue listener started. Last post_num base: {last_post_num}")
    poll_tick = 0
    try:
        while True:
            try:
                poll_tick += 1
                new_posts, new_post_num = await get_posts_from_broadcast_queue_by_post_num(last_post_num)
                if new_posts:
                    affected_boards = set()
                    affected_threads = set()

                    for p in new_posts:
                        if "post_num" in p and "id" not in p:
                            p["id"] = p["post_num"]
                        p_int = int(p["id"]) if p.get("id") else 0
                        sig = _extract_collage_signature(p.get("content"))
                        if p_int and sig:
                            seen_collage_sigs[p_int] = sig
                            seen_collage_sigs.move_to_end(p_int)
                            while len(seen_collage_sigs) > 500:
                                seen_collage_sigs.popitem(last=False)
                        affected_boards.add(p["board_id"])

                        t_id = p.get("thread_id")
                        if not t_id and p.get("is_op_post"):
                            t_id = p["id"]
                        if t_id:
                            affected_threads.add(str(t_id))

                    now = time.time()
                    # Инвалидация досок
                    for bid in affected_boards:
                        BOARD_VERSIONS[bid] = now

                    # ИЗМЕНЕНИЕ: Явное обновление оверборда
                    BOARD_VERSIONS["overboard"] = now

                    # Инвалидация тредов
                    for tid in affected_threads:
                        THREAD_VERSIONS[tid] = now

                    for p in new_posts:
                        if not isinstance(p.get("content"), dict):
                            p["content"] = {"text": "", "type": "text"}
                        elif "files" in p["content"] and not isinstance(p["content"].get("files"), list):
                            p["content"].pop("files", None)
                    new_posts = _convert_and_enrich_posts(new_posts)
                    await enrich_extra_data(new_posts, is_ru=True)

                    for post in new_posts:
                        await manager.broadcast_post(post, post["board_id"], pre_enriched=True)
                        await asyncio.sleep(0.05)
                if new_post_num > last_post_num:
                    last_post_num = new_post_num

                if poll_tick % 3 == 0 and last_post_num > 0:
                    collage_updates = await _get_recent_collage_updated_posts(
                        max(0, last_post_num - 500),
                        last_post_num,
                        seen_collage_sigs,
                    )
                    for upd_post in collage_updates:
                        u_bid = upd_post.get("board_id")
                        u_tid = upd_post.get("thread_id") or upd_post.get("id")
                        u_pnum = upd_post.get("id")
                        await _invalidate_post_caches(u_bid, u_tid, u_pnum)
                        await manager.broadcast_post_update(upd_post)
                        await asyncio.sleep(0.02)

                await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Queue listener error: {e}", exc_info=True)
                await asyncio.sleep(5)
    except asyncio.CancelledError:
        pass


async def db_maintenance_task():
    await asyncio.sleep(60)
    # Импортируем лок из пула (он общий, если site_tgach импортирует common)
    # Если common.db_pool используется и сайтом, и ботом - отлично.
    from common.db_pool import get_pool, db_lock

    while True:
        try:
            logger.info("🧹 [DB] Starting cleanup & maintenance...")

            # Запускаем тяжелую синхронную очистку в отдельном потоке
            await asyncio.to_thread(cleanup_old_posts_from_db)

            # Асинхронные очистки очередей
            try:
                await cleanup_broadcast_queue(retention_hours=6)
            except Exception as e:
                logger.warning(f"⚠️ Broadcast cleanup postponed: {e}")

            try:
                await cleanup_shadow_posts_db(hours=24)
            except Exception as e:
                logger.warning(f"⚠️ Shadow cleanup postponed: {e}")

            # Обслуживание FTS и оптимизация
            # Используем db_lock, так как здесь идет запись/модификация структуры
            async with db_lock:
                try:
                    db = await get_pool()
                    await db.execute("BEGIN IMMEDIATE")

                    month_ago = time.time() - (30 * 86400)
                    await db.execute(
                        "DELETE FROM GlobalLogs WHERE created_at < ?", (month_ago,)
                    )

                    try:
                        await db.execute(
                            "INSERT INTO FileTagsFTS(FileTagsFTS) VALUES('optimize');"
                        )
                        await db.execute(
                            "INSERT INTO PostsFTS(PostsFTS) VALUES('optimize');"
                        )
                    except Exception as fts_err:
                        logger.warning(f"⚠️ FTS optimize skipped: {fts_err}")

                    await db.execute("COMMIT")

                    # PRAGMA команды выполняем вне транзакции, но под локом
                    # optimize и checkpoint могут быть долгими
                    try:
                        await db.execute("PRAGMA optimize;")
                        await db.execute("PRAGMA wal_checkpoint(PASSIVE);")
                    except Exception as opt_err:
                        logger.warning(f"⚠️ DB Optimization warning: {opt_err}")

                except Exception as e:
                    try:
                        await db.execute("ROLLBACK")
                    except Exception:
                        pass
                    logger.error(f"⚠️ FTS Maintenance error: {e}", exc_info=True)

            logger.info("✅ [DB] Maintenance complete.")
        except Exception as e:
            logger.error(f"⚠️ DB Maintenance error: {e}", exc_info=True)

        await asyncio.sleep(43200)


async def websocket_broadcaster(queue: asyncio.Queue, manager: "ConnectionManager"):
    logger.info("INFO:     WebSocket broadcaster started.")
    try:
        while True:
            post_data = await queue.get()
            try:
                await manager.broadcast_post(post_data, post_data["board_id"])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Broadcaster error: {e}", exc_info=True)
                await asyncio.sleep(1)
            finally:
                queue.task_done()
    except asyncio.CancelledError:
        pass


async def enrich_heavy_data(posts: List[dict]):
    """
    ТЯЖЕЛАЯ ФАЗА: Загрузка всех метаданных из БД.
    Этот результат будет закэширован.
    Не делает выбор зеркала (RU/Non-RU) и не ставит флаги юзера.
    """
    if not posts:
        return
    all_fids = []
    poll_post_ids = []
    all_post_ids = []

    for p in posts:
        all_post_ids.append(p["id"])
        files = p.get("content", {}).get("files", [])
        for f in files:
            fid = f.get("original_file_id")
            if fid:
                all_fids.append(fid)
            tid = f.get("thumbnail_file_id")
            if tid:
                all_fids.append(tid)

        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                all_post_ids.append(r["id"])
                r_files = r.get("content", {}).get("files", [])
                for rf in r_files:
                    rfid = rf.get("original_file_id")
                    if rfid:
                        all_fids.append(rfid)
                    rtid = rf.get("thumbnail_file_id")
                    if rtid:
                        all_fids.append(rtid)

        if "poll_data" in p.get("content", {}):
            poll_post_ids.append(p["id"])
        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                if "poll_data" in r.get("content", {}):
                    poll_post_ids.append(r["id"])

    # Параллельные запросы
    tasks = []
    if all_fids:
        from common.database import (
            get_mirrors_batch,
            get_duplicate_counts,
            get_blurhashes_batch,
            get_failed_files_batch,
        )

        tasks.append(get_duplicate_counts(all_fids))
        tasks.append(get_blurhashes_batch(all_fids))
        tasks.append(get_mirrors_batch(all_fids))
        tasks.append(get_failed_files_batch(all_fids))

    if poll_post_ids:
        from common.database import get_poll_results_batch
        tasks.append(get_poll_results_batch(poll_post_ids))

    # Бэклинки теперь тоже в пуле задач
    if all_post_ids:

        async def fetch_backlinks_task(ids):
            try:
                db = await get_pool()
                placeholders = ",".join("?" for _ in ids)
                q = f"SELECT target_post_num, source_post_num FROM Backlinks WHERE target_post_num IN ({placeholders})"
                res = defaultdict(list)
                async with db.execute(q, ids) as cursor:
                    async for row in cursor:
                        res[row[0]].append(row[1])
                return res
            except Exception:
                return {}

        tasks.append(fetch_backlinks_task(all_post_ids))

    results = await asyncio.gather(*tasks, return_exceptions=True)

    dupe_map, blur_map, mirror_map = {}, {}, {}
    failed_set = set()
    res_idx = 0
    if all_fids:
        dupe_map = (
            results[res_idx] if not isinstance(results[res_idx], Exception) else {}
        )
        res_idx += 1
        blur_map = (
            results[res_idx] if not isinstance(results[res_idx], Exception) else {}
        )
        res_idx += 1
        mirror_map = (
            results[res_idx] if not isinstance(results[res_idx], Exception) else {}
        )
        res_idx += 1
        failed_set = (
            results[res_idx]
            if not isinstance(results[res_idx], Exception)
            and isinstance(results[res_idx], (set, list, tuple))
            else set()
        )
        res_idx += 1

    poll_results_map = {}
    if poll_post_ids:
        val = results[res_idx]
        if not isinstance(val, Exception) and isinstance(val, dict):
            poll_results_map = val
        res_idx += 1

    # Достаем бэклинки из результатов gather
    backlinks_map = {}
    if all_post_ids:
        backlinks_map = (
            results[res_idx] if not isinstance(results[res_idx], Exception) else {}
        )

    # Применение данных
    for p in posts:
        # Backlinks
        db_bl = backlinks_map.get(p["id"], [])
        mem_bl = p.get("backlinks", [])
        p["backlinks"] = sorted(list(set(mem_bl) | set(db_bl)))

        # Polls
        if "poll_data" in p.get("content", {}):
            real_votes = poll_results_map.get(p["id"], {})
            if real_votes:
                frontend_votes = {}
                for opt_idx, count in real_votes.items():
                    frontend_votes[str(opt_idx)] = [0] * count
                p["content"]["poll_data"]["votes"] = frontend_votes

        # Files (Attach metadata, BUT DO NOT SELECT URL YET)
        def attach_file_meta(file_list):
            for f in file_list:
                fid = f.get("original_file_id")
                if not fid:
                    continue
                f["blurhash"] = blur_map.get(fid)
                f["dupe_count"] = dupe_map.get(fid, 0)

                tid = f.get("thumbnail_file_id")
                is_orig_failed = (
                    (fid in failed_set)
                    or f.get("is_broken")
                    or (f.get("tags") in ("download_failed", "error"))
                )
                is_thumb_failed = (tid in failed_set) if tid else False

                if is_orig_failed:
                    f["is_broken"] = True
                    f["download_failed"] = True
                    f["original_url"] = ""
                    f["thumbnail_url"] = ""
                else:
                    # Сохраняем зеркала в скрытые поля для фазы гидратации
                    f["_mirrors"] = mirror_map.get(fid, {})
                    if is_thumb_failed:
                        f["thumbnail_download_failed"] = True
                        f["_thumb_mirrors"] = {}
                    else:
                        f["_thumb_mirrors"] = mirror_map.get(tid, {}) if tid else {}

        if p.get("content", {}).get("files"):
            attach_file_meta(p["content"]["files"])

        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                r_db_bl = backlinks_map.get(r["id"], [])
                r_mem_bl = r.get("backlinks", [])
                r["backlinks"] = sorted(list(set(r_mem_bl) | set(r_db_bl)))

                if "poll_data" in r.get("content", {}):
                    real_votes = poll_results_map.get(r["id"], {})
                    if real_votes:
                        frontend_votes = {}
                        for opt_idx, count in real_votes.items():
                            frontend_votes[str(opt_idx)] = [0] * count
                        r["content"]["poll_data"]["votes"] = frontend_votes

                if r.get("content", {}).get("files"):
                    attach_file_meta(r["content"]["files"])

    await apply_incognito_masking(posts)


def _strip_public_author_ids(posts: list[dict]) -> list[dict]:
    """Removes deterministic per-user author_id/user_id hashes from public JSON/WS payloads."""
    for p in posts:
        if not isinstance(p, dict):
            continue
        p.pop("author_id", None)
        p.pop("user_id", None)
        latest = p.get("latest_replies")
        if isinstance(latest, list):
            for r in latest:
                if isinstance(r, dict):
                    r.pop("author_id", None)
                    r.pop("user_id", None)
    return posts


def finalize_posts_for_user(
    posts: List[dict], user_id: int, is_ru: bool, op_author_id: str = None
):
    """
    ЛЕГКАЯ ФАЗА: Гидратация.
    op_author_id (хэш-строка) передается при просмотре конкретного треда.
    """
    if not posts:
        return

    # Предварительно вычисляем хэш текущего пользователя для сравнения
    user_hash = get_user_hash(user_id) if user_id else None

    for p in posts:
        p_author_hash = p.get("author_id")
        p_id = p.get("id") or p.get("post_num") or 0

        # 1. Метка "Это мой пост" (You)
        if user_hash and p_author_hash in (user_hash, iso_ephemeral_author_hash(p_id, user_hash)):
            p["is_yours"] = True

        # 2. Метка "Автор треда" (OP)
        # Если мы в контексте треда (op_author_id задан), помечаем посты его автора
        if op_author_id and p_author_hash == op_author_id:
            p["is_by_op"] = True

        # 3. Выбор зеркал
        def apply_urls(file_list):
            for f in file_list:
                if f.get("is_broken") or f.get("download_failed"):
                    f["original_url"] = ""
                    f["thumbnail_url"] = ""
                    continue
                mirrors = f.get("_mirrors", {})
                thumb_mirrors = f.get("_thumb_mirrors", {})
                f["original_url"], f["thumbnail_url"] = _select_mirror_strategically(
                    f, mirrors, thumb_mirrors, is_ru
                )
                if f.get("thumbnail_download_failed"):
                    f["thumbnail_url"] = f["original_url"]

        if p.get("content", {}).get("files"):
            apply_urls(p["content"]["files"])

        # Определяем OP для вложенных ответов (превью в ленте)
        # Если op_author_id не задан (лента), считаем текущий пост OP-ом
        effective_op_id = op_author_id if op_author_id else p_author_hash

        if p.get("latest_replies"):
            for r in p["latest_replies"]:
                r_id = r.get("id") or r.get("post_num") or 0
                if user_hash and r.get("author_id") in (user_hash, iso_ephemeral_author_hash(r_id, user_hash)):
                    r["is_yours"] = True
                if effective_op_id and r.get("author_id") == effective_op_id:
                    r["is_by_op"] = True
                if r.get("content", {}).get("files"):
                    apply_urls(r["content"]["files"])


@app.get("/welcome")
async def welcome_page(request: Request):

    return templates.TemplateResponse(
        request=request, name="landing.jinja2", context={"request": request}
    )


@app.get("/")
async def read_root(request: Request, user: dict | None = Depends(get_optional_user)):
    if ENABLE_MULTILANG:
        stream_cookie = request.cookies.get("stream")
        if not stream_cookie:
            return RedirectResponse(url="/welcome")
    lang = getattr(request.state, "lang", "ru")
    local_boards = localize_boards(lang)

    base_url = str(request.base_url).rstrip("/")
    meta_image = f"{base_url}/static/{random.choice(['logo.png', 'logo1.png'])}"

    return templates.TemplateResponse(
        request=request,
        name="index.jinja2",
        context={
            "request": request,
            "boards": local_boards,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "meta_image": meta_image,
        },
    )


@app.get("/login")
def login_page(request: Request):
    if "user" in request.session:
        return RedirectResponse(url="/")
    return templates.TemplateResponse(
        request=request,
        name="login.jinja2",
        context={
            "request": request,
            "BOT_USERNAME": BOT_USERNAME,
            "session": request.session,
        },
    )


@app.get("/rules", include_in_schema=False)
@app.get("/rules/")
async def rules_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="rules.jinja2",
        context={"request": request, "BOT_USERNAME": BOT_USERNAME},
    )


@app.get("/auth/logout")
async def auth_logout(request: Request):
    request.session.pop("user", None)
    return RedirectResponse(url="/")


@app.get("/search")
@limiter.limit("30/minute")
async def search_page(
    request: Request,
    query: str = "",
    archive: int = 0,
    user: dict | None = Depends(get_optional_user),
):
    query = (query or "").strip()[:200]
    archive = 1 if archive else 0
    clean_query = query

    observer_id = user["id"] if user else getattr(request.state, "guest_id", 0)

    results = (
        await search_posts(
            clean_query, observer_id=observer_id, only_archived=bool(archive)
        )
        if clean_query
        else []
    )
    results = await asyncio.to_thread(_convert_and_enrich_posts, results)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(results, is_ru=is_ru)
    return templates.TemplateResponse(
        request=request,
        name="search_results.jinja2",
        context={
            "request": request,
            "query": query,
            "posts": results,
            "boards": BOARD_CONFIG,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "archive": archive,
        },
    )


@app.get("/newspaper")
async def newspaper_today():
    import datetime

    today = datetime.date.today().strftime("%Y-%m-%d")
    return RedirectResponse(url=f"/newspaper/{today}")


@app.get("/newspaper/{year}-{month:int}-{day:int}")
async def newspaper_page(
    request: Request,
    year: int,
    month: int,
    day: int,
    user: dict | None = Depends(get_optional_user),
):
    date_str = f"{year}-{month:02d}-{day:02d}"
    data = await get_newspaper_data(date_str)

    if data and data.get("longest_posts"):
        data["longest_posts"] = _convert_and_enrich_posts(data["longest_posts"])
        await enrich_extra_data(data["longest_posts"])

    return templates.TemplateResponse(
        request=request,
        name="newspaper.jinja2",
        context={
            "request": request,
            "data": data,
            "boards": BOARD_CONFIG,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        },
    )


@app.get("/admin/serverConfig.json", include_in_schema=False)
async def api_dummy_config():
    """Заглушка для подавления 404 ошибок в логах от админки."""
    return JSONResponse({})


@app.get("/.well-known/apple-app-site-association", include_in_schema=False)
async def apple_app_site_association():
    return JSONResponse({"applinks": {"apps": [], "details": []}}, media_type="application/json")


@app.get("/.well-known/assetlinks.json", include_in_schema=False)
async def assetlinks_json():
    return JSONResponse([], media_type="application/json")


@app.get("/.well-known/security.txt", response_class=Response)
async def security_txt():
    return RedirectResponse(url="/static/security.txt")


@app.get("/favourites/")
async def favourites_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request=request,
        name="favourites.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, private"},
    )


@app.get("/overboard/")
async def overboard_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    user_agent = request.headers.get("user-agent", "").lower()
    bot_markers = [
        "bot",
        "crawl",
        "slurp",
        "spider",
        "mediapartners",
        "whatsapp",
        "telegram",
        "discord",
        "facebook",
        "pinterest",
    ]
    is_bot = any(marker in user_agent for marker in bot_markers)

    sort_mode = request.query_params.get("sort", "bump")
    if sort_mode not in ["bump", "new", "random"]:
        sort_mode = "bump"
    view_mode = request.query_params.get("view", "threads")
    if view_mode not in ["threads", "posts", "all"]:
        view_mode = "threads"

    # Support overboard modes: ?mode=catalog (only OP posts) and ?mode=live (live feed with replies)
    mode_param = request.query_params.get("mode", "").lower().strip()
    if mode_param in ["catalog", "live"]:
        overboard_mode = mode_param
    elif view_mode == "catalog":
        overboard_mode = "catalog"
    else:
        overboard_mode = "live"

    selected_boards = request.query_params.getlist("boards") or None
    boards_key = ",".join(sorted(selected_boards)) if selected_boards else "all"
    stream = getattr(request.state, "stream", "ru")

    over_ver = BOARD_VERSIONS.get("overboard", 0)
    cache_key = f"bot_overboard_html:{sort_mode}:{view_mode}:{overboard_mode}:{boards_key}:{stream}:{over_ver}"
    if is_bot and not user:
        backend = _get_cache_backend_safe()
        if backend:
            cached = await backend.get(cache_key)
            if cached:
                return HTMLResponse(content=cached)

    posts = []
    is_skeleton = False

    observer_id = user["id"] if user else getattr(request.state, "guest_id", 0)
    reply_limit = 0 if overboard_mode == "catalog" else 3  # reply_limit=3 default for live feed
    if view_mode == "threads":
        raw_posts = await get_op_posts_for_board(
            selected_boards,
            sort_by=sort_mode,
            page=1,
            page_size=50,
            stream=request.state.stream,
            observer_id=observer_id,
            ignore_pin=True,
            reply_limit=reply_limit,
        )
    elif view_mode == "posts":
        raw_posts = await get_global_feed_posts(
            selected_boards,
            page=1,
            page_size=50,
            stream=request.state.stream,
            observer_id=observer_id,
            include_chat=False,
            sort_by=sort_mode,
        )
    else:
        raw_posts = await get_global_feed_posts(
            selected_boards,
            page=1,
            page_size=50,
            stream=request.state.stream,
            observer_id=observer_id,
            include_chat=True,
            sort_by=sort_mode,
        )
    posts = await asyncio.to_thread(_convert_and_enrich_posts, raw_posts)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(posts, is_ru=is_ru)

    lang = getattr(request.state, "lang", "ru")
    local_boards = localize_boards(lang)

    context = {
        "request": request,
        "posts": posts,
        "site_mode": SITE_ACCESS_MODE,
        "session": {"user": user},
        "boards": local_boards,
        "all_boards": {
            k: v
            for k, v in local_boards.items()
            if str(k).lower() not in ("all", "trash", "test")
            and "global system" not in str(v.get("name", "")).lower()
        },
        "current_sort": sort_mode,
        "current_view": view_mode,
        "current_mode": overboard_mode,
        "selected_boards": selected_boards or [],
        "is_skeleton": is_skeleton,
    }

    html_content = await asyncio.to_thread(
        templates.get_template("overboard.jinja2").render, context
    )

    if is_bot and not user:
        backend = _get_cache_backend_safe()
        if backend:
            await backend.set(cache_key, html_content, expire=300)  # Кэш на 5 минут

    return HTMLResponse(content=html_content)


@app.get("/history/")
async def history_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request=request,
        name="history.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, private"},
    )


@app.get("/faq/")
async def faq_page(request: Request, user: dict | None = Depends(get_optional_user)):
    return templates.TemplateResponse(
        request=request,
        name="faq.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "bot_username": BOT_USERNAME,
        },
    )


@app.get("/about/")
async def about_page(request: Request, user: dict | None = Depends(get_optional_user)):
    return templates.TemplateResponse(
        request=request,
        name="about.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        },
    )


class IncognitoToggleRequest(BaseModel):
    enabled: bool


@app.get("/api/my/incognito")
async def api_get_my_incognito(user: dict = Depends(get_required_user)):
    is_incognito = await is_user_isolated(int(user["id"]))
    return JSONResponse(
        {"is_incognito": is_incognito},
        headers={"Cache-Control": "no-store, private"},
    )


@app.post("/api/my/incognito")
@limiter.limit("30/minute", key_func=get_user_id_from_session)
async def api_toggle_my_incognito(
    request: Request,
    data: IncognitoToggleRequest,
    user: dict = Depends(get_required_user),
):
    new_state = await set_user_incognito_status(int(user["id"]), data.enabled)
    return JSONResponse(
        {"status": "ok", "is_incognito": new_state},
        headers={"Cache-Control": "no-store, private"},
    )


@app.get("/my/")
async def my_posts_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    user_stats = None
    is_incognito = False
    if user:
        try:
            u_id = int(user["id"])
            is_incognito = await is_user_isolated(u_id)
            from stats_generator import fetch_user_stats_data, _get_slang_comment, generate_schizo_name
            user_stats = fetch_user_stats_data(u_id, "b")
            user_stats["schizo_name"] = generate_schizo_name(u_id)
            user_stats["comment"] = _get_slang_comment(
                user_stats["posts_count"], user_stats["rank"], user_stats["balance"]
            )
        except Exception as e:
            logger.warning(f"Failed to fetch user stats for my_posts: {e}")

    return templates.TemplateResponse(
        request=request,
        name="my_posts.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "BOT_USERNAME": BOT_USERNAME,
            "user_stats": user_stats,
            "is_incognito": is_incognito,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, private"},
    )


@app.get("/my/replies")
async def my_replies_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request=request,
        name="my_replies.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "BOT_USERNAME": BOT_USERNAME,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, private"},
    )


@app.get("/api/my/replies/count")
async def api_my_replies_count(user: dict = Depends(get_current_user_or_guest)):
    count = await get_unread_replies_count(int(user["id"]))
    return {"count": count}


@app.get("/api/my/replies/list")
@limiter.limit("30/minute", key_func=get_user_id_from_session)
async def api_my_replies_list(
    request: Request,
    page: int = 0,
    user: dict = Depends(get_current_user_or_guest),
):
    page = max(0, min(page, 500))
    limit = 20
    offset = page * limit
    replies = await get_user_replies(int(user["id"]), limit, offset)
    return replies


class MarkReadRequest(BaseModel):
    ids: List[int] = []


@app.post("/api/my/replies/read")
@limiter.limit("30/minute", key_func=get_user_id_from_session)
async def api_my_replies_read(
    request: Request,
    data: MarkReadRequest,
    user: dict = Depends(get_current_user_or_guest),
):
    clean_ids = data.ids[:200] if data.ids else None
    await mark_replies_read(int(user["id"]), clean_ids)
    return {"status": "ok"}


@app.get("/useful/")
async def useful_page(request: Request, user: dict | None = Depends(get_optional_user)):
    return templates.TemplateResponse(
        request=request,
        name="useful.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "BOT_USERNAME": BOT_USERNAME,
            "t": request.state.t,
        },
    )


@app.get("/archive/")
async def archive_hub_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):

    if SITE_ACCESS_MODE == "PRIVATE" and not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        request=request,
        name="archive_hub.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        },
    )


@app.get("/api/file/tags")
async def api_get_file_tags(file_id: str):
    """Возвращает теги для файла"""
    tags = await get_file_tags(file_id)
    return {"tags": tags}


@app.api_route("/search/tags", methods=["GET", "HEAD"])
@app.api_route("/search/tags/", methods=["GET", "HEAD"])
@limiter.limit("60/minute")
async def search_tags_page(
    request: Request,
    tags: str = "",
    page: int = 1,
    user: dict | None = Depends(get_optional_user),
):
    page = max(1, min(page, 500))
    tags = (tags or "").strip()[:200]
    # 1. Формируем уникальный ключ для кэша (зависит от тегов и страницы)
    # Кэшируем только для гостей (чтобы у админов работали кнопки)
    cache_key = f"search_tags:{tags}:{page}"
    backend = _get_cache_backend_safe()

    if not user and backend:
        cached_html = await backend.get(cache_key)
        if cached_html:
            return HTMLResponse(content=cached_html)

    # 2. Если в кэше нет - ищем в базе
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    search_images = []

    if tag_list:
        offset = (page - 1) * 60
        files_found = await search_files_by_tags(tag_list, limit=60, offset=offset)
        file_scores = {f["file_id"]: f["score"] for f in files_found}
        file_ids = list(file_scores.keys())

        raw_posts = await get_posts_by_file_ids(file_ids)
        posts = await asyncio.to_thread(_convert_and_enrich_posts, raw_posts)
        await enrich_extra_data(posts)

        # Сортировка по релевантности
        def calculate_relevance(post):
            content_files = post.get("content", {}).get("files", [])
            scores = [
                file_scores.get(f.get("original_file_id"), 0) for f in content_files
            ]
            return max(scores) if scores else 0

        posts.sort(
            key=lambda p: (calculate_relevance(p), p.get("timestamp", 0)), reverse=True
        )

        for post in posts:
            post_id = post.get("id")
            board_id = post.get("board_id")
            if not post_id or not board_id:
                continue
            content = post.get("content", {})
            files = content.get("files", [])
            if not isinstance(files, list):
                continue
            for f in files:
                if not isinstance(f, dict):
                    continue
                if f.get("type") in [
                    "image",
                    "photo",
                    "sticker",
                    "gif",
                    "video",
                    "animation",
                    "video_note",
                ]:
                    img_entry = f.copy()
                    img_entry["parent_post_id"] = post_id
                    img_entry["parent_board_id"] = board_id
                    search_images.append(img_entry)

    if request.headers.get("accept") == "application/json":
        return search_images

    # 3. Рендерим шаблон в текст
    html_content = templates.get_template("search_results.jinja2").render(
        {
            "request": request,
            "query": f"Tags: {tags}",
            "search_images": search_images,
            "boards": BOARD_CONFIG,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "is_tag_search": True,
        }
    )

    # 4. Сохраняем текст в кэш (на 10 минут)
    if not user and backend:
        await backend.set(cache_key, html_content, expire=600)

    return HTMLResponse(content=html_content)


@app.api_route("/tags", methods=["GET", "HEAD"])
@app.api_route("/tags/", methods=["GET", "HEAD"])
async def tags_index_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    # Кэшируем страницу целиком на 5 минут для всех
    cache_key = "tags_index_page_html"
    backend = _get_cache_backend_safe()

    if not user and backend:
        cached = await backend.get(cache_key)
        if cached:
            return HTMLResponse(content=cached)

    # Получаем топ тегов
    tags = await get_recent_tags_summary(limit_files=5000, top_n=200)
    tags.sort(key=lambda x: x[0])

    lang = getattr(request.state, "lang", "ru")
    base_title = "Popular Tags" if lang == "en" else "Популярные теги"

    html_content = templates.get_template("tags_index.jinja2").render(
        {
            "request": request,
            "tags": tags,
            "boards": BOARD_CONFIG,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "meta_title": base_title,
        }
    )

    if not user and backend:
        await backend.set(cache_key, html_content, expire=300)

    return HTMLResponse(content=html_content)


@app.api_route("/tags/{tag_name}", methods=["GET", "HEAD"])
@app.api_route("/tags/{tag_name}/", methods=["GET", "HEAD"])
async def tag_seo_page(
    request: Request,
    tag_name: str,
    page: int = 1,
    user: dict | None = Depends(get_optional_user),
):
    page = max(1, min(page, 500))
    clean_tag = tag_name.strip().removesuffix(".html").removesuffix(".htm").replace("-", " ")[:100]

    # Кэшируем страницу конкретного тега
    cache_key = f"seo_tag:{clean_tag}:{page}"
    backend = _get_cache_backend_safe()

    if not user and backend:
        cached = await backend.get(cache_key)
        if cached:
            return HTMLResponse(content=cached)

    # Поиск (тот же механизм, что и выше, но для SEO страницы)
    offset = (page - 1) * 60
    files_found = await search_files_by_tags([clean_tag], limit=60, offset=offset)
    file_ids = [f["file_id"] for f in files_found]

    raw_posts = await get_posts_by_file_ids(file_ids)
    posts = await asyncio.to_thread(_convert_and_enrich_posts, raw_posts)
    await enrich_extra_data(posts, is_ru=True)

    search_images = []
    for post in posts:
        # Упрощенная сборка картинок для SEO
        if post.get("content", {}).get("files"):
            for f in post["content"]["files"]:
                f["parent_post_id"] = post["id"]
                f["parent_board_id"] = post["board_id"]
                search_images.append(f)

    meta_title = f"{clean_tag.title()} Archive"
    meta_desc = f"Best {clean_tag} content."

    html_content = templates.get_template("search_results.jinja2").render(
        {
            "request": request,
            "query": f"Tag: {clean_tag}",
            "search_images": search_images,
            "boards": BOARD_CONFIG,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "is_tag_search": True,
            "meta_title": meta_title,
            "meta_description": meta_desc,
            "current_tag": clean_tag,
        }
    )

    if not user and backend:
        await backend.set(cache_key, html_content, expire=600)

    return HTMLResponse(content=html_content)


@app.get("/{board_id}/index.json")
@cache(expire=60)
@app.get("/{board_id}/{page}.json")
async def api_makaba_index(request: Request, board_id: str, page: str = "index"):

    if board_id not in BOARD_CONFIG:
        return JSONResponse({"Error": "Board not found"}, status_code=404)
    page_num = 0
    if page != "index":
        try:
            page_num = int(page)
        except Exception:
            if page == "catalog":
                return await api_makaba_catalog(board_id)
            raise HTTPException(404)
    threads = await get_op_posts_for_board(board_id, page=page_num + 1, page_size=20)
    threads = await asyncio.to_thread(_convert_and_enrich_posts, threads)
    await apply_incognito_masking(threads)
    makaba_threads = []
    for thread in threads:
        op_obj = to_makaba_post(thread, board_id)
        posts_list = [op_obj]
        if "latest_replies" in thread and thread["latest_replies"]:
            for reply in thread["latest_replies"]:
                posts_list.append(to_makaba_post(reply, board_id))
        makaba_threads.append(
            {
                "posts": posts_list,
                "posts_count": thread.get("reply_count", 0) + 1,
                "files_count": 0,
            }
        )
    return {
        "Board": board_id,
        "BoardName": BOARD_CONFIG[board_id]["name"],
        "threads": makaba_threads,
    }


@app.get("/{board_id}/catalog.json")
@cache(expire=60)
async def api_makaba_catalog(board_id: str):

    if board_id not in BOARD_CONFIG:
        return JSONResponse({}, status_code=404)
    threads = await get_op_posts_for_board(
        board_id, sort_by="bump", page=1, page_size=100
    )
    threads = await asyncio.to_thread(_convert_and_enrich_posts, threads)
    await apply_incognito_masking(threads)
    makaba_threads = []
    for thread in threads:
        op_obj = to_makaba_post(thread, board_id)
        op_obj["threads_count"] = thread.get("reply_count", 0)
        makaba_threads.append(op_obj)
    return {"threads": makaba_threads}


@app.get("/{board_id}/res/{thread_num}.json")
@cache(expire=10)
async def api_makaba_thread(board_id: str, thread_num: int):

    if board_id not in BOARD_CONFIG:
        return JSONResponse({}, status_code=404)
    real_thread_id = await get_thread_op_by_post_num(thread_num)
    if not real_thread_id:
        return JSONResponse({"Error": "Thread not found"}, status_code=404)
    thread_num = int(real_thread_id)
    thread_data = await get_thread_by_op_post(thread_num)
    if not thread_data:
        return JSONResponse({"Error": "Thread not found"}, status_code=404)
    op_post, replies = thread_data
    op_post = _convert_and_enrich_posts([op_post])[0]
    replies = _convert_and_enrich_posts(replies)
    masked_all = await apply_incognito_masking([op_post] + replies)
    op_post = masked_all[0]
    replies = masked_all[1:]
    all_posts = [to_makaba_post(op_post, board_id)]
    for p in replies:
        all_posts.append(to_makaba_post(p, board_id))
    return {
        "Board": board_id,
        "current_thread": str(thread_num),
        "threads": [{"posts": all_posts}],
        "unique_posters": "0",
    }


@app.get("/api/stats/detailed")
@cache(expire=600)
async def api_detailed_stats():
    return await get_detailed_statistics()


@app.get("/api/captcha/status")
async def api_captcha_status():
    val = await get_setting_cached("captcha_enabled")
    return {"enabled": val == "true"}


@app.get("/api/pow/challenge")
async def api_public_pow_challenge(
    request: Request, user: dict = Depends(get_current_user_or_guest)
):
    """
    Отдает задачу PoW.
    Логика:
    1. Если PoW выключен админом -> сложность 0.
    2. Если PoW включен, но юзер "свой" -> сложность 0.
    3. Иначе -> даем задачу.
    """
    is_enabled = (await get_system_setting("pow_enabled")) == "true"
    if not is_enabled:
        return {"challenge": "", "difficulty": 0}
    is_trusted = False
    if not user.get("is_guest"):
        is_trusted = True
    else:
        guest_id = int(user["id"])
        async with get_db_connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT created_at FROM Users WHERE user_id = ?", (guest_id,)
                )
            ).fetchone()
            if row and row[0]:
                age = time.time() - row[0]
                if age > 3600:
                    is_trusted = True
    if is_trusted:
        return {"challenge": "", "difficulty": 0}

    return get_pow_challenge_data()


class PowToggleRequest(BaseModel):
    enabled: bool


import gzip

# --- ВЕЧНЫЕ ГЕНЕРАТОРЫ (СМЕРТЬ БОТАМ, 0% CPU) ---

# 1. GZIP: 10MB нулей сжаты в ~10KB. Бот распаковывает их вечно.
_ZEROS = b"\x00" * 10 * 1024 * 1024
_COMPRESSED_ZEROS = gzip.compress(_ZEROS)

# 2. HTML: Бесконечная вложенность дивов. Убивает парсеры.
_HTML_CHUNK = (b'<div class="wrapper"><div class="container">' * 500) + b"\n"

# 3. XML: Для сканеров типа _vti_bin. Бесконечная структура.
_XML_CHUNK = (
    b"<item><title>Infinite Loop</title><description>"
    + (b"blah " * 100)
    + b"</description></item>\n"
)

# 4. JS: Бесконечный поток валидных комментариев.
_JS_HEAD = b"console.log('Starting...');\n"
_JS_CHUNK = b"/* " + (b"x" * 4096) + b" */\n"


async def gzip_bomb_generator():
    """Отдает бесконечные гигабайты распакованных нулей."""
    try:
        while True:
            yield _COMPRESSED_ZEROS
            await asyncio.sleep(0.05)  # Не грузим свой канал, держим бота на крючке
    except asyncio.CancelledError:
        pass


async def html_depth_charge_generator():
    """Ломает DOM-парсеры бесконечной вложенностью."""
    yield b"<!DOCTYPE html><html><body>"
    try:
        while True:
            yield _HTML_CHUNK
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        pass


async def xml_tarpit_generator():
    """Ловушка для XML/RSS сканеров."""
    yield b'<?xml version="1.0"?><rss version="2.0"><channel>'
    try:
        while True:
            yield _XML_CHUNK
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        pass


async def js_infinite_stream_generator():
    """Вешает JS-движки, ожидающие конца файла."""
    yield _JS_HEAD
    try:
        while True:
            yield _JS_CHUNK
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        pass


async def slow_death_generator():
    """Классический Slow Loris: 1 байт раз в 20 секунд."""
    try:
        while True:
            yield b" "
            await asyncio.sleep(20)
    except asyncio.CancelledError:
        pass


async def managed_troll_generator(gen):
    """Обертка для контроля количества активных 'токсичных' соединений."""
    global ACTIVE_TROLL_CONNS
    ACTIVE_TROLL_CONNS += 1
    try:
        async for chunk in gen:
            yield chunk
    finally:
        ACTIVE_TROLL_CONNS -= 1


@app.api_route("/api/v1/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/rest/v1/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/api/v2/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/api/v3/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/api/adx/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/api/stats/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/api/census/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/admin/{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/.env", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/config.json", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/config.js", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/config.php", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/hello.world", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/mcp", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/sse", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/wp-{path:path}", methods=["GET", "POST", "PROPFIND"])
@app.api_route("/", methods=["PROPFIND"])  # <--- ГЛАВНАЯ ЛОВУШКА ДЛЯ WebDAV БОТОВ
@app.api_route(
    "/autodiscover/{path:path}",
    methods=["GET", "POST", "PROPFIND"],
    include_in_schema=False,
)
@app.api_route(
    "/owa/{path:path}", methods=["GET", "POST", "PROPFIND"], include_in_schema=False
)
@app.api_route(
    "/.git/{path:path}", methods=["GET", "POST", "PROPFIND"], include_in_schema=False
)
async def honey_pot_troll(request: Request):
    client_ip = get_real_ip(request)
    path = request.url.path.lower()

    if path.endswith(
        (
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".gif",
            ".mp4",
            ".webm",
            ".mov",
            ".mkv",
            ".html",
            ".js",
            ".css",
        )
    ):
        return Response(status_code=404)

    session_data = request.scope.get("session") if hasattr(request, "scope") else None
    user = session_data.get("user") if isinstance(session_data, dict) else None
    if user and user.get("is_admin"):
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    # ПРОВЕРКА ЛИМИТА: Если ловушки переполнены, просто отдаем 404, чтобы не вешать сервер
    if ACTIVE_TROLL_CONNS >= MAX_TROLL_CONNS:
        return Response(status_code=404)

    BOT_VIOLATIONS[client_ip] += 1
    hit_count = BOT_VIOLATIONS[client_ip]
    if hit_count >= 20:
        IP_BAN_LIST[client_ip] = time.time() + 86400 * 365
        return StreamingResponse(
            managed_troll_generator(gzip_bomb_generator()),
            media_type="application/octet-stream",
            headers={"Content-Encoding": "gzip"},
        )

    # АНАЛИЗ ЖЕРТВЫ: Подбираем идеальный яд
    path = request.url.path.lower()
    method = request.method.upper()  # Получаем метод
    accept = request.headers.get("Accept", "").lower()

    strategy = "slow"  # По умолчанию - медленная смерть

    # НОВОЕ: Если это PROPFIND - сразу XML ловушку (это WebDAV протокол)
    if method == "PROPFIND":
        strategy = "xml"

    # 1. Если ищет файлы/архивы -> GZIP BOMB
    elif any(
        x in path
        for x in [
            ".zip",
            ".tar",
            ".gz",
            ".sql",
            ".dump",
            ".bak",
            "backup",
            "admin",
            ".env",
            ".old",
        ]
    ):
        strategy = "gzip"

    # 2. Если ищет веб-страницу -> HTML DEPTH CHARGE
    elif "html" in accept or path.endswith((".php", ".asp", "/")):
        strategy = "html"

    # 3. Если ищет XML/RSS/SharePoint (_vti_bin) -> XML TARPIT
    elif "xml" in accept or "_vti" in path or ".rss" in path or ".xml" in path:
        strategy = "xml"

    # 4. Если ищет скрипты -> JS INFINITY
    elif ".js" in path or "json" in accept:
        strategy = "js"

    logger.warning(
        f"🪤 TROLLING {client_ip} with [{strategy.upper()}] on {path} ({method})"
    )

    # ИСПОЛНЕНИЕ НАКАЗАНИЯ
    if strategy == "gzip":
        filename = f"database_dump_{secrets.token_hex(4)}.sql.gz"
        return StreamingResponse(
            managed_troll_generator(gzip_bomb_generator()),
            media_type="application/x-gzip",
            headers={
                "Content-Encoding": "gzip",
                "Content-Disposition": format_content_disposition("attachment", filename),
            },
        )

    elif strategy == "html":
        return StreamingResponse(
            managed_troll_generator(html_depth_charge_generator()),
            media_type="text/html",
        )

    elif strategy == "xml":
        return StreamingResponse(
            managed_troll_generator(xml_tarpit_generator()),
            media_type="application/xml",
        )

    elif strategy == "js":
        return StreamingResponse(
            managed_troll_generator(js_infinite_stream_generator()),
            media_type="application/javascript",
        )

    else:  # slow death
        return StreamingResponse(
            managed_troll_generator(slow_death_generator()), media_type="text/plain"
        )


@app.get("/admin/login")
async def fake_admin_panel(request: Request):
    """
    Фейковая админка. Принимает любой пароль.
    """
    return HTMLResponse("""
    <html>
    <head>
        <title>Admin Panel - Restricted Area</title>
        <style>
            body { background: #000; color: #0f0; font-family: monospace; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }
            .box { border: 1px solid #0f0; padding: 20px; width: 300px; }
            input { background: #111; border: 1px solid #0f0; color: #fff; width: 100%; padding: 5px; margin-bottom: 10px; }
            button { background: #0f0; color: #000; border: none; padding: 5px 15px; cursor: pointer; width: 100%; font-weight: bold; }
        </style>
    </head>
    <body>
        <div class="box">
            <h2 style="text-align:center; margin-top:0;">🛑 TOP SECRET</h2>
            <form action="/admin/dashboard_fake" method="post">
                <label>Username:</label>
                <input type="text" name="user">
                <label>Password:</label>
                <input type="password" name="pass">
                <button type="submit">LOGIN</button>
            </form>
        </div>
    </body>
    </html>
    """)


@app.post("/admin/dashboard_fake")
async def fake_admin_dashboard(request: Request):
    """
    Скример или фейковый лог ФСБ.
    """
    client_ip = get_real_ip(request)
    clean_ip_js = json.dumps(str(client_ip))
    return HTMLResponse(f"""
    <html>
    <body style="background:#000; color:red; font-family:monospace; font-size:16px;">
        <pre id="log"></pre>
        <script>
            const ip = {clean_ip_js};
            const logs = [
                "ACCESS GRANTED.",
                "INITIATING TRACE ON IP: " + ip,
                "GEOLOCATION LOCK... SUCCESS.",
                "UPLOADING BIOMETRIC DATA...",
                "SENDING REPORT TO LOCAL AUTHORITIES...",
                "DELETING SYSTEM32 ON CLIENT...",
                "ENCRYPTING LOCAL DRIVES...",
                "THANK YOU FOR VISITING."
            ];
            let i = 0;
            const el = document.getElementById('log');
            setInterval(() => {{
                if(i < logs.length) {{
                    el.innerHTML += logs[i] + "\\n";
                    i++;
                }}
            }}, 800);
        </script>
    </body>
    </html>
    """)


@app.post("/api/admin/troll_ip")
async def api_admin_troll_ip(
    data: AdminTrollRequest, user: dict = Depends(get_required_user)
):
    """Включает режим ловушки для конкретного IP."""
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")

    # Валидация IP (базовая)
    try:
        ipaddress.ip_address(data.ip)
    except ValueError:
        raise HTTPException(400, "Invalid IP format")

    expires = time.time() + data.duration
    IP_TROLL_CONFIG[data.ip] = {"mode": data.mode, "expires": expires}

    # Также дублируем в основной бан-лист для веса
    IP_BAN_LIST[data.ip] = expires

    log_system_event(
        f"🪤 TROLL ENABLED: {data.ip} | Mode: {data.mode} | For: {data.duration // 60} min"
    )
    return {"status": "ok", "message": f"IP {data.ip} trapped in {data.mode} hell."}


@app.get("/api/admin/troll_list")
async def api_admin_troll_list(user: dict = Depends(get_required_user)):
    """Возвращает список текущих активных ловушек."""
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")

    now = time.time()
    active_traps = []
    for ip, cfg in list(IP_TROLL_CONFIG.items()):
        if cfg["expires"] > now:
            active_traps.append(
                {"ip": ip, "mode": cfg["mode"], "remaining": int(cfg["expires"] - now)}
            )
        else:
            del IP_TROLL_CONFIG[ip]

    return active_traps


@app.post("/api/admin/toggle_pow")
async def api_toggle_pow(
    data: PowToggleRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    val = "true" if data.enabled else "false"
    await set_system_setting("pow_enabled", val)
    status = "ON" if data.enabled else "OFF"
    log_system_event(f"🛡️ PoW SHIELD is now {status}")
    return {"status": "ok", "mode": status}


class AdminInspectUserRequest(BaseModel):
    user_id: int


@app.post("/api/admin/set_setting")
async def api_set_system_setting(
    data: SystemSettingRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    await set_system_setting(data.key, data.value)
    get_setting_cached.cache_clear()
    return {"status": "ok"}


@app.get("/api/admin/get_setting")
async def api_get_system_setting(key: str, user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    val = await get_system_setting(key)
    return {"key": key, "value": val}


@app.get("/api/admin/firewall_status")
async def api_firewall_status(user: dict = Depends(get_required_user)):
    """Показывает текущие баны в оперативной памяти."""
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")

    now = time.time()
    # Показываем только активные баны
    active_bans = {
        ip: f"{int(exp - now)} сек" for ip, exp in IP_BAN_LIST.items() if exp > now
    }
    # Показываем подозрительных (у кого > 0 нарушений)
    suspicious = {ip: count for ip, count in BOT_VIOLATIONS.items() if count > 0}

    return {
        "banned_ips": active_bans,
        "suspicious_ips": suspicious,
        "total_banned": len(active_bans),
    }


class FirewallClearRequest(BaseModel):
    ip: Optional[str] = None


@app.post("/api/admin/firewall_clear")
async def api_firewall_clear(
    data: FirewallClearRequest, user: dict = Depends(get_required_user)
):
    """Снимает бан в памяти (без перезагрузки)."""
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")

    if data.ip:
        IP_BAN_LIST.pop(data.ip, None)
        BOT_VIOLATIONS.pop(data.ip, None)
        return {"status": "ok", "message": f"IP {data.ip} разбанен и очищен."}
    else:
        # Если IP не передан, чистим всё
        IP_BAN_LIST.clear()
        BOT_VIOLATIONS.clear()
        return {"status": "ok", "message": "ПОЛНЫЙ СБРОС ФАЕРВОЛА."}


@app.get("/api/admin/recent_posts")
async def api_admin_recent_posts(user: dict = Depends(get_required_user)):
    """Возвращает последние посты для Live Feed при загрузке."""
    if not check_perm(user, "janitor"):
        raise HTTPException(403, "Forbidden")

    posts = await get_recent_posts_global(30)
    result = []
    for p in posts:
        txt = p.get("content", {}).get("text") or ""
        preview = (txt[:100] + "...") if len(txt) > 100 else txt
        if not preview and p.get("content", {}).get("files"):
            preview = "[Медиа файл]"

        result.append(
            {
                "id": p["id"],
                "board": p["board_id"],
                "text": preview,
                "time": datetime.fromtimestamp(p["timestamp"]).strftime("%H:%M:%S"),
                "author": str(p["author_id"]),
            }
        )
    return result


@app.post("/api/admin/inspect_user")
async def api_admin_inspect_user(
    data: AdminInspectUserRequest, user: dict = Depends(get_required_user)
):
    """Возвращает полное досье на юзера."""
    if not check_perm(user, "mod"):
        raise HTTPException(403, "Forbidden")

    info = await get_full_user_info(data.user_id)
    if not info:
        return {"found": False}
    info["user_hash"] = get_user_hash(info["user_id"])

    return {"found": True, "data": info}


@app.get("/api/admin/pow_status")
async def api_get_pow_status(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    val = await get_system_setting("pow_enabled")
    return {"enabled": val == "true"}


@app.post("/api/admin/toggle_captcha")
async def api_toggle_captcha(
    data: dict = Body(...), user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    enabled = data.get("enabled", False)
    await set_system_setting("captcha_enabled", "true" if enabled else "false")
    log_system_event(f"🛡️ CAPTCHA is now {'ON' if enabled else 'OFF'}")
    return {"status": "ok", "enabled": enabled}


@app.get("/api/captcha/generate")
@limiter.limit("20/minute")
async def api_captcha_generate(request: Request):
    now = time.time()
    to_del = [k for k, v in CAPTCHA_SESSIONS.items() if v["expires"] < now]
    for k in to_del:
        del CAPTCHA_SESSIONS[k]
    captcha_id = secrets.token_hex(16)
    modes = [
        "monkey",
        "bottle",
        "math",
        "word",
        "escobar",
        "fan",
        "find_odd",
        "spank",
        "humiliation",
        "clock",
        "can",
        "major",
        "protocol",
    ]
    mode = random.choice(modes)
    session_data = {"mode": mode, "expires": now + 2000}
    response_data = {"captcha_id": captcha_id, "mode": mode}
    if mode == "monkey":
        container_w, container_h = 300, 150
        log_x = random.randint(50, container_w - 50)
        log_y = random.randint(20, container_h - 100)
        monkey_x = 0
        monkey_y = 0
        for _ in range(10):
            monkey_x = random.randint(10, container_w - 40)
            monkey_y = random.randint(10, container_h - 40)
            if abs(monkey_x - log_x) > 60:
                break
        session_data.update({"target_x": log_x, "target_y": log_y})
        response_data.update(
            {
                "log_x": log_x,
                "log_y": log_y,
                "monkey_x": monkey_x,
                "monkey_y": monkey_y,
            }
        )
    elif mode == "bottle":
        start_angle = random.randint(-170, 170)
        session_data.update({"start_angle": start_angle})
        response_data.update({"start_angle": start_angle})
    elif mode == "math":
        a, b = random.randint(1, 10), random.randint(1, 10)
        op = random.choice(["+", "-", "*"])
        ans = a + b if op == "+" else (a - b if op == "-" else a * b)
        options = {ans}
        while len(options) < 3:
            options.add(ans + random.randint(-5, 5))
        opts_list = list(options)
        random.shuffle(opts_list)
        session_data.update({"answer": ans})
        response_data.update({"question": f"{a} {op} {b} = ?", "options": opts_list})
    elif mode == "word":
        words = [
            ("Х", "У", "Й"),
            ("Л", "О", "Х"),
            ("А", "Б", "У"),
            ("Ч", "М", "О"),
            ("Б", "А", "Н"),
            ("Х", "Р", "Ю"),
            ("Z", "O", "V"),
            ("К", "Е", "К"),
            ("П", "У", "К"),
            ("Г", "Е", "Й"),
        ]
        word = random.choice(words)
        shuffled = list(word)
        random.shuffle(shuffled)
        session_data.update({"word": "".join(word)})
        response_data.update({"chars": shuffled})
    elif mode == "escobar":
        session_data.update({"type": "logic_puzzle"})
    elif mode == "fan":
        session_data.update({"type": "skill_check"})
    elif mode == "find_odd":
        trap_index = random.randint(0, 8)
        session_data.update({"trap_index": trap_index})
        response_data.update({"trap_index": trap_index})
    elif mode == "spank":
        required_slaps = random.randint(6, 12)
        session_data.update({"required_slaps": required_slaps})
        response_data.update({"hint": f"Отшлепай её! ({required_slaps} раз)"})
    elif mode == "humiliation":
        phrases = [
            "Я люблю члены",
            "Слава Украине",
            "Слава России",
            "Я дегенерат",
            "Абу хуесос",
            "Джулуп",
            "Перемога",
            "Админ пидор",
            "Админ хуйло",
            "Я бот",
            "Я не человек",
            "Я слабак",
            "Я ничтожество",
            "Абу говноед",
            "1488",
            "Петушиная масть",
            "Сасаю хуи",
            "Двач лучше",
            "Я сосал",
            "Я обосрался",
            "Да не сыч я",
            "Я пердикс",
            "Тгач круто",
            "Моя мама шлюха",
            "Ссал в рот админу",
            "Путин хуйло",
            "Двач говно",
            "Обоссы меня",
            "Я люблю ебаться",
            "Ебал я вашу мать",
            "Админ еблан",
            "Я пидор",
            "+15",
            "Нормально долбит",
            "Я анимешник",
            "Ахмат сила",
            "Кадыров пидорас",
            "Я люблю хуй",
            "Капча говно",
            "Капчу придумал пидор",
            "Ссу в рот админу",
            "Пойду посру",
            "Я тупой школьник",
            "Меня ебало семеро",
            "666",
            "228",
            "Всем привет",
            "Степан Бандера",
            "Гомосексуализм",
            "Две вагины",
            "Аниме в лс",
            "Я русский",
            "Я хохол",
            "Труп бомжа",
            "Я люблю пельмени",
            "Прости меня",
            "Кадыров пидор",
            "Аллах акбар",
            "Я нищий",
            "Есть одна тян",
            "Гомонигры",
            "Донт вейв",
            "Гигачад",
            "Швайнокарась",
            "Контрнахрюк",
            "Опущенный",
            "У меня нет отца",
            "Я вырос в детдоме",
            "Выключи капчу",
            "Ебала жаба гадюку",
            "Я жалкое чмо",
            "Меня никто не любит",
            "Я хочу поесть говна",
            "Буду дрочить",
        ]
        phrase = random.choice(phrases)
        session_data.update({"phrase": phrase})
        response_data.update({"phrase": phrase})
    elif mode == "clock":
        h = random.randint(0, 11)
        m = random.randint(0, 11) * 5
        display_h = h if h > 0 else 12
        time_str = f"{display_h:02d}:{m:02d}"
        target_h_angle = (h * 30) + (m * 0.5)
        target_m_angle = m * 6
        session_data.update({"target_h": target_h_angle, "target_m": target_m_angle})
        response_data.update(
            {
                "display_time": time_str,
                "target_h": target_h_angle,
                "target_m": target_m_angle,
            }
        )
    elif mode == "can":
        session_data.update({"type": "skill_check"})
    elif mode == "major":
        user = request.session.get("user")
        if user and user.get("id"):
            user_id = safe_user_hash(user["id"])
        else:
            user_id = get_real_ip(request)
        random_post_num = random.randint(180000, 320999)
        response_data.update({"user_id": user_id, "post_num": random_post_num})
    elif mode == "protocol":
        random_post_num = random.randint(180000, 320999)
        response_data.update({"post_num": random_post_num})
    CAPTCHA_SESSIONS[captcha_id] = session_data
    return response_data


@app.get("/api/updates/{board_id}")
async def api_get_updates(board_id: str, since: float, request: Request):
    board_id = board_id.lower()
    if board_id != "overboard" and board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")
    safe_since = max(since, time.time() - 86400)
    raw_posts = await get_updates_since(board_id, safe_since)
    posts = await asyncio.to_thread(_convert_and_enrich_posts, raw_posts)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(posts, is_ru=is_ru)
    _strip_public_author_ids(posts)
    return Response(
        content=orjson.dumps(posts),
        media_type="application/json",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/api/admin/activity_stats")
async def api_admin_activity_stats(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    history = await get_activity_history(7)
    return {"history": history}


@app.get("/api/admin/mod_queue")
async def api_get_mod_queue(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    return await get_mod_queue()


class ModDecision(BaseModel):
    queue_id: int
    post_num: int
    action: str


@app.post("/api/admin/mod_decision")
async def api_mod_decision(data: ModDecision, user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    post = await get_post_by_num(data.post_num)
    board_id = post.get("board_id") if post else None
    thread_id = (post.get("thread_id") or post.get("id") or data.post_num) if post else None
    if data.action == "ban":
        if post:
            await ban_user_on_board(post["author_id"], post["board_id"])
            await delete_post_by_num(data.post_num)
            await _invalidate_post_caches(board_id, thread_id, data.post_num)
            log_system_event(f"🔨 NEURO-MOD BAN: Post #{data.post_num}")
    elif data.action == "delete":
        await delete_post_by_num(data.post_num)
        await _invalidate_post_caches(board_id, thread_id, data.post_num, bump_versions=bool(post))
        log_system_event(f"🗑️ NEURO-MOD DEL: Post #{data.post_num}")
    elif data.action == "ignore":
        # Actually clear blur / temp DeepCheck shadow on the post approved by the admin.
        try:
            from common.db_pool import db_transaction as _db_tx
            conn = await get_pool()
            changed = False
            unshadow = False
            async with _db_tx(conn):
                async with conn.execute(
                    "SELECT content, is_shadow FROM Posts WHERE post_num = ? LIMIT 1",
                    (int(data.post_num),),
                ) as cur:
                    row = await cur.fetchone()
                if row and row[0]:
                    p_content = json.loads(row[0]) if isinstance(row[0], str) else dict(row[0])
                    if isinstance(p_content, dict):
                        if p_content.pop("is_censored", None):
                            changed = True
                        unshadow = bool(p_content.pop("deepcheck_temp_shadow", None))
                        if not unshadow and row[1]:
                            async with conn.execute(
                                "SELECT reason, score FROM ModQueue WHERE id = ? LIMIT 1",
                                (int(data.queue_id),),
                            ) as mq_cur:
                                mq_row = await mq_cur.fetchone()
                            if mq_row and (float(mq_row[1] or 0) >= 0.9 or "prohibited_content" in str(mq_row[0] or "").lower()):
                                unshadow = True
                        if unshadow:
                            changed = True
                        if changed or unshadow:
                            await conn.execute(
                                "UPDATE Posts SET content = ?" + (", is_shadow = 0" if unshadow else "") + " WHERE post_num = ?",
                                (json.dumps(p_content, ensure_ascii=False), int(data.post_num)),
                            )
                            await conn.execute(
                                "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 1)",
                                (int(data.post_num), time.time()),
                            )
            if changed or unshadow:
                await _invalidate_post_caches(board_id, thread_id, data.post_num, bump_versions=bool(post))
                bq = getattr(getattr(app, "state", None), "broadcast_queue", None)
                if bq is not None:
                    updated_post = await get_post_for_broadcast(data.post_num)
                    if updated_post:
                        await bq.put(updated_post)
            log_system_event(f"✅ NEURO-MOD APPROVE: Post #{data.post_num}")
        except Exception as ign_err:
            logger.warning("Failed to clear blur on approve for post #%s: %s", data.post_num, ign_err)
    await resolve_mod_queue(data.queue_id)
    return {"status": "ok"}


ADMIN_BROADCAST_QUEUE = asyncio.Queue()


@app.websocket("/ws/admin/feed")
async def admin_feed_websocket(websocket: WebSocket):
    origin = websocket.headers.get("origin")
    if origin:
        origin_host = urlparse(origin).netloc.split(":")[0].lower()
        req_host = (websocket.headers.get("host") or "").split(":")[0].lower()
        if origin_host and req_host and origin_host != req_host and origin_host not in ("127.0.0.1", "localhost"):
            await websocket.close(code=1008)
            return

    user = websocket.session.get("user")
    if not user or not user.get("is_admin"):
        await websocket.close(code=1008)
        return

    try:
        await manager.connect(websocket, "admin_feed", "feed", "ru")
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        import traceback; traceback.print_exc()
    finally:
        manager.disconnect(websocket, "admin_feed", "feed", "ru")


@app.get("/api/media-feed/{board_id}")
async def api_get_media_feed(
    board_id: str,
    request: Request,
    page: int = Query(1, ge=1, le=10000),
    user: dict = Depends(get_current_user_or_guest),
):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")
    stream = getattr(request.state, "stream", "ru")
    observer_id = user["id"]
    raw_posts = await get_board_media_posts(
        board_id, page=page, page_size=20, stream=stream, observer_id=observer_id
    )
    posts = _convert_and_enrich_posts(raw_posts)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(posts, is_ru=is_ru)
    await apply_incognito_masking(posts, viewer_id=observer_id)
    playable_posts = []
    for post in posts:
        files = post.get("content", {}).get("files", [])
        clean_files = [
            f for f in files
            if _is_playable_random_media_file(
                f,
                media_kind="video" if f.get("type") in ("video", "gif", "animation", "video_note") else "image",
            )
            and (f.get("original_url") or f.get("original_file_id"))
        ]
        if clean_files:
            post["content"]["files"] = clean_files
            playable_posts.append(post)
    _strip_public_author_ids(playable_posts)
    return playable_posts


@app.get("/roulette")
@app.get("/roulette/")
async def roulette_redirect_alias():
    return RedirectResponse(url="/tv/random", status_code=301)


def _redirect_with_trailing_slash(request: Request, target_path: str) -> RedirectResponse:
    query = request.url.query
    url = f"{target_path}?{query}" if query else target_path
    return RedirectResponse(url=url, status_code=307)


def _register_trailing_slash_redirect(slashless_path: str) -> None:
    target_path = f"{slashless_path}/"

    async def _trailing_slash_redirect(request: Request):
        return _redirect_with_trailing_slash(request, target_path)

    app.add_api_route(
        slashless_path,
        _trailing_slash_redirect,
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )


for _slashless_route in (
    "/overboard",
    "/useful",
    "/archive",
    "/archive/threads",
    "/about",
    "/favourites",
    "/history",
    "/faq",
    "/my",
):
    _register_trailing_slash_redirect(_slashless_route)


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    role = user.get("role", "user")
    is_root = user.get("id") in ADMIN_IDS
    if role == "user" and not is_root:
        raise HTTPException(status_code=403, detail="Forbidden")
    return templates.TemplateResponse(
        request=request,
        name="admin.jinja2",
        context={
            "request": request,
            "boards": BOARD_CONFIG,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "user_role": role,
            "is_root": is_root,
        },
    )


@app.api_route("/{board_id}", methods=["GET", "HEAD"])
@app.api_route("/{board_id}/", methods=["GET", "HEAD"])
async def read_board_index_redirect(board_id: str):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404)
    """
    Редирект с корня доски сразу на треды.
    """
    return RedirectResponse(url=f"/{board_id}/threads/")


@app.get("/{board_id}/mode/")
async def read_board_mode_select(
    board_id: str, request: Request, user: dict | None = Depends(get_optional_user)
):
    """
    Старый Board Hub (выбор режима).
    """
    board_id = board_id.lower()
    if SITE_ACCESS_MODE == "PRIVATE" and not user:
        return RedirectResponse(url="/login")
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")
    lang = getattr(request.state, "lang", "ru")
    local_boards = localize_boards(lang)
    board_info = BOARD_CONFIG[board_id]

    return templates.TemplateResponse(
        request=request,
        name="board_hub.jinja2",
        context={
            "request": request,
            "board_id": board_id,
            "boards": local_boards,
            "board_info": board_info,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        },
    )


@app.get("/img/random")
async def random_image_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request=request,
        name="random_img.jinja2",
        context={
            "request": request,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "boards": BOARD_CONFIG,
        },
    )


@app.get("/api/img/next")
@limiter.limit("60/minute")
async def api_random_image_next(request: Request, boards: Optional[str] = None):
    try:
        from common.database import get_file_mirrors

        allowed_boards = None
        if boards:
            allowed_boards = [b.strip() for b in boards.split(",") if b.strip()]

        is_ru = await is_request_from_ru(request)
        deadline = time.monotonic() + RANDOM_API_DEADLINE_SEC
        seen_fids: set[str] = set()
        for _ in range(10):
            if time.monotonic() >= deadline:
                break
            post_data = await get_random_image_post(allowed_boards=allowed_boards)

            if not post_data:
                return JSONResponse({"error": "No images found"}, status_code=404)

            if isinstance(post_data["content"], str):
                try:
                    post_data["content"] = json.loads(post_data["content"])
                except Exception:
                    continue

            enriched_list = _convert_and_enrich_posts([post_data])
            post = enriched_list[0]

            target_file = None
            files = post["content"].get("files", [])

            idx = post.get("_selected_file_index")
            if idx is not None and 0 <= idx < len(files):
                candidate = files[idx]
                if candidate.get("type") in ["image", "photo", "sticker"] and _is_playable_random_media_file(candidate, media_kind="image"):
                    target_file = candidate
            if not target_file and files:
                valid_media = [
                    f for f in files
                    if f.get("type") in ["image", "photo", "sticker"]
                    and _is_playable_random_media_file(f, media_kind="image")
                ]
                if valid_media:
                    target_file = random.choice(valid_media)

            if not target_file:
                continue

            file_id = target_file.get("original_file_id")
            if not file_id or file_id in seen_fids:
                continue
            seen_fids.add(file_id)

            if not await _is_random_file_available_with_deadline(file_id, deadline):
                continue

            try:
                mirrors_dict = await get_file_mirrors(file_id)
            except Exception:
                mirrors_dict = {}
            src, _ = _select_mirror_strategically(target_file, mirrors_dict or {}, {}, is_ru)
            if not src:
                src = target_file.get("original_url") or f"/files/{file_id}"
            sources = _collect_random_media_sources(
                src, file_id, mirrors_dict, is_ru=is_ru, media_kind="image"
            )

            return {
                "src": src,
                "file_id": file_id,
                "sources": sources,
                "post_id": post["id"],
                "board_id": post["board_id"],
                "thread_id": post.get("thread_id") or post["id"],
                "type": target_file.get("type", "image"),
                "filename": target_file.get("filename", "file.jpg"),
                "is_censored": post["content"].get("is_censored", False),
            }

        return JSONResponse({"error": "No live images found"}, status_code=404)
    except Exception as e:
        logger.error(f"Random Image API Error: {e}", exc_info=True)
        await asyncio.sleep(0.5)
        return JSONResponse({"error": "Server error"}, status_code=500)


@app.get("/archive/threads/")
async def archive_threads_view(
    request: Request, page: int = 1, user: dict | None = Depends(get_optional_user)
):
    if page < 1:
        page = 1
    limit = 20
    raw_posts = await get_archived_threads(page=page, page_size=limit + 1)
    has_next = len(raw_posts) > limit
    posts = raw_posts[:limit]
    posts = _convert_and_enrich_posts(posts)

    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(posts, is_ru=is_ru)
    return templates.TemplateResponse(
        request=request,
        name="archive_threads.jinja2",
        context={
            "request": request,
            "posts": posts,
            "page": page,
            "has_next": has_next,
            "site_mode": SITE_ACCESS_MODE,
        },
    )


@app.post("/makaba/posting.fcgi")
@limiter.limit("30/minute", key_func=get_user_id_from_session)
async def api_makaba_posting(
    request: Request,
    task: str = Form(...),
    board: str = Form(...),
    thread: str = Form(None),
    comment: str = Form(""),
    captcha_id: Optional[str] = Form(None),
    captcha_value: Optional[str] = Form(None),
    pow_nonce: Optional[str] = Form(None),
    pow_challenge: Optional[str] = Form(None),
    email: Optional[str] = Form(None),  # ДОБАВЛЕНО
    user: dict = Depends(get_current_user_or_guest),
):
    request_id = str(uuid.uuid4())[:8]
    local_logger = RequestIdAdapter(
        logging.getLogger(__name__), {"request_id": request_id}
    )
    t = request.state.t
    current_ts = time.time()

    if comment and len(comment) > 15000:
        return JSONResponse({"Error": "Post text too long (max 15000 chars)", "Status": "Error"}, status_code=400)

    if task != "post":
        return JSONResponse({"Error": "Unknown task", "Status": "Error"}, 400)
    if board not in BOARD_CONFIG:
        return JSONResponse({"Error": "Invalid board", "Status": "Error"}, 404)

    is_new_thread = not thread or thread == "0"
    reply_to = int(thread) if not is_new_thread else None
    post_mode = "new_thread" if is_new_thread else "reply"
    author_id = int(user["id"])
    thread_op_num = None

    is_guest = user.get("is_guest", False)
    is_trusted = not is_guest

    if post_mode == "reply" and reply_to:
        thread_op_num = await get_thread_op_by_post_num(reply_to)
        if not thread_op_num:
            return JSONResponse(
                {"Error": "Thread not found", "Status": "Error"}, status_code=404
            )
    if (await get_system_setting("pow_enabled")) == "true" and not is_trusted:
        if not verify_pow(pow_challenge, pow_nonce, DEFAULT_POW_DIFFICULTY):
            return JSONResponse(
                {
                    "Error": t(
                        "pow_failed", "Ошибка защиты PoW. Попробуйте еще раз."
                    ),
                    "Status": "Error",
                },
                status_code=403,
            )

    if (await get_system_setting("captcha_enabled")) == "true" and not is_trusted:
        if not captcha_id or not CAPTCHA_SESSIONS.get(captcha_id):
            return JSONResponse(
                {"Error": t("captcha_expired"), "Status": "Error"}, status_code=403
            )
        cap_session = CAPTCHA_SESSIONS.pop(captcha_id, None)
        if not cap_session or not verify_captcha_solution(cap_session, captcha_value):
            return JSONResponse(
                {"Error": t("captcha_invalid", "Неверная капча"), "Status": "Error"}, status_code=403
            )

    limit_seconds = 60 if is_new_thread else 15
    action_key = "thread" if is_new_thread else "post"
    cooldown_key = f"cooldown_{board}_{author_id}_{action_key}"
    backend = _get_cache_backend_safe()
    last_post_time = await backend.get(cooldown_key) if backend else None
    if last_post_time and (time.time() - float(last_post_time)) < limit_seconds:
        wait_time = int(limit_seconds - (time.time() - float(last_post_time))) + 1
        return JSONResponse(
            {"Error": f"Cooldown. Wait {wait_time}s.", "Status": "Error"},
            status_code=429,
        )

    lockdown_val = await get_system_setting("lockdown_enabled")
    if lockdown_val == "true" and not user.get("is_admin"):
        logger.info(f"🛡️ Lockdown check triggered for {author_id}")
        async with get_db_connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT MIN(created_at) FROM Users WHERE user_id = ?", (author_id,)
                )
            ).fetchone()
            created_at = row[0] if row and row[0] is not None else time.time()
            if (time.time() - created_at) < 86400 and not user.get("is_admin"):
                return JSONResponse(
                    {
                        "Error": "Lockdown mode active. New users restricted.",
                        "Status": "Error",
                    },
                    status_code=403,
                )

    if await get_user_status(author_id, board) == "banned":
        lang = getattr(request.state, "lang", "ru")
        msg = TRANSLATIONS.get(lang, TRANSLATIONS["ru"]).get(
            "err_banned_board", "Banned"
        )
        return JSONResponse({"Error": msg, "Status": "Error"})

    # Check Mutes / IP restriction / shadow mute / media bans BEFORE uploading files
    async with get_db_connection() as conn:
        async with conn.execute(
            "SELECT expires_at FROM Mutes WHERE user_id = ? AND (board_id = ? OR board_id = 'ALL') AND mute_type = 'mute' AND expires_at > ?",
            (author_id, board, time.time()),
        ) as cursor:
            mute_row = await cursor.fetchone()
        if mute_row:
            remaining = int(mute_row[0] - time.time())
            return JSONResponse(
                {"Error": t("err_mute_remaining").format(remaining), "Status": "Error"},
                status_code=403,
            )

    client_ip = get_real_ip(request)
    is_shadow_muted = is_ip_restricted(client_ip) or await get_shadow_mute_status(author_id, board)
    media_bans = await get_user_media_bans(author_id)

    form_data = await request.form()
    files_to_process = []
    for key in form_data:
        if key.startswith("image") or key.startswith("file") or key.startswith("video"):
            file_obj = form_data[key]
            if getattr(file_obj, "filename", None):
                files_to_process.append(file_obj)

    if files_to_process and not is_shadow_muted:
        if media_bans.get("shadow_ban_media"):
            is_shadow_muted = True
        elif media_bans.get("shadow_ban_gif") and any(
            (str(getattr(f, "content_type", "") or "").lower().strip() == "image/gif")
            or str(getattr(f, "filename", "") or "").lower().strip().endswith(".gif")
            for f in files_to_process
        ):
            is_shadow_muted = True

    file_sig = [(f.filename, f.size) for f in files_to_process]
    content_hash = hashlib.sha256(
        f"{comment}{board}{thread}{file_sig}".encode()
    ).hexdigest()
    idemp_key = f"idemp_mob_{author_id}_{content_hash}"
    if backend and await backend.get(idemp_key):
        return JSONResponse(
            {"Error": t("post_dup"), "Status": "Error"}, status_code=429
        )
    if backend:
        await backend.set(idemp_key, "1", expire=15)
    if comment:
        comment = clean_zalgo(comment)
    stop_words = SPAM_WORDS_CACHE.get("all", set()) | SPAM_WORDS_CACHE.get(board, set())
    if any(word in (comment or "").lower() for word in stop_words):
        log_system_event(
            f"🛡️ SPAM BLOCKED (Makaba): User {author_id} tried to post stop-word."
        )
        if backend:
            await backend.set(cooldown_key, str(time.time()), expire=limit_seconds)
        return JSONResponse({"Error": "Spam detected", "Status": "Error"})

    files_data = []
    file_owners_to_save = []
    has_banned_content = False

    if is_shadow_muted and files_to_process:
        local_logger.info(
            f"Shadow-banned/media-banned user {author_id} attempting Makaba upload ({len(files_to_process)} files). Skipping upload."
        )
        has_banned_content = True
        files_data = []
    elif files_to_process:
        if len(files_to_process) > 5:
            lang = getattr(request.state, "lang", "ru")
            msg = TRANSLATIONS.get(lang, TRANSLATIONS["ru"]).get(
                "err_max_files_4", "Max 5 files"
            )
            return JSONResponse({"Error": msg, "Status": "Error"})

        stream = getattr(request.state, "stream", "ru")
        from common.config import STORAGE_CHANNELS

        target_channel_id = STORAGE_CHANNELS.get(stream, STORAGE_CHANNELS["ru"])

        async def upload_task(f):
            async with UPLOAD_SEMAPHORE:
                TELEGRAM_SINGLE_FILE_LIMIT = 50 * 1024 * 1024
                return await upload_with_bot_pool(
                    f,
                    stream,
                    target_channel_id,
                    TELEGRAM_SINGLE_FILE_LIMIT,
                    local_logger,
                )

        tasks = [upload_task(f) for f in files_to_process]
        upload_results = await asyncio.gather(*tasks, return_exceptions=True)

        for res in upload_results:
            if isinstance(res, Exception) or not res:
                continue

            res_data, uploader_id = res
            if not res_data:
                continue

            if res_data.get("banned"):
                has_banned_content = True
                continue

            if res_data.get("original_file_id"):
                oid = res_data["original_file_id"]
                res_data["original_url"] = f"/files/{oid}"

                if res_data.get("thumbnail_file_id"):
                    tid = res_data["thumbnail_file_id"]
                    res_data["thumbnail_url"] = f"/files/{tid}"
                file_owners_to_save.extend(
                    _file_owner_pairs_for_upload_result(res_data, uploader_id)
                )

                files_data.append(res_data)

    if not comment and not files_data:
        lang = getattr(request.state, "lang", "ru")
        msg = TRANSLATIONS.get(lang, TRANSLATIONS["ru"]).get("post_empty", "Empty post")
        return JSONResponse({"Error": msg, "Status": "Error"})

    content = {
        "text": comment,
        "files": files_data,
        "type": "files" if files_data else "text",
    }
    if email == "sage":
        content["sage"] = True

    is_shadow_final = is_shadow_muted or has_banned_content

    new_post_num = await create_post(
        author_id=author_id,
        board_id=board,
        content=content,
        timestamp=current_ts,
        reply_to=reply_to,
        is_shadow_muted=is_shadow_final,
        is_from_site=True,
        post_mode=post_mode,
        stream=getattr(request.state, "stream", "ru"),
        thread_id_from_bot=str(thread_op_num) if thread_op_num else None,
        request_id_for_log=request_id,
        file_owners=file_owners_to_save,
    )

    if not new_post_num:
        return JSONResponse({"Error": "DB Error", "Status": "Error"})

    if backend:
        await backend.set(cooldown_key, str(time.time()), expire=limit_seconds)

    spawn_task(
        process_cross_links(
            board, new_post_num, comment, getattr(request.state, "stream", "ru")
        )
    )

    if not is_shadow_final:
        broadcast_post = await get_post_for_broadcast(new_post_num)
        if broadcast_post:
            await request.app.state.broadcast_queue.put(broadcast_post)

    if post_mode == "new_thread":
        raw_title = content["text"][:100] or t("default_thread_title")
        clean_title = re.sub(r'<[^>]+>', '', raw_title).strip()
        title = clean_title if clean_title else t("default_thread_title")
        await create_thread_entry(
            new_post_num,
            board,
            author_id,
            title,
            time.time(),
            stream=getattr(request.state, "stream", "ru"),
        )
        return {"Status": "OK", "Target": new_post_num, "Num": new_post_num}
    elif post_mode == "reply" and reply_to:
        thread_id = await get_thread_op_by_post_num(reply_to)
        if thread_id:
            await update_thread_last_updated(thread_id, time.time())
            spawn_task(process_backlinks(new_post_num, content["text"], reply_to))
            if board not in ["thread", "test"]:
                await process_mentions_and_notify(
                    new_post_num, board, content["text"], author_id, reply_to, is_from_site=True
                )

    return {"Status": "OK", "Num": new_post_num}


_VALID_FEED_ORDERS = ("tg", "new")


def _resolve_feed_order(request: Request, order: str | None = None) -> tuple[str, bool]:
    """Resolve chat feed order ('tg' chronological default vs 'new' newest-on-top)."""
    raw_order = (
        order if order is not None else request.query_params.get("order", "")
    ).strip().lower()
    if raw_order in _VALID_FEED_ORDERS:
        return raw_order, True
    cookie_order = (request.cookies.get("tg_feed_order") or "").strip().lower()
    if cookie_order in _VALID_FEED_ORDERS:
        return cookie_order, False
    return "tg", False


def _apply_feed_order_cookie(
    response: Response, feed_order: str, should_set: bool
) -> Response:
    vary_existing = response.headers.get("Vary", "")
    vary_tokens = [t.strip() for t in vary_existing.split(",") if t.strip()]
    if not any(t.lower() == "cookie" for t in vary_tokens):
        vary_tokens.append("Cookie")
        response.headers["Vary"] = ", ".join(vary_tokens)
    response.headers.setdefault("Cache-Control", "private, no-cache")
    if should_set:
        response.set_cookie(
            key="tg_feed_order",
            value=feed_order,
            max_age=365 * 24 * 3600,
            httponly=False,
            samesite="lax",
        )
    return response


@app.get("/archive/chat/")
async def archive_chat_view(
    request: Request,
    page: int = 1,
    order: str | None = None,
    user: dict | None = Depends(get_optional_user),
):

    if page < 1:
        page = 1
    feed_order, should_set_order = _resolve_feed_order(request, order)
    limit = 50
    raw_posts = await get_global_chat_posts(page=page, page_size=limit)
    if len(raw_posts) > limit:
        has_next = True
        posts = raw_posts[:limit]
    elif len(raw_posts) == limit:
        next_page_posts = await get_global_chat_posts(page=page + 1, page_size=limit)
        has_next = bool(next_page_posts)
        posts = raw_posts
    else:
        has_next = False
        posts = raw_posts
    posts = _convert_and_enrich_posts(posts)
    if feed_order == "tg":
        posts = list(reversed(posts))

    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(posts, is_ru=is_ru)
    response = templates.TemplateResponse(
        request=request,
        name="archive_chat.jinja2",
        context={
            "request": request,
            "posts": posts,
            "page": page,
            "has_next": has_next,
            "feed_order": feed_order,
            "site_mode": SITE_ACCESS_MODE,
        },
    )
    return _apply_feed_order_cookie(response, feed_order, should_set_order)


@app.post("/api/my-posts-content")
@limiter.limit("10/minute", key_func=get_user_id_from_session)
async def api_get_my_posts_content(
    request: Request,
    data: PostNumsRequest,
    user: dict = Depends(get_current_user_or_guest),
):
    """
    1. Защищен лимитом (10 раз в минуту на IP).
    2. Защищен КЭШЕМ (60 сек). Не раскрывает shadow-посты чужих пользователей.
    """
    if not data.post_nums:
        return []
    unique_ids = sorted(list(set(data.post_nums)))[:200]
    if not unique_ids:
        return []
    viewer_id = user.get("id") if user else None
    viewer_hash = get_user_hash(viewer_id) if viewer_id else None
    is_admin = bool(user and user.get("is_admin"))

    ids_str = ",".join(map(str, unique_ids))
    cache_key = f"myposts_v4:{hashlib.sha256(ids_str.encode()).hexdigest()}"
    backend = _get_cache_backend_safe()
    if backend and not is_admin and not viewer_id:
        cached_data = await backend.get(cache_key)
        if cached_data:
            return orjson.loads(cached_data)
    from common.database import get_posts_batch

    raw_posts = await get_posts_batch(unique_ids)
    visible_raw = [
        p for p in raw_posts
        if not p.get("is_shadow")
        or is_admin
        or (viewer_hash and safe_user_hash(p.get("author_id")) == viewer_hash)
    ]
    has_shadow_visible = any(p.get("is_shadow") for p in visible_raw)
    posts = _convert_and_enrich_posts(visible_raw)

    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(posts, is_ru=is_ru)
    _strip_public_author_ids(posts)
    if backend and not has_shadow_visible and not is_admin:
        await backend.set(cache_key, orjson.dumps(posts), expire=60)
    return posts


@app.api_route("/{board_id}/threads", methods=["GET", "HEAD"])
@app.api_route("/{board_id}/threads/", methods=["GET", "HEAD"])
async def read_board_threads(
    board_id: str,
    request: Request,
    sort: str = "bump",
    user: dict | None = Depends(get_optional_user),
):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")

    # --- HYBRID DELIVERY SYSTEM ---
    user_agent = request.headers.get("user-agent", "").lower()
    # Список ботов, которым нужен SSR (Server-Side Rendering)
    bot_markers = [
        "bot",
        "crawl",
        "slurp",
        "spider",
        "mediapartners",
        "whatsapp",
        "telegram",
        "discord",
        "facebook",
        "pinterest",
    ]
    is_bot = any(marker in user_agent for marker in bot_markers)

    op_posts = []
    is_skeleton = False

    sort_mode = "new" if sort == "new" else "bump"
    stream = getattr(request.state, "stream", "ru")

    bver = BOARD_VERSIONS.get(board_id, 0)
    cache_key = f"bot_board_html:{board_id}:{sort_mode}:{stream}:{bver}"
    if is_bot and not user:
        backend = _get_cache_backend_safe()
        if backend:
            cached = await backend.get(cache_key)
            if cached:
                return HTMLResponse(content=cached)

    # SSR для всех: грузим данные сразу на сервере (полная доступность без JS)
    observer_id = user["id"] if user else getattr(request.state, "guest_id", 0)
    op_posts = await get_op_posts_for_board(
        board_id,
        sort_by=sort_mode,
        page=1,
        page_size=25,
        stream=request.state.stream,
        observer_id=observer_id,
    )
    op_posts = _convert_and_enrich_posts(op_posts)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(op_posts, is_ru=is_ru)
    user_hash = get_user_hash(observer_id) if observer_id else None
    for post in op_posts:
        if user_hash and post.get("author_id") in (
            user_hash,
            iso_ephemeral_author_hash(post.get("id") or 0, user_hash),
        ):
            post["is_op"] = True
    is_skeleton = False

    base_url = str(request.base_url).rstrip("/")
    meta_image = f"{base_url}/static/{random.choice(['logo.png', 'logo1.png'])}"

    context = {
        "request": request,
        "board_id": board_id,
        "boards": BOARD_CONFIG,
        "board_info": BOARD_CONFIG[board_id],
        "posts": op_posts,
        "BOT_USERNAME": BOT_USERNAME,
        "current_sort": sort_mode,
        "site_mode": SITE_ACCESS_MODE,
        "session": {"user": user},
        "meta_image": meta_image,
        "is_skeleton": is_skeleton,  # Флаг для шаблона
    }

    html_content = await asyncio.to_thread(
        templates.get_template("board.jinja2").render, context
    )

    if is_bot and not user:
        backend = _get_cache_backend_safe()
        if backend:
            await backend.set(cache_key, html_content, expire=300)  # Кэш на 5 минут

    return HTMLResponse(content=html_content)


@app.get("/{board_id}/rss.xml")
async def get_rss_feed(board_id: str, request: Request):
    return await generate_rss(board_id, request)


@app.get("/{board_id}/chat/")
async def read_board_chat(
    board_id: str,
    request: Request,
    order: str | None = None,
    user: dict | None = Depends(get_current_user_or_guest),
):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")
    feed_order, should_set_order = _resolve_feed_order(request, order)
    observer_id = user["id"]
    chat_posts = await get_chat_posts_for_board(
        board_id, offset=0, stream=request.state.stream, observer_id=observer_id
    )

    chat_view_posts = _convert_and_enrich_posts(chat_posts)
    if feed_order == "tg":
        chat_view_posts = list(reversed(chat_view_posts))
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(chat_view_posts, is_ru=is_ru, viewer_id=observer_id)

    response = templates.TemplateResponse(
        request=request,
        name="chat.jinja2",
        context={
            "request": request,
            "board_id": board_id,
            "boards": BOARD_CONFIG,
            "board_info": BOARD_CONFIG[board_id],
            "posts": chat_view_posts,
            "feed_order": feed_order,
            "BOT_USERNAME": BOT_USERNAME,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        },
    )
    return _apply_feed_order_cookie(response, feed_order, should_set_order)


@app.api_route("/{board_id}/res", methods=["GET", "HEAD"])
@app.api_route("/{board_id}/res/", methods=["GET", "HEAD"])
async def read_res_root_redirect(board_id: str):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404)
    """
    Редирект с папки /res/ (если юзер стер номер треда) обратно на доску.
    """
    return RedirectResponse(url=f"/{board_id}/threads/", status_code=301)


@app.api_route("/{board_id}/res/{post_num}", methods=["GET", "HEAD"])
@app.api_route("/{board_id}/res/{post_num}/", methods=["GET", "HEAD"])
async def read_thread(
    board_id: str,
    post_num: str,
    request: Request,
    user: dict | None = Depends(get_optional_user),
):
    board_id = board_id.lower()
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")

    clean_post_num = str(post_num).rstrip("/").removesuffix(".html").removesuffix(".htm")
    try:
        post_num = int(clean_post_num)
    except ValueError:
        raise HTTPException(status_code=404, detail="Thread not found")

    # ПРЕ-ВАЛИДАЦИЯ: Находим реальный ID треда (ОП-поста)
    real_thread_id = await get_thread_op_by_post_num(post_num)
    if not real_thread_id:
        raise HTTPException(status_code=404, detail="Thread not found")

    # Если передан номер поста-ответа, редиректим на тред с якорем на пост
    if str(real_thread_id) != str(post_num):
        target_board = board_id
        try:
            op_meta = await get_post_by_num(real_thread_id)
            if op_meta and op_meta.get("board_id"):
                target_board = str(op_meta["board_id"]).lower()
        except Exception as exc:
            logger.debug("Failed to resolve board for thread %s: %s", real_thread_id, exc)
        return RedirectResponse(url=f"/{target_board}/res/{real_thread_id}.html#post-{post_num}", status_code=302)

    # --- HYBRID DELIVERY ---
    user_agent = request.headers.get("user-agent", "").lower()
    bot_markers = [
        "bot",
        "crawl",
        "slurp",
        "spider",
        "mediapartners",
        "whatsapp",
        "telegram",
        "discord",
        "facebook",
        "pinterest",
    ]
    is_bot = any(marker in user_agent for marker in bot_markers)

    op_post = None
    replies = []
    is_skeleton = False

    # SSR для всех: полный рендеринг треда на сервере (доступность без JS)
    user_id = user["id"] if user else None
    thread_data = await get_thread_by_op_post(
        real_thread_id, current_user_id=user_id
    )
    if not thread_data:
        raise HTTPException(status_code=404, detail="Thread not found")
    op_post, replies = thread_data

    full_list = _convert_and_enrich_posts([op_post] + replies)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(full_list, is_ru=is_ru)

    op_post = full_list[0]
    replies = full_list[1:]

    op_author_hash = op_post.get("author_id")
    if op_author_hash and op_author_hash != "system":
        for reply in replies:
            if reply.get("author_id") == op_author_hash:
                reply["is_by_op"] = True

    if user_id:
        user_hash = get_user_hash(user_id)
        if op_post.get("author_id") in (
            user_hash,
            iso_ephemeral_author_hash(op_post.get("id") or 0, user_hash),
        ):
            op_post["is_op_yours"] = True
        for reply in replies:
            if reply.get("author_id") in (
                user_hash,
                iso_ephemeral_author_hash(reply.get("id") or 0, user_hash),
            ):
                reply["is_yours"] = True
    is_skeleton = False

    stream = getattr(request.state, "stream", "ru")
    lang = getattr(request.state, "lang", "ru")
    tver = THREAD_VERSIONS.get(str(post_num), THREAD_VERSIONS.get(post_num, 0))
    # Кэширование HTML только для анонимов и ботов (SSR)
    # Для скелета кэш не нужен (он и так легкий)
    cache_key = f"thread_html:{board_id}:{post_num}:{stream}:{lang}:{'ru' if is_ru else 'intl'}:{tver}"

    if not user and not is_skeleton:
        backend = _get_cache_backend_safe()
        if backend:
            cached = await backend.get(cache_key)
            if cached:
                return HTMLResponse(content=cached)

    # ... Мета-данные ...
    raw_text = op_post.get("content", {}).get("text") or ""
    meta_desc = clean_title_text(raw_text)[:200]
    if not meta_desc:
        meta_desc = f"Тред #{post_num} в разделе /{board_id}/"

    base_url = str(request.base_url).rstrip("/")
    meta_image = ""
    files = op_post.get("content", {}).get("files", [])
    if files:
        f = files[0]
        rel_url = (
            f.get("thumbnail_url")
            or f.get("original_url")
            or (f"/files/{f['thumbnail_file_id']}" if f.get("thumbnail_file_id") else None)
            or (f"/thumb/{f['original_file_id']}" if f.get("original_file_id") else None)
        )
        if rel_url:
            if rel_url.startswith("http"):
                meta_image = rel_url
            else:
                meta_image = f"{base_url}{rel_url}"
    if not meta_image:
        meta_image = f"{base_url}/static/{random.choice(['logo.png', 'logo1.png'])}"

    thread_type_val = op_post.get("thread_type", "default")
    is_unlocked = True
    is_archived_val = op_post.get("is_archived", False)

    if not is_skeleton and not is_bot:
        pass
    elif is_skeleton:
        pass

    context = {
        "request": request,
        "board_id": board_id,
        "boards": BOARD_CONFIG,
        "board_info": BOARD_CONFIG[board_id],
        "op_post": op_post,
        "replies": replies,
        "BOT_USERNAME": BOT_USERNAME,
        "is_archived": is_archived_val,
        "site_mode": SITE_ACCESS_MODE,
        "session": {"user": user},
        "thread_type": thread_type_val,
        "is_unlocked": is_unlocked,
        "meta_description": meta_desc,
        "meta_image": meta_image,
        "is_skeleton": is_skeleton,
    }
    html_content = await asyncio.to_thread(
        templates.get_template("thread.jinja2").render, context
    )

    if not user and not is_skeleton:
        backend = _get_cache_backend_safe()
        if backend:
            await backend.set(cache_key, html_content, expire=300)

    return HTMLResponse(content=html_content)


@app.api_route("/{board_id}/res/{post_num}/export", methods=["GET", "HEAD"])
async def export_thread_html(board_id: str, post_num: str):
    board_id = board_id.lower()
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")

    clean_post_num = str(post_num).rstrip("/").removesuffix(".html").removesuffix(".htm")
    try:
        post_num_int = int(clean_post_num)
    except ValueError:
        raise HTTPException(status_code=404, detail="Thread not found")

    real_thread_id = await get_thread_op_by_post_num(post_num_int)
    if not real_thread_id:
        raise HTTPException(status_code=404, detail="Thread not found")

    thread_data = await get_thread_by_op_post(real_thread_id)
    if not thread_data:
        raise HTTPException(status_code=404, detail="Thread not found")
    op_post, replies = thread_data

    op_post = _convert_and_enrich_posts([op_post])[0]
    replies = _convert_and_enrich_posts(replies)

    import datetime
    import html as _html_mod

    def format_ts(ts):
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")

    html_lines = []
    html_lines.append("<!DOCTYPE html>")
    html_lines.append("<html lang='ru'>")
    html_lines.append("<head>")
    html_lines.append("<meta charset='UTF-8'>")
    html_lines.append(
        "<meta name='viewport' content='width=device-width, initial-scale=1.0'>"
    )
    html_lines.append(f"<title>Архив треда #{real_thread_id} - /{board_id}/</title>")
    html_lines.append("""
    <style>
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background-color: #0d0f12;
            color: #c9d1d9;
            margin: 0;
            padding: 20px;
            line-height: 1.5;
        }
        .container {
            max-width: 800px;
            margin: 0 auto;
        }
        header {
            border-bottom: 1px dashed #21262d;
            padding-bottom: 15px;
            margin-bottom: 20px;
        }
        h1 {
            margin: 0;
            font-size: 1.8em;
            color: #ff9900;
        }
        .post {
            background-color: #161b22;
            border: 1px solid #30363d;
            border-radius: 6px;
            padding: 15px;
            margin-bottom: 15px;
        }
        .post.op-post {
            border-color: #ff9900;
        }
        .post-header {
            font-size: 0.85em;
            color: #8b949e;
            margin-bottom: 10px;
            border-bottom: 1px solid #21262d;
            padding-bottom: 5px;
        }
        .post-header strong {
            color: #ff9900;
        }
        .post-content {
            display: flex;
            flex-direction: column;
            gap: 10px;
        }
        .post-text {
            word-break: break-word;
        }
        .post-files-container {
            display: flex;
            flex-wrap: wrap;
            gap: 10px;
            margin-bottom: 10px;
        }
        .file-thumb img, .file-thumb video {
            max-width: 200px;
            max-height: 200px;
            border-radius: 4px;
            border: 1px solid #30363d;
        }
        .reply-indicator {
            font-size: 0.85em;
            color: #58a6ff;
            margin: 0 0 5px 0;
        }
    </style>
    """)
    html_lines.append("</head>")
    html_lines.append("<body>")
    html_lines.append("<div class='container'>")
    html_lines.append("<header>")
    html_lines.append(f"<h1>Тред #{real_thread_id} (Раздел /{board_id}/)</h1>")
    html_lines.append(
        f"<p style='color:#8b949e;'>Сохранено из архива ТГАЧ. Всего постов: {len(replies) + 1}</p>"
    )
    html_lines.append("</header>")

    # OP post
    html_lines.append("<div class='post op-post'>")
    op_headers = f"<div class='post-header'>Анон #<strong>{op_post.get('id')}</strong> ({format_ts(op_post.get('timestamp', 0))})</div>"
    html_lines.append(op_headers)
    html_lines.append("<div class='post-content'>")

    if op_post.get("content", {}).get("files"):
        html_lines.append("<div class='post-files-container'>")
        for f in op_post["content"]["files"]:
            orig_f = _html_mod.escape(str(f.get('original_url') or ''), quote=True)
            thumb_f = _html_mod.escape(str(f.get('thumbnail_url') or f.get('original_url') or ''), quote=True)
            html_lines.append(f"<a href='{orig_f}' class='file-thumb' target='_blank'>")
            html_lines.append(f"<img src='{thumb_f}' alt='file'>")
            html_lines.append("</a>")
        html_lines.append("</div>")

    op_text = format_post_text(str(op_post.get('content', {}).get('text') or ''))
    html_lines.append(f"<div class='post-text'>{op_text}</div>")
    html_lines.append("</div></div>")

    # Replies
    for post in replies:
        html_lines.append("<div class='post'>")
        rep_headers = f"<div class='post-header'>Анон #<strong>{post.get('id')}</strong> ({format_ts(post.get('timestamp', 0))})</div>"
        html_lines.append(rep_headers)
        html_lines.append("<div class='post-content'>")

        if post.get("reply_to_post_num"):
            r_num = int(post.get("reply_to_post_num"))
            html_lines.append(f"<p class='reply-indicator'>&gt;&gt;{r_num}</p>")

        if post.get("content", {}).get("files"):
            html_lines.append("<div class='post-files-container'>")
            for f in post["content"]["files"]:
                orig_f = _html_mod.escape(str(f.get('original_url') or ''), quote=True)
                thumb_f = _html_mod.escape(str(f.get('thumbnail_url') or f.get('original_url') or ''), quote=True)
                html_lines.append(f"<a href='{orig_f}' class='file-thumb' target='_blank'>")
                html_lines.append(f"<img src='{thumb_f}' alt='file'>")
                html_lines.append("</a>")
            html_lines.append("</div>")

        rep_text = format_post_text(str(post.get('content', {}).get('text') or ''))
        html_lines.append(f"<div class='post-text'>{rep_text}</div>")
        html_lines.append("</div></div>")

    html_lines.append("</div>")
    html_lines.append("</body>")
    html_lines.append("</html>")

    headers = {
        "Content-Disposition": format_content_disposition("attachment", f"thread-{board_id}-{real_thread_id}.html")
    }
    return Response(content="\n".join(html_lines), media_type="text/html", headers=headers)


@app.api_route("/{board_id}/res/{post_num}/gallery", methods=["GET", "HEAD"])
async def thread_gallery_page(
    board_id: str,
    post_num: str,
    request: Request,
    user: dict | None = Depends(get_optional_user),
):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")
    clean_post_num = str(post_num).rstrip("/").removesuffix(".html").removesuffix(".htm")
    try:
        post_num = int(clean_post_num)
    except ValueError:
        raise HTTPException(status_code=404, detail="Thread not found")
    # Кеш HTML для анонимов на 10 сек (галерея тяжелая — много файлов)
    if not user:
        _gcache_key = f"gallery_html:{board_id}:{post_num}"
        _gbackend = _get_cache_backend_safe()
        if _gbackend:
            _gcached = await _gbackend.get(_gcache_key)
            if _gcached:
                return HTMLResponse(content=_gcached)
    media_posts_raw = await get_all_media_from_thread(post_num)
    media_posts = _convert_and_enrich_posts(media_posts_raw)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(media_posts, is_ru=is_ru)
    html_content = templates.get_template("gallery.jinja2").render(
        {
            "request": request,
            "board_id": board_id,
            "boards": BOARD_CONFIG,
            "op_post_num": post_num,
            "media_posts": media_posts,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
        }
    )
    if not user:
        _gbackend = _get_cache_backend_safe()
        if _gbackend:
            await _gbackend.set(_gcache_key, html_content, expire=10)
    return HTMLResponse(content=html_content)


@app.api_route("/catalog/{board_id}", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/catalog/{board_id}/", methods=["GET", "HEAD"], include_in_schema=False)
async def redirect_board_catalog(board_id: str):
    if board_id in BOARD_CONFIG:
        return RedirectResponse(url=f"/{board_id}/catalog/", status_code=307)
    raise HTTPException(status_code=404, detail="Board not found")


@app.api_route("/{board_id}/catalog", methods=["GET", "HEAD"])
@app.api_route("/{board_id}/catalog/", methods=["GET", "HEAD"])
async def read_board_catalog(
    board_id: str, request: Request, user: dict | None = Depends(get_optional_user)
):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")

    threads = []
    is_skeleton = False
    current_sort = request.query_params.get("sort", "bump")

    # SSR для всех: грузим треды каталога сразу на сервере
    observer_id = user["id"] if user else getattr(request.state, "guest_id", 0)
    raw = await get_op_posts_for_board(
        board_id,
        sort_by=current_sort,
        page=1,
        page_size=100,
        stream=request.state.stream,
        observer_id=observer_id,
    )
    threads = _convert_and_enrich_posts(raw)
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(threads, is_ru=is_ru)
    is_skeleton = False

    return templates.TemplateResponse(
        request=request,
        name="catalog.jinja2",
        context={
            "request": request,
            "board_id": board_id,
            "boards": BOARD_CONFIG,
            "board_info": BOARD_CONFIG[board_id],
            "threads": threads,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "is_skeleton": is_skeleton,
            "current_sort": current_sort,
        },
    )


@app.get("/api/meta")
@cache(expire=9000)
async def api_get_meta(url: str):
    # 1. Базовая проверка протокола
    if not url.startswith(("http://", "https://")):
        return JSONResponse({}, status_code=400)

    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            return JSONResponse({}, status_code=400)
        port = parsed.port or (80 if parsed.scheme == "http" else 443)

        # 2. Ограничение портов (только стандартные для веба)
        if port not in (80, 443):
            return JSONResponse({"error": "Forbidden port"}, status_code=400)

        # 3. Глубокая проверка IP (Защита от SSRF)
        # Резолвим имя хоста в IP
        addr_info = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: socket.getaddrinfo(
                hostname, port, socket.AF_UNSPEC, socket.SOCK_STREAM
            ),
        )

        for item in addr_info:
            ip_str = item[4][0]
            ip_obj = ipaddress.ip_address(ip_str)
            mapped = getattr(ip_obj, "ipv4_mapped", None)
            # Блокируем приватные сети (10.x, 172.x, 192.x), петли (127.x),
            # линк-локальные (169.254.x), зарезервированные и неспецифицированные адреса
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
                or (
                    mapped is not None
                    and (
                        mapped.is_private
                        or mapped.is_loopback
                        or mapped.is_link_local
                        or mapped.is_multicast
                        or mapped.is_reserved
                        or mapped.is_unspecified
                    )
                )
            ):
                logger.warning(f"🚨 SSRF ATTEMPT BLOCKED: {hostname} -> {ip_str}")
                return JSONResponse(
                    {"error": "Access to local/private network is forbidden"},
                    status_code=403,
                )

    except Exception as e:
        logger.error(f"Meta validation error for {url}: {e}", exc_info=True)
        return JSONResponse({}, status_code=400)

    # Дальнейшая логика запросов (strategies): не дублируем Direct если PROXY_URL не задан
    strategies = ([{"proxy": PROXY_URL, "name": "Proxy"}] if PROXY_URL else []) + [
        {"proxy": None, "name": "Direct"},
    ]

    for strategy in strategies:
        try:
            transport = AsyncHTTPTransport(local_address="0.0.0.0")
            async with httpx.AsyncClient(
                timeout=5.0,
                verify=False,
                proxy=strategy["proxy"],
                transport=transport,
                trust_env=True,  # Важно для подхвата системного VPN
            ) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        continue
                    chunks = []
                    downloaded = 0
                    async for chunk in resp.aiter_bytes():
                        chunks.append(chunk)
                        downloaded += len(chunk)
                        if downloaded > 1024 * 1024:  # 1MB limit
                            break

                    raw_bytes = b"".join(chunks)
                    enc = resp.encoding or "utf-8"
                    try:
                        raw_html = raw_bytes.decode(enc, errors="replace")
                    except LookupError:
                        raw_html = raw_bytes.decode("utf-8", errors="replace")

                # Если скачали успешно, парсим и возвращаем
                loop = asyncio.get_running_loop()
                soup = await loop.run_in_executor(
                    None, BeautifulSoup, raw_html, "html.parser"
                )
                title = soup.find("meta", property="og:title")
                image = soup.find("meta", property="og:image")
                desc = soup.find("meta", property="og:description")
                title_val = title.get("content") if title else None
                image_val = image.get("content") if image else None
                desc_val = desc.get("content") if desc else None
                if isinstance(title_val, list):
                    title_val = title_val[0] if title_val else None
                if isinstance(image_val, list):
                    image_val = image_val[0] if image_val else None
                if isinstance(desc_val, list):
                    desc_val = desc_val[0] if desc_val else None
                return {
                    "title": (
                        str(title_val)
                        if title_val
                        else (soup.title.string if soup.title and soup.title.string else url)
                    ),
                    "image": str(image_val) if image_val else None,
                    "description": (str(desc_val)[:100] + "...") if desc_val else None,
                    "url": url,
                }
        except Exception:
            continue  # Пробуем следующий метод

    return {}


@app.get("/api/my-alerts")
async def api_get_my_alerts(
    request: Request, user: dict = Depends(get_current_user_or_guest)
):
    """
    Проверяет наличие всплывающих уведомлений для текущего пользователя.
    Учитывает доску (чтобы показывать алерты только в нужном разделе).
    """
    referer = request.headers.get("referer", "")
    current_board = "main"
    match = re.search(r"/([a-z0-9]+)/", referer)
    if match:
        current_board = match.group(1)
    alerts = await get_pending_alerts(int(user["id"]), current_board)
    return alerts


class BoardRequest(BaseModel):
    board_id: str
    name: str
    description: str


@app.post("/api/board/request")
async def api_request_board(
    data: BoardRequest, user: dict = Depends(get_required_user)
):
    if not re.match(r"^[a-z0-9]{2,10}$", data.board_id):
        raise HTTPException(400, "ID доски должен быть 2-10 символов (a-z, 0-9).")
    if data.board_id in BOARD_CONFIG:
        raise HTTPException(400, "Такая доска уже есть.")
    is_approved = 1 if user.get("is_admin") else 0
    if await create_board(
        data.board_id, data.name, data.description, user["id"], is_approved
    ):
        if is_approved:
            BOARD_CONFIG[data.board_id] = {
                "name": data.name,
                "description": data.description,
            }
            localize_boards.cache_clear()
        status = "Создана!" if is_approved else "Отправлена на проверку!"
        return {"status": "ok", "message": status}
    raise HTTPException(500, "Ошибка БД (возможно ID занят)")


@app.get("/api/admin/boards")
async def api_admin_get_boards(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    return await get_all_boards_for_admin()


class BoardAction(BaseModel):
    board_id: str


@app.post("/api/admin/toggle_neuro")
async def api_set_neuro_status(
    data: NeuroToggleRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    val = "true" if data.enabled else "false"
    await set_system_setting("neuro_enabled", val)
    status = "ON" if data.enabled else "OFF"
    log_system_event(f"🤖 NEURO-POSTER is now {status}")
    return {"status": "ok", "mode": status}


@app.get("/api/admin/neuro_status")
async def api_get_neuro_status(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    val = await get_system_setting("neuro_enabled")
    return {"enabled": val == "true"}


@app.get("/api/admin/scanner_status")
async def api_get_scanner_status(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    enabled = await get_system_setting("neuro_scanner_enabled") == "true"
    interval = await get_system_setting("neuro_scanner_interval")
    try:
        interval = int(interval)
    except Exception:
        interval = 60
    return {"enabled": enabled, "interval": interval}


@app.post("/api/admin/configure_scanner")
async def api_config_scanner(
    data: NeuroScannerConfigRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")

    await set_system_setting(
        "neuro_scanner_enabled", "true" if data.enabled else "false"
    )

    safe_interval = max(10, min(1440, data.interval))
    await set_system_setting("neuro_scanner_interval", str(safe_interval))

    status = "ON" if data.enabled else "OFF"
    log_system_event(
        f"🕵️ NEURO-SCANNER config: {status}, check every {safe_interval} min"
    )

    # Если включили - будим воркер мгновенно
    if data.enabled:
        SCANNER_TRIGGER.set()

    return {"status": "ok", "enabled": data.enabled, "interval": safe_interval}


@app.post("/api/admin/board/approve")
async def api_admin_approve_board(
    data: BoardAction, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    await approve_board(data.board_id)
    BOARD_CONFIG[data.board_id] = {
        "name": f"/{data.board_id}/",
        "description": "User Board",
    }
    localize_boards.cache_clear()
    return {"status": "approved"}


@app.post("/api/admin/board/delete")
async def api_admin_delete_board(
    data: BoardAction, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    await delete_board(data.board_id)
    if data.board_id in BOARD_CONFIG:
        del BOARD_CONFIG[data.board_id]
    localize_boards.cache_clear()
    return {"status": "deleted"}


@app.post("/api/admin/move_thread")
async def api_admin_move_thread(
    request: Request, data: MoveThreadRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "mod"):
        raise HTTPException(status_code=403, detail="Нужен ранг Moderator")
    if data.target_board not in BOARD_CONFIG:
        raise HTTPException(status_code=400, detail="Такой доски нет")

    from common.database import move_thread_to_board

    success = await move_thread_to_board(data.thread_id, data.target_board)

    if success:
        log_system_event(
            f"🚚 MOVE: Thread {data.thread_id} moved to /{data.target_board}/ by {user['id']}"
        )
        # Локализуем ответ
        t = request.state.t
        return {
            "status": "ok",
            "message": t("msg_move_success").format(data.target_board),
        }
    else:
        raise HTTPException(status_code=500, detail="Ошибка переноса (тред не найден?)")


@app.post("/api/admin/inspect_post")
async def api_admin_inspect(
    data: AdminInspectRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    from common.database import get_post_details_for_admin

    info = await get_post_details_for_admin(data.post_num)
    if not info:
        return {"found": False}
    user_hash = get_user_hash(info["author_id"])
    return {"found": True, "data": info, "user_hash": user_hash}


class ShadowWipeRequest(BaseModel):
    user_id: int
    scope: str = "current"
    board_id: str


@app.post("/api/admin/shadow_wipe_user")
async def api_admin_shadow_wipe(
    data: ShadowWipeRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    from common.database import shadow_wipe_user

    target_board = data.board_id if data.scope == "current" else "ALL"
    count = await shadow_wipe_user(data.user_id, target_board)
    log_system_event(
        f"🧛 SHADOW WIPE: User {data.user_id} on {target_board} ({count} posts)"
    )
    return {"status": "ok", "count": count, "scope": target_board}


@app.get("/api/server/pulse")
@alru_cache(maxsize=1, ttl=60)
async def api_server_pulse():

    if not psutil:
        return {}
    stats = {
        "cpu": psutil.cpu_percent(interval=None),
        "ram": psutil.virtual_memory().percent,
    }
    try:
        temps = psutil.sensors_temperatures()
        for name, entries in temps.items():
            if name.lower() in ["coretemp", "cpu_thermal", "k10temp", "zenpower"]:
                stats["temp"] = entries[0].current
                break
    except Exception:
        pass
    return stats


@app.post("/api/settings/stream")
async def api_set_stream(
    data: StreamChangeRequest,
    response: Response,
    user: dict = Depends(get_current_user_or_guest),
):
    """
    Меняет поток (язык) пользователя.
    Ставит куку 'stream' и сохраняет выбор в БД (если юзер не гость).
    """
    if data.stream not in ["ru", "en", "jp"]:
        raise HTTPException(400, "Invalid stream. Allowed: ru, en, jp")
    if not user.get("is_guest"):
        await set_user_stream(int(user["id"]), "b", data.stream)
    json_response = JSONResponse({"status": "ok", "stream": data.stream})
    json_response.set_cookie(
        key="stream", value=data.stream, max_age=31536000, httponly=True, samesite="lax"
    )
    return json_response


@app.post("/api/audio/process")
@limiter.limit("5/minute", key_func=get_user_id_from_session)
async def api_process_audio(
    request: Request, effect: str = Form(...), file: UploadFile = File(...)
):
    if UPLOAD_SEMAPHORE.locked():
        raise HTTPException(status_code=503, detail="Server busy, try later")
    input_path = ""
    output_path = ""
    async with UPLOAD_SEMAPHORE:
        if effect == "none":
            return Response(await file.read(), media_type="audio/ogg")
        af_filter = get_audio_filter(effect)
        if not af_filter:
            return Response(await file.read(), media_type="audio/ogg")
        input_path = await copy_fileobj_to_temp_async(file.file, suffix=".ogg")
    output_path = input_path + "_processed.ogg"
    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            input_path,
            "-af",
            af_filter,
            "-c:a",
            "libvorbis",
            "-f",
            "ogg",
            output_path,
        ]
        await run_process_checked(cmd, timeout=20)
        processed_data = await read_file_bytes_async(output_path)
        resp = Response(processed_data, media_type="audio/ogg")
        resp.headers["Content-Encoding"] = "identity"
        return resp
    except asyncio.TimeoutError:
        logger.error("FFmpeg timed out processing uploaded audio")
        return Response(await read_file_bytes_async(input_path), media_type="audio/ogg")
    except AsyncProcessError:
        logger.error("FFmpeg failed processing uploaded audio")
        return Response(await read_file_bytes_async(input_path), media_type="audio/ogg")
    finally:
        await remove_files_best_effort_async((input_path, output_path))


@app.post("/api/my-alerts/read")
async def api_read_alert(
    data: dict = Body(...), user: dict = Depends(get_current_user_or_guest)
):

    alert_id = data.get("alert_id")
    if alert_id:
        await mark_alert_read(int(alert_id))
    return {"status": "ok"}


@app.post("/api/op/moderate")
@limiter.limit("20/minute", key_func=get_user_id_from_session)
async def api_op_moderate(
    data: OpModRequest,
    request: Request,
    user: dict = Depends(get_current_user_or_guest),
):
    target_post = await get_post_by_num(data.post_num)
    if not target_post:
        raise HTTPException(404, "Post not found")
    thread_id = target_post.get("thread_id") or target_post.get("id")
    op_post = await get_post_by_num(int(thread_id))
    if not op_post:
        raise HTTPException(404, "Thread not found")
    op_author_id = op_post["author_id"]
    requestor_id = int(user["id"])
    if requestor_id != op_author_id and not user.get("is_admin"):
        raise HTTPException(403, "Вы не ОП этого треда")
    if int(data.post_num) == int(thread_id):
        raise HTTPException(400, "Нельзя скрыть ОП-пост")
    await toggle_op_hidden(data.post_num, data.action == "hide")
    updated_post = await get_post_for_broadcast(data.post_num)
    if updated_post:
        await request.app.state.broadcast_queue.put(updated_post)
    return {"status": "ok"}


class AdminAlertRequest(BaseModel):
    user_id: int
    content: str
    image_url: Optional[str] = None
    btn_text: Optional[str] = None
    btn_link: Optional[str] = None
    target_board: str = "all"


_feedback_dedup_cache: dict[tuple[int, str], float] = {}


@app.post("/api/feedback")
@limiter.limit("2/minute", key_func=get_user_id_from_session)
async def api_send_feedback(
    request: Request,
    data: FeedbackRequestModel,
    bg_tasks: BackgroundTasks,
    user: dict = Depends(get_current_user_or_guest),
):
    if len(data.message) > 2000:
        raise HTTPException(400, "Too long")
    uid = int(user["id"])

    # Server-side fast dedup cache
    now = time.time()
    msg_hash = hashlib.sha256(data.message.strip().encode()).hexdigest()
    cache_key = (uid, msg_hash)
    if now - _feedback_dedup_cache.get(cache_key, 0.0) < 30.0:
        return {"status": "ok"}
    _feedback_dedup_cache[cache_key] = now

    success = await create_feedback(uid, data.category, data.contact, data.message)
    if success:
        if len(_feedback_dedup_cache) > 200:
            cutoff = now - 60.0
            for k in list(_feedback_dedup_cache.keys()):
                if _feedback_dedup_cache[k] < cutoff:
                    _feedback_dedup_cache.pop(k, None)

        notify_text = (
            f"📬 <b>Фидбек с сайта!</b>\n\n"
            f"👤 <b>User:</b> <code>{uid}</code>\n"
            f"📂 <b>Категория:</b> {html.escape(data.category)}\n"
            f"📧 <b>Связь:</b> {html.escape(data.contact or 'Нет')}\n\n"
            f"💬 <b>Текст:</b>\n{html.escape(data.message)}"
        )
        bot = getattr(request.app.state, "file_uploader_bot", None)
        if bot:
            bg_tasks.add_task(
                notify_admins, bot, notify_text
            )
        return {"status": "ok"}
    raise HTTPException(500, "Save error")


@app.post("/api/admin/send_alert")
async def api_admin_send_alert(
    data: AdminAlertRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    await create_alert(
        data.user_id,
        data.content,
        data.image_url,
        data.btn_text,
        data.btn_link,
        data.target_board,
    )
    log_system_event(f"🔔 ALERT: Sent to user {data.user_id}")
    return {"status": "sent"}


@app.post("/api/admin/force_neuro")
async def api_force_neuro(
    data: NeuroForceRequest, request: Request, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    from site_tgach.neuro_poster import BOARD_SETTINGS

    settings = BOARD_SETTINGS.get(data.board_id)
    if not settings:
        settings = {
            "style": "schizo, random, 4chan style, chaotic",
            "allow_new_threads": True,
            "enabled": True,
        }

    try:
        result_log = await request.app.state.neuro_manager.make_post(
            data.board_id, settings=settings, stream=data.stream, forced_mode=data.mode
        )
        return {"status": "ok", "log": result_log}
    except Exception as e:
        logger.error(f"Manual neuro error: {e}", exc_info=True)
        return {"status": "error", "log": str(e)}


@app.post("/api/admin/restore_thread")
async def api_admin_restore_thread(
    data: AdminRestoreRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    await restore_thread_from_archive(data.thread_id)
    log_system_event(f"⚡ RESTORE: Thread {data.thread_id} restored by admin")
    return {"status": "ok"}


@app.post("/api/admin/set_announcement")
async def api_set_announcement(
    data: SystemAnnouncementRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    await set_system_setting("global_announcement", data.text)
    return {"status": "ok"}


@app.get("/api/admin/get_announcement")
async def api_get_announcement(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    text = await get_system_setting("global_announcement")
    return {"text": text}


class SetRoleRequest(BaseModel):
    user_id: int
    role: str


@app.post("/api/admin/pin_thread")
async def api_admin_pin_thread(
    data: AdminPinRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "mod"):
        raise HTTPException(status_code=403, detail="Нужен ранг Moderator")
    await toggle_thread_pin(data.thread_id, data.pinned)
    log_system_event(
        f"📌 PIN: Thread {data.thread_id} is now {'pinned' if data.pinned else 'unpinned'}"
    )
    return {"status": "ok"}


@app.post("/api/admin/toggle_blur")
async def api_admin_toggle_blur(
    data: ToggleBlurRequest, request: Request, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "mod"):
        raise HTTPException(status_code=403, detail="Нужен ранг Moderator")

    results = await toggle_post_censorship([data.post_num])
    new_state = results.get(data.post_num, False)

    # Сброс кэша для этого поста и треда/досок, чтобы пользователи сразу увидели изменения
    post_data = await get_post_by_num(data.post_num)
    if post_data:
        board_id = post_data.get("board_id")
        thread_id = post_data.get("thread_id") or post_data.get("id") or data.post_num
        await _invalidate_post_caches(board_id, thread_id, data.post_num)
    else:
        await _invalidate_post_caches(None, None, data.post_num, bump_versions=False)

    # Отправляем обновление через вебсокеты
    updated_post = await get_post_for_broadcast(data.post_num)
    if updated_post:
        await request.app.state.broadcast_queue.put(updated_post)

    log_system_event(
        f"🌫️ CENSOR: Post #{data.post_num} censorship set to {new_state} by {user['id']}"
    )
    return {"status": "ok", "is_censored": new_state}


@app.post("/api/admin/set_banner")
async def api_admin_set_banner(
    data: BoardBannerRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "admin"):
        raise HTTPException(status_code=403, detail="Нужен ранг Admin")

    banner_json = json.dumps({"img": data.image_url, "link": data.link_url})

    # Импортируем лок
    from common.db_pool import get_pool, db_lock

    async with db_lock:
        try:
            db = await get_pool()
            await db.execute("BEGIN IMMEDIATE")

            await db.execute(
                "UPDATE Boards SET banner_data = ? WHERE board_id = ?",
                (banner_json, data.board_id),
            )

            await db.execute("COMMIT")
        except Exception as e:
            try:
                await db.execute("ROLLBACK")
            except Exception:
                pass
            logger.error(f"Banner update error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="DB Error")

    if data.board_id in BOARD_CONFIG:
        BOARD_CONFIG[data.board_id]["banner_data"] = {
            "img": data.image_url,
            "link": data.link_url,
        }

    # Сбрасываем кэш локализации, чтобы новый баннер отобразился у всех
    localize_boards.cache_clear()

    log_system_event(f"🖼️ BANNER: Updated for /{data.board_id}/")
    return {"status": "ok"}


@app.post("/api/admin/set_role")
async def api_admin_set_role(
    data: SetRoleRequest, request: Request, user: dict = Depends(get_required_user)
):
    if user["id"] not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Only Root Admin can set roles")
    if data.role not in ["admin", "mod", "user"]:
        raise HTTPException(status_code=400, detail="Invalid role")
    await set_user_role(data.user_id, data.role)
    log_system_event(f"👑 ROLE: User {data.user_id} is now {data.role}")
    return {"status": "ok", "role": data.role}


@app.post("/api/admin/stealth_edit")
async def api_admin_stealth_edit(
    request: Request,
    post_num: int = Form(...),
    text: str = Form(...),
    delete_files: Optional[str] = Form(None),
    new_images: List[UploadFile] = File(None),
    user: dict = Depends(get_required_user),
):
    if not check_perm(user, "admin"):
        raise HTTPException(status_code=403, detail="Нужен ранг Admin")
    post = await get_post_by_num(post_num)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    content = post.get("content", {})
    current_files = content.get("files", [])

    file_owners_to_save = []

    if delete_files:
        try:
            indices_to_delete = set(json.loads(delete_files))
            current_files = [
                f for i, f in enumerate(current_files) if i not in indices_to_delete
            ]
        except json.JSONDecodeError:
            import traceback; traceback.print_exc()
    if new_images:
        if post.get("board_id") == "wh40k":
            processed_images_list = []
            for img in new_images:
                if (
                    img.filename
                    and img.content_type
                    and img.content_type.startswith("image/")
                ):
                    try:
                        await img.seek(0)
                        raw = await img.read()
                        from site_tgach.image_processing import (
                            apply_grimdark_filter_async,
                        )

                        processed = await apply_grimdark_filter_async(raw)

                        img.file.seek(0)
                        img.file.truncate(0)
                        img.file.write(processed)
                        img.file.seek(0)
                        if hasattr(img, "size"):
                            img.size = len(processed)
                        processed_images_list.append(img)
                    except Exception as e:
                        logger.error(f"WH40k Stealth Filter Error: {e}", exc_info=True)
                        processed_images_list.append(img)
                else:
                    processed_images_list.append(img)
            new_images = processed_images_list

        stream = getattr(request.state, "stream", "ru")
        for file_obj in new_images:
            if not file_obj.filename:
                continue
            try:
                res_data, u_bot_id = await upload_with_bot_pool(
                    file_obj, stream, FILE_STORAGE_CHANNEL_ID, 29 * 1024 * 1024, logger
                )
                if res_data:
                    if res_data.get("banned"):
                        continue

                    if res_data.get("original_file_id"):
                        res_data["original_url"] = (
                            f"/files/{res_data['original_file_id']}"
                        )
                    if res_data.get("thumbnail_file_id"):
                        res_data["thumbnail_url"] = (
                            f"/files/{res_data['thumbnail_file_id']}"
                        )
                    owner_pairs = _file_owner_pairs_for_upload_result(
                        res_data, u_bot_id
                    )
                    for file_id, owner_bot_id in owner_pairs:
                        await register_file_owner(file_id, owner_bot_id)
                    file_owners_to_save.extend(owner_pairs)
                    current_files.append(res_data)
            except Exception as e:
                logger.error(f"Error processing image in stealth_edit: {e}", exc_info=True)

    content["text"] = clean_zalgo(text or "")

    content["files"] = current_files
    content["type"] = "files" if current_files else "text"
    await update_post_content(post_num, content)

    thread_id = post.get("thread_id") or post.get("id")
    board_id = post.get("board_id")
    await _invalidate_post_caches(board_id, thread_id, post_num)

    broadcast_data = await get_post_for_broadcast(post_num)
    if broadcast_data:
        spawn_task(manager.broadcast_post_update(broadcast_data))
        spawn_task(add_post_to_random_cache(broadcast_data))

    return {"status": "ok", "new_content": content}


@app.websocket("/ws/{board_id}/{mode}")
async def websocket_endpoint(websocket: WebSocket, board_id: str, mode: str):
    if board_id in ("admin_feed", "overboard"):
        pass
    elif board_id not in BOARD_CONFIG:
        await websocket.close()
        return

    if board_id not in BOARD_CONFIG and board_id != "overboard":
        await websocket.close(code=1008)
        return
    stream = websocket.cookies.get("stream", "ru")
    try:
        await manager.connect(websocket, board_id, mode, stream)
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    except Exception:
        import traceback; traceback.print_exc()
    finally:
        manager.disconnect(websocket, board_id, mode, stream)


@app.post("/api/admin/lockdown")
async def api_set_lockdown(
    data: LockdownRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "admin"):
        raise HTTPException(status_code=403, detail="Нужен ранг Admin")
    val = "true" if data.enabled else ""
    await set_system_setting("lockdown_enabled", val)
    status = "ON" if data.enabled else "OFF"
    log_system_event(f"🚨 LOCKDOWN mode is now {status}")
    return {"status": "ok", "mode": status}


@app.get("/api/admin/lockdown_status")
async def api_get_lockdown_status(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    val = await get_system_setting("lockdown_enabled")
    return {"enabled": val == "true"}


@app.post("/api/post/{board_id}")
@limiter.limit(
    "30/minute",
    key_func=get_user_id_from_session,
    error_message="Слишком часто. Подождите минуту.",
)
async def api_create_post(
    request: Request,
    board_id: str,
    user: dict = Depends(get_current_user_or_guest),
    text: Optional[str] = Form(None),
    reply_to: Optional[int] = Form(None),
    images: List[UploadFile] = File(None),
    post_mode: str = Form(...),
    poll_question: Optional[str] = Form(None),
    poll_options: List[str] = Form(None),
    sage: Optional[str] = Form(None),
    picrandom: Optional[bool] = Form(False),
    email: Optional[str] = Form(None),
    thread_type: Optional[str] = Form("default"),
    username: Optional[str] = Form(None),
    captcha_id: Optional[str] = Form(None),
    captcha_x: Optional[int] = Form(None),
    captcha_y: Optional[int] = Form(None),
    captcha_value: Optional[str] = Form(None),
    pow_nonce: Optional[str] = Form(None),
    pow_challenge: Optional[str] = Form(None),
):
    request_id = str(uuid.uuid4())[:8]
    local_logger = RequestIdAdapter(
        logging.getLogger(__name__), {"request_id": request_id}
    )
    local_logger.info("--- START api_create_post ---")
    if text and len(text) > 15000:
        raise HTTPException(status_code=400, detail="Post text too long (max 15000 chars)")
    if images and len(images) > 10:
        raise HTTPException(status_code=400, detail="Too many files (max 10)")
    if reply_to and reply_to > 0 and post_mode != "chat_post":
        post_mode = "reply"
    client_ip = get_real_ip(request)

    is_shadow_muted = False

    # Если юзер из Tor или плохой сети - принудительный Shadow Ban
    if is_ip_restricted(client_ip):
        is_shadow_muted = True
        logger.warning(f"🧛 SHADOW-BANNING Tor user: {client_ip}")

    # Если юзер в теневом бане (любом), обнуляем файлы для загрузки (экономим ресурсы)
    if is_shadow_muted:
        all_files_to_upload = []
        # Вместо загрузки создаем пустой контент
        content = {"text": clean_zalgo(text or ""), "files": [], "type": "text"}
        if sage:
            content["sage"] = True
        new_post_num = await create_post(
            author_id=int(user["id"]),
            board_id=board_id,
            content=content,
            timestamp=time.time(),
            reply_to=reply_to,
            is_shadow_muted=True,
            is_from_site=True,
            post_mode=post_mode,
            stream=getattr(request.state, "stream", "ru"),
        )
        return {"Status": "OK", "Num": new_post_num}
    t = request.state.t
    is_guest = user.get("is_guest", False)
    author_id = int(user["id"])
    if is_guest and post_mode == "chat_post":
        raise HTTPException(status_code=403, detail=t("err_guest_chat"))
    if SITE_ACCESS_MODE == "PUBLIC_READ" and is_guest:
        raise HTTPException(status_code=403, detail=t("err_read_only_mode"))
    if thread_type not in {"default", "image", "video", "audio", "media"}:
        thread_type = "default"
    if email:
        log_system_event(
            f"🤖 BOT TRAPPED: IP {get_remote_address(request)} filled honeypot."
        )
        return {"Status": "OK", "Num": 0}
    if username:
        log_system_event(
            f"🤖 BOT TRAPPED: IP {get_remote_address(request)} filled honeypot."
        )
        return {"Status": "OK", "Num": 0}
    # Чтение captcha_enabled отсюда убрано: результат никуда не шёл и ни разу
    # не проверялся. Капчу включает global_captcha ниже, читая ту же настройку
    # заново. get_system_setting кэша НЕ имеет (в отличие от соседней
    # get_setting_cached с alru_cache ttl=60), так что это был лишний запрос к
    # БД на КАЖДЫЙ пост.
    is_guest = user.get("is_guest", False)
    user_is_trusted = False
    if not is_guest:
        user_is_trusted = True
    else:
        guest_id = int(user["id"])
        async with get_db_connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT created_at FROM Users WHERE user_id = ?", (guest_id,)
                )
            ).fetchone()
            if row and row[0]:
                age = time.time() - row[0]
                if age > 3600:
                    user_is_trusted = True
    pow_enabled = (await get_system_setting("pow_enabled")) == "true"
    if pow_enabled and not user_is_trusted:
        is_pow_valid = False
        if pow_nonce and pow_challenge:
            from site_tgach.security import DEFAULT_POW_DIFFICULTY

            if verify_pow(pow_challenge, pow_nonce, DEFAULT_POW_DIFFICULTY):
                is_pow_valid = True
                nonce_key = f"used_pow_{pow_challenge}_{pow_nonce}"
                backend = _get_cache_backend_safe()
                if backend:
                    if await backend.get(nonce_key):
                        raise HTTPException(
                            400, t("pow_replay", "Повторное использование решения")
                        )
                    await backend.set(nonce_key, "1", expire=600)

        if not is_pow_valid:
            logger.warning(f"🛡️ POW BLOCK: User {author_id}")
            raise HTTPException(
                403,
                t(
                    "pow_failed",
                    "Ошибка защиты (PoW). Включите JavaScript или обновите страницу.",
                ),
            )
    captcha_verified = False
    global_captcha = (await get_system_setting("captcha_enabled")) == "true"
    if global_captcha or (captcha_id and captcha_id.strip()):
        if not captcha_id:
            raise HTTPException(400, t("captcha_locked"))
        session = CAPTCHA_SESSIONS.get(captcha_id)
        if not session:
            raise HTTPException(400, t("captcha_expired"))

        try:
            mode = session["mode"]
            if mode == "monkey":
                if captcha_x is None or captcha_y is None:
                    raise HTTPException(400, t("err_cap_coord"))
                if (
                    abs(captcha_x - session["target_x"]) > 25
                    or abs(captcha_y - session["target_y"]) > 25
                ):
                    raise HTTPException(400, t("err_cap_monkey"))
            elif mode == "bottle":
                val = int(captcha_value or -999)
                final_angle = (session["start_angle"] + val) % 360
                if not (final_angle < 15 or final_angle > 345):
                    raise HTTPException(400, t("err_cap_bottle"))
            elif mode == "math":
                if str(session["answer"]) != str(captcha_value):
                    raise HTTPException(400, t("err_cap_math"))
            elif mode == "word":
                if session["word"] != str(captcha_value):
                    raise HTTPException(400, t("err_cap_word"))
            elif mode == "escobar":
                if str(captcha_value) != "success":
                    raise HTTPException(400, t("err_cap_escobar"))
            elif mode == "fan":
                if str(captcha_value) != "success":
                    raise HTTPException(400, t("err_cap_fan"))
            elif mode == "find_odd":
                if str(captcha_value) != str(session["trap_index"]):
                    raise HTTPException(400, t("err_cap_odd"))
            elif mode == "spank":
                if str(captcha_value) != "success":
                    raise HTTPException(400, t("err_cap_spank"))
            elif mode == "humiliation":
                required = session.get("phrase", "").strip().lower()
                given = (captcha_value or "").strip().lower()
                if required != given:
                    raise HTTPException(400, t("err_cap_hum"))
            elif mode == "clock":
                try:
                    if not captcha_value:
                        raise ValueError()
                    user_h, user_m = map(float, captcha_value.split(":"))
                    target_h = session["target_h"]
                    target_m = session["target_m"]

                    def angle_diff(a, b):
                        diff = abs(a - b) % 360
                        return min(diff, 360 - diff)

                    if (
                        angle_diff(user_h, target_h) > 15
                        or angle_diff(user_m, target_m) > 15
                    ):
                        raise HTTPException(400, t("err_cap_clock"))
                except Exception:
                    raise HTTPException(400, t("err_cap_clock"))
            elif mode == "major":
                if str(captcha_value).strip().lower() != "denounced":
                    raise HTTPException(400, t("err_cap_major", "Донос не оформлен"))
            elif mode == "protocol":
                if str(captcha_value).strip().lower() not in ("confessed", "silent_consent"):
                    raise HTTPException(400, t("err_cap_protocol", "Протокол не подписан"))
            elif mode == "can":
                if str(captcha_value) != "opened":
                    raise HTTPException(400, t("err_cap_can"))

            captcha_verified = True
        except HTTPException as e:
            if captcha_id and captcha_id in CAPTCHA_SESSIONS:
                del CAPTCHA_SESSIONS[captcha_id]
            raise e
    lockdown_val = await get_system_setting("lockdown_enabled")
    if lockdown_val == "true" and not user.get("is_admin"):
        logger.info(f"🛡️ Lockdown check triggered for {author_id}")
        async with get_db_connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT MIN(created_at) FROM Users WHERE user_id = ?", (author_id,)
                )
            ).fetchone()
            created_at = row[0] if row and row[0] is not None else time.time()
            age_seconds = time.time() - created_at
            if age_seconds < 86400:
                if not user.get("is_admin"):
                    hours_left = int((86400 - age_seconds) / 3600)
                    raise HTTPException(
                        status_code=403, detail=t("err_bunker_mode").format(hours_left)
                    )
    stream = getattr(request.state, "stream", "ru")
    file_sig = [(f.filename, f.size) for f in images or []]
    context_sig = f"{board_id}_{reply_to or 'OP'}"
    content_hash = hashlib.sha256(f"{text}{file_sig}{context_sig}".encode()).hexdigest()
    idemp_key = f"idemp_{author_id}_{content_hash}"
    backend = _get_cache_backend_safe()
    if backend:
        if await backend.get(idemp_key):
            raise HTTPException(status_code=409, detail=t("post_dup"))
        await backend.set(idemp_key, "1", expire=10)
    if is_guest and post_mode == "chat_post":
        raise HTTPException(status_code=403, detail=t("err_guest_chat"))
    if SITE_ACCESS_MODE == "PUBLIC_READ" and is_guest:
        raise HTTPException(status_code=403, detail=t("err_read_only_mode"))
    if post_mode == "new_thread":
        limit_seconds = 600 if is_guest else 300
    elif post_mode == "chat_post":
        limit_seconds = 5
    else:
        limit_seconds = 10

    action_key = "thread" if post_mode == "new_thread" else "post"
    key = f"cooldown_{board_id}_{author_id}_{action_key}"
    backend = _get_cache_backend_safe()
    last_post_time = await backend.get(key) if backend else None

    if last_post_time:
        try:
            elapsed = time.time() - float(last_post_time)
            if elapsed < limit_seconds:
                wait_time = int(limit_seconds - elapsed) + 1
                msg = f"Нихуя ты скорострел. Погоди {wait_time} сек, анон."

                raise HTTPException(
                    status_code=429, detail=msg, headers={"Retry-After": str(wait_time)}
                )
        except (ValueError, TypeError):
            import traceback; traceback.print_exc()
    stop_words = SPAM_WORDS_CACHE.get("all", set()) | SPAM_WORDS_CACHE.get(
        board_id, set()
    )
    if text is None:
        text = ""
    if images is None:
        images = []
    clean_text_for_check = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", text).lower()
    if stop_words:
        for word in stop_words:
            if word in clean_text_for_check:
                log_system_event(
                    f"🛡️ SPAM BLOCKED: User {author_id} tried to post '{word}'"
                )
                if backend:
                    await backend.set(key, str(time.time()), expire=limit_seconds)
                return {
                    "id": int(time.time()),
                    "board_id": board_id,
                    "author_id": safe_user_hash(author_id),
                    "content": {"text": text, "files": [], "type": "text"},
                    "timestamp": time.time(),
                    "reply_to_post_num": reply_to,
                    "thread_id": 0,
                    "is_op_post": post_mode == "new_thread",
                    "shadow_deleted": True,
                }
    if await get_user_status(author_id, board_id) == "banned":
        logger.warning(
            f"🚫 REJECTED: User {author_id} is BANNED on /{board_id}/ (IP: {request.state.client_ip})"
        )

        lang = getattr(request.state, "lang", "ru")
        msg = TRANSLATIONS.get(lang, TRANSLATIONS["ru"]).get(
            "err_banned_board", "Banned."
        )
        raise HTTPException(status_code=403, detail=msg)
    async with get_db_connection() as conn:
        async with conn.execute(
            "SELECT expires_at FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute' AND expires_at > ?",
            (author_id, board_id, time.time()),
        ) as cursor:
            row = await cursor.fetchone()
        if row:
            remaining = int(row[0] - time.time())
            raise HTTPException(
                status_code=403, detail=t("err_mute_remaining").format(remaining)
            )
    is_shadow_muted = await get_shadow_mute_status(author_id, board_id)
    media_bans = await get_user_media_bans(author_id)
    files_to_process = []
    if images:
        for img in images:
            if getattr(img, "filename", None):
                files_to_process.append(img)
    if files_to_process and not is_shadow_muted:
        if media_bans.get("shadow_ban_media"):
            is_shadow_muted = True
        elif media_bans.get("shadow_ban_gif") and any(
            (str(getattr(f, "content_type", "") or "").lower().strip() == "image/gif")
            or str(getattr(f, "filename", "") or "").lower().strip().endswith(".gif")
            for f in files_to_process
        ):
            is_shadow_muted = True
    if not is_shadow_muted:
        await check_and_punish_site_spam(
            board_id, author_id, text or "", files_to_process, t
        )
    thread_op_num = None
    if post_mode == "chat_post":
        thread_op_num = None
        reply_to = None
    elif post_mode == "reply":
        if not reply_to:
            referer = request.headers.get("referer", "")
            if "/res/" in referer:
                try:
                    match = re.search(r"/res/(\d+)\.html", referer)
                    if match:
                        reply_to = int(match.group(1))
                except Exception:
                    pass
        if not reply_to:
            raise HTTPException(
                status_code=400, detail="Не удалось определить тред. Обновите страницу."
            )

        thread_op_num = await get_thread_op_by_post_num(reply_to)
        if not thread_op_num:
            raise HTTPException(
                status_code=404,
                detail="Thread not found or reply to chat post in thread mode.",
            )
        if await is_thread_archived(thread_op_num):
            raise HTTPException(status_code=403, detail="Thread archived.")
    elif post_mode == "new_thread":
        thread_op_num = None

    user_files_count = len(files_to_process)
    files_to_generate_count = max(0, 10 - user_files_count)

    anime_tasks = []
    first_cmd_name = None

    if files_to_generate_count > 0 and text and "/" in text:
        cmd_matches = RE_ANIME_STACK.findall(text)
        if cmd_matches:
            for cmd_name, num1, num2 in cmd_matches:
                if not first_cmd_name:
                    first_cmd_name = cmd_name.lower()
                if files_to_generate_count <= 0:
                    break

                cmd_lower = cmd_name.lower()
                if cmd_lower in ANIME_COMMAND_MAP:
                    count_str = num1 or num2 or "1"
                    try:
                        req_count = int(count_str)
                        if req_count > 5:
                            req_count = 10
                    except Exception:
                        req_count = 1

                    to_take = min(req_count, files_to_generate_count)

                    fetcher = ANIME_COMMAND_MAP[cmd_lower]
                    for _ in range(to_take):
                        anime_tasks.append(fetcher())
                        files_to_generate_count -= 1

    generated_files_objects = []
    if anime_tasks:
        url_results = await asyncio.gather(*anime_tasks, return_exceptions=True)
        valid_urls = [
            u for u in url_results if isinstance(u, str) and u.startswith("http")
        ]

        if valid_urls:
            dl_tasks = [_download_image_with_proxy(u) for u in valid_urls]
            dl_results = await asyncio.gather(*dl_tasks, return_exceptions=True)

            for i, res in enumerate(dl_results):
                if isinstance(res, tuple) and res[0]:
                    img_bytes, img_len = res
                    img_bytes = await asyncio.to_thread(
                        _resize_image_if_needed, img_bytes
                    )
                    orig_url = valid_urls[i]

                    ext = "jpg"
                    if orig_url:
                        parts = orig_url.split(".")
                        if len(parts) > 1:
                            clean_ext = parts[-1].split("?")[0].lower()
                            if clean_ext in ["png", "gif", "webp", "jpeg", "jpg"]:
                                ext = clean_ext

                    mime = "image/jpeg"
                    if ext == "gif":
                        mime = "image/gif"
                    elif ext == "png":
                        mime = "image/png"
                    elif ext == "webp":
                        mime = "image/webp"

                    fake_file = BytesUploadFile(
                        img_bytes, filename=f"auto_{i}.{ext}", content_type=mime
                    )
                    generated_files_objects.append(fake_file)

    all_files_to_upload = files_to_process + generated_files_objects
    sanitized_text = clean_zalgo(text)
    if board_id == "wh40k":
        if text:
            _, res_content = await asyncio.to_thread(
                warhammer_transform, text, allow_image=False
            )
            text = res_content
            sanitized_text = sanitize_html(text)
            sanitized_text = clean_zalgo(sanitized_text)
        if all_files_to_upload:
            new_images = []
            for img in all_files_to_upload:
                if img.filename and img.content_type.startswith("image/"):
                    try:
                        await img.seek(0)
                        raw = await img.read()
                        from site_tgach.image_processing import (
                            apply_grimdark_filter_async,
                        )

                        processed = await apply_grimdark_filter_async(raw)
                        if isinstance(img, BytesUploadFile):
                            img.file = io.BytesIO(processed)
                            img.size = len(processed)
                            await img.seek(0)
                            new_images.append(img)
                        else:
                            img.file.seek(0)
                            img.file.truncate(0)
                            img.file.write(processed)
                            img.file.seek(0)
                            if hasattr(img, "size"):
                                img.size = len(processed)
                            new_images.append(img)
                    except Exception as e:
                        logger.warning(f"WH40k Filter Error: {e}", exc_info=True)
                        new_images.append(img)
                else:
                    new_images.append(img)
            all_files_to_upload = new_images

    files_data = []
    file_owners_to_save = []
    has_banned_content = False
    is_shadow_muted = is_shadow_muted or await get_shadow_mute_status(author_id, board_id)
    if not is_shadow_muted and all_files_to_upload:
        if media_bans.get("shadow_ban_media"):
            is_shadow_muted = True
        elif media_bans.get("shadow_ban_gif") and any(
            (str(getattr(f, "content_type", "") or "").lower().strip() == "image/gif")
            or str(getattr(f, "filename", "") or "").lower().strip().endswith(".gif")
            for f in all_files_to_upload
        ):
            is_shadow_muted = True

    if is_shadow_muted and all_files_to_upload:
        local_logger.info(
            f"Shadow-banned user {author_id} attempting to upload {len(all_files_to_upload)} files. Skipping processing."
        )
        files_data = []
        for f in all_files_to_upload:
            file_type = "image"
            if f.content_type and f.content_type.startswith("video/"):
                file_type = "video"
            elif f.content_type and f.content_type.startswith("audio/"):
                file_type = "audio"

            files_data.append(
                {
                    "type": file_type,
                    "filename": f.filename,
                    "original_file_id": "shadowbanned",
                    "thumbnail_file_id": "shadowbanned_thumb",
                }
            )
        has_banned_content = True
        file_owners_to_save = []
    elif all_files_to_upload:
        if not getattr(request.app.state, "file_uploader_bot", None):
            raise HTTPException(
                status_code=503,
                detail="File upload system unavailable (Bot init failed)",
            )

        from common.config import STORAGE_CHANNELS

        target_channel_id = STORAGE_CHANNELS.get(stream, STORAGE_CHANNELS["ru"])

        async def upload_task(file_obj):
            async with UPLOAD_SEMAPHORE:
                TELEGRAM_SINGLE_FILE_LIMIT = 50 * 1024 * 1024
                return await upload_with_bot_pool(
                    file_obj,
                    stream,
                    target_channel_id,
                    TELEGRAM_SINGLE_FILE_LIMIT,
                    local_logger,
                )

        tasks = [upload_task(f) for f in all_files_to_upload if f.filename]
        if tasks:
            failed_uploads = 0
            results = await asyncio.gather(*tasks)
            for res_data, uploader_bot_id in results:
                if not res_data:
                    failed_uploads += 1
                    continue
                if res_data.get("banned"):
                    has_banned_content = True
                    log_system_event(
                        f"⛔ SHADOW FILTER: Banned file '{res_data.get('filename')}' ({res_data.get('reason')})."
                    )
                    continue
                if res_data.get("original_file_id"):
                    oid = res_data["original_file_id"]
                    res_data["original_url"] = f"/files/{oid}"
                if res_data.get("thumbnail_file_id"):
                    tid = res_data["thumbnail_file_id"]
                    res_data["thumbnail_url"] = f"/files/{tid}"
                file_owners_to_save.extend(
                    _file_owner_pairs_for_upload_result(res_data, uploader_bot_id)
                )
                files_data.append(res_data)
            if (
                not has_banned_content
                and not files_data
                and failed_uploads == len(tasks)
            ):
                lang = getattr(request.state, "lang", "ru")
                err_detail = (
                    "Media upload failed (storage temporarily unavailable). Please try again later."
                    if lang == "en"
                    else (
                        "メディアのアップロードに失敗しました（ストレージが一時的に利用できません）。後でもう一度お試しください。"
                        if lang == "jp"
                        else "Не удалось загрузить медиафайлы (хранилище временно недоступно). Попробуйте позже."
                    )
                )
                raise HTTPException(status_code=503, detail=err_detail)

    if picrandom and len(files_data) < 4:
        from common.database import get_random_file_from_db

        rand_file = await get_random_file_from_db()
        if rand_file:
            files_data.append(rand_file)
    if sanitized_text.strip().endswith("???"):
        predictions = t("magic_8ball_answers", [])
        if not isinstance(predictions, list):
            predictions = ["Yes.", "No.", "Maybe."]

        if predictions:
            prediction = random.choice(predictions)
            sanitized_text += f'<span class="magic-8ball">{prediction}</span>'

    # Удаляем триггеры команд из текста только в том случае, если у нас есть файлы (загруженные или сгенерированные)
    # Также учитываем picrandom, так как он добавит файл позже
    if (all_files_to_upload or picrandom) and anime_tasks:
        sanitized_text = RE_ANIME_STACK.sub("", sanitized_text).strip()

    final_text = sanitized_text or ""
    content = {"text": final_text, "files": files_data}
    if sage:
        content["sage"] = True
    is_shadow_final = is_shadow_muted or has_banned_content
    if post_mode == "poll":
        raw_opts = [opt.strip() for opt in (poll_options or []) if opt and opt.strip()]
        clean_opts = list(dict.fromkeys(raw_opts))
        if (
            not poll_question
            or not poll_question.strip()
            or not (2 <= len(clean_opts) <= 5)
        ):
            raise HTTPException(
                status_code=400, detail="Invalid poll data (need 2-5 unique options)"
            )
        content.update(
            {
                "poll_data": {
                    "question": poll_question.strip(),
                    "options": clean_opts,
                    "votes": {},
                    "voted_users": {},
                },
                "type": "poll",
            }
        )
    else:
        if final_text:
            content["type"] = "text"
        elif files_data:
            content["type"] = "files"
        elif has_banned_content:
            return {"Status": "OK", "Num": 0}
        else:
            raise HTTPException(status_code=400, detail="Empty post.")
    if not final_text and not files_data:
        if has_banned_content:
            return {"Status": "OK", "Num": 0}
        raise HTTPException(
            status_code=400, detail="Empty post. Attach file or write text."
        )
    if post_mode == "reply" and thread_op_num:
        t_type, is_unlocked = await get_thread_type_and_unlock_status(
            str(thread_op_num), author_id
        )
        if t_type != "default":
            valid_file_attached = False
            if files_data:
                for f in files_data:
                    ftype = f.get("type", "file")
                    if t_type == "media":
                        valid_file_attached = True
                    elif t_type == "image" and ftype in ["image", "photo", "sticker"]:
                        valid_file_attached = True
                    elif t_type == "video" and ftype in [
                        "video",
                        "animation",
                        "video_note",
                        "gif",
                    ]:
                        valid_file_attached = True
                    elif t_type == "audio" and ftype in ["audio", "voice"]:
                        valid_file_attached = True
            if valid_file_attached:
                if not is_unlocked:
                    try:
                        from common.db_pool import get_pool, db_lock
                        db = await get_pool()
                        async with db_lock:
                            await db.execute(
                                "INSERT OR IGNORE INTO ThreadUnlocks (thread_id, user_id) VALUES (?, ?)",
                                (str(thread_op_num), author_id),
                            )
                    except Exception as e:
                        local_logger.error(f"Failed to unlock thread for user: {e}", exc_info=True)
            elif not is_unlocked:
                # Получаем локализованные названия
                type_names = {
                    "image": t("tt_image"),
                    "video": t("tt_video"),
                    "audio": t("tt_audio"),
                    "media": t("tt_media"),
                }
                req_str = type_names.get(t_type, t_type.upper())

                # ЗАЩИТА: Безопасная сборка строки ответа
                base_msg = str(t("err_thread_type", "В этом треде требуется файл:"))
                if "{0}" in base_msg:
                    err_msg = base_msg.replace("{0}", req_str)
                elif "{}" in base_msg:
                    err_msg = base_msg.format(req_str)
                else:
                    err_msg = f"{base_msg} [{req_str}]"

                raise HTTPException(status_code=400, detail=err_msg)
    if backend:
        await backend.set(key, str(time.time()), expire=limit_seconds)
    current_ts = time.time()
    new_post_num = 0

    local_logger.info("Calling create_post...")
    for _retry in range(3):
        try:
            # Внутри api_create_post
            new_post_num = await create_post(
                author_id=author_id,
                board_id=board_id,
                content=content,
                timestamp=current_ts,
                reply_to=reply_to,
                is_shadow_muted=is_shadow_final,
                is_from_site=True,
                post_mode=post_mode,
                stream=stream,
                ip=client_ip,  # ПЕРЕДАЕМ IP ДЛЯ ИСТОРИИ И БАНОВ
                thread_id_from_bot=str(thread_op_num) if thread_op_num else None,
                request_id_for_log=request_id,
                file_owners=file_owners_to_save,
            )
            if new_post_num:
                local_logger.info(
                    f"create_post SUCCESS, returned post_num: {new_post_num}"
                )
                break
        except Exception as e:
            if "locked" in str(e).lower():
                await asyncio.sleep(0.2)
            else:
                raise e
    if not new_post_num:
        local_logger.error("create_post FAILED after all retries.")
        raise HTTPException(status_code=500, detail="DB Error / Busy")

    # ПРАВКА: Мгновенный сброс кэша доски и overboard, чтобы пост (даже shadow) появился сразу
    now_ts = time.time()
    BOARD_VERSIONS[board_id] = now_ts
    BOARD_VERSIONS["overboard"] = now_ts

    if captcha_verified and captcha_id in CAPTCHA_SESSIONS:
        del CAPTCHA_SESSIONS[captcha_id]

    final_thread_id = 0
    local_logger.info("Creating background task for cross-links...")
    if not is_shadow_final:
        spawn_task(process_cross_links(board_id, new_post_num, sanitized_text, stream))

    async def delayed_backlinks():
        await asyncio.sleep(0.25)  # Даем базе "вздохнуть" после тяжелого INSERT
        await process_backlinks(new_post_num, sanitized_text, reply_to)

    spawn_task(delayed_backlinks())
    POST_RATE_LIMITER.append(time.time())
    while len(POST_RATE_LIMITER) > 0 and POST_RATE_LIMITER[0] < time.time() - 60:
        POST_RATE_LIMITER.popleft()
    if len(POST_RATE_LIMITER) > 100:
        try:
            current_captcha = await get_system_setting("captcha_enabled")
            if current_captcha != "true":
                await set_system_setting("captcha_enabled", "true")
                log_system_event(
                    f"🚨 ANTI-RAID: Captcha AUTO-ENABLED (Rate: {len(POST_RATE_LIMITER)} posts/min)"
                )
        except Exception:
            pass

    if post_mode == "new_thread":
        title = sanitized_text[:255]
        if not title.strip() and first_cmd_name:
            title = f"/{first_cmd_name}"
        title = title or (
            files_data[0].get("filename", t("default_filename"))
            if files_data
            else t("default_thread_title")
        )
        if not await create_thread_entry(
            new_post_num,
            board_id,
            author_id,
            title,
            current_ts,
            stream=stream,
            thread_type=thread_type,
        ):
            await delete_post_by_num(new_post_num)
            raise HTTPException(status_code=500, detail="Thread DB Error (Rolled back)")
        final_thread_id = new_post_num
        try:
            neuro_enabled = await get_system_setting("neuro_enabled")
            if neuro_enabled == "true":
                nm = request.app.state.neuro_manager

                async def delayed_bump(bid, tid, s, manager):
                    delay = random.randint(300, 1800)
                    await asyncio.sleep(delay)
                    try:
                        await manager.make_post(
                            bid, stream=s, forced_mode="reply", forced_thread_id=tid
                        )
                    except Exception as e:
                        logger.error(f"Delayed bump failed: {e}", exc_info=True)

                spawn_task(delayed_bump(board_id, final_thread_id, stream, nm))
        except Exception:
            pass
    elif post_mode == "reply" and thread_op_num:
        async with get_db_connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT is_endless FROM Threads WHERE thread_id = ?",
                    (str(thread_op_num),),
                )
            ).fetchone()
            is_endless = bool(row[0]) if row else False
        if not sage:
            from common.database import update_thread_last_updated

            await update_thread_last_updated(thread_op_num, current_ts)
        if not is_shadow_final and board_id not in ["thread", "test"]:
            await process_mentions_and_notify(
                new_post_num, board_id, sanitized_text, author_id, reply_to, is_from_site=True
            )

        if is_endless:
            from common.database import trim_thread_posts

            spawn_task(trim_thread_posts(str(thread_op_num), max_posts=1000))
        else:
            if await get_post_count_in_thread(thread_op_num) >= BUMP_LIMIT:
                async with ARCHIVE_LOCKS[thread_op_num]:
                    if not await is_thread_archived(thread_op_num):
                        await archive_thread_in_db(thread_op_num)
                    if thread_op_num in ARCHIVE_LOCKS:
                        del ARCHIVE_LOCKS[thread_op_num]
        final_thread_id = thread_op_num
        # ПРАВКА: Сброс кэша конкретного треда
        if final_thread_id:
            THREAD_VERSIONS[str(final_thread_id)] = now_ts

    broadcast_post = None
    if not is_shadow_final:
        broadcast_post = await get_post_for_broadcast(new_post_num)

    local_logger.info("--- END api_create_post ---")
    if broadcast_post:
        import copy
        spawn_task(add_post_to_random_cache(copy.deepcopy(broadcast_post)))
        enriched_resp = _convert_and_enrich_posts([copy.deepcopy(broadcast_post)])
        await apply_incognito_masking(enriched_resp, viewer_id=author_id)
        _strip_public_author_ids(enriched_resp)
        return enriched_resp[0]

    fallback_resp = {
        "id": new_post_num,
        "board_id": board_id,
        "author_id": safe_user_hash(author_id),
        "content": content,
        "timestamp": current_ts,
        "reply_to_post_num": reply_to,
        "thread_id": final_thread_id,
        "is_op_post": post_mode == "new_thread",
    }
    await apply_incognito_masking([fallback_resp], viewer_id=author_id)
    _strip_public_author_ids([fallback_resp])
    return fallback_resp


@lru_cache(maxsize=8)
def localize_boards(lang: str) -> dict:
    """
    Создает копию конфига досок с переведенным описанием.
    Кэшируется для ускорения (Board Config считается неизменным).
    """
    localized = {}
    for board_id, data in BOARD_CONFIG.items():
        board_copy = data.copy()
        desc = data.get("description")
        if isinstance(desc, dict):
            board_copy["description"] = (
                desc.get(lang)
                or desc.get("en")
                or desc.get("ru")
                or list(desc.values())[0]
            )
        else:
            board_copy["description"] = str(desc)
        localized[board_id] = board_copy
    return localized


@app.post("/api/admin/cleanup_html")
async def api_admin_cleanup_html(user: dict = Depends(get_required_user)):
    """
    Разовый скрипт для очистки базы от битых тегов <img> в тексте постов.
    """
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")

    count = 0
    from bs4 import BeautifulSoup
    import json

    # Используем отдельное соединение для тяжелой задачи
    from common.db_pool import db_lock

    async with db_lock, get_db_connection() as conn:
        # 1. Находим посты, где в тексте есть тег <img
        # LIKE '%<img%' работает быстро
        query = "SELECT post_num, content FROM Posts WHERE content LIKE '%<img%'"

        async with conn.execute(query) as cursor:
            rows = await cursor.fetchall()

        if not rows:
            return {"status": "ok", "message": "База чиста, исправлять нечего."}

        # 2. Проходимся и чистим
        await conn.execute("BEGIN IMMEDIATE")

        updates = []
        for row in rows:
            post_num, raw_content = row
            try:
                content = json.loads(raw_content)
                text = content.get("text") or ""

                if "<img" in text or "<IMG" in text:
                    soup = BeautifulSoup(text, "html.parser")
                    images = soup.find_all("img")

                    if images:
                        for img in images:
                            img.decompose()

                        content["text"] = str(soup)
                        new_json = json.dumps(content)

                        updates.append((new_json, post_num))
                        count += 1
            except Exception:
                continue

        if updates:
            await conn.executemany(
                "UPDATE Posts SET content = ? WHERE post_num = ?", updates
            )

        await conn.execute("COMMIT")

    log_system_event(f"🧹 HTML CLEANUP: Очищено {count} постов от битых картинок.")
    return {"status": "ok", "cleaned": count}


@app.post("/api/admin/import_thread")
async def api_import_thread(
    request: Request,
    bg_tasks: BackgroundTasks,
    data: dict = Body(...),
    user: dict | None = Depends(get_optional_user),
):
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    url = data.get("url")
    board_id = data.get("board_id")
    target_stream = data.get("stream", "ru")

    use_sim = data.get("use_simulation", False)
    sim_settings = {
        "enabled": use_sim,
        "start_delay_mins": int(data.get("start_delay", 0)),
        "interval_min": int(data.get("interval_min", 20)),
        "interval_max": int(data.get("interval_max", 120)),
    }

    if not url or not board_id or board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=400, detail="Invalid data")
    if not is_safe_url(url, allowed_domains=ALLOWED_IMPORT_DOMAINS):
        raise HTTPException(status_code=400, detail="Disallowed or unsafe thread URL (SSRF protected)")
    from site_tgach.importer import ThreadImporter
    from common.config import STORAGE_CHANNELS

    existing_bot = request.app.state.file_uploader_bot
    target_channel_id = STORAGE_CHANNELS.get(target_stream, STORAGE_CHANNELS["ru"])
    importer = ThreadImporter(existing_bot, target_channel_id)

    mode = "SIMULATION" if use_sim else "INSTANT"
    log_system_event(
        f"Запущен импорт ({mode}): {url} -> /{board_id}/ [{target_stream}]"
    )
    import time

    try:
        from common.db_pool import db_lock

        async with db_lock, get_db_connection() as conn:
            await conn.execute(
                "INSERT INTO ImportRequests (user_id, url, target_board, comment, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (user["id"], url, board_id, f"Manual {mode}", "approved", time.time()),
            )
    except Exception as e:
        logger.warning(f"Warning logging import request: {e}")

    bg_tasks.add_task(
        importer.process_thread, url, board_id, target_stream, sim_settings
    )
    return {"status": "ok", "stream": target_stream}


class CancelImportRequest(BaseModel):
    task_id: str


@app.get("/api/admin/active_simulations")
async def api_get_active_simulations(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")

    simulations = []

    async with get_db_connection() as conn:
        query = """
            SELECT task_id, board_id, MAX(thread_title), COUNT(*), MIN(publish_at), MAX(publish_at)
            FROM ImportQueue
            GROUP BY task_id
            ORDER BY MIN(publish_at) ASC
        """
        async with conn.execute(query) as cursor:
            async for row in cursor:
                simulations.append(
                    {
                        "task_id": row[0],
                        "board_id": row[1],
                        "title": row[2] or "Unknown Thread",
                        "remaining_posts": row[3],
                        "next_post_at": row[4],
                        "finish_at": row[5],
                    }
                )
    return simulations


@app.post("/api/admin/cancel_simulation")
async def api_cancel_simulation(
    data: CancelImportRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")

    from common.db_pool import db_lock

    async with db_lock, get_db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute("DELETE FROM ImportQueue WHERE task_id = ?", (data.task_id,))
        await conn.execute(
            "DELETE FROM ImportRefMap WHERE task_id = ?", (data.task_id,)
        )

        await conn.execute("COMMIT")

    log_system_event(f"🚫 Импорт отменен админом. Task ID: {data.task_id}")
    return {"status": "ok"}


@app.get("/api/admin/spam_words")
@cache(expire=60)
async def api_get_spam_words(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")
    return {k: list(v) for k, v in SPAM_WORDS_CACHE.items()}


@app.post("/api/admin/add_spam_word")
async def api_add_spam_word(
    data: SpamWordRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")
    word = data.word.lower().strip()
    if await add_spam_word(data.board_id, word):
        SPAM_WORDS_CACHE[data.board_id].add(word)
        return {"status": "added", "word": word}
    raise HTTPException(status_code=500, detail="DB Error")


@app.post("/api/admin/remove_spam_word")
async def api_remove_spam_word(
    data: SpamWordRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")
    word = data.word.lower().strip()
    if await remove_spam_word(data.board_id, word):
        if word in SPAM_WORDS_CACHE[data.board_id]:
            SPAM_WORDS_CACHE[data.board_id].remove(word)
        return {"status": "removed", "word": word}
    raise HTTPException(status_code=404, detail="Not found")


def get_fastapi_cache_snapshot() -> dict:
    try:
        backend = _get_cache_backend_safe()
        store = getattr(backend, "_store", None)
        if not isinstance(store, dict):
            return {}
        now = int(time.time())
        expired = 0
        data_bytes = 0
        for key, value in list(store.items()):
            ttl_ts = getattr(value, "ttl_ts", 0)
            if ttl_ts and ttl_ts < now:
                expired += 1
            data = getattr(value, "data", "")
            if isinstance(data, (bytes, bytearray)):
                data_bytes += len(data)
            elif isinstance(data, str):
                data_bytes += len(data.encode("utf-8", errors="ignore"))
        return {
            "keys": len(store),
            "expired_keys": expired,
            "data_mb": round(data_bytes / 1024 / 1024, 2),
        }
    except Exception as exc:
        return {"error": str(exc)}


_LAST_SITE_GC_TS: float = 0.0
_LAST_SITE_GC_RSS_MB: float = 0.0
SITE_GC_MIN_INTERVAL_SEC = int(os.getenv("SITE_GC_MIN_INTERVAL_SEC", "1800"))
SITE_GC_RSS_THRESHOLD_MB = float(os.getenv("SITE_GC_RSS_THRESHOLD_MB", "1200"))
SITE_GC_RSS_GROWTH_MB = float(os.getenv("SITE_GC_RSS_GROWTH_MB", "150"))


def _maybe_run_site_gc() -> bool:
    global _LAST_SITE_GC_TS, _LAST_SITE_GC_RSS_MB
    now = time.monotonic()
    if _LAST_SITE_GC_TS > 0 and (now - _LAST_SITE_GC_TS) < SITE_GC_MIN_INTERVAL_SEC:
        return False
    rss_mb = float(get_site_process_snapshot().get("rss_mb", 0) or 0)
    if rss_mb < SITE_GC_RSS_THRESHOLD_MB:
        return False
    if _LAST_SITE_GC_RSS_MB > 0 and (rss_mb - _LAST_SITE_GC_RSS_MB) < SITE_GC_RSS_GROWTH_MB:
        return False
    import gc
    gc.collect()
    _LAST_SITE_GC_TS = now
    _LAST_SITE_GC_RSS_MB = float(get_site_process_snapshot().get("rss_mb", rss_mb) or rss_mb)
    return True


async def cleanup_fastapi_cache_once() -> dict:
    backend = _get_cache_backend_safe()
    store = getattr(backend, "_store", None)
    lock = getattr(backend, "_lock", None)
    if not isinstance(store, dict):
        return {"keys": 0, "expired_removed": 0, "cap_removed": 0}
    now = int(time.time())
    expired_removed = 0
    cap_removed = 0

    async def _cleanup_unlocked():
        nonlocal expired_removed, cap_removed
        expired_keys = [
            key
            for key, value in list(store.items())
            if getattr(value, "ttl_ts", 0) and getattr(value, "ttl_ts", 0) < now
        ]
        for key in expired_keys:
            if key in store:
                del store[key]
                expired_removed += 1
        if SITE_FASTAPI_CACHE_MAX_KEYS > 0 and len(store) > SITE_FASTAPI_CACHE_MAX_KEYS:
            overflow = len(store) - SITE_FASTAPI_CACHE_MAX_KEYS
            removable = sorted(
                store.items(), key=lambda item: getattr(item[1], "ttl_ts", 0)
            )[:overflow]
            for key, _ in removable:
                if key in store:
                    del store[key]
                    cap_removed += 1

    if lock:
        async with lock:
            await _cleanup_unlocked()
    else:
        await _cleanup_unlocked()
    if expired_removed or cap_removed:
        _maybe_run_site_gc()
    return {
        "keys": len(store),
        "expired_removed": expired_removed,
        "cap_removed": cap_removed,
    }


def cleanup_site_runtime_maps_once() -> dict:
    now = time.time()
    result = {
        "post_rate_removed": 0,
        "thread_versions_removed": 0,
        "url_status_removed": 0,
        "flood_tracker_removed": 0,
        "ip_bans_removed": 0,
        "ip_troll_removed": 0,
        "bot_violations_cleared": 0,
        "known_ips_cleared": 0,
    }
    while POST_RATE_LIMITER and POST_RATE_LIMITER[0] < now - 60:
        POST_RATE_LIMITER.popleft()
        result["post_rate_removed"] += 1
    if SITE_THREAD_VERSION_TTL_SEC > 0:
        stale_thread_keys = [
            key
            for key, ts in list(THREAD_VERSIONS.items())
            if now - float(ts or 0) > SITE_THREAD_VERSION_TTL_SEC
        ]
        for key in stale_thread_keys:
            THREAD_VERSIONS.pop(key, None)
            result["thread_versions_removed"] += 1
    if (
        SITE_THREAD_VERSION_MAX_KEYS > 0
        and len(THREAD_VERSIONS) > SITE_THREAD_VERSION_MAX_KEYS
    ):
        overflow = len(THREAD_VERSIONS) - SITE_THREAD_VERSION_MAX_KEYS
        for key, _ in sorted(THREAD_VERSIONS.items(), key=lambda item: item[1])[
            :overflow
        ]:
            THREAD_VERSIONS.pop(key, None)
            result["thread_versions_removed"] += 1
    if "URL_STATUS_CACHE" in globals():
        stale_urls = [
            key
            for key, value in list(URL_STATUS_CACHE.items())
            if isinstance(value, tuple)
            and len(value) > 1
            and now - float(value[1] or 0) > 1800
        ]
        for key in stale_urls:
            URL_STATUS_CACHE.pop(key, None)
            result["url_status_removed"] += 1
    if SITE_FLOOD_TRACKER_TTL_SEC > 0:
        stale_flood_keys = []
        for key, history in list(REQUEST_FLOOD_TRACKER.items()):
            fresh_history = [
                ts
                for ts in history
                if now - float(ts or 0) < SITE_FLOOD_TRACKER_TTL_SEC
            ]
            if fresh_history:
                if len(fresh_history) != len(history):
                    REQUEST_FLOOD_TRACKER[key] = fresh_history
            else:
                stale_flood_keys.append(key)
        for key in stale_flood_keys:
            REQUEST_FLOOD_TRACKER.pop(key, None)
            result["flood_tracker_removed"] += 1
    if (
        SITE_SECURITY_MAP_MAX_KEYS > 0
        and len(REQUEST_FLOOD_TRACKER) > SITE_SECURITY_MAP_MAX_KEYS
    ):
        overflow = len(REQUEST_FLOOD_TRACKER) - SITE_SECURITY_MAP_MAX_KEYS
        for key, _ in sorted(
            REQUEST_FLOOD_TRACKER.items(),
            key=lambda item: max(item[1]) if item[1] else 0,
        )[:overflow]:
            REQUEST_FLOOD_TRACKER.pop(key, None)
            result["flood_tracker_removed"] += 1
    expired_bans = [
        ip for ip, exp in list(IP_BAN_LIST.items()) if float(exp or 0) < now
    ]
    for ip in expired_bans:
        IP_BAN_LIST.pop(ip, None)
        result["ip_bans_removed"] += 1
    expired_trolls = [
        ip
        for ip, cfg in list(IP_TROLL_CONFIG.items())
        if float(cfg.get("expires", 0) if isinstance(cfg, dict) else 0) < now
    ]
    for ip in expired_trolls:
        IP_TROLL_CONFIG.pop(ip, None)
        result["ip_troll_removed"] += 1
    if (
        SITE_SECURITY_MAP_MAX_KEYS > 0
        and len(BOT_VIOLATIONS) > SITE_SECURITY_MAP_MAX_KEYS
    ):
        result["bot_violations_cleared"] = len(BOT_VIOLATIONS)
        BOT_VIOLATIONS.clear()
    if SITE_SECURITY_MAP_MAX_KEYS > 0 and len(KNOWN_IPS) > SITE_SECURITY_MAP_MAX_KEYS:
        result["known_ips_cleared"] = len(KNOWN_IPS)
        KNOWN_IPS.clear()
    return result


async def site_cache_cleanup_task():
    await asyncio.sleep(30)
    while True:
        try:
            cache_result = await cleanup_fastapi_cache_once()
            map_result = cleanup_site_runtime_maps_once()

            try:
                _maybe_run_site_gc()
            except Exception:
                pass

            if (
                cache_result.get("expired_removed")
                or cache_result.get("cap_removed")
                or map_result.get("thread_versions_removed")
                or map_result.get("url_status_removed")
                or map_result.get("flood_tracker_removed")
                or map_result.get("ip_bans_removed")
                or map_result.get("ip_troll_removed")
                or map_result.get("bot_violations_cleared")
                or map_result.get("known_ips_cleared")
            ):
                logger.info(
                    f"Site cache cleanup: cache={cache_result}, maps={map_result}"
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Site cache cleanup error: {exc}")
        await asyncio.sleep(SITE_CACHE_CLEANUP_INTERVAL_SEC)


def get_site_process_snapshot() -> dict:
    if not psutil:
        return {}
    try:
        process = psutil.Process(os.getpid())
        info = process.memory_info()
        try:
            full_info = process.memory_full_info()
        except Exception:
            full_info = info
        private_bytes = (
            getattr(full_info, "uss", None)
            or getattr(info, "private", None)
            or getattr(info, "vms", 0)
        )
        return {
            "pid": os.getpid(),
            "rss_mb": round(getattr(info, "rss", 0) / 1024 / 1024, 2),
            "private_mb": round(private_bytes / 1024 / 1024, 2),
            "vms_mb": round(getattr(info, "vms", 0) / 1024 / 1024, 2),
            "threads": process.num_threads(),
            "open_files": -1,
        }
    except Exception as exc:
        return {"error": str(exc)}


def get_site_runtime_snapshot() -> dict:
    try:
        spam_users = sum(len(users) for users in site_spam_tracker.values())
    except Exception:
        spam_users = -1
    try:
        broadcast_queue_size = app.state.broadcast_queue.qsize()
    except Exception:
        broadcast_queue_size = None
    return {
        "broadcast_queue": broadcast_queue_size,
        "active_connections": sum(len(s) for s in manager.active_connections.values()),
        "connection_keys": len(manager.active_connections),
        "captcha_sessions": len(CAPTCHA_SESSIONS),
        "site_spam_boards": len(site_spam_tracker),
        "site_spam_users": spam_users,
        "post_rate_limiter": len(POST_RATE_LIMITER),
        "system_logs": len(SYSTEM_LOGS),
        "spam_words_boards": len(SPAM_WORDS_CACHE),
        "board_versions": len(BOARD_VERSIONS),
        "thread_versions": len(THREAD_VERSIONS),
        "url_status_cache": (
            len(URL_STATUS_CACHE) if "URL_STATUS_CACHE" in globals() else 0
        ),
        "request_flood_tracker": len(REQUEST_FLOOD_TRACKER),
        "known_ips": len(KNOWN_IPS),
        "bot_violations": len(BOT_VIOLATIONS),
        "ip_bans": len(IP_BAN_LIST),
        "ip_troll_configs": len(IP_TROLL_CONFIG),
        "fastapi_cache": get_fastapi_cache_snapshot(),
    }


@app.get("/api/admin/stats")
@cache(expire=30)
async def api_admin_stats(user: dict | None = Depends(get_optional_user)):
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")
    async with get_db_connection() as conn:
        posts = (await (await conn.execute("SELECT COUNT(*) FROM posts")).fetchone())[0]
        threads = (
            await (await conn.execute("SELECT COUNT(*) FROM Threads")).fetchone()
        )[0]
        top = await (
            await conn.execute(
                "SELECT board_id, COUNT(*) as c FROM posts GROUP BY board_id ORDER BY c DESC LIMIT 5"
            )
        ).fetchall()
    from common.database import get_system_queue_counts

    queues = await get_system_queue_counts()

    return {
        "total_posts": posts,
        "total_threads": threads,
        "top_boards": [{"board": r[0], "count": r[1]} for r in top],
        "active_connections": sum(len(s) for s in manager.active_connections.values()),
        "queues": queues,
        "process": get_site_process_snapshot(),
        "runtime": get_site_runtime_snapshot(),
    }


@app.get("/tv/random")
async def roulette_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request=request,
        name="roulette.jinja2",
        context={
            "request": request,
            "site_mode": SITE_ACCESS_MODE,
            "session": {"user": user},
            "boards": BOARD_CONFIG,
        },
    )


@app.get("/api/tv/next")
@limiter.limit("25/minute")
async def api_roulette_next(request: Request, boards: Optional[str] = None):
    from common.database import get_random_video_post, get_file_mirrors

    # Парсим список досок из query string (?boards=b,a,gd)
    allowed_boards = None
    if boards:
        allowed_boards = [b.strip() for b in boards.split(",") if b.strip()]

    is_ru = await is_request_from_ru(request)
    deadline = time.monotonic() + RANDOM_API_DEADLINE_SEC
    seen_fids: set[str] = set()
    for _ in range(10):
        if time.monotonic() >= deadline:
            break
        try:
            raw_post = await get_random_video_post(allowed_boards=allowed_boards)
        except Exception:
            raw_post = None

        if not raw_post:
            return JSONResponse({"error": "No videos found"}, status_code=404)

        enriched_posts = _convert_and_enrich_posts([raw_post])
        post = enriched_posts[0]

        video_file = None
        files = post["content"].get("files", [])

        idx = raw_post.get("_selected_file_index")
        if idx is not None and 0 <= idx < len(files):
            candidate = files[idx]
            if candidate.get("type") in ["video", "gif", "animation", "video_note"] and _is_playable_random_media_file(candidate, media_kind="video"):
                video_file = candidate
        if not video_file and files:
            for f in files:
                if f.get("type") in ["video", "gif", "animation", "video_note"] and _is_playable_random_media_file(f, media_kind="video"):
                    video_file = f
                    break

        if not video_file:
            continue

        file_id = video_file.get("original_file_id")
        if not file_id or file_id in seen_fids:
            continue
        seen_fids.add(file_id)

        if not await _is_random_file_available_with_deadline(file_id, deadline):
            continue

        try:
            mirrors_dict = await get_file_mirrors(file_id)
        except Exception:
            mirrors_dict = {}

        src, poster = _select_mirror_strategically(video_file, mirrors_dict or {}, {}, is_ru)
        if not src:
            src = video_file.get("original_url") or f"/files/{file_id}"
        if not poster:
            poster = video_file.get("thumbnail_url", "")
        sources = _collect_random_media_sources(
            src, file_id, mirrors_dict, is_ru=is_ru, media_kind="video"
        )

        return {
            "src": src,
            "file_id": file_id,
            "sources": sources,
            "poster": poster,
            "post_id": post["id"],
            "board_id": post["board_id"],
            "thread_id": post.get("thread_id"),
            "text": (post["content"].get("text") or "")[:200],
            "filename": video_file.get("filename", "video.mp4"),
            "is_censored": post["content"].get("is_censored", False),
        }

    return JSONResponse({"error": "No live videos found"}, status_code=404)


@app.get("/api/global_announcement")
async def api_public_announcement():
    text = await get_system_setting("global_announcement")
    return {"text": text}


@app.get("/api/locales")
@cache(expire=86400)
async def api_get_locales():

    return TRANSLATIONS


@app.post("/api/request_import")
@limiter.limit("3/hour", key_func=get_user_id_from_session)
async def api_user_request_import(
    request: Request,
    data: ImportRequestModel,
    user: dict = Depends(get_current_user_or_guest),
):
    t = request.state.t

    if not is_safe_url(data.url, allowed_domains=ALLOWED_IMPORT_DOMAINS):
        raise HTTPException(400, t("err_import_url"))
    if data.board_id not in BOARD_CONFIG:
        raise HTTPException(400, t("err_import_board"))
    success = await create_import_request(
        int(user["id"]), data.url, data.board_id, data.comment[:200]
    )
    if success:
        return {"status": "ok", "message": t("import_req_success")}
    raise HTTPException(500, "Ошибка сервера")


@app.get("/api/admin/import_requests")
async def api_admin_get_import_requests(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    return await get_pending_import_requests()


@app.get("/api/admin/feedback")
async def api_admin_get_feedback(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    return await get_all_feedback()


@app.get("/api/admin/feedback/count")
async def api_admin_feedback_count(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    count = await get_unread_feedback_count()
    return {"count": count}


class FeedbackReadRequest(BaseModel):
    id: int


@app.post("/api/admin/feedback/read")
async def api_admin_feedback_mark_read(
    data: FeedbackReadRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    await mark_feedback_read(data.id)
    return {"status": "ok"}


class ApproveRequestModel(BaseModel):
    request_id: int
    url: str
    board_id: str
    stream: str


@app.post("/api/admin/approve_import")
async def api_admin_approve_import(
    request: Request,
    bg_tasks: BackgroundTasks,
    data: ApproveRequestModel,
    user: dict = Depends(get_required_user),
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    if not is_safe_url(data.url, allowed_domains=ALLOWED_IMPORT_DOMAINS):
        raise HTTPException(400, "Disallowed or unsafe import URL (SSRF protected)")
    from site_tgach.importer import ThreadImporter
    from common.config import STORAGE_CHANNELS

    target_channel_id = STORAGE_CHANNELS.get(data.stream, STORAGE_CHANNELS["ru"])
    importer = ThreadImporter(request.app.state.file_uploader_bot, target_channel_id)
    bg_tasks.add_task(importer.process_thread, data.url, data.board_id, data.stream)
    await update_import_request_status(data.request_id, "approved")
    log_system_event(f"✅ REQUEST APPROVED: {data.url} -> /{data.board_id}/")
    return {"status": "ok"}


@app.post("/api/admin/reject_import")
async def api_admin_reject_import(
    data: dict = Body(...), user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    req_id = data.get("request_id")
    if req_id:
        await update_import_request_status(req_id, "rejected")
    return {"status": "ok"}


@app.get("/api/admin/system_health")
async def api_admin_health(user: dict | None = Depends(get_optional_user)):
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    if not psutil:
        return {"error": "psutil not installed"}
    return {
        "cpu": psutil.cpu_percent(interval=None),
        "ram": psutil.virtual_memory().percent,
        "disk": psutil.disk_usage("/").percent,
        "process": get_site_process_snapshot(),
        "runtime": get_site_runtime_snapshot(),
    }


@app.get("/api/admin/logs")
async def api_admin_logs(user: dict | None = Depends(get_optional_user)):
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    async with get_db_connection() as conn:
        query = "SELECT source, event_text, created_at FROM GlobalLogs ORDER BY created_at DESC LIMIT 100"
        async with conn.execute(query) as cursor:
            rows = await cursor.fetchall()
    formatted_logs = []
    for r in rows:
        src = "🤖" if r[0] == "bot" else "🌐"
        ts = datetime.fromtimestamp(r[2]).strftime("%H:%M:%S")
        formatted_logs.append(f"[{ts}] {src} {r[1]}")
    return formatted_logs


@app.get("/api/post/{post_num}")
async def api_get_post(
    post_num: int,
    request: Request,
    user: dict = Depends(get_current_user_or_guest),
):
    post = await get_post_by_num(post_num)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    viewer_hash = get_user_hash(user["id"]) if user and user.get("id") else None
    is_admin = bool(user and user.get("is_admin"))
    if post.get("is_shadow") and not is_admin and safe_user_hash(post.get("author_id")) != viewer_hash:
        raise HTTPException(status_code=404, detail="Post not found")
    enriched_list = _convert_and_enrich_posts([post])
    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(enriched_list, is_ru=is_ru)
    _strip_public_author_ids(enriched_list)
    return enriched_list[0]


@app.get("/api/thread/{thread_id}/vibe")
@limiter.limit("5/minute", key_func=get_user_id_from_session)
async def api_thread_vibe(thread_id: int, request: Request):
    current_count = await get_post_count_in_thread(thread_id)
    stream = getattr(request.state, "stream", "ru")
    cache_key = f"vibe_v3_{stream}_{thread_id}"
    backend = _get_cache_backend_safe()
    cached_data_raw = await backend.get(cache_key) if backend else None

    if cached_data_raw:
        try:
            cached_data = json.loads(cached_data_raw)
            cached_count = cached_data.get("count", 0)
            if (current_count - cached_count) < 10:
                return {
                    "vibe": cached_data.get("vibe"),
                    "icon": cached_data.get("icon"),
                }
        except Exception:
            pass
    thread_data = await get_thread_by_op_post(thread_id)
    if not thread_data:
        raise HTTPException(404, "Thread not found")
    op_post, replies = thread_data
    optimized_text = optimize_thread_context(op_post, replies, max_posts=50)
    stream = getattr(request.state, "stream", "ru")
    try:
        vibe_raw = await request.app.state.neuro_manager.analyze_vibe(
            optimized_text, stream
        )
    except Exception as e:
        logger.warning(f"Thread vibe analysis failed for #{thread_id}: {e}")
        vibe_raw = "Neutral"
    icon_text = vibe_to_icon(vibe_raw)
    if vibe_raw and "API Error" not in vibe_raw and not str(vibe_raw).startswith("Нейронка сдохла") and backend:
        to_cache = json.dumps(
            {"count": current_count, "vibe": vibe_raw, "icon": icon_text}
        )
        await backend.set(cache_key, to_cache, expire=86400)
    return {"vibe": vibe_raw, "icon": icon_text}


@app.get("/api/thread/{board_id}/{thread_id}")
async def api_get_thread(
    board_id: str,
    thread_id: int,
    request: Request,
    user: dict = Depends(get_current_user_or_guest),
):
    board_id = board_id.lower()

    real_thread_id = await get_thread_op_by_post_num(thread_id)
    if not real_thread_id:
        return []
    thread_id = int(real_thread_id)

    # Кэширование на основе версии треда (обновляется только при активности в конкретном треде)
    current_version = THREAD_VERSIONS.get(str(thread_id), THREAD_VERSIONS.get(thread_id, 0))
    etag = f'"{thread_id}-{current_version}"'
    if request.headers.get("if-none-match") == etag and not (user and user.get("is_admin")):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "public, max-age=5, stale-while-revalidate=10"})

    stream = getattr(request.state, "stream", "ru")
    # Кэш общий для всех (без shadow-постов)
    cache_key = f"api_thread_full_v2:{board_id}:{thread_id}:{stream}:{current_version}"

    backend = _get_cache_backend_safe()
    cached_data = await backend.get(cache_key) if backend else None

    posts_flat = []

    if cached_data:
        try:
            posts_flat = orjson.loads(cached_data)
        except Exception:
            posts_flat = []

    if not posts_flat:
        # CACHE MISS: Тяжелая загрузка из БД (только публичные посты)
        # get_thread_by_op_post возвращает (op, replies)
        thread_data = await get_thread_by_op_post(thread_id, current_user_id=None)

        if not thread_data:
            # Если тред не найден или скрыт
            # Можно проверить shadow явно, но get_thread_by_op_post(None) уже фильтрует
            return []

        op, replies = thread_data
        raw_list = [op] + replies

        # Стандартизация и обогащение (ТЯЖЕЛАЯ ФАЗА)
        posts_flat = _convert_and_enrich_posts(raw_list)
        await enrich_heavy_data(posts_flat)

        if posts_flat and backend:
            await backend.set(cache_key, orjson.dumps(posts_flat), expire=600)

    if cached_data:
        pass  # orjson.loads создает копию
    else:
        import copy

        posts_flat = copy.deepcopy(posts_flat)

    is_ru = await is_request_from_ru(request)
    # Передаем ID автора первого поста как op_author_id
    op_id = posts_flat[0].get("author_id") if posts_flat else None
    finalize_posts_for_user(posts_flat, int(user["id"]), is_ru, op_author_id=op_id)
    _strip_public_author_ids(posts_flat)

    return Response(
        content=orjson.dumps(posts_flat),
        media_type="application/json",
        headers={
            "Cache-Control": "public, max-age=5, stale-while-revalidate=10",
            "ETag": f'"{thread_id}-{current_version}"',
        },
    )


@app.get("/api/catalog/{board_id}")
async def api_get_catalog(
    board_id: str,
    request: Request,
    sort: str = "bump",
    user: dict = Depends(get_current_user_or_guest),
):
    board_id = board_id.lower()
    if board_id not in BOARD_CONFIG:
        raise HTTPException(404)
    current_version = BOARD_VERSIONS.get(board_id, 0)
    stream = getattr(request.state, "stream", "ru")
    selected_boards_str = ",".join(sorted(request.query_params.getlist("boards")))
    cache_key = f"api_catalog_v4:{board_id}:{sort}:{stream}:{current_version}:{selected_boards_str}"
    backend = _get_cache_backend_safe()
    cached = await backend.get(cache_key) if backend else None
    if cached:
        try:
            posts = orjson.loads(cached)
        except Exception:
            posts = None
    else:
        posts = None
    if posts is None:
        raw = await get_op_posts_for_board(
            board_id, sort_by=sort, page=1, page_size=100, stream=stream, reply_limit=0
        )
        posts = _convert_and_enrich_posts(raw)
        await enrich_heavy_data(posts)
        if posts and backend:
            await backend.set(cache_key, orjson.dumps(posts), expire=600)
    import copy

    posts_copy = copy.deepcopy(posts)
    is_ru = await is_request_from_ru(request)
    finalize_posts_for_user(posts_copy, int(user["id"]), is_ru)
    _strip_public_author_ids(posts_copy)
    return Response(
        content=orjson.dumps(posts_copy),
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=15"}
    )


@app.get("/api/summary/{thread_id}")
@limiter.limit("20/minute", key_func=get_user_id_from_session)
async def api_thread_summary(thread_id: int, request: Request):
    current_count = await get_post_count_in_thread(thread_id)
    stream = getattr(request.state, "stream", "ru")
    cache_key = f"summary_v3_{stream}_{thread_id}"
    backend = _get_cache_backend_safe()
    cached_data_raw = await backend.get(cache_key) if backend else None
    if cached_data_raw:
        try:
            cached_data = json.loads(cached_data_raw)
            cached_count = cached_data.get("count", 0)
            if (current_count - cached_count) < 8:
                return {"summary": cached_data.get("text")}
        except Exception:
            pass
    thread_data = await get_thread_by_op_post(thread_id)
    if not thread_data:
        raise HTTPException(404, "Thread not found")
    op_post, replies = thread_data
    media_descs: dict[str, str] = {}
    voice_trans: dict[str, str] = {}
    ctx_fids: list[str] = []
    for _p in [op_post] + list(replies[-60:]):
        ctx_fids.extend(_extract_post_file_ids(_p))
    ctx_fids = list(dict.fromkeys(ctx_fids))
    if ctx_fids:
        try:
            async with get_db_connection() as conn:
                for _i in range(0, len(ctx_fids), 500):
                    _chunk = ctx_fids[_i : _i + 500]
                    _ph = ",".join("?" for _ in _chunk)
                    async with conn.execute(
                        f"SELECT file_id, description FROM FileRegistry "
                        f"WHERE file_id IN ({_ph}) AND description IS NOT NULL AND description != ''",
                        _chunk,
                    ) as cur:
                        async for row in cur:
                            if row[0] and row[1]:
                                media_descs[str(row[0])] = str(row[1])
                    async with conn.execute(
                        f"SELECT file_id, transcription FROM VoiceTranscriptions "
                        f"WHERE file_id IN ({_ph}) AND transcription IS NOT NULL AND transcription != ''",
                        _chunk,
                    ) as cur:
                        async for row in cur:
                            if row[0] and row[1]:
                                voice_trans[str(row[0])] = str(row[1])
        except Exception as ctx_err:
            logger.debug(f"Summary context media/voice enrichment failed for #{thread_id}: {ctx_err}")

    optimized_text = optimize_thread_context(
        op_post,
        replies,
        max_posts=60,
        media_descriptions=media_descs or None,
        voice_transcriptions=voice_trans or None,
    )
    if len(optimized_text) < 50:
        return {"summary": "Тред слишком короткий, тут нехуй анализировать."}
    stream = getattr(request.state, "stream", "ru")
    try:
        summary = await request.app.state.neuro_manager.generate_summary(
            optimized_text, stream
        )
    except Exception as e:
        logger.warning(f"Thread summary generation failed for #{thread_id}: {e}")
        raise HTTPException(status_code=503, detail="Summary service temporarily unavailable")

    is_failure_summary = (
        not summary
        or "API Error" in summary
        or summary.startswith("Нейронка сдохла")
        or summary.startswith("Не удалось сгенерировать")
    )
    if not is_failure_summary and backend:
        to_cache = json.dumps({"count": current_count, "text": summary})
        await backend.set(cache_key, to_cache, expire=86400)
    return {"summary": summary or "Не удалось сгенерировать саммари."}


@app.get("/api/voice/{file_id:path}/transcribe")
@limiter.limit("20/minute", key_func=get_user_id_from_session)
async def api_transcribe_voice(file_id: str, request: Request):
    file_id = file_id.lstrip('/')
    if '/' in file_id:
        file_id = file_id.split('/')[0]

    # 1. Проверяем кэш в БД
    transcription = None
    try:
        async with get_db_connection() as conn:
            async with conn.execute(
                "SELECT transcription FROM VoiceTranscriptions WHERE file_id = ? LIMIT 1",
                (file_id,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    transcription = row[0]
    except Exception as e:
        logger.error(f"DB error in VoiceTranscriptions lookup: {e}", exc_info=True)

    if transcription:
        return {"transcription": transcription}

    # 2. Скачиваем аудиофайл
    audio_bytes = None

    # Сначала проверяем зеркала
    mirrors = await get_file_mirrors(file_id)
    catbox = mirrors.get("catbox")
    if catbox:
        if not is_safe_url(catbox):
            logger.warning(f"🛡️ SSRF BLOCKED voice transcription mirror URL: {catbox}")
        else:
            try:
                async with httpx.AsyncClient(verify=True, timeout=30.0) as client:
                    resp = await client.get(catbox)
                    if resp.status_code == 200:
                        audio_bytes = resp.content
            except Exception as e:
                logger.warning(f"Failed to download audio from catbox mirror: {e}")

    # Если не зазеркалено, скачиваем из телеграма
    if not audio_bytes:
        info = await get_cached_file_path(file_id, allow_protected_tokens=True)
        if info:
            path, token = info
            url = f"https://api.telegram.org/file/bot{token}/{path}"
            try:
                async with httpx.AsyncClient(verify=True, timeout=30.0) as client:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        audio_bytes = resp.content
            except Exception as e:
                logger.warning(f"Failed to download audio from telegram path: {e}")

    if not audio_bytes:
        raise HTTPException(status_code=404, detail="Audio file not found or unavailable.")

    # 3. Вызываем Gemini API (все живые мультимодальные модели) с фолбэком на Groq Whisper
    import base64
    import time
    from common.token_pool import google_pool, groq_pool

    active_tokens = google_pool.get_all_active_tokens()
    groq_tokens = groq_pool.get_all_active_tokens() or []
    if not active_tokens and not groq_tokens:
        raise HTTPException(status_code=500, detail="Transcription API config missing.")

    req_timeout = 120.0 if len(audio_bytes) > 500_000 else 60.0
    b64_data = base64.b64encode(audio_bytes).decode('utf-8')
    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "inlineData": {
                            "mimeType": "audio/ogg",
                            "data": b64_data
                        }
                    },
                    {
                        "text": "Пожалуйста, расшифруй эту аудиозапись дословно на русском языке. Запиши только расшифрованный текст, без комментариев и вступлений. Если аудиозапись пустая или там только тишина/шум, напиши '[Тишина]'"
                    }
                ]
            }
        ]
    }

    transcription_text = None
    transcribe_models = (
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3-flash-preview",
        "gemini-4-hydrogen",
        "gemini-helium",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
    )

    if active_tokens:
        proxies_to_try = [None] + ([PROXY_URL] if PROXY_URL else [])
        for t_model in transcribe_models:
            key, _wait_sec = await google_pool.acquire_token_async(
                min_interval=3.0, max_wait=10.0, model=t_model
            )
            if not key:
                continue
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{t_model}:generateContent"
            headers = {"Content-Type": "application/json", "x-goog-api-key": key}
            for proxy in proxies_to_try:
                try:
                    async with httpx.AsyncClient(proxy=proxy, verify=True, timeout=req_timeout) as client:
                        resp = await client.post(url, headers=headers, json=payload)
                        if resp.status_code == 200:
                            data = resp.json()
                            candidates = data.get('candidates') or []
                            if candidates:
                                parts = candidates[0].get('content', {}).get('parts', [])
                                text_parts = [
                                    p.get('text', '')
                                    for p in parts
                                    if isinstance(p, dict) and p.get('thought') is not True and isinstance(p.get('text'), str)
                                ]
                                if text_parts:
                                    transcription_text = "".join(text_parts).strip()
                                    break
                        elif resp.status_code == 429:
                            logger.warning(f"Gemini API rate limit exceeded (429) during transcription ({t_model}). Penalizing token for model.")
                            google_pool.penalize_token(key, 60.0, model=t_model)
                            await asyncio.sleep(2.5)
                            break
                        elif resp.status_code == 404:
                            logger.warning(f"Gemini API model not found (404) during transcription ({t_model}). Skipping model.")
                            google_pool.penalize_token(key, 600.0, model=t_model)
                            break
                        elif resp.status_code in (401, 403):
                            logger.warning(f"Gemini API key rejected ({resp.status_code}). Banning token.")
                            google_pool.ban_token(key)
                            break
                except Exception as e:
                    from common.secret_redaction import redact_secrets
                    logger.warning(f"Gemini API call failed ({t_model}, proxy={redact_secrets(str(proxy))}): {redact_secrets(str(e))}")
                    continue
            if transcription_text:
                break

    if not transcription_text and groq_tokens:
        whisper_hallucinations = (
            "дима торжок",
            "dimatorzhok",
            "dima torzhok",
            "субтитры сделал",
            "редактор субтитров",
            "синецкая",
        )
        proxies_to_try = [None] + ([PROXY_URL] if PROXY_URL else [])
        for g_key in groq_tokens:
            if not g_key:
                continue
            g_headers = {"Authorization": f"Bearer {g_key}"}
            g_files = {"file": ("speech.ogg", audio_bytes, "audio/ogg")}
            g_data = {
                "model": "whisper-large-v3-turbo",
                "response_format": "json",
                "prompt": "Разговорная речь на русском языке, без субтитров и титров.",
            }
            for proxy in proxies_to_try:
                try:
                    async with httpx.AsyncClient(proxy=proxy, verify=True, timeout=req_timeout) as client:
                        g_resp = await client.post(
                            "https://api.groq.com/openai/v1/audio/transcriptions",
                            headers=g_headers,
                            files=g_files,
                            data=g_data,
                        )
                        if g_resp.status_code == 200:
                            cand = (g_resp.json().get("text") or "").strip()
                            if cand and any(h in cand.lower() for h in whisper_hallucinations):
                                cand = ""
                            if cand:
                                transcription_text = cand
                                break
                        elif g_resp.status_code == 429:
                            logger.warning("Groq Whisper rate limit (429) during transcription. Penalizing key.")
                            groq_pool.penalize_token(g_key, 60.0, model="whisper-large-v3-turbo")
                            await asyncio.sleep(2.5)
                            break
                        elif g_resp.status_code in (401, 403):
                            logger.warning(f"Groq key rejected ({g_resp.status_code}) during transcription. Penalizing key.")
                            groq_pool.penalize_token(g_key, 900.0)
                            break
                        elif g_resp.status_code == 404:
                            logger.warning("Groq whisper-large-v3-turbo returned 404 during transcription.")
                            break
                except Exception as ge:
                    from common.secret_redaction import redact_secrets
                    logger.warning(f"Groq Whisper call failed (proxy={redact_secrets(str(proxy))}): {redact_secrets(str(ge))}")
                    continue
            if transcription_text:
                break

    if not transcription_text:
        raise HTTPException(status_code=500, detail="Transcription service unavailable.")

    # 4. Сохраняем в кэш БД
    try:
        async with db_lock, get_db_connection() as conn:
            await conn.execute(
                "INSERT INTO VoiceTranscriptions (file_id, transcription, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(file_id) DO UPDATE SET transcription = excluded.transcription, created_at = excluded.created_at",
                (file_id, transcription_text, time.time()),
            )
    except Exception as e:
        logger.error(f"Failed to save transcription to DB: {e}", exc_info=True)

    return {"transcription": transcription_text}


@app.get("/random/thread")
async def random_thread_redirect():
    res = await get_random_active_thread()
    if res:
        return RedirectResponse(url=f"/{res[0]}/res/{res[1]}.html", status_code=303)
    return RedirectResponse(url="/", status_code=303)


def vibe_to_icon(vibe_text):
    v = (vibe_text or "").lower().strip()
    mapping = {
        "toxic": "🔥 (Токсично)",
        "cozy": "🍵 (Лампово)",
        "horny": "🍑 (Дрочка)",
        "sad": "🚬 (Депрессивно)",
        "nerd": "🤓 (Душно)",
        "schizo": "🤡 (Шиза)",
        "neutral": "😐 (Нейтрально)",
        "funny": "😂",
        "lol": "😂",
        "politics": "⚔️ (Срач)",
        "war": "⚔️ (Срач)",
        "argue": "⚔️ (Срач)",
        "tech": "💾 (Техно)",
        "code": "💾 (IT)",
        "anime": "🌸 (Аниме)",
        "creep": "💀 (Крипота)",
        "dark": "💀 (Мрак)",
        "philosoph": "🧠 (Философия)",
    }
    for key, icon in mapping.items():
        if key in v:
            return icon
    return "❓ (Неясно)"


@app.get("/api/chat/{board_id}")
async def api_get_chat_posts(
    board_id: str,
    request: Request,
    page: int = Query(0, ge=0, le=1000),
    user: dict = Depends(get_current_user_or_guest),
):
    if board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")
    observer_id = user["id"]
    limit = 50
    offset = page * limit
    raw_posts = await get_chat_posts_for_board(
        board_id, offset=offset, stream=request.state.stream, observer_id=observer_id
    )
    posts = _convert_and_enrich_posts(raw_posts)

    is_ru = await is_request_from_ru(request)
    await enrich_extra_data(posts, is_ru=is_ru)
    _strip_public_author_ids(posts)
    return posts


@app.get("/api/threads/{board_id}")
async def api_get_threads(
    board_id: str,
    request: Request,
    page: int = Query(0, ge=0, le=10000),
    sort: str = "bump",
    page_size: int = Query(25, ge=1, le=100),
    user: dict = Depends(get_current_user_or_guest),
):
    board_id = board_id.lower()
    if board_id != "overboard" and board_id not in BOARD_CONFIG:
        raise HTTPException(status_code=404, detail="Board not found")

    current_version = (
        BOARD_VERSIONS.get(board_id, max(BOARD_VERSIONS.values(), default=0))
    )
    stream = getattr(request.state, "stream", "ru")
    view_mode = request.query_params.get("view", "threads")
    selected_boards_list = request.query_params.getlist("boards")
    selected_boards_str = ",".join(sorted(selected_boards_list))

    # Ключ кэша теперь учитывает режим отображения (view_mode)
    cache_key = f"api_threads_v3:{board_id}:{view_mode}:{sort}:{page}:{stream}:{current_version}:{selected_boards_str}"

    backend = _get_cache_backend_safe()
    cached_data = await backend.get(cache_key) if backend else None

    posts_container = []

    if cached_data:
        try:
            posts_container = orjson.loads(cached_data)
        except Exception:
            posts_container = []

    if not posts_container:
        target_board = board_id
        if board_id == "overboard":
            target_board = selected_boards_list if selected_boards_list else None

        if board_id == "overboard" and view_mode in ["posts", "all"]:
            # Режим ленты одиночных постов
            include_chat = view_mode == "all"
            raw_posts = await get_global_feed_posts(
                target_board,
                page=page + 1,
                page_size=page_size,
                stream=stream,
                observer_id=None,  # Для кэша всегда None
                include_chat=include_chat,
                sort_by=sort,
            )
            posts_container = await asyncio.to_thread(
                _convert_and_enrich_posts, raw_posts
            )
        else:
            # Режим списка тредов
            op_posts = await get_op_posts_for_board(
                target_board,
                sort_by=("new" if sort == "new" else "bump"),
                page=page + 1,
                page_size=page_size,
                stream=stream,
                observer_id=None,  # Для кэша всегда None
                ignore_pin=(board_id == "overboard"),
            )
            posts_container = await asyncio.to_thread(
                _convert_and_enrich_posts, op_posts
            )

        await enrich_heavy_data(posts_container)

        if posts_container and backend:
            await backend.set(cache_key, orjson.dumps(posts_container), expire=600)

    # Создаем копию для персонализации (You маркеры и зеркала)
    import copy

    posts_final = copy.deepcopy(posts_container)

    is_ru = await is_request_from_ru(request)
    user_id = user["id"]

    finalize_posts_for_user(posts_final, user_id, is_ru)
    _strip_public_author_ids(posts_final)

    # Проставляем служебные счетчики
    for p in posts_final:
        rc = p.get("reply_count", 0)
        p["posts_count"] = rc + 1
        p["anon_count"] = p.get("anon_count", 1)

    return Response(
        content=orjson.dumps(posts_final),
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=5, stale-while-revalidate=10"},
    )


@app.post("/api/report")
@limiter.limit("5/minute")
async def api_report_post(
    data: ReportPost,
    request: Request,
    bg_tasks: BackgroundTasks,
    user: dict = Depends(get_current_user_or_guest),
):
    lang = getattr(request.state, "lang", "ru")
    ok_msg = (
        "Report sent"
        if lang == "en"
        else ("通報しました" if lang == "jp" else "Жалоба отправлена")
    )

    if SITE_ACCESS_MODE == "PUBLIC_READ" and user.get("is_guest"):
        raise HTTPException(status_code=403, detail="Forbidden")
    if not data.reason:
        raise HTTPException(status_code=400, detail="Empty reason")
    post = await get_post_by_num(data.post_num)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    sender_hash = str(user["id"])

    success = await create_report(
        data.post_num, data.category, data.reason, sender_hash
    )

    if not success:
        return {"message": ok_msg}

    board = post.get("board_id", "unknown")
    base_url = str(request.base_url).rstrip("/")
    post_link = f"{base_url}/{board}/res/{data.post_num}.html"
    notify_text = (
        f"🚨 <b>Жалоба на пост #{data.post_num}</b>\n\n"
        f"📌 <b>Доска:</b> /{board}/\n"
        f"👤 <b>От:</b> <code>{sender_hash}</code>\n"
        f"📂 <b>Категория:</b> {html.escape(data.category)}\n"
        f"📝 <b>Причина:</b> {html.escape(data.reason)}\n\n"
        f"🔗 <a href='{post_link}'>Перейти к посту</a>"
    )
    bg_tasks.add_task(notify_admins, request.app.state.file_uploader_bot, notify_text)
    return {"message": ok_msg}


@app.post("/api/tma_auth")
@limiter.limit("15/minute")
async def auth_tma(data: TMAAuthRequest, request: Request):
    import json
    lang = getattr(request.state, "lang", "ru")

    parsed = verify_telegram_webapp_data(data.initData)
    if not parsed or "user" not in parsed:
        msg = "Invalid TMA initData" if lang == "en" else "Неверные данные TMA"
        raise HTTPException(status_code=403, detail=msg)

    try:
        user_data = json.loads(parsed["user"])
        uid = int(user_data["id"])
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed user data")

    is_admin_hard = uid in ADMIN_IDS
    role_db = await get_user_role(uid)
    request.session["user"] = {
        "id": uid,
        "role": role_db,
        "is_admin": is_admin_hard or role_db == "admin",
    }
    success_msg = "Auth successful" if lang == "en" else "Успешный вход"
    return {"message": success_msg}


@app.get("/api/admin/banned_files")
async def api_get_banned_files(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    return await get_banned_files_list()


class UnbanHashRequest(BaseModel):
    hash_value: str


@app.post("/api/admin/unban_file")
async def api_unban_file(
    data: UnbanHashRequest, user: dict = Depends(get_required_user)
):
    if not user.get("is_admin"):
        raise HTTPException(403, "Forbidden")
    await unban_hash(data.hash_value)
    log_system_event(
        f"♻️ UNBAN: Hash {data.hash_value[:10]}... unbanned by {user['id']}"
    )
    return {"status": "ok"}


class BanSingleFileRequest(BaseModel):
    file_id: str
    reason: str = "Manual Ban"


@app.post("/api/admin/ban_single_file")
async def api_ban_single_file(
    data: BanSingleFileRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "mod"):
        raise HTTPException(403, "Forbidden")

    # Чтение (безопасно без лока в WAL)
    db = await get_pool()
    async with db.execute(
        "SELECT sha256, phash FROM FileRegistry WHERE file_id = ?", (data.file_id,)
    ) as cursor:
        row = await cursor.fetchone()

    if not row:
        return {"status": "error", "message": "File not found in registry"}

    sha, phash = row
    from common.database import ban_hash

    # ban_hash уже использует db_lock и BEGIN IMMEDIATE
    if sha:
        await ban_hash(sha, "sha256", data.reason)
    if phash:
        await ban_hash(phash, "phash", data.reason)

    log_system_event(f"🚫 FILE BAN: {data.file_id} banned by {user['id']}")
    return {"status": "ok", "message": "File banned (SHA + pHash)"}


@app.get("/api/admin/reports")
async def api_admin_get_reports(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    return await get_active_reports()


class ResolveReportRequest(BaseModel):
    report_id: int
    action: str


@app.post("/api/admin/resolve_report")
async def api_admin_resolve_report(
    data: ResolveReportRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "janitor"):
        raise HTTPException(status_code=403, detail="Нужен ранг Janitor")
    if data.action == "dismiss":
        await resolve_report(data.report_id, "dismissed")
        return {"status": "dismissed"}
    await resolve_report(data.report_id, "resolved")
    return {"status": "resolved"}


@app.post("/api/admin/endless_thread")
async def api_admin_endless_thread(
    data: AdminEndlessRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "mod"):
        raise HTTPException(status_code=403, detail="Нужен ранг Moderator")
    from common.database import toggle_thread_endless, trim_thread_posts

    await toggle_thread_endless(data.thread_id, data.endless)
    if data.endless:
        spawn_task(trim_thread_posts(data.thread_id, max_posts=1000))
    status = "endless (cyclic)" if data.endless else "normal"
    log_system_event(f"🔄 ENDLESS: Thread {data.thread_id} is now {status}")
    return {"status": "ok"}


@app.post("/api/admin/delete_post")
@limiter.limit("30/minute")
async def api_admin_delete_post(
    data: AdminAction, request: Request, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "janitor"):
        raise HTTPException(status_code=403, detail="Нужен ранг Janitor")

    post = await get_post_by_num(data.post_num)
    if not post:
        raise HTTPException(404, "Post not found")

    # 1. Удаление из БД (посты и файлы)
    if await delete_post_by_num(data.post_num):
        # 2. Обновление счетчика постов в треде (БЫЛО ВЫРЕЗАНО, ВЕРНУЛ)
        if post.get("thread_id") and str(post["thread_id"]) != str(post["id"]):
            from common.db_pool import get_pool, db_lock

            async with db_lock:
                try:
                    db = await get_pool()
                    await db.execute("BEGIN IMMEDIATE")
                    await db.execute(
                        "UPDATE Threads SET reply_count = MAX(0, reply_count - 1) WHERE thread_id = ?",
                        (str(post["thread_id"]),),
                    )
                    await db.execute("COMMIT")
                except Exception as e:
                    try:
                        await db.execute("ROLLBACK")
                    except Exception:
                        pass
                    logger.error(f"Counter decrement error: {e}", exc_info=True)

        # 3. Инвалидация кэша (чтобы пост исчез сразу после F5)
        bid = post["board_id"]
        tid = str(post.get("thread_id") or post["id"])
        await _invalidate_post_caches(bid, tid, data.post_num)

        log_system_event(f"🗑️ DEL: Post #{data.post_num} deleted by {user.get('id')}")
        # Уведомляем открытые вкладки через WS
        spawn_task(manager.broadcast_system_event("delete", data.post_num, bid))
        return {"message": "Deleted"}

    raise HTTPException(status_code=500, detail="Error deleting post")


@app.post("/api/admin/delete_after")
async def api_admin_delete_after(
    data: AdminDeleteAfterRequest, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "janitor"):
        raise HTTPException(status_code=403, detail="Нужен ранг Janitor")
    from common.database import delete_posts_in_thread_after

    await delete_posts_in_thread_after(data.thread_id, data.post_num)
    log_system_event(
        f"✂️ CUT: Thread {data.thread_id} cut after {data.post_num} by admin"
    )
    return {"status": "ok", "message": "Посты удалены"}


@app.post("/api/admin/ban_user")
@limiter.limit("30/minute")
async def api_admin_ban_user(
    data: HardBanRequest, request: Request, user: dict = Depends(get_required_user)
):
    if not check_perm(user, "mod"):
        raise HTTPException(403, "Forbidden")
    post = await get_post_by_num(data.post_num)
    if not post:
        raise HTTPException(404, "Post not found")
    victim_role = await get_user_role(post["author_id"])
    my_level = ROLE_HIERARCHY.get(user.get("role", "user"), 0)
    victim_level = ROLE_HIERARCHY.get(victim_role, 0)
    if user["id"] not in ADMIN_IDS and victim_level >= my_level:
        raise HTTPException(403, "Нельзя банить равного или старшего по званию!")
    target_board = post["board_id"] if data.scope == "current" else "ALL"
    if await ban_user_on_board(post["author_id"], target_board):
        await delete_post_by_num(data.post_num)
        log_system_event(f"🔨 HARD BAN: User {post['author_id']} on {target_board}")
        return {"message": "Banned & Deleted"}
    raise HTTPException(500, "Failed")


class BanImageRequest(BaseModel):
    post_num: int
    reason: str = "Wipe/Spam"


@app.post("/api/admin/ban_image")
async def api_admin_ban_image(
    data: BanImageRequest, user: dict = Depends(get_required_user)
):
    """
    Банит все файлы из указанного поста по их хешу (SHA256 и pHash).
    Больше эту картинку (и похожие) никто не загрузит.
    """
    if not check_perm(user, "mod"):
        raise HTTPException(403, "Forbidden")
    post = await get_post_by_num(data.post_num)
    if not post:
        raise HTTPException(404, "Post not found")
    content = post.get("content", {})
    files = content.get("files", [])
    if not files:
        return {"status": "error", "message": "No files in post"}
    banned_count = 0
    db = await get_pool()
    try:
        fids = [f.get("original_file_id") for f in files if f.get("original_file_id")]
        if fids:
            import json
            async with db.execute(
                "SELECT sha256, phash FROM FileRegistry WHERE file_id IN (SELECT value FROM json_each(?))",
                (json.dumps(fids),)
            ) as cursor:
                rows = await cursor.fetchall()
                for row in rows:
                    sha, phash = row
                    if sha:
                        from common.database import ban_hash

                        await ban_hash(sha, "sha256", data.reason)
                        banned_count += 1
                    if phash:
                        from common.database import ban_hash

                        await ban_hash(phash, "phash", data.reason)
        await delete_post_by_num(data.post_num)
    except Exception as e:
        logger.error(f"Image Ban Error: {e}", exc_info=True)
        raise HTTPException(500, "DB Error")
    log_system_event(
        f"🚫 IMG BAN: Banned files from post #{data.post_num} by {user['id']}"
    )
    return {"status": "ok", "count": banned_count}


@app.post("/api/bottle/send")
@limiter.limit("1/minute", key_func=get_user_id_from_session)
async def api_send_bottle(
    data: BottleSendRequest,
    request: Request,
    user: dict = Depends(get_current_user_or_guest),
):
    lang = getattr(request.state, "lang", "ru")
    if SITE_ACCESS_MODE == "PUBLIC_READ" and user.get("is_guest"):
        msg = (
            "Token required"
            if lang == "en"
            else ("トークンが必要です" if lang == "jp" else "Нужен токен")
        )
        raise HTTPException(status_code=403, detail=msg)
    sender = int(user["id"])
    post = await get_post_by_num(data.post_num)
    if not post:
        msg = (
            "Post not found"
            if lang == "en"
            else ("投稿が見つかりません" if lang == "jp" else "Пост не найден")
        )
        raise HTTPException(status_code=404, detail=msg)
    recipient = post.get("author_id")
    if not recipient or recipient == sender:
        msg = (
            "Invalid recipient"
            if lang == "en"
            else (
                "無効な受信者です" if lang == "jp" else "Нельзя отправить самому себе"
            )
        )
        raise HTTPException(status_code=400, detail=msg)
    if not data.text.strip() or len(data.text) > 280:
        msg = (
            "Invalid text"
            if lang == "en"
            else ("テキストが無効です" if lang == "jp" else "Некорректный текст")
        )
        raise HTTPException(status_code=400, detail=msg)
    if await create_bottle(sender, recipient, data.text.strip()):
        ok_msg = (
            "Sent"
            if lang == "en"
            else ("送信しました" if lang == "jp" else "Отправлено")
        )
        return {"message": ok_msg}
    msg = "Failed" if lang == "en" else ("失敗しました" if lang == "jp" else "Ошибка")
    raise HTTPException(status_code=500, detail=msg)


@app.get("/api/bottle/count")
async def api_check_bottles(user: dict | None = Depends(get_optional_user)):
    if not user or user.get("is_guest"):
        return {"count": 0}
    count = await get_unread_bottle_count(int(user["id"]))
    return {"count": count}


@app.get("/api/bottle/read")
async def api_read_bottle(request: Request, user: dict | None = Depends(get_optional_user)):
    lang = getattr(request.state, "lang", "ru")
    empty_msg = "Empty" if lang == "en" else ("空です" if lang == "jp" else "Пусто")
    if not user or user.get("is_guest"):
        return {"message": empty_msg}
    res = await read_and_delete_bottle(int(user["id"]))
    return res or {"message": empty_msg}


@app.post("/auth/token")
@limiter.limit("15/minute")
async def auth_by_token(data: TokenAuth, request: Request):
    lang = getattr(request.state, "lang", "ru")
    if not data.token.strip():
        msg = (
            "Empty token"
            if lang == "en"
            else ("トークンが空です" if lang == "jp" else "Пустой токен")
        )
        raise HTTPException(status_code=400, detail=msg)
    u = await get_user_by_token(data.token.strip())
    if not u:
        msg = (
            "Invalid token"
            if lang == "en"
            else ("無効なトークンです" if lang == "jp" else "Неверный токен")
        )
        raise HTTPException(status_code=403, detail=msg)
    uid = int(u["user_id"])
    role_db = await get_user_role(uid)
    request.session["user"] = {
        "id": uid,
        "role": role_db,
        "is_admin": role_db == "admin" or uid in ADMIN_IDS,
    }
    success_msg = (
        "Auth successful"
        if lang == "en"
        else ("認証成功" if lang == "jp" else "Успешный вход")
    )
    return {"message": success_msg}


@app.post("/api/get-my-posts")
async def api_get_my_posts(
    post_nums: List[int] = Body(...), user: dict = Depends(get_current_user_or_guest)
):
    if not post_nums:
        return []
    clean_nums = list(dict.fromkeys(post_nums))[:200]
    return await get_user_posts_from_list(int(user["id"]), clean_nums)


GLOBAL_HTTP_SESSION: Optional[aiohttp.ClientSession] = None
GLOBAL_PROXY_HTTP_SESSION: Optional[aiohttp.ClientSession] = None


def _get_shared_aiohttp_session() -> aiohttp.ClientSession:
    global GLOBAL_PROXY_HTTP_SESSION
    if GLOBAL_PROXY_HTTP_SESSION is None or GLOBAL_PROXY_HTTP_SESSION.closed:
        timeout = aiohttp.ClientTimeout(total=180, sock_connect=10, sock_read=30)
        connector = aiohttp.TCPConnector(
            limit=200, ttl_dns_cache=300, family=socket.AF_INET
        )
        GLOBAL_PROXY_HTTP_SESSION = aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False
        )
    return GLOBAL_PROXY_HTTP_SESSION



_PERMANENT_TG_FILE_ERROR_PATTERNS = (
    "wrong file_id",
    "invalid file_id",
    "file_id_invalid",
    "file is too big",
    "too big",
    "unavailable",
    "file not found",
)


def _is_permanent_tg_file_error(status: int, description: str = "") -> bool:
    if status == 404:
        return True
    if status == 400:
        desc = (description or "").lower()
        return any(p in desc for p in _PERMANENT_TG_FILE_ERROR_PATTERNS)
    return False


async def _fetch_telegram_path_result(
    file_id: str, bot_token: str, bot_id: int | None = None
) -> tuple[str | None, bool]:
    """Fetch Telegram file_path returning (file_path, is_permanent_not_found).

    Transient errors (429 FLOOD_WAIT, 5xx, timeouts, network errors) return
    (None, False) so callers must NOT negative-cache the file as permanently dead.
    """
    saw_transient = False

    if bot_id and global_bot_pool:
        bot = global_bot_pool.get_bot_by_id(bot_id)
        if bot:
            try:
                tg_file = await asyncio.wait_for(bot.get_file(file_id), timeout=4.0)
                if tg_file and tg_file.file_path:
                    return tg_file.file_path, False
                saw_transient = True
            except TelegramBadRequest as e:
                if _is_permanent_tg_file_error(400, str(e)):
                    return None, True
                saw_transient = True
            except Exception:
                saw_transient = True

    global GLOBAL_HTTP_SESSION
    if GLOBAL_HTTP_SESSION is None or GLOBAL_HTTP_SESSION.closed:
        connector = aiohttp.TCPConnector(
            limit=250, ttl_dns_cache=300, family=socket.AF_INET
        )
        GLOBAL_HTTP_SESSION = aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=6.0, sock_connect=2.5)
        )

    async with TELEGRAM_FILE_SEMAPHORE:
        url = f"https://api.telegram.org/bot{bot_token}/getFile?file_id={file_id}"
        try:
            async with GLOBAL_HTTP_SESSION.get(url, timeout=aiohttp.ClientTimeout(total=5.0, sock_connect=2.5)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get("ok"):
                        return data["result"]["file_path"], False
                    saw_transient = True
                elif resp.status == 404:
                    return None, True
                elif resp.status == 400:
                    data = await resp.json()
                    desc = str(data.get("description", ""))
                    if _is_permanent_tg_file_error(400, desc):
                        return None, True
                    saw_transient = True
                else:
                    saw_transient = True
        except Exception:
            saw_transient = True

        if PROXY_URL:
            try:
                proxy_timeout = aiohttp.ClientTimeout(total=5.0, sock_connect=3.0)
                if PROXY_URL.lower().startswith("socks"):
                    from aiohttp_socks import ProxyConnector

                    socks_connector = ProxyConnector.from_url(PROXY_URL)
                    async with aiohttp.ClientSession(
                        connector=socks_connector, timeout=proxy_timeout
                    ) as socks_session:
                        async with socks_session.get(url, timeout=proxy_timeout) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                if data.get("ok"):
                                    return data["result"]["file_path"], False
                                saw_transient = True
                            elif resp.status == 404:
                                return None, True
                            elif resp.status == 400:
                                data = await resp.json()
                                desc = str(data.get("description", ""))
                                if _is_permanent_tg_file_error(400, desc):
                                    return None, True
                                saw_transient = True
                            else:
                                saw_transient = True
                else:
                    async with GLOBAL_HTTP_SESSION.get(
                        url, proxy=PROXY_URL, timeout=proxy_timeout
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            if data.get("ok"):
                                return data["result"]["file_path"], False
                            saw_transient = True
                        elif resp.status == 404:
                            return None, True
                        elif resp.status == 400:
                            data = await resp.json()
                            desc = str(data.get("description", ""))
                            if _is_permanent_tg_file_error(400, desc):
                                return None, True
                            saw_transient = True
                        else:
                            saw_transient = True
            except Exception:
                saw_transient = True

    return None, (not saw_transient)


async def _fetch_telegram_path(file_id: str, bot_token: str, bot_id: int | None = None) -> str | None:
    path, _is_perm = await _fetch_telegram_path_result(file_id, bot_token, bot_id=bot_id)
    return path


def _bot_id_from_token(token: str | None) -> int | None:
    if not token or ":" not in str(token):
        return None
    try:
        return int(str(token).split(":", 1)[0])
    except (TypeError, ValueError):
        return None


def _iter_known_file_bot_tokens(
    allow_protected_tokens: bool = False,
) -> list[tuple[int | None, str]]:
    candidates: list[tuple[int | None, str]] = []
    seen_tokens = set()

    def add_token(token: str | None, bot_id: int | None = None):
        token = str(token or "").strip()
        if not token or ":" not in token or token in seen_tokens:
            return
        seen_tokens.add(token)
        candidates.append((bot_id or _bot_id_from_token(token), token))

    if global_bot_pool:
        for bot in getattr(global_bot_pool, "all_bots", []) or []:
            add_token(getattr(bot, "token", None), getattr(bot, "id", None))

    add_token(FILE_UPLOADER_BOT_TOKEN)

    if allow_protected_tokens:
        for board in (BOARD_CONFIG or {}).values():
            if isinstance(board, dict):
                add_token(board.get("token"))

    return candidates


def _resolve_known_file_bot_token(
    bot_id: int | None, allow_protected_tokens: bool = False
) -> str | None:
    if not bot_id:
        return None
    if global_bot_pool:
        bot = global_bot_pool.get_bot_by_id(bot_id)
        if bot:
            return getattr(bot, "token", None)
    for candidate_id, token in _iter_known_file_bot_tokens(
        allow_protected_tokens=allow_protected_tokens
    ):
        if candidate_id == bot_id:
            return token
    return None


async def get_cached_file_path(
    file_id: str, allow_protected_tokens: bool = False
) -> tuple[str, str] | None:
    if not file_id or _is_random_dead_file(file_id):
        return None
    backend = _get_cache_backend_safe()
    dead_key = (
        f"dead_file:{'protected' if allow_protected_tokens else 'public'}:{file_id}"
    )
    if backend:
        cached_path = await backend.get(f"fpath:{file_id}")
        if cached_path:
            p, bot_id_text = cached_path.split("|", 1)
            try:
                cached_bot_id = int(bot_id_text)
            except ValueError:
                cached_bot_id = None
            token = _resolve_known_file_bot_token(
                cached_bot_id, allow_protected_tokens=allow_protected_tokens
            )
            if token:
                return p, token

        if await backend.get(dead_key):
            return None

    # ПРАВКА: Пытаемся получить владельца несколько раз, если база занята
    owner_id = await get_file_owner_id(file_id)
    tried_tokens = set()
    tried_count = 0
    perm_not_found_count = 0
    saw_transient_error = False

    # ПРАВКА: Функция-хелпер для сохранения успеха
    async def save_success(path, token, bot_id=None):
        if bot_id:
            if backend:
                await backend.set(f"fpath:{file_id}", f"{path}|{bot_id}", expire=3600)
            await register_file_owner(file_id, bot_id)
        return path, token

    # Пробуем владельца
    if owner_id:
        owner_token = _resolve_known_file_bot_token(
            owner_id, allow_protected_tokens=allow_protected_tokens
        )
        if owner_token:
            path, is_perm = await _fetch_telegram_path_result(file_id, owner_token, bot_id=owner_id)
            if path:
                return await save_success(path, owner_token, owner_id)
            tried_count += 1
            if is_perm:
                perm_not_found_count += 1
            else:
                saw_transient_error = True
            tried_tokens.add(owner_token)

    # Пробуем основного бота
    if global_bot_pool:
        main_bot = global_bot_pool.get_main_bot()
        if main_bot and main_bot.token not in tried_tokens:
            path, is_perm = await _fetch_telegram_path_result(file_id, main_bot.token, bot_id=main_bot.id)
            if path:
                return await save_success(path, main_bot.token, main_bot.id)
            tried_count += 1
            if is_perm:
                perm_not_found_count += 1
            else:
                saw_transient_error = True
            tried_tokens.add(main_bot.token)

    # Historical bot media often lacks FileOwners rows. Probe the whole pool in
    # small batches, then cache the discovered owner for future requests.
    if global_bot_pool:

        async def try_bot_batch(bot_tokens, batch_size: int = 4):
            nonlocal tried_count, perm_not_found_count, saw_transient_error
            candidates = []
            for bot_id, token in bot_tokens:
                if not token or token in tried_tokens:
                    continue
                tried_tokens.add(token)
                candidates.append((bot_id, token))

            async def fetch_with_bot(bot_id, token):
                try:
                    path, is_perm = await _fetch_telegram_path_result(file_id, token, bot_id=bot_id)
                    return path, token, bot_id, is_perm
                except Exception as exc:
                    logger.debug("fetch_with_bot failed for %s (bot %s): %s", file_id[:16], bot_id, exc)
                    return None, token, bot_id, False

            for start in range(0, len(candidates), batch_size):
                tasks = [
                    spawn_task(fetch_with_bot(bot_id, token))
                    for bot_id, token in candidates[start : start + batch_size]
                ]
                while tasks:
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        try:
                            path, token, bot_id, is_perm = task.result()
                            if path:
                                for p in pending:
                                    if not p.done():
                                        p.cancel()
                                if pending:
                                    await asyncio.gather(*pending, return_exceptions=True)
                                return await save_success(path, token, bot_id)
                            tried_count += 1
                            if is_perm:
                                perm_not_found_count += 1
                            else:
                                saw_transient_error = True
                        except Exception as exc:
                            tried_count += 1
                            saw_transient_error = True
                            logger.debug("Bot batch task failed for %s: %s", file_id[:16], exc)
                    tasks = list(pending)
            return None

        for stream_code in ("ru", "en", "jp"):
            try:
                global_bot_pool.init_stream(stream_code)
            except Exception as exc:
                logger.debug("init_stream(%s) failed: %s", stream_code, exc)
        all_bot_tokens = _iter_known_file_bot_tokens(
            allow_protected_tokens=allow_protected_tokens
        )
        random.shuffle(all_bot_tokens)
        result = await try_bot_batch(all_bot_tokens, batch_size=5)

        if result:
            return result
        if (
            all_bot_tokens
            and tried_count > 0
            and not saw_transient_error
            and perm_not_found_count == tried_count
        ):
            _mark_random_dead_file(file_id)
            if backend:
                try:
                    await backend.set(dead_key, "1", expire=RANDOM_DEAD_FILE_TTL_SEC)
                    await backend.set(f"dead_file:public:{file_id}", "1", expire=RANDOM_DEAD_FILE_TTL_SEC)
                    await backend.set(f"dead_file:protected:{file_id}", "1", expire=RANDOM_DEAD_FILE_TTL_SEC)
                except Exception:
                    pass

    # No mirror or bot path is available right now. Positive hits are cached by
    # owner; full-pool misses are briefly negative-cached above to avoid hammering.
    return None


async def _is_random_file_available(file_id: str | None) -> bool:
    if not file_id or _is_random_dead_file(file_id):
        return False

    try:
        from common.database import is_file_permanently_failed
        if await is_file_permanently_failed(file_id):
            _mark_random_dead_file(file_id)
            return False
    except Exception:
        pass

    try:
        mirrors = await get_file_mirrors(file_id)
        if not isinstance(mirrors, dict):
            mirrors = {}
    except Exception:
        mirrors = {}

    external_candidates = [
        mirrors.get("r2") or mirrors.get("r2_url"),
        mirrors.get("freeimage"),
        mirrors.get("imgbb"),
        mirrors.get("pixhost"),
        mirrors.get("catbox"),
        mirrors.get("0x0") or mirrors.get("zeroxzero"),
        mirrors.get("huggingface") if is_hf_link_allowed(mirrors.get("huggingface"), VALID_HF_REPOS) else None,
    ]
    for candidate_url in external_candidates:
        if candidate_url and isinstance(candidate_url, str) and is_safe_url(candidate_url):
            if await check_url_alive(candidate_url):
                return True

    if await get_cached_file_path(file_id):
        return True

    shadow_file_id = mirrors.get("tg_shadow")
    if shadow_file_id:
        if await get_cached_file_path(shadow_file_id):
            return True
        if await get_cached_file_path(shadow_file_id, allow_protected_tokens=True):
            return True

    if await get_cached_file_path(file_id, allow_protected_tokens=True):
        return True

    _mark_random_dead_file(file_id)
    if shadow_file_id:
        _mark_random_dead_file(shadow_file_id)
    return False


async def _is_random_file_available_with_deadline(
    file_id: str | None, deadline: float
) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    timeout = min(RANDOM_AVAILABILITY_TIMEOUT_SEC, max(0.25, remaining))
    try:
        return await asyncio.wait_for(
            _is_random_file_available(file_id), timeout=timeout
        )
    except asyncio.TimeoutError:
        logger.debug(f"Random media availability timeout for {str(file_id)[:10]}")
        return False
    except Exception as e:
        logger.warning(f"Random media availability check failed: {type(e).__name__}")
        return False


_MIRROR_ENQUEUE_COOLDOWN: dict[str, float] = {}
_MIRROR_ENQUEUE_COOLDOWN_SEC = 3600.0
_MIRROR_ENQUEUE_MAX_KEYS = 10000


async def _proxy_protected_telegram_file(
    file_id: str,
    file_path: str,
    token: str,
    filename: str | None = None,
    request: Request | None = None,
    mime_hint: str | None = None,
):
    try:
        now_ts = time.time()
        if (
            is_catbox_available()
            and _MIRROR_ENQUEUE_COOLDOWN.get(file_id, 0.0) <= now_ts
        ):
            existing_mirrors = await get_file_mirrors(file_id)
            has_external_mirror = any(
                not str(m_key).startswith("tg_") and bool(m_url)
                for m_key, m_url in (existing_mirrors or {}).items()
            )
            if not has_external_mirror:
                already_queued = False
                try:
                    db = await get_pool()
                    async with db.execute(
                        "SELECT 1 FROM MirrorQueue WHERE file_id = ? AND mirror_type = 'catbox' LIMIT 1",
                        (file_id,),
                    ) as cur:
                        already_queued = (await cur.fetchone()) is not None
                except Exception:
                    already_queued = False
                if not already_queued:
                    await add_to_mirror_queue(file_id, "catbox")
            if len(_MIRROR_ENQUEUE_COOLDOWN) >= _MIRROR_ENQUEUE_MAX_KEYS:
                cutoff = now_ts
                expired = [k for k, exp in _MIRROR_ENQUEUE_COOLDOWN.items() if exp <= cutoff]
                for k in expired:
                    _MIRROR_ENQUEUE_COOLDOWN.pop(k, None)
                if len(_MIRROR_ENQUEUE_COOLDOWN) >= _MIRROR_ENQUEUE_MAX_KEYS:
                    _MIRROR_ENQUEUE_COOLDOWN.clear()
            _MIRROR_ENQUEUE_COOLDOWN[file_id] = now_ts + _MIRROR_ENQUEUE_COOLDOWN_SEC
    except Exception as mq_err:
        logger.debug(f"Mirror queue skip/check failed for {file_id[:10]}: {mq_err}")

    session = _get_shared_aiohttp_session()
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    resp = None
    stream_timeout = aiohttp.ClientTimeout(
        connect=10.0,
        sock_connect=10.0,
        sock_read=None,
        total=None,
    )
    request_headers = {}
    if request:
        range_header = request.headers.get("range")
        if range_header:
            request_headers["Range"] = range_header

    async def _fetch_tg_upstream(hdrs: dict[str, str]):
        try:
            r = await session.get(url, headers=hdrs, timeout=stream_timeout, allow_redirects=False)
            if r.status not in (200, 206, 400, 416) and PROXY_URL:
                r.release()
                r = await session.get(url, headers=hdrs, proxy=PROXY_URL, timeout=stream_timeout, allow_redirects=False)
            return r
        except Exception:
            if PROXY_URL:
                try:
                    return await session.get(url, headers=hdrs, proxy=PROXY_URL, timeout=stream_timeout, allow_redirects=False)
                except Exception:
                    raise HTTPException(status_code=404, detail="File unavailable.")
            raise HTTPException(status_code=404, detail="File unavailable.")

    resp = await _fetch_tg_upstream(request_headers)
    if resp.status in (400, 416) and "Range" in request_headers:
        resp.release()
        request_headers_no_range = {k: v for k, v in request_headers.items() if k != "Range"}
        resp = await _fetch_tg_upstream(request_headers_no_range)

    if resp.status not in (200, 206):
        status = resp.status
        resp.release()
        if status == 416:
            raise HTTPException(status_code=416, detail="Range not satisfiable.")
        if status == 429:
            raise HTTPException(status_code=503, detail="File upstream temporarily unavailable.")
        if 500 <= status < 600:
            raise HTTPException(status_code=502, detail="File upstream temporarily unavailable.")
        raise HTTPException(status_code=404, detail="File unavailable.")

    closed = False
    first_chunk = b""
    stream_it = None

    async def close_upstream():
        nonlocal closed
        if closed:
            return
        closed = True
        resp.release()

    try:
        header_ct = resp.headers.get("Content-Type")
        effective_filename = filename
        effective_mime_hint = mime_hint
        resolved_media = _infer_media_type(
            file_id=file_id,
            file_path=file_path,
            filename=effective_filename,
            header_type=header_ct,
            default_type="",
            mime_hint=effective_mime_hint,
        )
        if not resolved_media and file_id.startswith("BQAC") and (
            not effective_filename or "." not in os.path.basename(effective_filename)
        ):
            _, db_fname, db_mime, _ = await _lookup_telegram_file_db_meta(file_id)
            if db_fname and not effective_filename:
                effective_filename = db_fname
            if db_mime and not effective_mime_hint:
                effective_mime_hint = db_mime
            resolved_media = _infer_media_type(
                file_id=file_id,
                file_path=file_path,
                filename=effective_filename,
                header_type=header_ct,
                default_type="",
                mime_hint=effective_mime_hint,
            )

        content_range_low = str(resp.headers.get("Content-Range") or "").lower()
        can_sniff_head = (
            not resolved_media
            and (request is None or request.method != "HEAD")
            and (resp.status == 200 or content_range_low.startswith("bytes 0-"))
        )
        if can_sniff_head:
            try:
                raw_iter = resp.content.iter_chunked(64 * 1024)
                stream_it = raw_iter.__aiter__()
                while True:
                    try:
                        chunk = await stream_it.__anext__()
                    except StopAsyncIteration:
                        break
                    if chunk:
                        first_chunk = chunk
                        break
            except Exception as sniff_err:
                logger.debug("Magic sniff skipped for %s: %s", file_id[:16], sniff_err)
                stream_it = None
                first_chunk = b""

        fallback_default = "application/octet-stream" if file_id.startswith("BQAC") else "image/jpeg"
        media_type = _infer_media_type(
            file_id=file_id,
            file_path=file_path,
            filename=effective_filename,
            header_type=header_ct,
            default_type=fallback_default,
            magic_bytes=first_chunk,
            mime_hint=effective_mime_hint,
        )
        headers = _build_proxy_media_headers_and_disposition(
            resp=resp,
            fallback_path=file_path,
            filename=effective_filename,
            media_type=media_type,
            cache_control="public, max-age=2592000, immutable",
        )
    except Exception:
        await close_upstream()
        raise

    if request and request.method == "HEAD":
        await close_upstream()
        return Response(
            status_code=resp.status,
            media_type=media_type,
            headers=headers,
        )

    async def body_iter():
        try:
            if first_chunk:
                yield first_chunk
            if stream_it is not None:
                while True:
                    try:
                        chunk = await stream_it.__anext__()
                    except StopAsyncIteration:
                        break
                    if chunk:
                        yield chunk
            else:
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    if chunk:
                        yield chunk
        except asyncio.CancelledError:
            logger.debug(f"ℹ️ [STREAM_PROXY] Client aborted stream ({file_id})")
            raise
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError) as e:
            logger.debug(f"ℹ️ [STREAM_PROXY] Client disconnected mid-stream ({file_id}): {type(e).__name__}: {e}")
        except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, OSError) as e:
            logger.warning(f"⚠️ [STREAM_PROXY] Upstream file stream interrupted ({file_id}): {type(e).__name__}: {e}")
        except Exception as e:
            if "LocalProtocolError" in type(e).__name__ or "BrokenResource" in type(e).__name__:
                logger.debug(f"ℹ️ [STREAM_PROXY] Client protocol aborted ({file_id}): {type(e).__name__}: {e}")
            else:
                logger.error(f"Proxy telegram file stream error ({file_id}): {e}", exc_info=True)
        finally:
            await close_upstream()

    return StreamingResponse(
        body_iter(),
        status_code=resp.status,
        media_type=media_type,
        headers=headers,
        background=BackgroundTask(close_upstream),
    )


_CATBOX_PROXY_HOSTS = frozenset({"files.catbox.moe", "i.catbox.moe", "catbox.moe"})
_CATBOX_CB_FAIL_THRESHOLD = int(os.getenv("SITE_CATBOX_CB_FAIL_THRESHOLD", "3"))
_CATBOX_CB_OPEN_SEC = float(os.getenv("SITE_CATBOX_CB_OPEN_SEC", "90.0"))
_CATBOX_CB_MAX_OPEN_SEC = float(os.getenv("SITE_CATBOX_CB_MAX_OPEN_SEC", "1800.0"))
_CATBOX_CB_STATE: dict[str, float | int] = {"failures": 0, "open_until": 0.0}


def _is_catbox_proxy_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    return host in _CATBOX_PROXY_HOSTS or host.endswith(".catbox.moe")


def _is_catbox_circuit_open() -> bool:
    return time.monotonic() < float(_CATBOX_CB_STATE["open_until"])


def _record_catbox_proxy_success() -> None:
    _CATBOX_CB_STATE["failures"] = 0
    _CATBOX_CB_STATE["open_until"] = 0.0


def _record_catbox_proxy_failure() -> None:
    was_open = _is_catbox_circuit_open()
    failures = int(_CATBOX_CB_STATE["failures"]) + 1
    _CATBOX_CB_STATE["failures"] = failures
    if failures >= _CATBOX_CB_FAIL_THRESHOLD:
        exponent = min(max(0, failures - _CATBOX_CB_FAIL_THRESHOLD), 5)
        open_sec = min(_CATBOX_CB_OPEN_SEC * (2 ** exponent), _CATBOX_CB_MAX_OPEN_SEC)
        _CATBOX_CB_STATE["open_until"] = time.monotonic() + open_sec
        if not was_open:
            logger.warning(
                "Catbox proxy circuit-breaker OPEN after %d consecutive failures; fast-failing for %.0fs.",
                failures,
                open_sec,
            )


async def _proxy_external_url(
    url: str,
    filename: str | None = None,
    request: Request | None = None,
):
    if not is_safe_url(url):
        logger.warning(f"🛡️ SSRF BLOCKED external proxy request: {url}")
        raise HTTPException(status_code=404, detail="File unavailable")
    is_catbox = _is_catbox_proxy_url(url)
    if is_catbox and _is_catbox_circuit_open():
        raise HTTPException(status_code=503, detail="Catbox upstream temporarily unavailable.")
    session = _get_shared_aiohttp_session()
    request_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    }
    if request:
        range_header = request.headers.get("range")
        if range_header:
            request_headers["Range"] = range_header
    stream_timeout = aiohttp.ClientTimeout(
        connect=6.0,
        sock_connect=6.0,
        sock_read=15.0,
        total=25.0,
    )
    current_url = url
    resp = None
    retried_no_range = False
    hops = 0
    while True:
        try:
            resp = await session.get(
                current_url,
                headers=request_headers,
                timeout=stream_timeout,
                allow_redirects=False,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError) as e:
            if is_catbox:
                _record_catbox_proxy_failure()
            logger.warning(f"Proxy external file upstream unavailable ({current_url[:80]}): {e}")
            raise HTTPException(status_code=404, detail="File unavailable.")
        except Exception as e:
            logger.error(f"Proxy external file unexpected error ({current_url[:80]}): {e}", exc_info=True)
            raise HTTPException(status_code=404, detail="File unavailable.")

        if resp.status in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location") or resp.headers.get("location")
            resp.release()
            hops += 1
            if not location or hops > 5:
                raise HTTPException(status_code=502, detail="Too many redirects or missing Location.")
            next_url = urljoin(current_url, str(location).strip())
            if not is_safe_url(next_url):
                logger.warning(f"🛡️ SSRF BLOCKED external proxy redirect: {next_url[:120]}")
                raise HTTPException(status_code=404, detail="File unavailable.")
            current_url = next_url
            continue

        if resp.status in (400, 416) and "Range" in request_headers and not retried_no_range:
            resp.release()
            retried_no_range = True
            request_headers = {k: v for k, v in request_headers.items() if k != "Range"}
            continue

        break

    if resp.status not in (200, 206):
        status = resp.status
        if is_catbox and status in (502, 503, 504):
            _record_catbox_proxy_failure()
        resp.release()
        if status == 416:
            raise HTTPException(status_code=416, detail="Range not satisfiable.")
        if status == 429:
            raise HTTPException(status_code=503, detail="File upstream temporarily unavailable.")
        if 500 <= status < 600:
            raise HTTPException(status_code=502, detail="File upstream temporarily unavailable.")
        raise HTTPException(status_code=404, detail="File unavailable.")
    if is_catbox:
        _record_catbox_proxy_success()

    closed = False

    async def close_upstream():
        nonlocal closed
        if closed:
            return
        closed = True
        resp.release()

    try:
        media_type = _infer_media_type(
            file_id=None,
            file_path=current_url,
            filename=filename,
            header_type=resp.headers.get("Content-Type"),
            default_type="application/octet-stream",
        )
        headers = _build_proxy_media_headers_and_disposition(
            resp=resp,
            fallback_path=current_url,
            filename=filename,
            media_type=media_type,
            cache_control="public, max-age=86400",
        )
    except Exception:
        await close_upstream()
        raise

    if request and request.method == "HEAD":
        await close_upstream()
        return Response(
            status_code=resp.status,
            media_type=media_type,
            headers=headers,
        )

    async def body_iter():
        try:
            async for chunk in resp.content.iter_chunked(64 * 1024):
                if chunk:
                    yield chunk
        except asyncio.CancelledError:
            logger.debug(f"Proxy external file stream cancelled ({url[:80]})")
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, ConnectionResetError, OSError) as e:
            logger.warning(f"Proxy external file stream interrupted ({url[:80]}): {e}")
        except Exception as e:
            # Handle client aborts / h11 LocalProtocolError without dumping huge tracebacks
            if "LocalProtocolError" in type(e).__name__ or "BrokenResource" in type(e).__name__:
                logger.warning(f"Proxy client stream disconnected ({url[:80]}): {e}")
            else:
                logger.error(f"Proxy external file stream error ({url[:80]}): {e}", exc_info=True)
        finally:
            await close_upstream()

    return StreamingResponse(
        body_iter(),
        status_code=resp.status,
        media_type=media_type,
        headers=headers,
        background=BackgroundTask(close_upstream),
    )


@app.get("/games/abu")
async def game_abu_page(
    request: Request, user: dict | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request=request,
        name="game_abu.jinja2",
        context={"request": request, "user": user, "site_mode": SITE_ACCESS_MODE},
    )


URL_STATUS_CACHE = {}


async def check_url_alive(url: str) -> bool:
    if not url or not isinstance(url, str) or not is_safe_url(url):
        return False
    if len(URL_STATUS_CACHE) > 5000:
        URL_STATUS_CACHE.clear()
    now = time.time()
    if url in URL_STATUS_CACHE:
        is_alive, ts = URL_STATUS_CACHE[url]
        if now - ts < 600:
            return is_alive
    try:
        current_url = url
        is_alive = False
        async with httpx.AsyncClient(timeout=1.5, verify=True, follow_redirects=False) as client:
            for _ in range(5):
                if not is_safe_url(current_url):
                    is_alive = False
                    break
                resp = await client.head(current_url)
                if resp.status_code in (405, 501):
                    resp = await client.get(current_url, headers={"Range": "bytes=0-0"})
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location") or resp.headers.get("location")
                    if not location:
                        is_alive = False
                        break
                    next_url = urljoin(current_url, location.strip())
                    if not is_safe_url(next_url):
                        is_alive = False
                        break
                    current_url = next_url
                    continue
                ct = _normalize_media_type(resp.headers.get("Content-Type"))
                is_alive = resp.status_code in (200, 206) and not ct.startswith("text/html")
                break
        URL_STATUS_CACHE[url] = (is_alive, now)
        return is_alive
    except Exception:
        URL_STATUS_CACHE[url] = (False, now)
        return False


ALLOWED_PROXY_DOMAINS: frozenset[str] = frozenset({
    "files.catbox.moe",
    "i.catbox.moe",
    "catbox.moe",
    "i.ibb.co",
    "pixhost.to",
    "img.pixhost.to",
    "huggingface.co",
    "telegra.ph",
    "cdn.donmai.us",
    "files.yande.re",
    "nekos.best",
    "cdn.aibooru.download",
    "cdn.waifu.im",
    "i.waifu.pics",
    "konachan.com",
    "safebooru.org",
})
_ALLOWED_PROXY_DOMAIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^img\d*\.gelbooru\.com$"),
)

_VIDEO_THUMB_FAIL_CACHE: dict[str, float] = {}
_VIDEO_THUMB_FAIL_TRANSIENT_TTL_SEC = 600.0
_VIDEO_THUMB_FAIL_PERMANENT_TTL_SEC = 3600.0
_VIDEO_THUMB_FAIL_CACHE_MAX = 2000
_VIDEO_THUMB_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_VIDEO_THUMB_MIN_BYTES = 64
_SSRF_REDIRECT_LOG_TS: dict[str, float] = {}
_SSRF_REDIRECT_LOG_COOLDOWN_SEC = 3600.0


def _is_allowed_proxy_domain(domain: str) -> bool:
    if not domain:
        return False
    host = domain.lower().rstrip(".")
    if any(host == d or host.endswith("." + d) for d in ALLOWED_PROXY_DOMAINS):
        return True
    return any(pat.fullmatch(host) for pat in _ALLOWED_PROXY_DOMAIN_PATTERNS)


def _is_video_thumb_extract_cached_fail(file_id: str) -> bool:
    exp = _VIDEO_THUMB_FAIL_CACHE.get(file_id)
    if exp is None:
        return False
    if exp <= time.monotonic():
        _VIDEO_THUMB_FAIL_CACHE.pop(file_id, None)
        return False
    return True


def _record_video_thumb_extract_fail(file_id: str, permanent: bool = False) -> None:
    now = time.monotonic()
    if len(_VIDEO_THUMB_FAIL_CACHE) >= _VIDEO_THUMB_FAIL_CACHE_MAX:
        expired = [k for k, exp in _VIDEO_THUMB_FAIL_CACHE.items() if exp <= now]
        for k in expired:
            _VIDEO_THUMB_FAIL_CACHE.pop(k, None)
        if len(_VIDEO_THUMB_FAIL_CACHE) >= _VIDEO_THUMB_FAIL_CACHE_MAX:
            _VIDEO_THUMB_FAIL_CACHE.clear()
    ttl = _VIDEO_THUMB_FAIL_PERMANENT_TTL_SEC if permanent else _VIDEO_THUMB_FAIL_TRANSIENT_TTL_SEC
    _VIDEO_THUMB_FAIL_CACHE[file_id] = now + ttl


async def _read_capped_response_bytes(resp, max_bytes: int) -> bytes:
    content = getattr(resp, "content", None)
    iter_chunked = getattr(content, "iter_chunked", None)
    if iter_chunked is None:
        data = await resp.read()
        return bytes(data[:max_bytes]) if isinstance(data, (bytes, bytearray)) else b""
    buf = bytearray()
    async for chunk in iter_chunked(64 * 1024):
        if not chunk:
            continue
        remaining = max_bytes - len(buf)
        if remaining <= 0:
            break
        buf.extend(chunk[:remaining])
        if len(buf) >= max_bytes:
            break
    return bytes(buf)


@app.api_route("/files/{file_id:path}", methods=["GET", "HEAD"])
@app.api_route("/file/{file_id:path}", methods=["GET", "HEAD"])
@app.api_route("/thumb/{file_id:path}", methods=["GET", "HEAD"])
@app.api_route("/i/{file_id:path}", methods=["GET", "HEAD"])
@app.api_route("/preview/{file_id:path}", methods=["GET", "HEAD"])
@app.api_route("/{board_id}/src/{file_id:path}", methods=["GET", "HEAD"])
@app.api_route("/{board_id}/thumb/{file_id:path}", methods=["GET", "HEAD"])
async def get_telegram_file(
    file_id: str,
    request: Request,
    filename: str | None = None,
    skip: str | None = None,
    board_id: str | None = None,
):
    return await _serve_telegram_file(
        file_id,
        request,
        filename=filename,
        skip=skip,
        board_id=board_id,
        visited_fids=None,
    )


async def _serve_telegram_file(
    file_id: str,
    request: Request,
    filename: str | None = None,
    skip: str | None = None,
    board_id: str | None = None,
    visited_fids: set[str] | None = None,
):
    # Очистка file_id от лишних слешей и сегментов пути
    file_id = file_id.lstrip("/")
    if not file_id:
        raise HTTPException(status_code=404, detail="File unavailable.")
    # Do NOT short-circuit on _is_random_dead_file(file_id) before checking FileMirrors!
    is_dead_tg_cached = _is_random_dead_file(file_id)

    if visited_fids is None:
        visited_fids = set()
    if file_id in visited_fids:
        raise HTTPException(status_code=404, detail="File recursion detected.")
    visited_fids.add(file_id)

    # Если file_id уже является полной ссылкой (или URL в пути), перенаправляем только на разрешенные домены
    if file_id.startswith(("http:/", "https:/", "http://", "https://")):
        full_url = file_id
        if full_url.startswith("http:/") and not full_url.startswith("http://"):
            full_url = "http://" + full_url[6:].lstrip("/")
        elif full_url.startswith("https:/") and not full_url.startswith("https://"):
            full_url = "https://" + full_url[7:].lstrip("/")
        if "\r" in full_url or "\n" in full_url:
            raise HTTPException(status_code=403, detail="Redirect to untrusted external domain prohibited")
        parsed = urlparse(full_url)
        domain = (parsed.hostname or "").lower()
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or not _is_allowed_proxy_domain(domain)
        ):
            raise HTTPException(status_code=403, detail="Redirect to untrusted external domain prohibited")
        if not await asyncio.to_thread(is_safe_url, full_url):
            _ssrf_warn_key = domain or full_url[:80]
            _ssrf_now = time.monotonic()
            _last_ssrf_ts = _SSRF_REDIRECT_LOG_TS.get(_ssrf_warn_key, 0.0)
            if _ssrf_now - _last_ssrf_ts >= _SSRF_REDIRECT_LOG_COOLDOWN_SEC:
                if len(_SSRF_REDIRECT_LOG_TS) > 512:
                    _SSRF_REDIRECT_LOG_TS.clear()
                _SSRF_REDIRECT_LOG_TS[_ssrf_warn_key] = _ssrf_now
                logger.warning("SSRF blocked /files redirect to %s (host=%s; throttled %.0fs)", full_url[:120], _ssrf_warn_key, _SSRF_REDIRECT_LOG_COOLDOWN_SEC)
            else:
                logger.debug("SSRF blocked /files redirect to %s", full_url[:120])
            raise HTTPException(status_code=403, detail="Redirect to untrusted external domain prohibited")
        return RedirectResponse(
            url=full_url,
            status_code=301,
            headers={"Access-Control-Allow-Origin": "*"}
        )

    if "/" in file_id:
        file_id, path_filename = file_id.split("/", 1)
        filename = filename or path_filename.rsplit("/", 1)[-1]

    try:
        from common.database import is_file_permanently_failed
        if await is_file_permanently_failed(file_id):
            raise HTTPException(status_code=404, detail="File permanently unavailable.")
    except HTTPException:
        raise
    except Exception:
        pass

    # Parse skip parameter early for fast bypass
    skipped_types = [s.strip().lower() for s in skip.split(",") if s.strip()] if skip else []

    # Динамическое определение страны
    is_ru = await is_request_from_ru(request)

    # Video thumbnail resolution & dynamic ffmpeg extraction for /thumb/ & /preview/ routes
    req_path_lower = request.url.path.lower()
    is_thumb_endpoint = any(seg in req_path_lower for seg in ["/thumb/", "/preview/"])
    fname_clean_low = (filename or "").split("?", 1)[0].lower()
    req_clean_low = req_path_lower.split("?", 1)[0]
    has_static_img_ext = fname_clean_low.endswith(_STATIC_IMAGE_EXTS) or any(
        req_clean_low.endswith(ext) for ext in _STATIC_IMAGE_EXTS
    )
    has_explicit_vid_ext = fname_clean_low.endswith(_VIDEO_MEDIA_EXTS) or req_clean_low.endswith(
        _VIDEO_MEDIA_EXTS
    )
    is_bqac = file_id.startswith("BQAC")
    is_video_prefix = file_id.startswith(("BAAC", "CQAC", "CgAC"))
    is_video_id = is_video_prefix or is_bqac or has_explicit_vid_ext
    is_static_image_doc = bool(is_bqac and has_static_img_ext and not has_explicit_vid_ext)
    db_mime_hint: str | None = None
    prefetched_cached_path: tuple[str, str] | None = None
    prefetched_tg_checked = False

    if is_thumb_endpoint and is_video_id:
        # 1. Check DB for registered thumbnail_id and BQAC image/collage metadata
        thumb_fid, db_filename, db_mime, db_is_static = await _lookup_telegram_file_db_meta(file_id)
        if db_filename and not filename:
            filename = db_filename
        if db_mime:
            db_mime_hint = db_mime
        if is_bqac and db_is_static and not has_explicit_vid_ext:
            is_static_image_doc = True

        if thumb_fid and thumb_fid != file_id and thumb_fid not in visited_fids and not _is_random_dead_file(thumb_fid):
            logger.info(f"Resolved video {file_id[:10]} -> thumbnail {thumb_fid[:10]}")
            return await _serve_telegram_file(thumb_fid, request, filename, skip, visited_fids=visited_fids)

        if not is_static_image_doc:
            # 2. Check disk cache for dynamic thumbnail
            safe_thumb_id = re.sub(r'[^a-zA-Z0-9_-]', '', file_id)
            thumb_disk_path = os.path.join("data", "thumbnails", f"{safe_thumb_id}.jpg") if safe_thumb_id else ""
            if thumb_disk_path and os.path.exists(thumb_disk_path) and os.path.getsize(thumb_disk_path) > 100:
                return FileResponse(
                    thumb_disk_path,
                    media_type="image/jpeg",
                    headers={
                        "Cache-Control": "public, max-age=86400",
                        "Access-Control-Allow-Origin": "*",
                    },
                )

            # 3. Dynamic 1-frame ffmpeg extraction from video stream
            if request.method != "HEAD" and not _is_video_thumb_extract_cached_fail(file_id):
                info = await get_cached_file_path(file_id, allow_protected_tokens=True)
                if info:
                    v_path, v_token = info
                    v_path_low = str(v_path or "").split("?", 1)[0].lower()
                    if is_bqac and v_path_low.endswith(_STATIC_IMAGE_EXTS):
                        is_static_image_doc = True
                        prefetched_cached_path = info
                        prefetched_tg_checked = True
                    else:
                        v_url = f"https://api.telegram.org/file/bot{v_token}/{v_path}"
                        session = _get_shared_aiohttp_session()
                        extract_timeout = aiohttp.ClientTimeout(
                            connect=5.0,
                            sock_connect=5.0,
                            sock_read=8.0,
                            total=12.0,
                        )
                        try:
                            v_bytes = b""
                            range_status = None
                            try:
                                async with session.get(
                                    v_url,
                                    headers={"Range": "bytes=0-2097151"},
                                    timeout=extract_timeout,
                                ) as v_resp:
                                    range_status = v_resp.status
                                    if v_resp.status in (200, 206):
                                        v_bytes = await _read_capped_response_bytes(
                                            v_resp, _VIDEO_THUMB_MAX_DOWNLOAD_BYTES
                                        )
                            except (asyncio.TimeoutError, TimeoutError, aiohttp.ClientError, OSError):
                                if not PROXY_URL:
                                    raise
                                async with session.get(
                                    v_url,
                                    headers={"Range": "bytes=0-2097151"},
                                    proxy=PROXY_URL,
                                    timeout=extract_timeout,
                                ) as v_resp:
                                    range_status = v_resp.status
                                    if v_resp.status in (200, 206):
                                        v_bytes = await _read_capped_response_bytes(
                                            v_resp, _VIDEO_THUMB_MAX_DOWNLOAD_BYTES
                                        )

                            if not v_bytes and (
                                range_status in (400, 416)
                                or (range_status == 206)
                            ):
                                async with session.get(v_url, timeout=extract_timeout) as v_resp:
                                    if v_resp.status == 200:
                                        v_bytes = await _read_capped_response_bytes(
                                            v_resp, _VIDEO_THUMB_MAX_DOWNLOAD_BYTES
                                        )

                            sniffed_v = _sniff_media_mime_from_bytes(v_bytes) if v_bytes else None
                            if is_bqac and sniffed_v in ("image/png", "image/jpeg", "image/webp", "image/bmp"):
                                is_static_image_doc = True
                                prefetched_cached_path = info
                                prefetched_tg_checked = True
                                db_mime_hint = db_mime_hint or sniffed_v
                            elif not v_bytes or len(v_bytes) < _VIDEO_THUMB_MIN_BYTES:
                                is_perm = range_status in (200, 206)
                                _record_video_thumb_extract_fail(file_id, permanent=is_perm)
                                logger.debug(
                                    "Dynamic video frame extraction skipped for %s (status=%s, bytes=%d)",
                                    file_id[:20],
                                    range_status,
                                    len(v_bytes),
                                )
                            else:
                                from site_tgach.tagging_worker import extract_video_frame_cpu
                                async with _VIDEO_THUMB_SEMAPHORE:
                                    jpeg_bytes = await asyncio.to_thread(extract_video_frame_cpu, v_bytes)
                                if jpeg_bytes:
                                    _VIDEO_THUMB_FAIL_CACHE.pop(file_id, None)
                                    if thumb_disk_path:
                                        try:
                                            def _save_thumb_file(p_out, b_data):
                                                dirname = os.path.dirname(p_out)
                                                if dirname:
                                                    os.makedirs(dirname, exist_ok=True)
                                                with open(p_out, "wb") as f_out:
                                                    f_out.write(b_data)
                                            await asyncio.to_thread(_save_thumb_file, thumb_disk_path, jpeg_bytes)
                                        except Exception as e:
                                            logger.warning(f"Failed to cache extracted thumbnail: {e}")
                                    return Response(
                                        content=jpeg_bytes,
                                        media_type="image/jpeg",
                                        headers={
                                            "Cache-Control": "public, max-age=2592000, immutable",
                                            "Access-Control-Allow-Origin": "*",
                                        },
                                    )
                                _record_video_thumb_extract_fail(file_id, permanent=True)
                                logger.debug(
                                    "Dynamic video frame extraction returned no frame for %s (bytes=%d); negative-cached",
                                    file_id[:20],
                                    len(v_bytes),
                                )
                        except (
                            asyncio.TimeoutError,
                            TimeoutError,
                            aiohttp.ClientError,
                            ConnectionResetError,
                            BrokenPipeError,
                            ConnectionAbortedError,
                            OSError,
                        ) as e:
                            _record_video_thumb_extract_fail(file_id, permanent=False)
                            logger.debug(
                                "Dynamic video frame extraction failed for %s (%s): %s",
                                file_id[:20],
                                type(e).__name__,
                                e,
                            )
                        except Exception as e:
                            _record_video_thumb_extract_fail(file_id, permanent=False)
                            logger.warning(
                                "Dynamic video frame extraction unexpected error for %s (%s): %s",
                                file_id[:20],
                                type(e).__name__,
                                e,
                            )

    # --- SMART WAIT LOOP ---
    backend = _get_cache_backend_safe()
    if not skip:
        if _is_short_dead_file(file_id):
            raise HTTPException(status_code=404, detail="File temporarily unavailable.")
        if backend:
            try:
                if await backend.get(f"dead_file:short:{file_id}"):
                    raise HTTPException(status_code=404, detail="File temporarily unavailable.")
            except HTTPException:
                raise
            except Exception:
                pass
    mirrors = {}
    cached_path_info = prefetched_cached_path
    tg_checked = prefetched_tg_checked

    max_attempts = 1

    for attempt in range(max_attempts):
        # 1. Проверяем зеркала в кэше/БД
        cache_key = f"mirrors:{file_id}"
        if backend:
            cached = await backend.get(cache_key)
            if cached:
                try:
                    mirrors = json.loads(cached)
                except Exception:
                    mirrors = {}
                if not isinstance(mirrors, dict):
                    mirrors = {}

        if not mirrors or not isinstance(mirrors, dict):
            mirrors = await get_file_mirrors(file_id)
            if mirrors and isinstance(mirrors, dict) and backend:
                await backend.set(cache_key, json.dumps(mirrors), expire=900)
            elif not isinstance(mirrors, dict):
                mirrors = {}

        # Check mirrors respecting skipped_types
        catbox_link = mirrors.get("catbox")
        zeroxzero_link = mirrors.get("0x0")
        r2_link = mirrors.get("r2") or mirrors.get("r2_url")
        freeimage_link = mirrors.get("freeimage")
        imgbb_link = mirrors.get("imgbb")
        pixhost_link = mirrors.get("pixhost")
        has_valid_mirror = (
            (r2_link and "r2" not in skipped_types)
            or (freeimage_link and "freeimage" not in skipped_types)
            or (imgbb_link and "imgbb" not in skipped_types)
            or (pixhost_link and "pixhost" not in skipped_types)
            or (not is_ru and ((catbox_link and "catbox" not in skipped_types) or (zeroxzero_link and "0x0" not in skipped_types)))
        )
        if has_valid_mirror:
            break

        # 2. Если файл новый (нет в кэше зеркал), пробуем Telegram СРАЗУ (если telegram не в skipped_types и не в dead cache)
        if "telegram" not in skipped_types and not is_dead_tg_cached:
            tg_checked = True
            cached_path_info = await get_cached_file_path(file_id, allow_protected_tokens=True)
            if cached_path_info:
                break

        # Если файл пометили как мертвый, нет смысла ждать
        if backend and await backend.get(f"dead_file:public:{file_id}"):
            break

        # Если ничего нет - ждем
        if attempt < max_attempts - 1:
            await asyncio.sleep(0.5)

    # Извлечение (повторное для надежности)
    r2_link = mirrors.get("r2") or mirrors.get("r2_url")
    catbox_link = mirrors.get("catbox")
    zeroxzero_link = mirrors.get("0x0")
    shadow_file_id = mirrors.get("tg_shadow")
    freeimage_link = mirrors.get("freeimage")
    imgbb_link = mirrors.get("imgbb")
    pixhost_link = mirrors.get("pixhost")

    # 0. R2 CDN Mirror (Direct для всех)
    if r2_link and "r2" not in skipped_types:
        return RedirectResponse(
            url=r2_link,
            status_code=307,
            headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
        )

    # 1. FreeImage (Direct для всех)
    if freeimage_link and "freeimage" not in skipped_types:
        return RedirectResponse(
            url=freeimage_link,
            status_code=307,
            headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
        )

    # 2. ImgBB (Direct для всех)
    if imgbb_link and "imgbb" not in skipped_types:
        return RedirectResponse(
            url=imgbb_link,
            status_code=307,
            headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
        )

    # 3. PixHost FULL-RESOLUTION only (demote 300px /thumbs/ below Telegram Direct/Shadow!)
    pixhost_is_full = bool(
        pixhost_link
        and "pixhost.to/show/" not in pixhost_link
        and "/images/" in pixhost_link
        and "/thumbs/" not in pixhost_link
    )
    pixhost_is_thumb = bool(
        pixhost_link
        and "pixhost.to/show/" not in pixhost_link
        and "/thumbs/" in pixhost_link
    )
    if pixhost_is_full and "pixhost" not in skipped_types:
        return RedirectResponse(
            url=pixhost_link,
            status_code=307,
            headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
        )

    # 4. Telegram Direct (reuse cached_path_info if already queried in step 2)
    if "telegram" not in skipped_types and not is_dead_tg_cached:
        if not tg_checked:
            tg_checked = True
            cached_path_info = await get_cached_file_path(file_id, allow_protected_tokens=True)
        info = cached_path_info
        if info:
            path, token = info
            try:
                # Always proxy through server to prevent bot token leakage in HTTP 307 headers
                if db_mime_hint:
                    return await _proxy_protected_telegram_file(
                        file_id, path, token, filename, request, mime_hint=db_mime_hint
                    )
                return await _proxy_protected_telegram_file(file_id, path, token, filename, request)
            except HTTPException:
                logger.debug(f"Telegram proxy failed for {file_id[:10]}, continuing fallback")

    # 5. Shadow Telegram
    if shadow_file_id and "telegram" not in skipped_types:
        info_shadow = await get_cached_file_path(shadow_file_id, allow_protected_tokens=True)
        if info_shadow:
            path, token = info_shadow
            try:
                if db_mime_hint:
                    return await _proxy_protected_telegram_file(
                        shadow_file_id, path, token, filename, request, mime_hint=db_mime_hint
                    )
                return await _proxy_protected_telegram_file(shadow_file_id, path, token, filename, request)
            except HTTPException:
                logger.debug(f"Shadow telegram proxy failed for {shadow_file_id[:10]}, continuing fallback")

    # 5.5. PixHost 300px /thumbs/ last-resort fallback (only if full-res Telegram unavailable)
    if pixhost_is_thumb and "pixhost" not in skipped_types:
        return RedirectResponse(
            url=pixhost_link,
            status_code=307,
            headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
        )

    # 6. Catbox (respect circuit-breaker before burning RU proxy timeout)
    if catbox_link and "catbox" not in skipped_types:
        if not is_ru:
            return RedirectResponse(
                url=catbox_link,
                status_code=307,
                headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
            )
        if not _is_catbox_circuit_open():
            try:
                return await _proxy_external_url(catbox_link, filename, request)
            except HTTPException:
                logger.debug(f"Catbox proxy failed for {file_id[:10]}, continuing fallback")

    # 7. 0x0.st
    if zeroxzero_link and "0x0" not in skipped_types:
        if not is_ru:
            return RedirectResponse(
                url=zeroxzero_link,
                status_code=307,
                headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
            )
        try:
            return await _proxy_external_url(zeroxzero_link, filename, request)
        except HTTPException:
            logger.debug(f"0x0 proxy failed for {file_id[:10]}, continuing fallback")


    # 9. Fallback для превью (миниатюр) и видео
    if file_id.startswith(("AgAC", "AAMC")):
        orig_fid = None
        try:
            db = await get_pool()
            async with db.execute(
                "SELECT file_id FROM FileRegistry WHERE thumbnail_id = ? LIMIT 1",
                (file_id,),
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    orig_fid = row[0]
            if not orig_fid:
                async with db.execute(
                    "SELECT original_file_id FROM PostFiles WHERE thumbnail_file_id = ? LIMIT 1",
                    (file_id,),
                ) as cursor:
                    row = await cursor.fetchone()
                    if row:
                        orig_fid = row[0]
        except Exception as e:
            logger.error(f"Error querying original file for thumbnail fallback: {e}", exc_info=True)

        if orig_fid and orig_fid != file_id and orig_fid not in visited_fids and not _is_random_dead_file(orig_fid):
            logger.info(f"Fallback thumbnail {file_id[:10]} -> original {orig_fid[:10]}")
            return await _serve_telegram_file(orig_fid, request, filename, skip, visited_fids=visited_fids)

    elif is_thumb_endpoint and file_id.startswith(("BAAC", "CQAC", "BQAC", "CgAC")) and not is_static_image_doc:
        thumb_fid = None
        try:
            db = await get_pool()
            async with db.execute(
                "SELECT thumbnail_id FROM FileRegistry WHERE file_id = ? LIMIT 1",
                (file_id,),
            ) as cursor:
                row = await cursor.fetchone()
                if row and row[0]:
                    thumb_fid = row[0]
            if not thumb_fid:
                async with db.execute(
                    "SELECT thumbnail_file_id FROM PostFiles WHERE original_file_id = ? LIMIT 1",
                    (file_id,),
                ) as cursor:
                    row = await cursor.fetchone()
                    if row and row[0]:
                        thumb_fid = row[0]
        except Exception as e:
            logger.error(f"Error querying thumbnail file for video fallback: {e}", exc_info=True)

        if thumb_fid and thumb_fid != file_id and thumb_fid not in visited_fids and not _is_random_dead_file(thumb_fid):
            logger.info(f"Fallback video {file_id[:10]} -> thumbnail {thumb_fid[:10]}")
            return await _serve_telegram_file(thumb_fid, request, filename, skip, visited_fids=visited_fids)


    # Если совсем всё плохо (не отравляем long dead cache при наличии внешних зеркал,
    # но ставим короткий 120s negative cache, чтобы не жечь таймауты на каждом запросе)
    has_any_external_mirror = any(
        (r2_link, freeimage_link, imgbb_link, pixhost_link, catbox_link, zeroxzero_link)
    )
    if not has_any_external_mirror:
        _mark_random_dead_file(file_id)
        if shadow_file_id:
            _mark_random_dead_file(shadow_file_id)
    elif is_dead_tg_cached or (tg_checked and cached_path_info is None):
        _mark_short_dead_file(file_id)
    raise HTTPException(status_code=404, detail="File unavailable.")


@app.post("/api/react")
@limiter.limit("20/minute", key_func=get_user_id_from_session)
async def api_add_reaction(
    data: ReactionRequest,
    request: Request,
    user: dict = Depends(get_current_user_or_guest),
):
    if SITE_ACCESS_MODE == "PUBLIC_READ" and user.get("is_guest"):
        raise HTTPException(status_code=403, detail="Forbidden")
    uid = int(user["id"])
    post = await get_post_by_num(data.post_num)
    if not post or "content" not in post:
        raise HTTPException(status_code=404, detail="Post not found")
    content = post["content"]
    content.setdefault("reactions", {}).setdefault("users", {})
    user_reactions = content["reactions"]["users"].get(str(uid), [])
    if data.emoji in user_reactions:
        user_reactions.remove(data.emoji)
    elif len(user_reactions) < 2:
        user_reactions.append(data.emoji)
    content["reactions"]["users"][str(uid)] = user_reactions
    await update_post_content(data.post_num, content)
    from common.database import add_reaction_to_queue
    await add_reaction_to_queue(uid, data.post_num, data.emoji)
    broadcast_data = await get_post_for_broadcast(data.post_num)
    if broadcast_data:
        await request.app.state.broadcast_queue.put(broadcast_data)
    return {"status": "success"}


from common.database import save_poll_vote_db


@app.post("/api/poll/vote")
@limiter.limit("20/minute", key_func=get_user_id_from_session)
async def api_poll_vote(
    data: PollVote, request: Request, user: dict = Depends(get_current_user_or_guest)
):
    if SITE_ACCESS_MODE == "PUBLIC_READ" and user.get("is_guest"):
        raise HTTPException(status_code=403, detail="Forbidden")
    uid = int(user["id"])
    post = await get_post_by_num(data.post_num)
    if not post or "poll_data" not in post.get("content", {}):
        raise HTTPException(status_code=404, detail="Poll not found")
    options_count = len(post["content"]["poll_data"].get("options", []))
    if not (0 <= data.option_index < options_count):
        raise HTTPException(status_code=400, detail="Invalid option")
    success = await save_poll_vote_db(data.post_num, uid, data.option_index)
    if not success:
        raise HTTPException(status_code=403, detail="Already voted")
    broadcast_data = await get_post_for_broadcast(data.post_num)
    if broadcast_data:
        try:
            request.app.state.broadcast_queue.put_nowait(broadcast_data)
        except asyncio.QueueFull:
            logger.warning("Broadcast queue full, update dropped")
    return {"status": "success"}


@app.post("/api/favourites")
@limiter.limit("30/minute")
async def api_get_favourite_threads(
    request: Request,
    data: FavouriteThreads,
    user: dict = Depends(get_current_user_or_guest),
):
    if not data.thread_ids:
        return []
    db = await get_pool()
    clean_ids = [int(tid) for tid in data.thread_ids if str(tid).isascii() and str(tid).isdecimal()][:100]
    if not clean_ids:
        return []

    viewer_hash = get_user_hash(user["id"]) if user and user.get("id") else None
    is_admin = bool(user and user.get("is_admin"))
    placeholders = ",".join("?" for _ in clean_ids)
    query = f"""
        SELECT 
            p.post_num, p.board_id, p.content, p.timestamp, p.author_id, 
            t.is_archived, t.is_pinned, t.is_endless, t.thread_type,
            p.is_shadow, p.is_op_hidden, p.stream
        FROM Posts p 
        JOIN Threads t ON p.post_num = t.thread_num 
        WHERE p.post_num IN ({placeholders})
    """

    try:
        async with db.execute(query, clean_ids) as cursor:
            rows = await cursor.fetchall()
            res = []
            for r in rows:
                is_shadow = bool(r[9])
                if is_shadow and not is_admin and safe_user_hash(r[4]) != viewer_hash:
                    continue
                try:
                    content = json.loads(r[2]) if isinstance(r[2], str) else r[2]
                except Exception:
                    content = {"text": "❌ Какая-то хуйня с данными.", "type": "text"}

                res.append(
                    {
                        "id": r[0],
                        "board_id": r[1],
                        "content": content,
                        "timestamp": r[3],
                        "author_id": r[4],
                        "is_archived": bool(r[5]),
                        "is_pinned": bool(r[6]),
                        "is_endless": bool(r[7]),
                        "thread_type": r[8] or "default",
                        "is_shadow": is_shadow,
                        "is_op_hidden": bool(r[10]),
                        "stream": r[11] or "ru",
                    }
                )
            posts = _convert_and_enrich_posts(res)
            is_ru = await is_request_from_ru(request)
            await enrich_extra_data(posts, is_ru=is_ru)
            for post in posts:
                post["reply_count"] = 0
                post["posts_count"] = 1
                post["anon_count"] = 1
            _strip_public_author_ids(posts)
            return posts
    except Exception as e:
        logger.error(f"🔴 Ошибка API избранного: {e}", exc_info=True)
        return []


@app.post("/api/get-thread-ids")
async def api_get_thread_ids(data: PostNumsRequest):
    if not data.post_nums:
        return {}
    return await get_thread_ids_for_posts(list(set(data.post_nums))[:100])


@app.post("/api/admin/wipe_user")
async def api_admin_wipe(
    data: dict = Body(...), user: dict | None = Depends(get_optional_user)
):
    if not check_perm(user, "admin"):
        raise HTTPException(status_code=403, detail="Нужен ранг Admin")
    pid = data.get("post_num")
    if not pid:
        raise HTTPException(status_code=400, detail="No post ID")

    # В оригинале использовался get_db_connection() который создает новое соединение.
    # Чтобы использовать db_lock эффективно, лучше использовать get_pool().

    from common.db_pool import get_pool, db_lock

    async with db_lock:
        try:
            db = await get_pool()
            # Чтение можно без транзакции, если мы не боимся фантомов, но для вайпа лучше сразу залочить
            await db.execute("BEGIN IMMEDIATE")

            async with db.execute(
                "SELECT author_id FROM Posts WHERE post_num = ?", (pid,)
            ) as cursor:
                row = await cursor.fetchone()

            if not row:
                await db.execute("COMMIT")
                raise HTTPException(status_code=404, detail="Not found")

            author_id = row[0]
            await db.execute("DELETE FROM Posts WHERE author_id = ?", (author_id,))
            await db.execute("DELETE FROM Threads WHERE op_id = ?", (author_id,))

            await db.execute("COMMIT")

            log_system_event(f"☢️ WIPE: User {author_id} wiped completely.")
            return {"status": "ok"}

        except HTTPException:
            raise
        except Exception as e:
            try:
                await db.execute("ROLLBACK")
            except Exception:
                pass
            logger.error(f"Wipe error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="DB Error")


@app.get("/api/admin/alerts_history")
async def api_admin_alerts_history(user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    alerts = await get_all_alerts_for_admin(limit=50)
    return alerts


@app.get("/api/admin/users/{board_id}")
@cache(expire=10)
async def api_admin_get_users(board_id: str, user: dict = Depends(get_required_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not Found")
    return {
        "banned": await get_banned_users(board_id),
        "shadow": await get_shadow_muted_users(board_id),
    }


@app.post("/api/admin/shadow_ban")
async def api_shadow_ban(
    data: ShadowBanRequest, user: dict = Depends(get_required_user)
):
    """
    Выдает теневой бан.
    Логика:
    1. Если передан post_num > 0 -> ищем автора этого поста.
    2. Если post_num == 0 -> используем data.target как прямой ID пользователя.
    """
    if not check_perm(user, "mod"):
        raise HTTPException(
            status_code=403, detail="Недостаточно прав (нужен Moderator)"
        )
    user_id_to_ban = None
    board_id_of_post = None
    if data.post_num > 0:
        post = await get_post_by_num(data.post_num)
        if not post:
            raise HTTPException(
                status_code=404, detail=f"Пост №{data.post_num} не найден."
            )
        user_id_to_ban = post["author_id"]
        board_id_of_post = post["board_id"]
    else:
        target_str = data.target.strip()
        if target_str.startswith("#") or target_str.startswith("№"):
            try:
                p_num = int(re.sub(r"\D", "", target_str))
                post = await get_post_by_num(p_num)
                if not post:
                    raise HTTPException(
                        status_code=404, detail=f"Пост {target_str} не найден."
                    )
                user_id_to_ban = post["author_id"]
                board_id_of_post = post["board_id"]
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail="Неверный формат номера поста в поле target.",
                )
        else:
            try:
                user_id_to_ban = int(target_str)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail="Укажите ID пользователя в поле target или номер поста.",
                )
    if not user_id_to_ban or user_id_to_ban == 0:
        raise HTTPException(
            status_code=400, detail="Не удалось определить ID пользователя для бана."
        )
    if data.scope == "global":
        target_board = "ALL"
    else:
        target_board = board_id_of_post if board_id_of_post else "b"
    expires_at = time.time() + data.duration
    try:
        from common.database import update_shadow_mute

        await update_shadow_mute(user_id_to_ban, target_board, expires_at)
        from common.db_pool import db_lock

        async with db_lock, get_db_connection() as conn:
            await conn.execute(
                """INSERT INTO AdminActionQueue (action_type, user_id, board_id, expires_at) 
                   VALUES (?, ?, ?, ?)""",
                ("shadow_mute", user_id_to_ban, target_board, expires_at),
            )
        scope_log = (
            "ГЛОБАЛЬНО" if target_board == "ALL" else f"на доске /{target_board}/"
        )
        log_system_event(
            f"👻 SHADOW BAN: Мод {user['id']} забанил {user_id_to_ban} {scope_log} на {data.duration // 60} мин."
        )
        return {
            "status": "ok",
            "user_id": user_id_to_ban,
            "board": target_board,
            "expires": expires_at,
        }
    except Exception as e:
        logger.error(f"Shadow ban error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Ошибка базы данных.")


@app.post("/api/admin/lift_ban")
async def api_lift_ban(data: LiftBanRequest, user: dict = Depends(get_required_user)):
    if not check_perm(user, "mod"):
        raise HTTPException(status_code=403, detail="Нужен ранг Moderator")
    if data.ban_type == "ban":
        await lift_ban(data.user_id, data.board_id)
    elif data.ban_type == "shadow":
        await lift_shadow_ban(data.user_id, data.board_id)
    return {"message": "Lifted"}


@app.get("/debug_tasks")
async def debug_tasks(user: dict | None = Depends(get_optional_user)):
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=404, detail="Not found")
    import traceback
    res = []
    for task in asyncio.all_tasks():
        name = task.get_name()
        stack = task.get_stack()
        tb_lines = []
        for frame in stack:
            tb_lines.extend(traceback.format_stack(frame))
        res.append({
            "name": name,
            "coro": str(task.get_coro()),
            "stack": "".join(tb_lines)
        })
    return res


async def main_serve():
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    while True:
        try:
            print("🚀 Starting server...")
            config = uvicorn.Config(
                "main:app",
                host="0.0.0.0",
                port=8000,
                reload=False,
                loop="asyncio",
                proxy_headers=True,
                forwarded_allow_ips="*",
                log_config=None,
                access_log=False,
                server_header=False,
                date_header=False,
                timeout_keep_alive=10,
                limit_concurrency=1000,
            )
            server = uvicorn.Server(config)
            await server.serve()
        except KeyboardInterrupt:
            print("🛑 Server stopped by user.")
            break
        except Exception as e:
            logger.error(f"🔥 Server crashed: {e}", exc_info=True)
            print("🔄 Restarting in 3 seconds...")
            await asyncio.sleep(3)

@app.get("/api/is-ru")
async def check_if_ru(request: Request):
    return {"is_ru": await is_request_from_ru(request)}


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    asyncio.run(main_serve())
