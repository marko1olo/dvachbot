from __future__ import annotations

import asyncio
import io
import json
import logging
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)

import bot_watchdog
from common import task_manager
from common.bot_pool import MultiStreamBotPool
from common.task_manager import (
    ProactorNoiseFilter,
    _background_tasks,
    close_all_tasks,
    install_proactor_safety_net,
    spawn_task,
)


@pytest.fixture(autouse=True)
def clean_task_manager():
    _background_tasks.clear()
    yield
    _background_tasks.clear()


# ==============================================================================
# 1. common/task_manager.py
# ==============================================================================


@pytest.mark.asyncio
async def test_spawn_task_logs_exception_with_name_and_traceback(caplog):
    async def exploding_coro():
        await asyncio.sleep(0)
        raise RuntimeError("boom_in_bg_task")

    with caplog.at_level(logging.ERROR, logger="task_manager"):
        task = spawn_task(exploding_coro(), name="wave20_exploding")
        try:
            await task
        except RuntimeError:
            pass
        await asyncio.sleep(0)

    assert task not in _background_tasks
    err_logs = [r for r in caplog.records if r.levelno == logging.ERROR and "wave20_exploding" in r.message]
    assert len(err_logs) == 1
    assert "RuntimeError" in err_logs[0].message
    assert "boom_in_bg_task" in err_logs[0].message
    assert err_logs[0].exc_info is not None


@pytest.mark.asyncio
async def test_spawn_task_cancelled_error_clean(caplog):
    async def waiter():
        await asyncio.sleep(30)

    with caplog.at_level(logging.WARNING, logger="task_manager"):
        task = spawn_task(waiter(), name="wave20_cancelled")
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

    assert task not in _background_tasks
    assert not [r for r in caplog.records if "wave20_cancelled" in r.message]


@pytest.mark.asyncio
async def test_spawn_task_derives_name_before_wrapping_awaitable():
    class FakeTelegramMethod:
        def __await__(self):
            async def _run():
                return "sent"
            return _run().__await__()

    task = spawn_task(FakeTelegramMethod())
    assert task.get_name() == "FakeTelegramMethod"
    assert await task == "sent"
    await asyncio.sleep(0)
    assert task not in _background_tasks


def test_proactor_noise_filter_never_suppresses_unretrieved_task_exception():
    nf = ProactorNoiseFilter()
    rec = logging.LogRecord(
        "asyncio",
        logging.ERROR,
        "",
        0,
        "Task exception was never retrieved",
        (),
        (ConnectionResetError, ConnectionResetError(10054, "reset"), None),
    )
    assert nf.filter(rec) is True


def test_proactor_safety_net_does_not_swallow_unexpected_errors(caplog):
    if sys.platform != "win32":
        pytest.skip("Windows-specific Proactor test")

    import asyncio.proactor_events as pe

    assert install_proactor_safety_net() is True

    # Unexpected ValueError inside _call_connection_lost must be logged AND re-raised
    transport = pe._ProactorBasePipeTransport.__new__(pe._ProactorBasePipeTransport)
    transport._called_connection_lost = False
    transport._protocol = MagicMock()
    transport._server = None
    bad_sock = MagicMock()
    bad_sock.fileno.return_value = 42
    bad_sock.shutdown.side_effect = ValueError("unexpected real bug")
    transport._sock = bad_sock

    with caplog.at_level(logging.ERROR, logger="task_manager"):
        with pytest.raises(ValueError, match="unexpected real bug"):
            transport._call_connection_lost(None)
    assert any("unexpected real bug" in r.message for r in caplog.records if r.levelno == logging.ERROR)

    # Unexpected PermissionError inside _call_connection_lost must also re-raise
    perm_sock = MagicMock()
    perm_sock.fileno.return_value = 43
    perm_sock.shutdown.side_effect = PermissionError("access denied")
    transport._sock = perm_sock
    with pytest.raises(PermissionError, match="access denied"):
        transport._call_connection_lost(None)

    # Unexpected ValueError inside __del__ must NOT be silently swallowed
    del_transport = pe._ProactorBasePipeTransport.__new__(pe._ProactorBasePipeTransport)
    del_transport._closing = False
    del_transport._loop = None
    del_transport._read_fut = None
    del_transport._write_fut = None
    del_sock = MagicMock()
    del_sock.fileno.side_effect = ValueError("unexpected del bug")
    del_transport._sock = del_sock
    with patch.object(pe, "_warn", create=True):
        with pytest.raises(ValueError, match="unexpected del bug"):
            del_transport.__del__()
    del_transport._sock = None

    # Expected WinError 10054 is still cleanly suppressed and socket closed
    reset_sock = MagicMock()
    reset_sock.fileno.return_value = 44
    reset_sock.shutdown.side_effect = ConnectionResetError(10054, "forcibly closed")
    transport._sock = reset_sock
    transport._call_connection_lost(None)
    assert transport._sock is None
    reset_sock.close.assert_called_once()


