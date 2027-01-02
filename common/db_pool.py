import aiosqlite
import asyncio
import atexit
import sqlite3
import os
import logging
import contextvars
import time
from typing import Optional
from common.config import DB_NAME

logger = logging.getLogger("db_pool")

# Отслеживание глубины транзакций для конкретной asyncio задачи (с защитой от утечек в дочерние таски)
class _TaskTxDepthWrapper:
    """
    Изолирует глубину транзакций по конкретным asyncio задачам.
    Предотвращает утечку глубины транзакций в дочерние таски при asyncio.create_task(),
    гарантируя, что дочерние таски всегда стартуют с depth = 0.
    """
    def __init__(self):
        self._var = contextvars.ContextVar("_task_tx_depth_tuple", default=(None, 0))

    def get(self, default: int = 0) -> int:
        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        task, depth = self._var.get()
        if task is not cur:
            return default
        return depth

    def set(self, depth: int):
        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        self._var.set((cur, depth))

_task_tx_depth = _TaskTxDepthWrapper()


class _TaskSafeBeginLockWrapper:
    """Tracks whether safe_begin_immediate() actually acquired db_lock for the current task (None = unset)."""
    def __init__(self):
        self._var = contextvars.ContextVar("_task_safe_begin_lock_tuple", default=(None, None))

    def get(self):
        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        task, acquired = self._var.get()
        if task is not cur:
            return None
        return acquired

    def set(self, acquired):
        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        self._var.set((cur, acquired))


_task_safe_begin_acquired_lock = _TaskSafeBeginLockWrapper()


def _patch_aiosqlite_safe_worker():
    """
    Защищает рабочий поток aiosqlite от краша с RuntimeError('Event loop is closed')
    при завершении работы бота и закрытии asyncio event loop.
    """
    try:
        import aiosqlite.core
        if getattr(aiosqlite.core.Connection, "_safe_worker_patched", False):
            return

        def _safe_run(self):
            while True:
                tx_item = self._tx.get()
                if tx_item is aiosqlite.core._STOP_RUNNING_SENTINEL:
                    break

                future, function = tx_item

                try:
                    result = function()
                    loop = getattr(future, "get_loop", None)
                    if loop:
                        ev_loop = loop()
                        if ev_loop and not ev_loop.is_closed():
                            try:
                                ev_loop.call_soon_threadsafe(aiosqlite.core.set_result, future, result)
                            except RuntimeError:
                                pass
                except BaseException as e:
                    try:
                        loop = getattr(future, "get_loop", None)
                        if loop:
                            ev_loop = loop()
                            if ev_loop and not ev_loop.is_closed():
                                try:
                                    ev_loop.call_soon_threadsafe(aiosqlite.core.set_exception, future, e)
                                except RuntimeError:
                                    pass
                    except Exception:
                        pass

        aiosqlite.core.Connection.run = _safe_run
        aiosqlite.core.Connection._safe_worker_patched = True
    except Exception as e:
        print(f"[DB] Could not patch aiosqlite worker: {e}")


_patch_aiosqlite_safe_worker()

# Глобальная переменная соединения
_db_connection = None


