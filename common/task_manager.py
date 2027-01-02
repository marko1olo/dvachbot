import asyncio
import errno
import logging
import sys
import weakref
from typing import Set, Any, Optional

_EXPECTED_WINERRORS = frozenset((10022, 10038, 10053, 10054, 10057, 10058))
_EXPECTED_ERRNOS = frozenset(
    getattr(errno, name)
    for name in ("ECONNRESET", "ECONNABORTED", "EPIPE", "ENOTCONN", "EBADF")
    if hasattr(errno, name)
)


def _is_expected_proactor_disconnect(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in _EXPECTED_WINERRORS:
            return True
        if getattr(exc, "errno", None) in _EXPECTED_ERRNOS:
            return True
        return False
    if isinstance(exc, ValueError):
        low = str(exc).lower()
        return any(tok in low for tok in ("closed pipe", "closed socket", "closed file"))
    return False

_background_tasks: Set[asyncio.Task] = set()
_tracked_http_clients: weakref.WeakSet[Any] = weakref.WeakSet()

logger = logging.getLogger("task_manager")


class ProactorNoiseFilter(logging.Filter):
    """
    Suppresses noisy WinError 10054 / ConnectionResetError / closed pipe
    transport noise emitted by asyncio default logger on Windows without
    swallowing unrelated errors that merely mention _ProactorBasePipeTransport.
    """
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        exc_text = ""
        if record.exc_info and record.exc_info[0] is not None:
            exc_type = record.exc_info[0]
            exc_val = record.exc_info[1]
            exc_text = f"{exc_type.__name__}: {exc_val}"
        combined = f"{msg}\n{exc_text}" if exc_text else msg

        # Never suppress leaked task exceptions — those indicate missing error handling.
        if "Task exception was never retrieved" in msg:
            return True

        if (
            "WinError 10054" in combined
            or "ConnectionResetError" in combined
            or "I/O operation on closed pipe" in combined
        ):
            return False

        if "_ProactorBasePipeTransport" in msg or "_call_connection_lost" in msg:
            if any(
                tok in combined
                for tok in ("WinError 10053", "WinError 10058", "BrokenPipeError", "ConnectionAbortedError")
            ):
                return False
            if (
                "Exception in callback" in msg
                and not exc_text
                and "Error" not in msg
                and "Exception:" not in msg
            ):
                return False

        return True


def install_proactor_safety_net() -> bool:
    """
    On Windows (ProactorEventLoop), abrupt socket disconnection by remote hosts
    (Telegram, Groq, Gemini, Edge-TTS) causes ConnectionResetError (WinError 10054)
    inside _ProactorBasePipeTransport._call_connection_lost when calling self._sock.shutdown().
    In Python on Windows, this unhandled exception aborts self._sock.close() and leaks
    the socket handle until GC, where __del__ then raises ValueError: I/O operation on closed pipe.
    
    This function installs a defensive patch around _ProactorBasePipeTransport._call_connection_lost
    and __del__ to ensure graceful socket cleanup without uncaught callback crashes.
    """
    if sys.platform != "win32":
        return False
    try:
        import asyncio.proactor_events as pe

        orig_call_connection_lost = pe._ProactorBasePipeTransport._call_connection_lost
        if not getattr(orig_call_connection_lost, "_is_proactor_safety_patched", False):
            def _patched_call_connection_lost(self, exc):
                try:
                    orig_call_connection_lost(self, exc)
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError, ValueError) as caught:
                    if not _is_expected_proactor_disconnect(caught):
                        logger.error(
                            "Unexpected error in _ProactorBasePipeTransport._call_connection_lost: %s: %s",
                            type(caught).__name__, caught,
                            exc_info=caught,
                        )
                        raise
                    try:
                        if hasattr(self, "_sock") and self._sock is not None:
                            self._sock.close()
                            self._sock = None
                    except Exception as close_err:
                        logger.debug("Ignoring socket close error during connection_lost cleanup: %s", close_err)
                    if hasattr(self, "_server") and self._server is not None:
                        try:
                            self._server._detach(self)
                            self._server = None
                        except Exception as detach_err:
                            logger.debug("Ignoring server detach error during connection_lost cleanup: %s", detach_err)
                    self._called_connection_lost = True

            _patched_call_connection_lost._is_proactor_safety_patched = True
            pe._ProactorBasePipeTransport._call_connection_lost = _patched_call_connection_lost

        orig_del = pe._ProactorBasePipeTransport.__del__
        if not getattr(orig_del, "_is_proactor_safety_patched", False):
            def _patched_del(self, _warn=None):
                try:
                    if _warn is not None:
                        orig_del(self, _warn)
                    else:
                        orig_del(self)
                except (ValueError, OSError, AttributeError) as caught:
                    if _is_expected_proactor_disconnect(caught):
                        return
                    if isinstance(caught, AttributeError) and any(
                        tok in str(caught) for tok in ("_sock", "_closed", "_closing", "_loop")
                    ):
                        return
                    raise

            _patched_del._is_proactor_safety_patched = True
            pe._ProactorBasePipeTransport.__del__ = _patched_del

        asyncio_logger = logging.getLogger("asyncio")
        if not any(isinstance(f, ProactorNoiseFilter) for f in asyncio_logger.filters):
            asyncio_logger.addFilter(ProactorNoiseFilter())
        return True
    except Exception as e:
        logger.warning("Could not install Windows Proactor safety net: %s", e, exc_info=True)
        return False