def test_proactor_safety_net_no_duplicate_filters():
    if sys.platform != "win32":
        pytest.skip("Windows-specific Proactor test")

    asyncio_logger = logging.getLogger("asyncio")
    install_proactor_safety_net()
    install_proactor_safety_net()
    count = sum(1 for f in asyncio_logger.filters if isinstance(f, ProactorNoiseFilter))
    assert count == 1


@pytest.mark.asyncio
async def test_close_all_tasks_logs_shutdown_exception(caplog):
    async def crash_on_cancel():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup_failed_on_shutdown")

    task = spawn_task(crash_on_cancel(), name="wave20_shutdown_crash")
    await asyncio.sleep(0.01)

    with patch.object(task_manager, "close_tracked_http_clients", new=AsyncMock()):
        with caplog.at_level(logging.ERROR, logger="task_manager"):
            await close_all_tasks(timeout=1.0, close_http_clients=False)

    assert task not in _background_tasks
    err_logs = [r for r in caplog.records if r.levelno == logging.ERROR and "wave20_shutdown_crash" in r.message]
    assert len(err_logs) == 1
    assert "cleanup_failed_on_shutdown" in err_logs[0].message
    assert err_logs[0].exc_info is not None


@pytest.mark.asyncio
async def test_close_all_tasks_timeout_keeps_hung_task_ref(caplog):
    release_evt = asyncio.Event()

    async def stubborn():
        while not release_evt.is_set():
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                if release_evt.is_set():
                    raise
                continue

    task = spawn_task(stubborn(), name="wave20_stubborn")
    await asyncio.sleep(0.01)

    try:
        with patch.object(task_manager, "close_tracked_http_clients", new=AsyncMock()):
            with caplog.at_level(logging.WARNING, logger="task_manager"):
                await close_all_tasks(timeout=0.05, close_http_clients=False)

        assert task in _background_tasks
        assert any("wave20_stubborn" in r.message for r in caplog.records if r.levelno == logging.WARNING)
    finally:
        release_evt.set()
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        await asyncio.sleep(0)


# ==============================================================================
# 2. common/bot_pool.py
# ==============================================================================


def _make_empty_pool() -> MultiStreamBotPool:
    with patch.dict("os.environ", {"BOT_TOKEN": ""}, clear=False):
        pool = MultiStreamBotPool()
    pool._loaded_streams.update({"ru", "en", "jp"})
    return pool


