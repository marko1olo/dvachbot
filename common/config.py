# -*- coding: utf-8 -*-

"""
Центральный файл конфигурации для общих модулей (бот и веб-сайт).
"""
from pathlib import Path
import os
from dotenv import load_dotenv

# 1. СНАЧАЛА определяем корень проекта
PROJECT_ROOT = Path(__file__).parent.parent

# 2. ПОТОМ загружаем .env, используя PROJECT_ROOT
dotenv_path = PROJECT_ROOT / '.env'
load_dotenv(dotenv_path=dotenv_path)

# 3. ПОТОМ уже считываем переменные
BIND_IPV4 = os.getenv("BIND_IPV4", "0.0.0.0")
DB_NAME = PROJECT_ROOT / "dvach_bot.db"
DATA_DIR = PROJECT_ROOT / "data"
DB_TIMEOUT = 30.0
DB_POST_LIMIT = int(os.getenv("DB_POST_LIMIT", "25000"))
BOT_POST_CACHE_LIMIT = int(os.getenv("BOT_POST_CACHE_LIMIT", "10000"))
BOT_MESSAGES_STORAGE_LIMIT = int(os.getenv("BOT_MESSAGES_STORAGE_LIMIT", "12000"))
BOT_COPY_CACHE_POST_LIMIT = int(os.getenv("BOT_COPY_CACHE_POST_LIMIT", "300"))
BOT_MESSAGE_TO_POST_LIMIT = int(os.getenv("BOT_MESSAGE_TO_POST_LIMIT", "50000"))
POST_COPY_RETENTION_POSTS = int(os.getenv("POST_COPY_RETENTION_POSTS", "12000"))
POST_COPY_RETENTION_DAYS = int(os.getenv("POST_COPY_RETENTION_DAYS", "3"))
BOT_PRIORITY_DELIVERY = os.getenv("BOT_PRIORITY_DELIVERY", "1").lower() not in {"0", "false", "no", "off"}
BOT_WEEKLY_ACTIVE_DAYS = int(os.getenv("BOT_WEEKLY_ACTIVE_DAYS", "7"))
BOT_WEEKLY_ACTIVE_REFRESH_SEC = int(os.getenv("BOT_WEEKLY_ACTIVE_REFRESH_SEC", "900"))
BOT_PRIORITY_SPLIT_FANOUT = os.getenv("BOT_PRIORITY_SPLIT_FANOUT", "1").lower() not in {"0", "false", "no", "off"}
BOT_PRIORITY_SPLIT_MIN_PASSIVE = int(os.getenv("BOT_PRIORITY_SPLIT_MIN_PASSIVE", "30"))
BOT_PRIORITY_PASSIVE_SLICE_SIZE = int(os.getenv("BOT_PRIORITY_PASSIVE_SLICE_SIZE", "250"))
BOT_PRIORITY_PASSIVE_MEDIA_SLICE_SIZE = int(os.getenv("BOT_PRIORITY_PASSIVE_MEDIA_SLICE_SIZE", "120"))
BOT_PRIORITY_PRESSURE_SLICE_AGE_SEC = float(os.getenv("BOT_PRIORITY_PRESSURE_SLICE_AGE_SEC", "600"))
BOT_PRIORITY_PRESSURE_PASSIVE_SLICE_SIZE = int(os.getenv("BOT_PRIORITY_PRESSURE_PASSIVE_SLICE_SIZE", "150"))
BOT_PRIORITY_PRESSURE_PASSIVE_MEDIA_SLICE_SIZE = int(os.getenv("BOT_PRIORITY_PRESSURE_PASSIVE_MEDIA_SLICE_SIZE", "80"))
BOT_PASSIVE_MAX_PREEMPTIONS = int(os.getenv("BOT_PASSIVE_MAX_PREEMPTIONS", "3"))
BOT_PRIORITY_PHASE_BUDGET_SEC = float(os.getenv("BOT_PRIORITY_PHASE_BUDGET_SEC", "45"))
BOT_PASSIVE_PHASE_BUDGET_SEC = float(os.getenv("BOT_PASSIVE_PHASE_BUDGET_SEC", "25"))
BOT_DELIVERY_SLOW_PHASE_SEC = float(os.getenv("BOT_DELIVERY_SLOW_PHASE_SEC", "10"))
BOT_DELIVERY_INITIAL_CHUNK_SIZE = int(os.getenv("BOT_DELIVERY_INITIAL_CHUNK_SIZE", "25"))
BOT_DELIVERY_MAX_CHUNK_SIZE = int(os.getenv("BOT_DELIVERY_MAX_CHUNK_SIZE", "30"))
BOT_DELIVERY_MIN_CHUNK_SIZE = int(os.getenv("BOT_DELIVERY_MIN_CHUNK_SIZE", "10"))
BOT_DELIVERY_PER_RECIPIENT_TIMEOUT_SEC = float(os.getenv("BOT_DELIVERY_PER_RECIPIENT_TIMEOUT_SEC", "20"))
BOT_DELIVERY_MAX_RECIPIENT_RETRIES = int(os.getenv("BOT_DELIVERY_MAX_RECIPIENT_RETRIES", "5"))
BOT_DELIVERY_PHASE_GUARD_SEC = float(os.getenv("BOT_DELIVERY_PHASE_GUARD_SEC", "5"))
BOT_CONTROLLED_STOP_DRAIN_TIMEOUT_SEC = float(os.getenv("BOT_CONTROLLED_STOP_DRAIN_TIMEOUT_SEC", "120"))
BOT_CONTROLLED_STOP_LOG_INTERVAL_SEC = float(os.getenv("BOT_CONTROLLED_STOP_LOG_INTERVAL_SEC", "10"))
BOT_DURABLE_DELIVERY_QUEUE = os.getenv("BOT_DURABLE_DELIVERY_QUEUE", "1").lower() not in {"0", "false", "no", "off"}
BOT_B_MAX_STACKED_ANIME_IMAGES = int(os.getenv("BOT_B_MAX_STACKED_ANIME_IMAGES", "10"))
BOT_ANIME_MEDIA_CONCURRENCY = int(os.getenv("BOT_ANIME_MEDIA_CONCURRENCY", "1"))
BOT_ANIME_URL_FETCH_TIMEOUT_SEC = float(os.getenv("BOT_ANIME_URL_FETCH_TIMEOUT_SEC", "12"))
BOT_ANIME_URL_FETCH_TOTAL_SEC = float(os.getenv("BOT_ANIME_URL_FETCH_TOTAL_SEC", "35"))
BOT_ANIME_URL_FETCH_PARALLEL = int(os.getenv("BOT_ANIME_URL_FETCH_PARALLEL", "3"))
BOT_ANIME_DOWNLOAD_TIMEOUT_SEC = float(os.getenv("BOT_ANIME_DOWNLOAD_TIMEOUT_SEC", "35"))
BOT_ANIME_DOWNLOAD_TOTAL_SEC = float(os.getenv("BOT_ANIME_DOWNLOAD_TOTAL_SEC", "45"))
BOT_ANIME_DOWNLOAD_PARALLEL = int(os.getenv("BOT_ANIME_DOWNLOAD_PARALLEL", "2"))
BOT_ANIME_REFILL_ROUNDS = int(os.getenv("BOT_ANIME_REFILL_ROUNDS", "2"))
BOT_MODE_PUNCHUP_ENABLED = os.getenv("BOT_MODE_PUNCHUP_ENABLED", "1").lower() not in {"0", "false", "no", "off"}
BOT_MODE_PUNCHUP_QUEUE_SHED_SEC = float(os.getenv("BOT_MODE_PUNCHUP_QUEUE_SHED_SEC", "8"))
BOT_MODE_PUNCHUP_SLOW_LOG_US = int(os.getenv("BOT_MODE_PUNCHUP_SLOW_LOG_US", "2500"))
BOT_CONTEXTUAL_REPLIES_ENABLED = os.getenv("BOT_CONTEXTUAL_REPLIES_ENABLED", "1").lower() not in {"0", "false", "no", "off"}
BOT_CONTEXTUAL_REPLY_COOLDOWN_SEC = float(os.getenv("BOT_CONTEXTUAL_REPLY_COOLDOWN_SEC", "45"))
BOT_CONTEXTUAL_REPLY_DAILY_LIMIT = int(os.getenv("BOT_CONTEXTUAL_REPLY_DAILY_LIMIT", "80"))