# Auto-install on Windows on import
if sys.platform == "win32":
    install_proactor_safety_net()


def _on_task_done(task: asyncio.Task) -> None:
    """
    Снимает ссылку на завершённую задачу и ОБЯЗАТЕЛЬНО забирает исключение.
    Логирует ожидаемые разрывы сокетов (WinError 10054 / reset by peer) как warning,
    а реальные сбои выполнения — как error.
    """
    _background_tasks.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        exc_type_name = type(exc).__name__
        is_conn_drop = isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))
        if not is_conn_drop:
            if exc_type_name in ("ServerDisconnectedError", "ClientOSError", "RemoteProtocolError", "IncompleteReadError"):
                is_conn_drop = True
            elif isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054, 10058):
                is_conn_drop = True

        if is_conn_drop:
            logger.warning(
                "Фоновая задача %r прервана из-за разрыва соединения (%s): %s",
                task.get_name(), exc_type_name, exc,
            )
        else:
            logger.error(
                "Фоновая задача %r завершилась с ошибкой: %s: %s",
                task.get_name(), exc_type_name, exc,
                exc_info=exc,
            )


def _derive_name(coro: Any) -> Optional[str]:
    qualname = getattr(coro, "__qualname__", None)
    if qualname:
        return qualname
    code = getattr(coro, "cr_code", None)
    return getattr(code, "co_name", None)


async def _wrap_awaitable(awaitable: Any) -> Any:
    return await awaitable


def _is_http_client_closed(client: Any) -> bool:
    try:
        if getattr(client, "closed", False) is True:
            return True
        if getattr(client, "is_closed", False) is True:
            return True
    except Exception as e:
        logger.debug("Could not inspect closed state for HTTP client %r: %s", client, e)
    return False


def prune_done_tasks() -> int:
    """
    Defensive sweep for any completed tasks still present in _background_tasks
    and any already-closed clients in _tracked_http_clients.
    """
    done = [t for t in list(_background_tasks) if t.done()]
    for t in done:
        _background_tasks.discard(t)
    closed_clients = [c for c in list(_tracked_http_clients) if _is_http_client_closed(c)]
    for c in closed_clients:
        _tracked_http_clients.discard(c)
    return len(done)


def get_task_manager_stats() -> dict:
    done_cnt = sum(1 for t in list(_background_tasks) if t.done())
    return {
        "background_tasks": len(_background_tasks),
        "done_background_tasks": done_cnt,
        "tracked_http_clients": len(_tracked_http_clients),
    }


def register_http_client(client: Any) -> None:
    """
    Register an httpx.AsyncClient or aiohttp.ClientSession to be closed
    gracefully when close_all_tasks() is called during shutdown.
    """
    if client is not None:
        closed_clients = [c for c in list(_tracked_http_clients) if _is_http_client_closed(c)]
        for c in closed_clients:
            _tracked_http_clients.discard(c)
        try:
            _tracked_http_clients.add(client)
        except TypeError:
            pass


def unregister_http_client(client: Any) -> None:
    """
    Unregister an HTTP client that was already closed.
    """
    _tracked_http_clients.discard(client)


