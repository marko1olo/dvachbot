import asyncio
import contextlib
import io
import os
from pathlib import Path
import sys
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

# Must be set at module level — pytest-asyncio STRICT creates per-test event loops
# before any fixture runs, so setting it inside a fixture is too late on Windows.
if sys.platform == "win32":
    _orig_set_policy = asyncio.set_event_loop_policy
    _selector_policy = asyncio.WindowsSelectorEventLoopPolicy()
    _orig_set_policy(_selector_policy)

    def _guarded_set_policy(policy):
        if isinstance(policy, asyncio.WindowsProactorEventLoopPolicy):
            return
        _orig_set_policy(policy)

    asyncio.set_event_loop_policy = _guarded_set_policy

import pytest

# --- Корень проекта ---
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# --- Список запрещенных боевых БД ---
FORBIDDEN_DB_NAMES = {
    "dvach_bot.db",
    "2d2vach_bot.db",
    "bot_database.db",
    "database.db",
    "dvach.db",
    "dvachbot.db",
    "tgach.db",
    "hecton.db",
    "dvach_bot_backup.db",
    "dvach_bot_backup_audit.db",
    "dvach_bot_backup_before_postcopies_cleanup.db",
    "dvach_bot_backup_pre_repair.db",
    "dvach_bot_copy.db",
    "dvach_bot_stress_backup.db",
}

CRITICAL_ERROR_MSG = "CRITICAL: Production DB / Bot access forbidden in test environment!"


def _extract_candidate_db_path(database):
    """
    Нормализует путь или SQLite file: URI (включая ?mode=ro, file:///..., percent-encoding).
    Возвращает (candidate_path_str, is_memory_uri).
    """
    if isinstance(database, bytes):
        db_str = os.fsdecode(database).strip()
    else:
        try:
            fs_val = os.fspath(database)
            db_str = (os.fsdecode(fs_val) if isinstance(fs_val, bytes) else str(fs_val)).strip()
        except TypeError:
            db_str = str(database).strip()

    if not db_str or db_str == ":memory:":
        return "", True

    if db_str.lower().startswith("file:"):
        parsed = urlsplit(db_str)
        query_params = parse_qs(parsed.query.lower())
        raw_path = unquote(parsed.path or "")
        if raw_path == ":memory:" or "memory" in query_params.get("mode", []):
            return "", True
        # SQLite file:///C:/... or file://localhost/C:/... carries a leading slash before drive letter on Windows.
        if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[1].isalpha() and raw_path[2] == ":":
            raw_path = raw_path[1:]
        elif parsed.netloc and parsed.netloc.lower() != "localhost" and raw_path.startswith("/"):
            raw_path = f"//{parsed.netloc}{raw_path}"
        return raw_path, False

    return db_str, False


def _check_db_path_forbidden(database):
    """
    Проверяет путь или file: URI к базе данных. Если попытка открыть боевую БД
    в корне проекта — немедленно бросает RuntimeError.
    """
    if database is None:
        return

    candidate_path, is_memory = _extract_candidate_db_path(database)
    if is_memory or not candidate_path:
        return

    root_resolved = PROJECT_ROOT.resolve()
    root_norm = os.path.normcase(os.path.realpath(root_resolved))
    prod_db_norm = os.path.normcase(os.path.realpath(root_resolved / "dvach_bot.db"))

    try:
        resolved = Path(candidate_path).resolve()
        resolved_norm = os.path.normcase(os.path.realpath(resolved))
        parent_norm = os.path.normcase(os.path.realpath(resolved.parent))
    except Exception:
        resolved = None
        resolved_norm = ""
        parent_norm = ""

    if resolved is not None:
        if parent_norm == root_norm and (
            resolved.suffix.lower() == ".db" or resolved.name.lower() in FORBIDDEN_DB_NAMES
        ):
            raise RuntimeError(CRITICAL_ERROR_MSG)
        if resolved_norm == prod_db_norm:
            raise RuntimeError(CRITICAL_ERROR_MSG)
    else:
        cand_name = os.path.basename(candidate_path.rstrip("/\\")).lower()
        if candidate_path.lower() in FORBIDDEN_DB_NAMES or cand_name in FORBIDDEN_DB_NAMES:
            raise RuntimeError(CRITICAL_ERROR_MSG)


# --- Установка хуков на sqlite3 и aiosqlite ---
import sqlite3
_orig_sqlite3_connect = sqlite3.connect

def guarded_sqlite3_connect(database, *args, **kwargs):
    _check_db_path_forbidden(database)
    return _orig_sqlite3_connect(database, *args, **kwargs)

sqlite3.connect = guarded_sqlite3_connect

try:
    import aiosqlite
    _orig_aiosqlite_connect = aiosqlite.connect

    def guarded_aiosqlite_connect(database, *args, **kwargs):
        _check_db_path_forbidden(database)
        return _orig_aiosqlite_connect(database, *args, **kwargs)

    aiosqlite.connect = guarded_aiosqlite_connect