# --- НАСТРОЙКИ МУЛЬТИЯЗЫЧНОСТИ (ПОТОКИ) ---
ENABLE_MULTILANG = False

# --- НАСТРОЙКИ УВЕДОМЛЕНИЙ ОБ ОТВЕТАХ В ЛС (REPLY NOTIFICATIONS) ---
ENABLE_REPLY_NOTIFICATIONS = os.getenv("ENABLE_REPLY_NOTIFICATIONS", "1").lower() not in {"0", "false", "no", "off"}

# Карта каналов для сохранения файлов (Stream -> Channel ID)
# Теперь os.getenv точно сработает, так как load_dotenv был вызван выше
STORAGE_CHANNELS = {
    'ru': int(os.getenv("FILE_STORAGE_CHANNEL_ID_RU", os.getenv("FILE_STORAGE_CHANNEL_ID", 0))),
    'en': int(os.getenv("FILE_STORAGE_CHANNEL_ID_EN", 0)),
    'jp': int(os.getenv("FILE_STORAGE_CHANNEL_ID_JP", 0)),
}

# --- 4-TIER ARCHIVE CHANNEL TOPOLOGY & FAILOVER CONFIG ---
ARCHIVE_CHANNEL_ROLE_PUBLIC_OPEN = "public_open"
ARCHIVE_CHANNEL_ROLE_PRIVATE_STORAGE = "private_storage"
ARCHIVE_CHANNEL_ROLE_STANDBY_PRIVATE = "standby_private"
ARCHIVE_CHANNEL_ROLES = (
    ARCHIVE_CHANNEL_ROLE_PUBLIC_OPEN,
    ARCHIVE_CHANNEL_ROLE_PRIVATE_STORAGE,
    ARCHIVE_CHANNEL_ROLE_STANDBY_PRIVATE,
)
ARCHIVE_CHANNEL_STATUS_ACTIVE = "active"
ARCHIVE_CHANNEL_STATUS_BANNED = "banned"
ARCHIVE_CHANNEL_STATUS_DISABLED = "disabled"