async def close_tracked_http_clients() -> None:
    """
    Gracefully close all registered HTTP clients and sessions, followed by
    Windows Proactor event loop drain (await asyncio.sleep(0.250)).
    """
    clients = list(_tracked_http_clients)
    _tracked_http_clients.clear()

    for client in clients:
        try:
            # 1. aiohttp ClientSession (identified by .closed property and .close())
            if hasattr(client, "closed") and hasattr(client, "close") and callable(client.close):
                if not getattr(client, "closed", False):
                    res = client.close()
                    if asyncio.iscoroutine(res):
                        await res
                connector = getattr(client, "connector", None) or getattr(client, "_connector", None)
                if connector and not getattr(connector, "closed", False):
                    c_res = connector.close()
                    if asyncio.iscoroutine(c_res):
                        await c_res
            # 2. httpx.AsyncClient (identified by .aclose())
            elif hasattr(client, "aclose") and callable(client.aclose):
                if not getattr(client, "is_closed", False):
                    await client.aclose()
            # 3. Generic client with close()
            elif hasattr(client, "close") and callable(client.close):
                if not getattr(client, "is_closed", False) and not getattr(client, "closed", False):
                    res = client.close()
                    if asyncio.iscoroutine(res):
                        await res
        except Exception as e:
            logger.warning(f"Error closing tracked HTTP client {client!r}: {e}")

    await asyncio.sleep(0.250)


def spawn_task(coro: Any, name: Optional[str] = None) -> asyncio.Task:
    """
    Creates an asyncio Task and retains a hard reference to it
    until it completes, preventing accidental GC during heavy load.
    Supports standard coroutines and Aiogram SendMessage/TelegramMethod awaitables.
    """
    if len(_background_tasks) > 256:
        prune_done_tasks()

    if name is None:
        try:
            name = _derive_name(coro) or type(coro).__name__
        except Exception:
            name = None

    if not asyncio.iscoroutine(coro):
        coro = _wrap_awaitable(coro)

    try:
        try:
            task = asyncio.create_task(coro, name=name)
        except TypeError:
            task = asyncio.create_task(coro)
    except Exception:
        try:
            coro.close()
        except Exception:
            pass
        raise
    _background_tasks.add(task)
    task.add_done_callback(_on_task_done)
    return task


async def close_all_tasks(timeout: float = 10.0, close_http_clients: bool = True) -> None:
    """
    Cancels and awaits all background tasks currently tracked by task manager.
    Optionally closes summarize._SHARED_HTTP_CLIENT and any registered HTTP clients/sessions.
    Includes mandatory 0.250s sleep to let Windows Proactor transports drain cleanly.
    """
    active_tasks = [t for t in _background_tasks if not t.done()]
    count = len(active_tasks)
    if count > 0:
        logger.info(f"Cancelling {count} active background tasks...")
        for task in active_tasks:
            task.cancel()

        try:
            done, pending = await asyncio.wait(active_tasks, timeout=timeout)
        except Exception as e:
            logger.warning("Exception during background tasks cancellation: %s", e, exc_info=True)
        else:
            if pending:
                hung_names = [t.get_name() for t in pending]
                logger.warning(
                    "Timeout (%.1fs) waiting for %d background task(s) to cancel: %s",
                    timeout, len(hung_names), ", ".join(hung_names[:10]),
                )
            for task in done:
                if not task.cancelled():
                    try:
                        res = task.exception()
                    except asyncio.CancelledError:
                        res = None
                    if res is not None and task in _background_tasks:
                        try:
                            task.remove_done_callback(_on_task_done)
                        except Exception:
                            pass
                        logger.error(
                            "Фоновая задача %r завершилась с ошибкой при остановке: %s: %s",
                            task.get_name(), type(res).__name__, res,
                            exc_info=res,
                        )
                _background_tasks.discard(task)

    for done_task in [t for t in list(_background_tasks) if t.done()]:
        _background_tasks.discard(done_task)

    if close_http_clients:
        try:
            import summarize
            if hasattr(summarize, "close_shared_http_client"):
                await summarize.close_shared_http_client()
        except ImportError as e:
            logger.debug(f"Could not import summarize to close shared http client: {e}")
        except Exception as e:
            logger.warning("Failed to close shared http client from summarize: %s", e, exc_info=True)

    await close_tracked_http_clients()
    logger.info("All background tasks and HTTP clients have been closed and drained.")


# Alias for full backward compatibility
cancel_all_background_tasks = close_all_tasks