except ImportError:
    pass


# --- Установка хуков на Telegram Bot API / Network ---
try:
    import aiogram.client.session.base as aiogram_base_session
    _orig_make_request = aiogram_base_session.BaseSession.make_request

    async def guarded_make_request(self, bot, method, timeout=None):
        raise RuntimeError(CRITICAL_ERROR_MSG)

    aiogram_base_session.BaseSession.make_request = guarded_make_request
except ImportError:
    pass

GEMINI_BLOCK_MSG = (
    "CRITICAL: Real HTTP call to generativelanguage.googleapis.com attempted in pytest! "
    "Mock the LLM/TTS client (or set ALLOW_LIVE_GEMINI_TESTS=1 only when explicitly requested)."
)


def _assert_test_url_allowed(url_value) -> None:
    url_str = str(url_value)
    if "api.telegram.org" in url_str:
        raise RuntimeError(CRITICAL_ERROR_MSG)
    if (
        "generativelanguage.googleapis.com" in url_str
        and os.environ.get("ALLOW_LIVE_GEMINI_TESTS") != "1"
    ):
        raise RuntimeError(GEMINI_BLOCK_MSG)


try:
    import aiohttp
    _orig_aiohttp_request = aiohttp.ClientSession._request

    async def guarded_aiohttp_request(self, method, str_or_url, *args, **kwargs):
        _assert_test_url_allowed(str_or_url)
        return await _orig_aiohttp_request(self, method, str_or_url, *args, **kwargs)

    aiohttp.ClientSession._request = guarded_aiohttp_request
except ImportError:
    pass

try:
    import requests
    _orig_requests_send = requests.Session.send

    def guarded_requests_send(self, request, **kwargs):
        _assert_test_url_allowed(getattr(request, "url", ""))
        return _orig_requests_send(self, request, **kwargs)

    requests.Session.send = guarded_requests_send
except ImportError:
    pass

try:
    import httpx
    _orig_httpx_send = httpx.Client.send

    def guarded_httpx_send(self, request, **kwargs):
        _assert_test_url_allowed(getattr(request, "url", ""))
        return _orig_httpx_send(self, request, **kwargs)

    httpx.Client.send = guarded_httpx_send

    _orig_httpx_async_send = httpx.AsyncClient.send

    async def guarded_httpx_async_send(self, request, **kwargs):
        _assert_test_url_allowed(getattr(request, "url", ""))
        return await _orig_httpx_async_send(self, request, **kwargs)

    httpx.AsyncClient.send = guarded_httpx_async_send
except ImportError:
    pass

try:
    import urllib.request
    _orig_urlopen = urllib.request.urlopen

    def guarded_urlopen(url, *args, **kwargs):
        req_url = getattr(url, "full_url", str(url))
        _assert_test_url_allowed(req_url)
        return _orig_urlopen(url, *args, **kwargs)

    urllib.request.urlopen = guarded_urlopen
except ImportError:
    pass


try:
    import site_tgach
    sys.modules['Dubsite_tgach'] = site_tgach
except ImportError:
    pass


# --- Защита от выселения нативных модулей из sys.modules -------------------
for _module_name in ("numpy", "scipy", "scipy.stats", "pandas", "matplotlib",
                     "matplotlib.pyplot", "seaborn", "PIL.Image"):
    try:
        __import__(_module_name)
    except ImportError:
        pass
del _module_name

# Снимок настоящих модулей, пока ни один тестовый файл ещё не импортирован.
_PRISTINE_MODULES = dict(sys.modules)


@pytest.fixture(scope="session", autouse=True)
def _session_logging_isolation(tmp_path_factory):
    """
    Один раз на сессию: отключаем FileHandler'ы боевых логгеров и изолируем
    файловые пути bot_watchdog во временную директорию pytest.
    Не создаём event loop — pytest-asyncio strict mode управляет им сам.
    """
    import logging
    for logger_name in [None, "runtime", "tgach.runtime", "site_tgach"]:
        log_obj = logging.getLogger(logger_name)
        for h in list(log_obj.handlers):
            if isinstance(h, logging.FileHandler):
                log_obj.removeHandler(h)
        if not any(isinstance(h, logging.NullHandler) for h in log_obj.handlers):
            log_obj.addHandler(logging.NullHandler())

    # Redirect bot_watchdog paths so tests (e.g., test_bot_watchdog.py pid=1000/9999)
    # never append to live logs/bot_supervisor.log or mutate root locks/signals.
    # Note: BOT_FATAL_CRASH_DUMP_PATH does not exist in production code
    # (faulthandler.enable() only lives at site_tgach/main.py:212).
    wd_root = tmp_path_factory.mktemp("watchdog_isolated")
    wd_logs = wd_root / "logs"
    wd_logs.mkdir(parents=True, exist_ok=True)
    mp = pytest.MonkeyPatch()
    try:
        import bot_watchdog
        mp.setattr(bot_watchdog, "LOG_DIR", wd_logs)
        mp.setattr(bot_watchdog, "SUPERVISOR_LOG", wd_logs / "bot_supervisor.log")
        mp.setattr(bot_watchdog, "STDOUT_LOG", wd_logs / "bot_stdout_utf8.log")
        mp.setattr(bot_watchdog, "HEARTBEAT_LOG", wd_logs / "bot_heartbeat.json")
        mp.setattr(bot_watchdog, "BOT_LOCK", wd_root / "bot.lock")
        mp.setattr(bot_watchdog, "BOT_RESTART_PATH", wd_root / "bot.restart")
        mp.setattr(bot_watchdog, "STOP_REQUEST", wd_root / "bot.stop")
        mp.setattr(bot_watchdog, "SUPERVISOR_LOCK", wd_root / "supervisor.lock")
    except ImportError:
        pass
    try:
        yield
    finally:
        mp.undo()