# Известные мёртвые каналы из инцидента #609138/#609141 и #638888/#639999/#640000
# (-1002940230858: ArchiveChannels.status='banned', Bad Request: chat not found)
DEAD_ARCHIVE_CHANNEL_IDS = frozenset({
    -1003549106152,
    -1003651702446,
    -1003614166511,
    -1002940230858,
})


def _parse_int_env(name: str, default: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _parse_channel_id_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    result: list[int] = []
    seen: set[int] = set()
    for part in str(raw).split(","):
        token = part.strip()
        if not token:
            continue
        try:
            cid = int(token)
        except ValueError:
            continue
        if cid != 0 and cid not in seen:
            seen.add(cid)
            result.append(cid)
    return result


ARCHIVE_TARGET_STANDBY_COUNT = max(1, _parse_int_env("ARCHIVE_TARGET_STANDBY_COUNT", 2))
ARCHIVE_BAN_FAILURE_THRESHOLD = max(1, _parse_int_env("ARCHIVE_BAN_FAILURE_THRESHOLD", 3))
ARCHIVE_POSTING_BOT_ID = os.getenv("ARCHIVE_POSTING_BOT_ID", "test")
ARCHIVE_PUBLIC_CHANNEL_ID = _parse_int_env("ARCHIVE_PUBLIC_CHANNEL_ID", _parse_int_env("ARCHIVE_CHANNEL_ID", 0))
ARCHIVE_PRIVATE_STORAGE_CHANNEL_ID = _parse_int_env(
    "ARCHIVE_PRIVATE_STORAGE_CHANNEL_ID",
    int(STORAGE_CHANNELS.get("ru") or STORAGE_CHANNELS.get("en") or STORAGE_CHANNELS.get("jp") or 0),
)
ARCHIVE_STANDBY_CHANNELS = _parse_channel_id_list(os.getenv("ARCHIVE_STANDBY_CHANNELS"))


def get_storage_channel_id(stream: str = "ru") -> int:
    """Returns active storage channel ID for stream with fallback to 'ru' and configured private storage."""
    cid = int(STORAGE_CHANNELS.get(stream) or STORAGE_CHANNELS.get("ru") or 0)
    if cid:
        return cid
    return int(ARCHIVE_PRIVATE_STORAGE_CHANNEL_ID or 0)


def get_archive_seed_config() -> dict:
    """
    Returns structured 4-tier archive channel seed configuration derived from env vars:
      - public_open: single open archive channel ID (0 if unset)
      - private_storage: single closed media/site storage channel ID (0 if unset)
      - standby_private: list of closed reserve channel IDs
      - dead_channels: known banned/dead channel IDs to suppress unless explicitly overridden
    """
    explicit_public = _parse_int_env("ARCHIVE_PUBLIC_CHANNEL_ID", 0)
    env_archive_single = _parse_int_env("ARCHIVE_CHANNEL_ID", 0)
    env_mirror_list = _parse_channel_id_list(os.getenv("ARCHIVE_CHANNELS") or os.getenv("MIRROR_CHANNELS"))
    env_standby_list = _parse_channel_id_list(os.getenv("ARCHIVE_STANDBY_CHANNELS"))
    env_dead_list = set(_parse_channel_id_list(os.getenv("ARCHIVE_DEAD_CHANNELS")))

    dead_channels = set(DEAD_ARCHIVE_CHANNEL_IDS) | env_dead_list

    public_open = explicit_public or (env_archive_single if env_archive_single not in dead_channels else 0)
    if not public_open:
        for cid in env_mirror_list:
            if cid not in dead_channels:
                public_open = cid
                break

    private_storage = _parse_int_env(
        "ARCHIVE_PRIVATE_STORAGE_CHANNEL_ID",
        int(STORAGE_CHANNELS.get("ru") or STORAGE_CHANNELS.get("en") or STORAGE_CHANNELS.get("jp") or 0),
    )
    if private_storage in dead_channels or private_storage == public_open:
        if not _parse_int_env("ARCHIVE_PRIVATE_STORAGE_CHANNEL_ID", 0):
            private_storage = 0 if private_storage == public_open else private_storage

    standby_private: list[int] = []
    assigned = {c for c in (public_open, private_storage) if c}
    for cid in env_standby_list + env_mirror_list:
        if cid not in assigned and cid not in dead_channels and cid not in standby_private:
            standby_private.append(cid)
            assigned.add(cid)

    # Explicitly configured channels are never pre-marked dead
    dead_channels -= assigned
    return {
        "public_open": public_open,
        "private_storage": private_storage,
        "standby_private": standby_private,
        "dead_channels": sorted(dead_channels),
    }


# Список стран СНГ для автоопределения русского потока (ISO 3166-1 alpha-2)
CIS_COUNTRY_CODES = {'RU', 'UA', 'BY', 'KZ', 'KG', 'TJ', 'UZ', 'AM', 'AZ', 'MD', 'TM'}

# Получение списка ID админов из .env (переменная ADMINS)
# Превращаем строку "123,456" в множество {123, 456}
admin_env = os.getenv("ADMINS", "")
ADMIN_IDS = {int(s) for x in admin_env.split(",") if (s := x.strip()).isascii() and s.isdigit()}

SITE_PUBLIC_BASE_URL = os.getenv("SITE_PUBLIC_BASE_URL", "https://tgach.top").rstrip("/")
SITE_ONLINE = os.getenv("SITE_ONLINE", "0").strip().lower() in {"1", "true", "yes", "on"}
AGENTROUTER_BASE_URL = os.getenv("AGENTROUTER_BASE_URL", "https://agentrouter.org/v1")
AGENTROUTER_MODEL = os.getenv("AGENTROUTER_MODEL", "deepseek-v4.1-flash")