def _sync_wal_checkpoint_truncate():
    """
    Синхронный сброс WAL при завершении процесса Python (через atexit).
    Гарантирует, что даже при выходе из процесса без вызова close_pool(),
    WAL сбрасывается и сжимается до 0 байт.
    """
    db_path = str(DB_NAME) if DB_NAME else None
    if not db_path or not os.path.exists(db_path):
        return
    try:
        conn = sqlite3.connect(db_path, timeout=3.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            conn.close()
    except Exception:
        pass


atexit.register(_sync_wal_checkpoint_truncate)

class LazyLock:
    WATCHDOG_TIMEOUT_SEC: float = 35.0

    def __init__(self):
        self._lock = None
        self._loop = None
        self._owner = None
        self._owner_label = None
        self._depth = 0
        self._acquired_at = 0.0
        self._watchdog_timeout = self.WATCHDOG_TIMEOUT_SEC
        self._high_waiters = []  # list of (asyncio.Future, asyncio.Task)
        self._low_waiters = []   # list of (asyncio.Future, asyncio.Task)
        self._waiter_labels = {}  # asyncio.Future -> optional owner_label

    def _ensure_loop(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._lock is None or (loop and self._loop is not loop):
            self._lock = asyncio.Lock()
            self._loop = loop
            self._owner = None
            self._owner_label = None
            self._depth = 0
            self._acquired_at = 0.0
            self._high_waiters.clear()
            self._low_waiters.clear()
            self._waiter_labels.clear()
        return loop

    def _get_lock(self):
        self._ensure_loop()
        return self._lock

    def locked(self) -> bool:
        self._ensure_loop()
        return self._owner is not None

    def is_owned_by_current_task(self) -> bool:
        """Проверяет, удерживает ли текущая задача этот замок."""
        self._ensure_loop()
        if self._owner is None:
            return False
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if self._owner is not None and getattr(self._owner, "done", lambda: False)():
            return False
        return current is not None and self._owner is current

    def locked_by_current_task(self) -> bool:
        """Алиас/хелпер для проверки владения замком текущей задачей."""
        return self.is_owned_by_current_task()

    def has_pending_high_priority(self) -> bool:
        """Проверяет, ожидают ли высокоприоритетные задачи (например, входящие посты)."""
        self._ensure_loop()
        if self._high_waiters:
            self._high_waiters = [(f, t) for f, t in self._high_waiters if not f.done()]
        if self._low_waiters:
            self._low_waiters = [(f, t) for f, t in self._low_waiters if not f.done()]
        return bool(self._high_waiters)

    def _check_watchdog(self):
        if self._owner is None:
            return
        now = time.monotonic()
        watchdog_threshold = getattr(self, "_watchdog_timeout", self.WATCHDOG_TIMEOUT_SEC)
        is_hung = self._acquired_at > 0.0 and (now - self._acquired_at > watchdog_threshold)
        is_dead = getattr(self._owner, "done", lambda: False)()
        if is_dead or is_hung:
            duration = f"{now - self._acquired_at:.1f}s" if self._acquired_at > 0 else "unknown"
            owner_desc = f"{self._owner}" if self._owner else "None"
            if self._owner_label:
                owner_desc = f"{owner_desc} label={self._owner_label!r}"
            stack_info = ""
            if self._owner and hasattr(self._owner, "get_stack"):
                try:
                    import traceback
                    frames = self._owner.get_stack()
                    if frames:
                        stack_info = "\n" + "".join(
                            "".join(traceback.format_stack(fr, limit=1)) for fr in frames[-10:]
                        )
                except Exception:
                    pass
            reason = "завершился (done)" if is_dead else f"удерживает замок > {watchdog_threshold:.0f}с ({duration})"
            logger.critical(
                f"🚨 [LAZY_LOCK] Принудительный сброс замка! Владелец {reason}: {owner_desc}{stack_info}"
            )
            self._depth = 0
            self._owner = None
            self._owner_label = None
            self._acquired_at = 0.0
            if self._lock and self._lock.locked():
                try:
                    self._lock.release()
                except RuntimeError:
                    pass
            self._wake_next()

    def _wake_next(self):
        while self._high_waiters:
            fut, task = self._high_waiters.pop(0)
            label = self._waiter_labels.pop(fut, None)
            if not fut.done():
                self._owner = task
                self._owner_label = label
                self._depth = 1
                self._acquired_at = time.monotonic()
                fut.set_result(True)
                return
        while self._low_waiters:
            fut, task = self._low_waiters.pop(0)
            label = self._waiter_labels.pop(fut, None)
            if not fut.done():
                self._owner = task
                self._owner_label = label
                self._depth = 1
                self._acquired_at = time.monotonic()
                fut.set_result(True)
                return

    async def acquire(self, timeout: float = None, priority: bool = False, owner_label: Optional[str] = None) -> bool:
        loop = self._ensure_loop()
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None

        # Реентерабельный повторный захват из той же таски
        if current is not None and self._owner is current:
            self._depth += 1
            if self._owner_label is None and owner_label:
                self._owner_label = owner_label
            return True

        self._check_watchdog()

        if self._owner is None:
            if self.has_pending_high_priority() and not priority:
                self._wake_next()
            else:
                self._owner = current
                self._owner_label = owner_label
                self._depth = 1
                self._acquired_at = time.monotonic()
                return True

        fut = loop.create_future()
        waiter_entry = (fut, current)
        if owner_label:
            self._waiter_labels[fut] = owner_label
        if priority:
            self._high_waiters.append(waiter_entry)
        else:
            self._low_waiters.append(waiter_entry)

        start_time = time.monotonic()
        try:
            while not fut.done():
                self._check_watchdog()
                if fut.done():
                    break
                elapsed = time.monotonic() - start_time
                if timeout is not None and elapsed >= timeout:
                    raise asyncio.TimeoutError()
                wait_chunk = 5.0
                if timeout is not None:
                    wait_chunk = min(wait_chunk, timeout - elapsed)
                try:
                    await asyncio.wait_for(asyncio.shield(fut), timeout=wait_chunk)
                except asyncio.TimeoutError:
                    pass
            return True
        except BaseException:
            if waiter_entry in self._high_waiters:
                self._high_waiters.remove(waiter_entry)
            if waiter_entry in self._low_waiters:
                self._low_waiters.remove(waiter_entry)
            self._waiter_labels.pop(fut, None)
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                self._owner = current
                self._owner_label = owner_label
                self._depth = 1
                self._acquired_at = time.monotonic()
                self.release()
            raise

    def release(self):
        self._ensure_loop()
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None

        if current is not None and self._owner is current:
            self._depth -= 1
            if self._depth <= 0:
                self._depth = 0
                self._owner = None
                self._owner_label = None
                self._acquired_at = 0.0
                if self._lock and self._lock.locked():
                    try:
                        self._lock.release()
                    except RuntimeError:
                        pass
                self._wake_next()
        elif self._owner is None or getattr(self._owner, "done", lambda: False)():
            self._depth = 0
            self._owner = None
            self._owner_label = None
            self._acquired_at = 0.0
            if self._lock and self._lock.locked():
                try:
                    self._lock.release()
                except RuntimeError:
                    pass
            self._wake_next()

    def prioritized(self, owner_label: Optional[str] = None):
        """Контекстный менеджер для приоритетного захвата замка."""
        return _PrioritizedLockContext(self, owner_label=owner_label)

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.is_owned_by_current_task():
            self.release()


class _PrioritizedLockContext:
    def __init__(self, lock: LazyLock, owner_label: Optional[str] = None):
        self._lock = lock
        self._owner_label = owner_label

    async def __aenter__(self):
        await self._lock.acquire(priority=True, owner_label=self._owner_label)
        return self._lock

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._lock.is_owned_by_current_task():
            self._lock.release()


def has_pending_high_priority() -> bool:
    """Глобальный хелпер: проверяет наличие ожидающих высокоприоритетных запросов к БД."""
    fn = getattr(db_lock, "has_pending_high_priority", None)
    return fn() if callable(fn) else False

# ГАРАНТИЯ БЕЗОПАСНОСТИ:
# Этот замок (Lock) не даст боту и сайту одновременно пытаться пересоздать подключение.
_reconnect_lock = LazyLock()

# Глобальный замок для синхронизации задач внутри одного процесса (Task-Safety).
# Обязателен при использовании ручных транзакций (BEGIN IMMEDIATE),
# чтобы задачи не вклинивались в чужие транзакции.
db_lock = LazyLock()

async def get_pool():
    """
    Возвращает активное соединение.
    Thread-Safe: безопасен для одновременной работы бота и сайта.
    """
    global _db_connection

    # 1. Быстрая проверка (Optimistic check)
    if _db_connection is not None:
        try:
            # Проверяем внутренний флаг aiosqlite, жив ли поток
            if _db_connection._running and _db_connection._conn:
                return _db_connection
        except Exception:
            import traceback; traceback.print_exc() # Если проверка не удалась, идем на восстановление

    # 2. Если соединения нет или оно мертвое — входим в режим восстановления
    async with _reconnect_lock:
        # Повторная проверка внутри замка
        if _db_connection is not None:
            try:
                if _db_connection._running and _db_connection._conn:
                    return _db_connection
            except Exception:
                import traceback; traceback.print_exc()
            print("[DB] Reconnecting to database...")

        # 3. Аккуратное закрытие старого трупа (если есть)
        if _db_connection:
            try:
                await _db_connection.close()
            except Exception:
                import traceback; traceback.print_exc()
            _db_connection = None

        retries = 3
        for attempt in range(retries):
            try:
                # isolation_level=None ОТКЛЮЧАЕТ неявные транзакции.
                # Теперь мы обязаны сами писать BEGIN/COMMIT, но получаем полный контроль
                # и возможность использовать BEGIN IMMEDIATE для предотвращения дедлоков.
                conn = await aiosqlite.connect(DB_NAME, timeout=30.0, isolation_level=None)

                await conn.execute("PRAGMA busy_timeout = 15000;")
                await conn.execute("PRAGMA journal_mode=WAL;")
                await conn.execute("PRAGMA synchronous = NORMAL;")
                await conn.execute("PRAGMA temp_store = MEMORY;")
                mmap_bytes = max(0, int(os.getenv("BOT_SQLITE_MMAP_BYTES", "67108864")))
                cache_kb = max(1024, abs(int(os.getenv("BOT_SQLITE_CACHE_KB", "16384"))))
                await conn.execute(f"PRAGMA mmap_size = {mmap_bytes};")
                await conn.execute(f"PRAGMA cache_size = -{cache_kb};")

                await conn.execute("PRAGMA foreign_keys = ON;")
                await conn.execute("PRAGMA wal_autocheckpoint=500;")
                journal_size_limit = max(-1, int(os.getenv("BOT_SQLITE_JOURNAL_SIZE_LIMIT_BYTES", "16777216")))
                await conn.execute(f"PRAGMA journal_size_limit = {journal_size_limit};")
                # Нет await conn.commit(), так как мы в режиме autocommit (isolation_level=None)

                _db_connection = conn
                print(f"[DB] Connected successfully (attempt {attempt+1}, isolation_level=None)")
                return _db_connection
            except Exception as e:
                if "Production DB / Bot access forbidden" in str(e):
                    raise e
                print(f"[DB] Retry {attempt+1}/{retries} failed: {e}")
                if attempt < retries - 1:
                    await asyncio.sleep(2)  # Backoff перед retry
                else:
                    print(f"[DB] CRITICAL ERROR: {e}")
                    raise e

        return _db_connection

async def create_pool():
    """Алиас для инициализации, использует ту же безопасную логику."""
    return await get_pool()

_wal_checkpoint_lock = None
_wal_checkpoint_lock_loop = None
_VALID_WAL_CHECKPOINT_MODES = frozenset({"PASSIVE", "FULL", "RESTART", "TRUNCATE"})
WAL_LARGE_CHECKPOINT_THRESHOLD_MB: float = 20.0


def _is_sqlite_lock_error(exc: BaseException) -> bool:
    err_l = str(exc).lower()
    return ("locked" in err_l) or ("busy" in err_l)


def _is_sqlite_interrupted_error(exc: BaseException) -> bool:
    return "interrupted" in str(exc).lower()


async def recycle_interrupted_connection(broken_conn=None) -> bool:
    """Closes and clears the shared singleton connection when stuck in SQLite interrupted state."""
    global _db_connection
    async with _reconnect_lock:
        current = _db_connection
        if current is None:
            return False
        if broken_conn is not None and current is not broken_conn:
            return False
        logger.critical(
            "🚨 [DB_POOL] Detected sticky SQLite 'interrupted' state on shared connection; "
            "closing and recycling DB connection."
        )
        _db_connection = None
        try:
            await asyncio.wait_for(current.close(), timeout=3.0)
        except Exception as close_err:
            logger.warning("[DB_POOL] Error closing interrupted connection: %s", close_err)
        try:
            is_alive_fn = getattr(current, "is_alive", None)
            if callable(is_alive_fn) and not asyncio.iscoroutinefunction(is_alive_fn):
                alive = is_alive_fn()
                if alive and not asyncio.iscoroutine(alive):
                    await asyncio.wait_for(asyncio.to_thread(current.join, 1.5), timeout=2.0)
        except Exception:
            pass
        return True


def _get_wal_size_mb(db_path: str | None = None) -> float:
    path = str(db_path or DB_NAME or "")
    if not path:
        return 0.0
    try:
        return os.path.getsize(f"{path}-wal") / (1024 * 1024)
    except OSError:
        return 0.0


def _get_wal_checkpoint_lock() -> asyncio.Lock:
    """Возвращает модульный loop-aware asyncio.Lock для сериализации WAL-чекпоинтов."""
    global _wal_checkpoint_lock, _wal_checkpoint_lock_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _wal_checkpoint_lock is None or (loop is not None and _wal_checkpoint_lock_loop is not loop):
        _wal_checkpoint_lock = asyncio.Lock()
        _wal_checkpoint_lock_loop = loop
    return _wal_checkpoint_lock


def _interrupt_sqlite_connection(conn) -> None:
    """Прерывает зависший SQLite-запрос через thread-safe sqlite3.Connection.interrupt()."""
    if conn is None:
        return
    raw_conn = getattr(conn, "_conn", None)
    interrupt_fn = getattr(raw_conn, "interrupt", None)
    if callable(interrupt_fn):
        try:
            interrupt_fn()
        except Exception:
            pass


def _run_private_wal_checkpoint(db_path: str, mode: str, busy_ms: int, holder: dict) -> tuple[bool, object]:
    """Executes PRAGMA wal_checkpoint on an isolated connection so shared cursors are never interrupted."""
    priv_conn = sqlite3.connect(db_path, timeout=max(0.1, busy_ms / 1000.0), isolation_level=None)
    holder["conn"] = priv_conn
    try:
        priv_conn.execute(f"PRAGMA busy_timeout = {int(max(100, busy_ms))};")
        cur = priv_conn.execute(f"PRAGMA wal_checkpoint({mode});")
        try:
            row = cur.fetchone()
        finally:
            cur.close()
        return True, row
    finally:
        holder["conn"] = None
        try:
            priv_conn.close()
        except Exception:
            pass


async def run_wal_checkpoint(
    db=None,
    mode: str = "PASSIVE",
    timeout: float = 5.0,
    skip_if_busy: bool = False,
    max_retries: int = 3,
    base_delay: float = 0.25,
) -> tuple[bool, object]:
    """
    Сериализованный запуск PRAGMA wal_checkpoint(<mode>) с финализацией курсора,
    защитой от наложения чекпоинтов и backoff при locked/busy.
    Для общего singleton-соединения _db_connection на файловой БД использует изолированное
    короткоживущее соединение, чтобы таймаут никогда не вызывал sqlite3.interrupt() на
    рабочем соединении бота (открытые курсоры иначе навсегда залипают в OperationalError: interrupted).
    Возвращает (completed_without_error, row_or_none).
    """
    safe_mode = str(mode or "PASSIVE").upper()
    if safe_mode not in _VALID_WAL_CHECKPOINT_MODES:
        safe_mode = "PASSIVE"

    # Never attempt a WAL checkpoint inside an active write transaction of the current task.
    if _task_tx_depth.get(0) > 0:
        logger.debug("[DB] WAL Checkpoint (%s) skipped inside active transaction.", safe_mode)
        return False, None

    ckpt_lock = _get_wal_checkpoint_lock()
    if skip_if_busy and ckpt_lock.locked():
        return False, None

    conn = db or _db_connection
    if conn is None:
        return True, None

    is_shared_conn = conn is _db_connection
    is_real_sqlite = isinstance(getattr(conn, "_conn", None), sqlite3.Connection)
    db_path = str(DB_NAME or "")
    use_private_conn = (
        is_shared_conn
        and is_real_sqlite
        and bool(db_path)
        and db_path != ":memory:"
        and not db_path.startswith("file::memory:")
        and os.path.exists(db_path)
    )

    deadline = time.monotonic() + max(0.05, float(timeout))
    attempts = max(1, int(max_retries))
    acquired_ckpt = False
    acquired_db_lock = False
    priv_holder: dict = {"conn": None}
    try:
        if skip_if_busy:
            if ckpt_lock.locked():
                return False, None
            await ckpt_lock.acquire()
            acquired_ckpt = True
        else:
            remaining = max(0.01, deadline - time.monotonic())
            await asyncio.wait_for(ckpt_lock.acquire(), timeout=remaining)
            acquired_ckpt = True

        last_lock_err: BaseException | None = None
        for attempt in range(attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0.01:
                raise asyncio.TimeoutError()

            try:
                if use_private_conn:
                    busy_ms = int(min(1000, max(100, remaining * 500)))
                    ok, row = await asyncio.wait_for(
                        asyncio.to_thread(_run_private_wal_checkpoint, db_path, safe_mode, busy_ms, priv_holder),
                        timeout=remaining,
                    )
                    return ok, row

                acquired_db_lock = False

                async def _do_exec():
                    nonlocal acquired_db_lock
                    async with db_lock:
                        acquired_db_lock = True
                        async with conn.execute(f"PRAGMA wal_checkpoint({safe_mode});") as cursor:
                            return await cursor.fetchone()

                row = await asyncio.wait_for(_do_exec(), timeout=remaining)
                return True, row
            except (asyncio.TimeoutError, TimeoutError):
                raise
            except Exception as e:
                if _is_sqlite_interrupted_error(e) and is_shared_conn and not use_private_conn:
                    await recycle_interrupted_connection(conn)
                    return False, None
                if _is_sqlite_lock_error(e):
                    last_lock_err = e
                    logger.debug(
                        "[DB] WAL Checkpoint (%s) transient lock (attempt %d/%d): %s",
                        safe_mode, attempt + 1, attempts, e,
                    )
                    if attempt < attempts - 1:
                        remaining_after = deadline - time.monotonic()
                        delay = min(max(0.02, float(base_delay) * (2 ** attempt)), max(0.0, remaining_after - 0.02))
                        if delay > 0.0:
                            await asyncio.sleep(delay)
                            continue
                    if safe_mode == "TRUNCATE" and not skip_if_busy:
                        logger.info("[DB] WAL Checkpoint (TRUNCATE) deferred due to active lock: %s", e)
                    else:
                        logger.debug("[DB] WAL Checkpoint (%s) skipped due to active lock: %s", safe_mode, e)
                    return False, None
                raise

        if last_lock_err is not None:
            logger.debug("[DB] WAL Checkpoint (%s) exhausted retries on lock: %s", safe_mode, last_lock_err)
        return False, None
    except (asyncio.TimeoutError, TimeoutError):
        priv_conn = priv_holder.get("conn")
        if priv_conn is not None:
            try:
                priv_conn.interrupt()
            except Exception:
                pass
        elif acquired_ckpt and acquired_db_lock and not is_shared_conn:
            _interrupt_sqlite_connection(conn)
        logger.warning("[DB] WAL Checkpoint (%s) timed out after %.1fs (private=%s)", safe_mode, timeout, use_private_conn)
        return False, None
    except Exception as e:
        if _is_sqlite_lock_error(e):
            logger.debug("[DB] WAL Checkpoint (%s) deferred on lock: %s", safe_mode, e)
        else:
            logger.warning(f"[DB] WAL Checkpoint ({safe_mode}) error: {e}")
        return False, None
    finally:
        if acquired_ckpt and ckpt_lock.locked():
            ckpt_lock.release()


async def wal_checkpoint_truncate(db=None, timeout: float = 5.0) -> bool:
    """
    Принутельный асинхронный сброс всех данных из WAL в основной файл базы данных
    и усечение WAL-файла до 0 байт (PRAGMA wal_checkpoint(TRUNCATE)).
    Защищен таймаутом timeout (по умолчанию 5.0с) и сериализацией WAL-чекпоинтов.
    """
    conn = db or _db_connection
    if conn is None:
        return True
    ok, row = await run_wal_checkpoint(conn, mode="TRUNCATE", timeout=timeout, skip_if_busy=False)
    if not ok:
        return False
    if row:
        busy, log_frames, ckpt_frames = row
        print(f"[DB] WAL Checkpoint (TRUNCATE): Busy={busy}, Log={log_frames}, Checkpointed={ckpt_frames}")
        return busy == 0
    return True


async def close_pool():
    """Безопасное закрытие при выключении бота с обязательным TRUNCATE чекпоинтом."""
    global _db_connection
    async with _reconnect_lock:
        if _db_connection:
            conn = _db_connection
            try:
                try:
                    db_path = str(DB_NAME or "")
                    is_real_sqlite = isinstance(getattr(conn, "_conn", None), sqlite3.Connection)
                    if is_real_sqlite and db_path and db_path != ":memory:" and not db_path.startswith("file::memory:") and os.path.exists(db_path):
                        priv_holder: dict = {"conn": None}
                        try:
                            await asyncio.wait_for(
                                asyncio.to_thread(_run_private_wal_checkpoint, db_path, "TRUNCATE", 1000, priv_holder),
                                timeout=3.0,
                            )
                            print("[DB] WAL checkpoint (TRUNCATE) completed successfully before close.")
                        except (asyncio.TimeoutError, TimeoutError):
                            p = priv_holder.get("conn")
                            if p is not None:
                                try:
                                    p.interrupt()
                                except Exception:
                                    pass
                            print("[DB] WAL checkpoint on close timed out after 3.0s, proceeding to close.")
                    else:
                        await asyncio.wait_for(conn.execute("PRAGMA wal_checkpoint(TRUNCATE);"), timeout=3.0)
                        print("[DB] WAL checkpoint (TRUNCATE) completed successfully before close.")
                except (asyncio.TimeoutError, TimeoutError):
                    print("[DB] WAL checkpoint on close timed out after 3.0s, proceeding to close.")
                except Exception as ckpt_e:
                    print(f"[DB] WAL checkpoint on close error: {ckpt_e}")
                await conn.close()
                is_alive_fn = getattr(conn, "is_alive", None)
                if callable(is_alive_fn) and not asyncio.iscoroutinefunction(is_alive_fn):
                    try:
                        alive = is_alive_fn()
                        if alive and not asyncio.iscoroutine(alive):
                            await asyncio.wait_for(asyncio.to_thread(conn.join, 2.0), timeout=2.5)
                    except Exception:
                        pass
                print("[DB] Connection closed successfully.")
            except Exception as e:
                print(f"[DB] Close error: {e}")
            finally:
                _db_connection = None

async def db_sleep(delay: float):
    """Безопасный sleep для отпускания db_lock во время ожидания (не отпускает внутри активной транзакции)."""
    saved_depth = 0
    is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
    if is_owned_fn and is_owned_fn():
        if _task_tx_depth.get(0) > 0:
            logger.warning(
                f"[DB_POOL] db_sleep({delay:.3f}s) called inside active db_transaction "
                f"(depth={_task_tx_depth.get(0)}); keeping db_lock held to prevent foreign ROLLBACK."
            )
            await asyncio.sleep(delay)
            return
        try:
            saved_depth = getattr(db_lock, "_depth", 1)
            db_lock._depth = 0
            db_lock._owner = None
            db_lock._acquired_at = 0.0
            if hasattr(db_lock, "_wake_next"):
                db_lock._wake_next()
            elif db_lock._lock and db_lock._lock.locked():
                try:
                    db_lock._lock.release()
                except RuntimeError:
                    pass
        except RuntimeError:
            saved_depth = 0
    try:
        await asyncio.sleep(delay)
    finally:
        if saved_depth > 0:
            cancelled_exc: BaseException | None = None
            reacquired = False
            for _ in range(3):
                try:
                    await db_lock.acquire(priority=True)
                    reacquired = True
                    break
                except asyncio.CancelledError as ce:
                    cancelled_exc = ce
            if reacquired and callable(is_owned_fn) and is_owned_fn():
                db_lock._depth = saved_depth
            if cancelled_exc is not None:
                raise cancelled_exc


async def reset_orphaned_transaction(db=None) -> bool:
    """
    Проверяет наличие зависшей/осиротевшей транзакции на соединении и принудительно
    сбрасывает её через ROLLBACK.
    Учитывает, что при isolation_level=None свойство conn.in_transaction может быть False
    даже при незавершенной активной транзакции в SQLite.
    Возвращает True, если был выполнен ROLLBACK.
    """
    conn = db or _db_connection
    if not conn:
        return False
    try:
        await conn.execute("ROLLBACK")
        logger.warning("🔄 [DB_POOL] Успешно сброшена зависшая транзакция на соединении через ROLLBACK.")
        return True
    except Exception as e:
        err_msg = str(e).lower()
        if "interrupted" in err_msg:
            logger.error(f"❌ [DB_POOL] Ошибка сброса зависшей транзакции: {e}")
            if conn is _db_connection:
                await recycle_interrupted_connection(conn)
        elif "no transaction is active" not in err_msg and "cannot rollback" not in err_msg:
            logger.error(f"❌ [DB_POOL] Ошибка сброса зависшей транзакции: {e}")
    return False


class db_transaction:
    """
    Асинхронный контекстный менеджер для безопасного выполнения транзакций.
    - Автоматически захватывает db_lock (если текущая задача им еще не владеет).
    - Поддерживает приоритезацию (priority=True) для критических операций (create_post).
    - Защищает от дедлоков и утечек при отмене задач / таймаутах (shielded ROLLBACK).
    - Автоматически обнаруживает и откатывает (ROLLBACK) зависшие осиротевшие транзакции.
    - Предотвращает ошибки SQLite 'cannot start a transaction within a transaction'
      путем использования SAVEPOINT при вложенных транзакциях.
    - Поддерживает автоматический retry при sqlite3.OperationalError: database is locked / busy.
    - Гарантирует отсутствие 'cannot commit - no transaction is active' и 'cannot rollback'.
    - Корректно откатывает только свой savepoint при вложенной ошибке или всю транзакцию на верхнем уровне.
    """
    _sp_counter = 0

    def __init__(self, db=None, immediate: bool = True, max_retries: int = 5, base_delay: float = 0.1, priority: bool = False):
        self.db = db
        self.immediate = immediate
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.priority = priority
        self._is_nested = False
        self._savepoint_name = None
        self._lock_acquired = False
        self._tx_started = False

    async def __aenter__(self):
        is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
        is_owned = is_owned_fn() if callable(is_owned_fn) else False
        if not is_owned:
            try:
                await db_lock.acquire(priority=self.priority)
                self._lock_acquired = True
            except BaseException:
                if self._lock_acquired:
                    db_lock.release()
                    self._lock_acquired = False
                raise

        try:
            if self.db is None:
                self.db = await get_pool()

            depth = _task_tx_depth.get()
            if depth == 0:
                self._is_nested = False
                was_shared = (self.db is _db_connection)
                # Проверяем наличие осиротевшей транзакции от предыдущего отмененного таска
                await reset_orphaned_transaction(self.db)
                if was_shared and self.db is not _db_connection:
                    self.db = await get_pool()
            else:
                self._is_nested = True

            for attempt in range(self.max_retries):
                try:
                    if self._is_nested:
                        db_transaction._sp_counter += 1
                        self._savepoint_name = f"sp_{id(self)}_{db_transaction._sp_counter}"
                        await self.db.execute(f"SAVEPOINT {self._savepoint_name}")
                    else:
                        if self.immediate:
                            await self.db.execute("BEGIN IMMEDIATE")
                        else:
                            await self.db.execute("BEGIN")
                    self._tx_started = True
                    break
                except Exception as e:
                    err_str = str(e).lower()
                    if "cannot start a transaction within a transaction" in err_str:
                        logger.warning(
                            "⚠️ [DB_POOL] Обнаружена незакрытая транзакция при BEGIN IMMEDIATE (isolation_level=None). "
                            "Выполняем ROLLBACK и повторяем попытку..."
                        )
                        try:
                            await self.db.execute("ROLLBACK")
                        except Exception as rb_err:
                            logger.error(f"❌ [DB_POOL] Ошибка ROLLBACK при сбросе транзакции: {rb_err}")

                        if self._is_nested:
                            await self.db.execute(f"SAVEPOINT {self._savepoint_name}")
                        else:
                            if self.immediate:
                                await self.db.execute("BEGIN IMMEDIATE")
                            else:
                                await self.db.execute("BEGIN")
                        self._tx_started = True
                        break

                    if _is_sqlite_interrupted_error(e) and attempt < self.max_retries - 1 and not self._is_nested:
                        if self.db is _db_connection:
                            await recycle_interrupted_connection(self.db)
                            self.db = await get_pool()
                            continue
                    if ("locked" in err_str or "busy" in err_str) and attempt < self.max_retries - 1:
                        if self._lock_acquired:
                            db_lock.release()
                            self._lock_acquired = False
                        await asyncio.sleep(self.base_delay * (2 ** attempt))
                        if not is_owned:
                            await db_lock.acquire(priority=self.priority)
                            self._lock_acquired = True
                    else:
                        raise

            _task_tx_depth.set(depth + 1)
            return self.db
        except BaseException:
            # Если в __aenter__ случилась отмена задачи или ошибка ПОСЛЕ или ВО ВРЕМЯ попытки BEGIN / SAVEPOINT,
            # мы обязаны гарантировать откат через shielded ROLLBACK, чтобы соединение не осталось с зомби-транзакцией!
            if getattr(self, "db", None) is not None:
                async def _abort_enter():
                    try:
                        if self._is_nested and self._savepoint_name:
                            try:
                                await self.db.execute(f"ROLLBACK TO {self._savepoint_name}")
                                await self.db.execute(f"RELEASE {self._savepoint_name}")
                            except Exception:
                                pass
                        elif not self._is_nested:
                            try:
                                await self.db.execute("ROLLBACK")
                            except Exception:
                                pass
                    except BaseException:
                        pass
                try:
                    await asyncio.shield(_abort_enter())
                except BaseException:
                    pass
                self._tx_started = False

            # Гарантируем немедленное освобождение лока при любой ошибке или таймауте внутри __aenter__
            if self._lock_acquired:
                is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
                if callable(is_owned_fn) and is_owned_fn():
                    db_lock.release()
                self._lock_acquired = False
            raise

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        try:
            # ПРОВЕРКА ВЛАДЕНИЯ ЗАМКОМ:
            # Если сторожевой таймер (watchdog) сбросил замок из-за зависания (>20с),
            # мы больше не владеем соединением! Запрещено делать COMMIT или ROLLBACK,
            # иначе мы перезапишем или сломаем транзакцию нового владельца!
            is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
            is_owned = is_owned_fn() if callable(is_owned_fn) else False
            if not is_owned:
                logger.critical(
                    f"🚨 [DB_TRANSACTION] Сторожевой таймер сбросил замок у таски {asyncio.current_task()}! "
                    "Пропускаем COMMIT/ROLLBACK для предотвращения порчи данных нового владельца."
                )
                self._lock_acquired = False
                depth = _task_tx_depth.get()
                _task_tx_depth.set(max(0, depth - 1))
                if exc_type is None:
                    raise RuntimeError("Transaction lock was revoked by watchdog; transaction lost")
                return

            depth = _task_tx_depth.get()
            _task_tx_depth.set(max(0, depth - 1))

            if not self._tx_started:
                return

            if exc_type is not None:
                # Ошибка или отмена/таймаут - ОБЯЗАТЕЛЬНО выполняем ROLLBACK под shield!
                async def _do_rollback():
                    try:
                        if self._is_nested and self._savepoint_name:
                            try:
                                await self.db.execute(f"ROLLBACK TO {self._savepoint_name}")
                                await self.db.execute(f"RELEASE {self._savepoint_name}")
                            except Exception:
                                pass
                        else:
                            try:
                                await self.db.execute("ROLLBACK")
                            except Exception:
                                pass
                    except BaseException:
                        pass

                try:
                    await asyncio.shield(_do_rollback())
                except BaseException:
                    pass
            else:
                # Штатный выход - ОБЯЗАТЕЛЬНО под shield, чтобы внешняя отмена задачи во время COMMIT
                # не оставила зомби-транзакцию на соединении!
                commit_started = False

                async def _do_commit():
                    nonlocal commit_started
                    if self._is_nested and self._savepoint_name:
                        try:
                            await self.db.execute(f"RELEASE {self._savepoint_name}")
                        except Exception:
                            pass
                    else:
                        for commit_attempt in range(3):
                            try:
                                commit_started = True
                                await self.db.execute("COMMIT")
                                return
                            except Exception as commit_err:
                                err_msg = str(commit_err).lower()
                                if "statements in progress" in err_msg and commit_attempt < 2:
                                    commit_started = False
                                    logger.warning(f"⚠️ [DB_POOL] Statements in progress during COMMIT, retrying ({commit_attempt + 1}/3)...")
                                    await asyncio.sleep(0.05)
                                    continue
                                elif "cannot commit - no transaction is active" in err_msg or "no transaction is active" in err_msg or "cannot commit" in err_msg:
                                    logger.warning(f"⚠️ [DB_POOL] COMMIT skipped, no active transaction: {commit_err}")
                                    return
                                else:
                                    logger.error(f"❌ [DB_POOL] COMMIT failed: {commit_err}")
                                    try:
                                        await self.db.execute("ROLLBACK")
                                    except Exception:
                                        pass
                                    raise

                try:
                    await asyncio.shield(_do_commit())
                except BaseException:
                    # Do NOT fire a concurrent ROLLBACK while a shielded COMMIT is in flight
                    # (or after non-nested _do_commit already handled ROLLBACK on SQL error).
                    if not commit_started and not self._is_nested:
                        try:
                            await asyncio.shield(self.db.execute("ROLLBACK"))
                        except Exception:
                            pass
                    raise
        finally:
            if self._lock_acquired:
                is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
                if callable(is_owned_fn) and is_owned_fn():
                    db_lock.release()
                self._lock_acquired = False


async def execute_with_retry(func_or_coro, *args, max_retries: int = 5, base_delay: float = 0.1, **kwargs):
    """
    Выполняет асинхронную функцию или корутину с автоматическим повтором при блокировках SQLite
    (sqlite3.OperationalError: database is locked / busy) с экспоненциальным backoff.
    """
    for attempt in range(max_retries):
        try:
            if callable(func_or_coro):
                res = func_or_coro(*args, **kwargs)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    return await res
                return res
            return await func_or_coro
        except Exception as e:
            err_str = str(e).lower()
            if "interrupted" in err_str and attempt < max_retries - 1:
                await recycle_interrupted_connection()
                await db_sleep(base_delay * (2 ** attempt))
                continue
            if ("locked" in err_str or "busy" in err_str) and attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                await db_sleep(delay)
            else:
                raise


async def safe_begin_immediate(db, priority: bool = False, max_retries: int = 5, base_delay: float = 0.1) -> bool:
    """
    Безопасно начинает транзакцию BEGIN IMMEDIATE, если транзакция еще не активна.
    Возвращает True, если транзакция была начата этим вызовом, иначе False.
    Гарантирует владение db_lock текущей задачей и отслеживает глубину через _task_tx_depth.
    Защищен от утечек замка при ошибках/отменах и поддерживает retry при database is locked / busy.
    """
    if db is None:
        db = await get_pool()

    is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
    is_owned = is_owned_fn() if callable(is_owned_fn) else False
    lock_acquired = False
    if not is_owned:
        await db_lock.acquire(priority=priority)
        lock_acquired = True

    try:
        depth = _task_tx_depth.get()
        if depth > 0:
            if lock_acquired:
                db_lock.release()
            return False

        in_tx = getattr(db, "in_transaction", False)
        if not in_tx:
            conn = getattr(db, "_conn", None)
            if conn:
                in_tx = getattr(conn, "in_transaction", False)
        if in_tx:
            logger.warning("⚠️ [DB_POOL] safe_begin_immediate: обнаружена осиротевшая транзакция, сбрасываем...")
            was_shared = (db is _db_connection)
            await reset_orphaned_transaction(db)
            if was_shared and db is not _db_connection:
                db = await get_pool()

        for attempt in range(max_retries):
            try:
                await db.execute("BEGIN IMMEDIATE")
                _task_tx_depth.set(depth + 1)
                _task_safe_begin_acquired_lock.set(lock_acquired)
                return True
            except Exception as e:
                err_str = str(e).lower()
                if "cannot start a transaction within a transaction" in err_str:
                    logger.warning("⚠️ [DB_POOL] safe_begin_immediate: незакрытая транзакция, выполняем ROLLBACK и повторяем BEGIN IMMEDIATE...")
                    try:
                        await db.execute("ROLLBACK")
                    except Exception as rb_err:
                        if _is_sqlite_interrupted_error(rb_err) and db is _db_connection and attempt < max_retries - 1:
                            await recycle_interrupted_connection(db)
                            db = await get_pool()
                            continue
                    await db.execute("BEGIN IMMEDIATE")
                    _task_tx_depth.set(depth + 1)
                    _task_safe_begin_acquired_lock.set(lock_acquired)
                    return True
                if _is_sqlite_interrupted_error(e):
                    if db is _db_connection and attempt < max_retries - 1:
                        await recycle_interrupted_connection(db)
                        db = await get_pool()
                        continue
                    # Non-shared broken connection cannot be recycled in-place — fail fast instead of spinning.
                    raise
                if ("locked" in err_str or "busy" in err_str) and attempt < max_retries - 1:
                    if lock_acquired:
                        db_lock.release()
                        lock_acquired = False
                    await asyncio.sleep(base_delay * (2 ** attempt))
                    if not is_owned:
                        await db_lock.acquire(priority=priority)
                        lock_acquired = True
                else:
                    raise
    except BaseException:
        if lock_acquired:
            is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
            if callable(is_owned_fn) and is_owned_fn():
                db_lock.release()
        raise


async def safe_commit(db, started_by_caller: bool = True):
    """
    Безопасно фиксирует транзакцию, если она активна и была начата данным контекстом.
    Корректно обновляет _task_tx_depth под защитой asyncio.shield.
    """
    if not started_by_caller or db is None:
        return
    depth = _task_tx_depth.get()
    if depth > 1:
        _task_tx_depth.set(depth - 1)
        return

    is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
    is_owned = is_owned_fn() if callable(is_owned_fn) else False
    if not is_owned:
        logger.warning("[DB_POOL] safe_commit: lock is no longer owned by current task, skipping COMMIT.")
        _task_tx_depth.set(0)
        _task_safe_begin_acquired_lock.set(None)
        return

    async def _do_commit():
        try:
            await db.execute("COMMIT")
        except Exception as e:
            err_msg = str(e).lower()
            if "no transaction is active" in err_msg or "cannot commit" in err_msg:
                logger.warning(f"[DB_POOL] safe_commit: skipped, no active transaction: {e}")
            else:
                logger.error(f"[DB_POOL] safe_commit failed, rolling back: {e}")
                try:
                    await db.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    try:
        await asyncio.shield(_do_commit())
    finally:
        acquired_by_begin = _task_safe_begin_acquired_lock.get()
        _task_safe_begin_acquired_lock.set(None)
        _task_tx_depth.set(max(0, depth - 1))
        if depth <= 1 and acquired_by_begin is not False:
            if callable(is_owned_fn) and is_owned_fn():
                db_lock.release()


async def safe_rollback(db, started_by_caller: bool = True):
    """
    Безопасно откатывает транзакцию, если она активна и была начата данным контекстом.
    Корректно обновляет _task_tx_depth под защитой asyncio.shield.
    """
    if not started_by_caller or db is None:
        return
    depth = _task_tx_depth.get()
    if depth > 1:
        _task_tx_depth.set(depth - 1)
        return

    is_owned_fn = getattr(db_lock, "is_owned_by_current_task", None)
    is_owned = is_owned_fn() if callable(is_owned_fn) else False
    if not is_owned:
        logger.warning("[DB_POOL] safe_rollback: lock is no longer owned by current task, skipping ROLLBACK.")
        _task_tx_depth.set(0)
        _task_safe_begin_acquired_lock.set(None)
        return

    async def _do_rollback():
        try:
            await db.execute("ROLLBACK")
        except Exception:
            pass

    try:
        await asyncio.shield(_do_rollback())
    finally:
        acquired_by_begin = _task_safe_begin_acquired_lock.get()
        _task_safe_begin_acquired_lock.set(None)
        _task_tx_depth.set(max(0, depth - 1))
        if depth <= 1 and acquired_by_begin is not False:
            if callable(is_owned_fn) and is_owned_fn():
                db_lock.release()


async def sqlite_wal_checkpoint_task(
    interval_seconds: int = 600,
    checkpoint_timeout: float = 5.0,
    large_wal_mb: float = WAL_LARGE_CHECKPOINT_THRESHOLD_MB,
):
    """
    Периодическая фоновая задача сброса SQLite WAL в основной файл базы данных.
    - Раз в interval_seconds выполняет PRAGMA wal_checkpoint(PASSIVE).
    - Дополнительно проверяет размер WAL раз в 60с и запускает PASSIVE при превышении large_wal_mb (>20 MB)
      вне активных пишущих транзакций.
    - В ночные часы (03:00 - 06:00) выполняет PRAGMA wal_checkpoint(TRUNCATE) для усечения WAL-файла.
    - Защищена жестким asyncio.wait_for (по умолчанию 5.0с), чтобы никогда не блокировать event loop.
    """
    import logging
    from datetime import datetime
    wal_logger = logging.getLogger("wal_checkpoint")
    elapsed_since_regular = 0.0
    poll_step = float(interval_seconds) if interval_seconds < 60 else min(60.0, float(interval_seconds))
    large_wal_cooldown_sec = min(300.0, float(interval_seconds))
    last_large_ckpt_at = 0.0
    last_large_wal_mb = 0.0

    while True:
        try:
            await asyncio.sleep(poll_step)
            elapsed_since_regular += poll_step
            db = await get_pool()
            if not db:
                continue

            wal_mb = _get_wal_size_mb()
            if wal_mb < large_wal_mb:
                last_large_ckpt_at = 0.0
                last_large_wal_mb = 0.0
            now_mono = time.monotonic()
            large_wal_due = (
                wal_mb >= large_wal_mb
                and not db_lock.locked()
                and not has_pending_high_priority()
                and _task_tx_depth.get(0) == 0
                and (
                    last_large_ckpt_at == 0.0
                    or (now_mono - last_large_ckpt_at) >= large_wal_cooldown_sec
                    or wal_mb >= (last_large_wal_mb + 5.0)
                )
            )
            regular_due = elapsed_since_regular >= float(interval_seconds)
            if not regular_due and not large_wal_due:
                continue

            if _get_wal_checkpoint_lock().locked():
                continue

            if regular_due:
                elapsed_since_regular = 0.0
                current_hour = datetime.now().hour
                is_night_time = 3 <= current_hour < 6
                mode = "TRUNCATE" if is_night_time else "PASSIVE"
                effective_timeout = checkpoint_timeout
            else:
                mode = "PASSIVE"
                effective_timeout = max(checkpoint_timeout, 5.0)
                last_large_ckpt_at = now_mono
                last_large_wal_mb = wal_mb

            ok, row = await run_wal_checkpoint(
                db,
                mode=mode,
                timeout=effective_timeout,
                skip_if_busy=True,
            )
            if ok:
                if row:
                    busy, log_frames, ckpt_frames = row
                    if busy == 0 and log_frames == ckpt_frames and wal_mb >= large_wal_mb:
                        last_large_ckpt_at = time.monotonic()
                        last_large_wal_mb = wal_mb
                    wal_logger.info(
                        f"💾 [WAL Checkpoint] Mode={mode}, Busy={busy}, Log={log_frames}, Checkpointed={ckpt_frames}, WalMB={wal_mb:.2f}"
                    )
            elif mode == "TRUNCATE":
                wal_logger.debug(f"[WAL Checkpoint] Mode={mode} deferred after {effective_timeout}s, trying PASSIVE.")
                fb_ok, _ = await run_wal_checkpoint(db, mode="PASSIVE", timeout=2.0, skip_if_busy=True)
                if fb_ok:
                    wal_logger.info("💾 [WAL Checkpoint] Fallback PASSIVE completed successfully.")

        except asyncio.CancelledError:
            break
        except Exception as e:
            if _is_sqlite_lock_error(e):
                wal_logger.debug("[WAL Checkpoint] Deferred on transient lock: %s", e)
            else:
                wal_logger.warning(f"⚠️ [WAL Checkpoint] Error during checkpoint: {e}")
            await asyncio.sleep(30)