@pytest.fixture(autouse=True)
def _restore_pristine_modules(monkeypatch):
    """
    Перед каждым тестом:
    - Возвращает подменённые модули (мокирование, monkey-patching) на оригиналы.
    - Переустанавливает защитные хуки sqlite3/aiosqlite/Telegram.
    - Сбрасывает боевое in-memory состояние (cooldowns, effects).
    """
    # Restore подменённых — не трогаем новые модули (они нужны тестам)
    for _name, _real in _PRISTINE_MODULES.items():
        if sys.modules.get(_name) is not _real:
            sys.modules[_name] = _real

    # Гарантируем активность защитных хуков
    sqlite3.connect = guarded_sqlite3_connect
    if 'aiosqlite' in sys.modules:
        import aiosqlite
        aiosqlite.connect = guarded_aiosqlite_connect

    try:
        import shared_state
        shared_state.combat_cooldowns.clear()
        shared_state._attacker_effects.clear()
        shared_state._target_attacks.clear()
    except Exception:
        pass

    spam_mod = sys.modules.get("common.spam_filter")
    if spam_mod is not None:
        sm_users = getattr(spam_mod, "_in_memory_shadow_muted_users", None)
        if isinstance(sm_users, dict):
            sm_users.clear()

    bh_mod = sys.modules.get("bot_helpers")
    if bh_mod is not None and hasattr(bh_mod, "_GLOBAL_ADMIN_IDS"):
        bh_mod._GLOBAL_ADMIN_IDS = None

    for _env_key in ("TAX_HOLIDAY_UNTIL", "TAX_HOLIDAY_FORCE", "NY_EVENT_START", "NY_EVENT_UNTIL", "NY_EVENT_ENABLED"):
        monkeypatch.delenv(_env_key, raising=False)

    yield


try:
    import pytest_asyncio
    _fixture_decorator = pytest_asyncio.fixture
except ImportError:
    _fixture_decorator = pytest.fixture


@_fixture_decorator
async def isolated_test_db(tmp_path):
    """
    Фикстура для создания изолированной временной БД с полной схемой проекта.
    Никогда не касается боевой базы.
    """
    import aiosqlite
    import common.config
    import common.database
    import common.db_pool

    db_path = str(tmp_path / "isolated_test.db")
    db = await aiosqlite.connect(db_path, timeout=30.0, isolation_level=None)
    await db.execute("PRAGMA busy_timeout = 30000;")
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA synchronous = OFF;")
    await db.execute("PRAGMA temp_store = MEMORY;")
    await db.execute("PRAGMA cache_size = -8000;")
    await db.execute("PRAGMA foreign_keys = ON;")
    await db.execute("BEGIN IMMEDIATE")
    with contextlib.redirect_stdout(io.StringIO()):
        await common.database._create_tables(db)
        await common.database._apply_migrations(db)
        await common.database._create_indices(db)
        await common.database._create_triggers(db)
        await common.database._insert_initial_data(db)
    await db.execute("COMMIT")

    saved_conn = common.db_pool._db_connection
    common.db_pool._db_connection = db
    pool_stub = mock.AsyncMock(return_value=db)
    patches = [
        mock.patch.object(common.db_pool, "get_pool", pool_stub),
        mock.patch.object(common.database, "get_pool", pool_stub),
        mock.patch.object(common.db_pool, "DB_NAME", db_path),
        mock.patch.object(common.database, "DB_NAME", db_path),
        mock.patch.object(common.config, "DB_NAME", db_path),
        mock.patch.object(common.db_pool, "db_lock", common.db_pool.LazyLock()),
    ]
    for p in patches:
        p.start()
    try:
        yield db
    finally:
        for p in reversed(patches):
            p.stop()
        common.db_pool._db_connection = saved_conn
        await db.close()