@pytest.mark.asyncio
async def test_download_media_logs_unexpected_error_and_falls_back(caplog):
    pool = _make_empty_pool()
    bot = MagicMock()
    bot.id = 1001
    bot.download = AsyncMock(side_effect=RuntimeError("weird_download_bug"))
    bot.get_file = AsyncMock(return_value=MagicMock(file_path="photos/a.jpg"))

    async def fake_download_file(file_path, destination):
        destination.write(b"FALLBACK_OK")

    bot.download_file = AsyncMock(side_effect=fake_download_file)

    with patch.object(pool, "get_download_candidates", return_value=[bot]):
        with caplog.at_level(logging.WARNING, logger="BotPool"):
            data = await pool.download_media_bytes_with_pool("FID_FALLBACK", timeout_per_bot=1.0)

    assert data == b"FALLBACK_OK"
    assert any("weird_download_bug" in r.message for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.asyncio
async def test_download_media_file_too_big_stops_immediately_and_logs(caplog):
    pool = _make_empty_pool()
    bot1 = MagicMock()
    bot1.id = 2001
    bot1.download = AsyncMock(side_effect=TelegramBadRequest(method="getFile", message="Bad Request: file is too big"))
    bot2 = MagicMock()
    bot2.id = 2002
    bot2.download = AsyncMock()

    with patch.object(pool, "get_download_candidates", return_value=[bot1, bot2]):
        with caplog.at_level(logging.WARNING, logger="BotPool"):
            data = await pool.download_media_bytes_with_pool("FID_HUGE", timeout_per_bot=1.0)

    assert data is None
    bot2.download.assert_not_called()
    assert any("too big" in r.message.lower() for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.asyncio
async def test_download_media_unauthorized_marks_bot_dead_and_logs_error(caplog):
    pool = _make_empty_pool()
    dead_bot = MagicMock()
    dead_bot.id = 3001
    dead_bot.download = AsyncMock(side_effect=TelegramUnauthorizedError(method="getFile", message="Unauthorized"))
    good_bot = MagicMock()
    good_bot.id = 3002

    async def ok_dl(fid, destination):
        destination.write(b"ALIVE_BYTES")

    good_bot.download = AsyncMock(side_effect=ok_dl)

    with patch.object(pool, "get_download_candidates", return_value=[dead_bot, good_bot]):
        with caplog.at_level(logging.ERROR, logger="BotPool"):
            data = await pool.download_media_bytes_with_pool("FID_UNAUTH", timeout_per_bot=1.0)

    assert data == b"ALIVE_BYTES"
    assert 3001 in pool.disabled_bot_ids
    assert any("Unauthorized" in r.message and "3001" in r.message for r in caplog.records if r.levelno == logging.ERROR)


@pytest.mark.asyncio
async def test_download_media_all_failed_logs_summary_with_reasons(caplog):
    pool = _make_empty_pool()
    b1 = MagicMock()
    b1.id = 4001
    b1.download = AsyncMock(side_effect=asyncio.TimeoutError())
    b2 = MagicMock()
    b2.id = 4002
    b2.download = AsyncMock(side_effect=TelegramBadRequest(method="getFile", message="wrong file_id"))
    b3 = MagicMock()
    b3.id = 4003
    b3.download = AsyncMock(side_effect=TelegramRetryAfter(method="getFile", message="flood", retry_after=20))

    with patch.object(pool, "get_download_candidates", return_value=[b1, b2, b3]):
        with caplog.at_level(logging.WARNING, logger="BotPool"):
            data = await pool.download_media_bytes_with_pool("FID_FAIL_ALL", timeout_per_bot=1.0)

    assert data is None
    assert 4003 in pool.cooldown_bots
    summaries = [r.message for r in caplog.records if r.levelno == logging.WARNING and "FID_FAIL_ALL" in r.message]
    assert len(summaries) == 1
    assert "timeout" in summaries[0]
    assert "bad_request" in summaries[0]
    assert "429" in summaries[0]


@pytest.mark.asyncio
async def test_download_media_skips_disabled_primary_bot_and_warns_empty(caplog):
    pool = _make_empty_pool()
    disabled_bot = MagicMock()
    disabled_bot.id = 5001
    disabled_bot.download = AsyncMock()
    pool.disabled_bot_ids.add(5001)

    with patch.object(pool, "get_download_candidates", return_value=[]):
        with caplog.at_level(logging.WARNING, logger="BotPool"):
            data = await pool.download_media_bytes_with_pool("FID_NO_BOT", primary_bot=disabled_bot)

    assert data is None
    disabled_bot.download.assert_not_called()
    assert any("no active candidate bots" in r.message for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.asyncio
async def test_close_all_logs_session_close_error(caplog):
    pool = _make_empty_pool()
    broken_bot = MagicMock()
    broken_bot.id = 6001
    broken_bot.session.close = AsyncMock(side_effect=RuntimeError("session_close_boom"))
    pool.all_bots.append(broken_bot)

    with caplog.at_level(logging.WARNING, logger="BotPool"):
        await pool.close_all()

    assert any("session_close_boom" in r.message and "6001" in r.message for r in caplog.records if r.levelno == logging.WARNING)


def test_init_stream_malformed_token_warns_with_fingerprint(caplog):
    pool = _make_empty_pool()
    pool._loaded_streams.discard("ru")
    fake_bad_tok = "MALFORMED_SECRET_VALUE_NO_COLON"

    with patch.dict("os.environ", {"UPLOAD_BOT_POOL_RU": fake_bad_tok}, clear=False):
        with caplog.at_level(logging.WARNING, logger="BotPool"):
            pool.init_stream("ru")

    msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("secret-" in m for m in msgs)
    assert all(fake_bad_tok not in m for m in msgs)


def test_dead_bots_cache_corrupt_json_warns(tmp_path: Path, caplog):
    pool = _make_empty_pool()
    cache_file = tmp_path / "dead_upload_bots.json"
    cache_file.write_text("{not valid json", encoding="utf-8")
    pool._dead_bots_cache_path = cache_file

    with patch.dict("os.environ", {}, clear=False) as env:
        env.pop("PYTEST_CURRENT_TEST", None)
        with caplog.at_level(logging.WARNING, logger="BotPool"):
            pool._load_dead_bots_cache()

    assert any("Failed to load dead bots cache" in r.message for r in caplog.records if r.levelno == logging.WARNING)


# ==============================================================================
# 3. bot_watchdog.py
# ==============================================================================


@pytest.fixture
def isolated_wd(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    with patch.object(bot_watchdog, "ROOT", tmp_path), \
         patch.object(bot_watchdog, "LOG_DIR", logs_dir), \
         patch.object(bot_watchdog, "STDOUT_LOG", logs_dir / "bot_stdout_utf8.log"), \
         patch.object(bot_watchdog, "SUPERVISOR_LOG", logs_dir / "bot_supervisor.log"), \
         patch.object(bot_watchdog, "HEARTBEAT_LOG", logs_dir / "bot_heartbeat.json"), \
         patch.object(bot_watchdog, "BOT_LOCK", tmp_path / "bot.lock"), \
         patch.object(bot_watchdog, "BOT_RESTART_PATH", tmp_path / "bot.restart"), \
         patch.object(bot_watchdog, "STOP_REQUEST", tmp_path / "bot.stop"), \
         patch.object(bot_watchdog, "SUPERVISOR_LOCK", tmp_path / "supervisor.lock"):
        yield tmp_path, logs_dir


def test_monitor_child_logs_exit_code_42_as_deadlock_restart(isolated_wd):
    _, logs_dir = isolated_wd
    child = MagicMock(spec=subprocess.Popen)
    child.pid = 7001
    child.poll.return_value = 42

    with patch.object(bot_watchdog, "_close_child_log"), \
         patch.object(bot_watchdog, "_locked_live_bot_pid", return_value=None):
        should_exit = bot_watchdog._monitor_child(child)

    assert should_exit is False
    assert child._last_exit_code == 42
    sup_text = (logs_dir / "bot_supervisor.log").read_text(encoding="utf-8")
    assert "code=42" in sup_text
    assert "deadlock" in sup_text.lower()


def test_monitor_child_corrupt_heartbeat_ts_does_not_crash_supervisor(isolated_wd):
    _, logs_dir = isolated_wd
    (logs_dir / "bot_heartbeat.json").write_text(
        json.dumps({"pid": 7002, "ts": "not-a-number", "drain_shutdown_requested": True}),
        encoding="utf-8",
    )
    child = MagicMock(spec=subprocess.Popen)
    child.pid = 7002
    child.poll.side_effect = [None, 0]
    child.wait.return_value = 0

    with patch.object(bot_watchdog, "_kill_tree") as mock_kill, \
         patch.object(bot_watchdog, "_close_child_log"), \
         patch.object(bot_watchdog, "_locked_live_bot_pid", return_value=None):
        should_exit = bot_watchdog._monitor_child(child)

    assert should_exit is False
    mock_kill.assert_not_called()


def test_close_child_log_does_not_close_fh_while_pump_thread_alive(isolated_wd):
    _, logs_dir = isolated_wd
    proc = MagicMock()
    proc.pid = 7003
    pump_thread = MagicMock(spec=threading.Thread)
    pump_thread.is_alive.return_value = True
    fh = MagicMock()
    proc._pump_thread = pump_thread
    proc._stdout_fh = fh

    bot_watchdog._close_child_log(proc)

    fh.close.assert_not_called()
    fh.flush.assert_called_once()
    sup_text = (logs_dir / "bot_supervisor.log").read_text(encoding="utf-8")
    assert "still active" in sup_text


def test_pump_child_output_rotates_stdout_log_at_threshold(isolated_wd):
    _, logs_dir = isolated_wd
    stdout_log = logs_dir / "bot_stdout_utf8.log"
    fh = stdout_log.open("a", encoding="utf-8", buffering=1)
    proc = MagicMock()
    proc.pid = 7004
    proc.stdout = io.StringIO("A" * 120 + "\n" + "B" * 120 + "\n")
    proc._stdout_fh = fh

    with patch.object(bot_watchdog, "STDOUT_LOG_MAX_BYTES", 150):
        bot_watchdog._pump_child_output(proc, fh)

    try:
        latest_fh = proc._stdout_fh
        latest_fh.close()
    except OSError:
        pass

    assert stdout_log.with_name("bot_stdout_utf8.log.1").exists()
    assert stdout_log.exists()


def test_pump_child_output_logs_stream_error_and_redaction_error(isolated_wd):
    _, logs_dir = isolated_wd
    fh = io.StringIO()
    proc = MagicMock()
    proc.pid = 7005

    class ExplodingStream:
        def __iter__(self):
            yield "secret_line_should_not_leak\n"
            raise RuntimeError("broken_pipe_reader")

        def close(self):
            pass

    proc.stdout = ExplodingStream()

    with patch("common.secret_redaction.redact_secrets", side_effect=ValueError("regex_boom")):
        bot_watchdog._pump_child_output(proc, fh)

    written = fh.getvalue()
    assert "secret_line_should_not_leak" not in written
    assert "[REDACT_ERROR:" in written
    sup_text = (logs_dir / "bot_supervisor.log").read_text(encoding="utf-8")
    assert "broken_pipe_reader" in sup_text


def test_start_child_closes_stdout_fh_on_popen_failure(isolated_wd):
    _, logs_dir = isolated_wd
    opened_handles = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        fh = real_open(self, *args, **kwargs)
        if self == logs_dir / "bot_stdout_utf8.log":
            opened_handles.append(fh)
        return fh

    with patch.object(Path, "open", tracking_open), \
         patch("subprocess.Popen", side_effect=OSError("spawn_failed")):
        with pytest.raises(OSError, match="spawn_failed"):
            bot_watchdog._start_child()

    assert len(opened_handles) == 1
    assert opened_handles[0].closed is True


def test_main_startup_failure_logs_and_backs_off(isolated_wd):
    _, logs_dir = isolated_wd
    sleeps = []

    def fake_sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt("stop_test")

    with patch.object(bot_watchdog, "_acquire_supervisor_lock", return_value=True), \
         patch.object(bot_watchdog, "_release_supervisor_lock"), \
         patch.object(bot_watchdog, "_setup_signal_handlers"), \
         patch.object(bot_watchdog, "_locked_live_bot_pid", return_value=None), \
         patch.object(bot_watchdog, "_start_child", side_effect=OSError("no_python")), \
         patch.object(bot_watchdog, "RESTART_DELAY_SEC", 5.0), \
         patch.object(bot_watchdog, "MAX_RESTART_BACKOFF_SEC", 60.0), \
         patch("time.sleep", side_effect=fake_sleep):
        rc = bot_watchdog.main()

    assert rc == 0
    assert sleeps == [5.0, 10.0]
    sup_text = (logs_dir / "bot_supervisor.log").read_text(encoding="utf-8")
    assert "no_python" in sup_text


def test_main_rapid_crash_loop_backoff(isolated_wd):
    _, logs_dir = isolated_wd
    sleeps = []

    def fake_start():
        p = MagicMock(spec=subprocess.Popen)
        p.pid = 8000
        p._last_exit_code = 42
        return p

    def fake_sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 3:
            raise KeyboardInterrupt("stop_test")

    with patch.object(bot_watchdog, "_acquire_supervisor_lock", return_value=True), \
         patch.object(bot_watchdog, "_release_supervisor_lock"), \
         patch.object(bot_watchdog, "_setup_signal_handlers"), \
         patch.object(bot_watchdog, "_locked_live_bot_pid", return_value=None), \
         patch.object(bot_watchdog, "_start_child", side_effect=fake_start), \
         patch.object(bot_watchdog, "_monitor_child", return_value=False), \
         patch.object(bot_watchdog, "RESTART_DELAY_SEC", 5.0), \
         patch.object(bot_watchdog, "MAX_RESTART_BACKOFF_SEC", 60.0), \
         patch("time.sleep", side_effect=fake_sleep):
        rc = bot_watchdog.main()

    assert rc == 0
    assert sleeps == [5.0, 10.0, 20.0]
    sup_text = (logs_dir / "bot_supervisor.log").read_text(encoding="utf-8")
    assert "Rapid crash loop detected" in sup_text
