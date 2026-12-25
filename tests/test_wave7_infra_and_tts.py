# -*- coding: utf-8 -*-
"""
Wave 7 Infrastructure, LLM Cascade, Pools, DB Pool, Watchdog & TTS regression tests.
Covers every fix across:
- bot_watchdog.py
- common/tts_engine.py
- summarize.py
- common/token_pool.py
- common/bot_pool.py
- common/db_pool.py
"""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest
from aiogram.exceptions import TelegramBadRequest

import bot_watchdog
import common.bot_pool as bot_pool_module
import common.db_pool as db_pool_module
import common.tts_engine as tts_engine
import summarize
from common.db_pool import LazyLock, _task_tx_depth, db_sleep, db_transaction, safe_begin_immediate, safe_commit, safe_rollback
from common.token_pool import TokenRotator


# ==============================================================================
# 1. bot_watchdog.py
# ==============================================================================


def test_watchdog_start_child_uses_venv_python_not_base(tmp_path: Path):
    """_start_child must prefer ROOT/venv/Scripts/python.exe instead of sys._base_executable."""
    venv_dir = tmp_path / "venv"
    scripts_dir = venv_dir / "Scripts"
    scripts_dir.mkdir(parents=True)
    venv_python = scripts_dir / "python.exe"
    venv_python.write_bytes(b"fake-venv-python")
    (venv_dir / "pyvenv.cfg").write_text("home = C:\\Python313\n", encoding="utf-8")

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    mock_proc = MagicMock(spec=subprocess.Popen)
    mock_proc.pid = 4242
    mock_proc.stdout = None

    with patch.object(bot_watchdog, "ROOT", tmp_path), \
         patch.object(bot_watchdog, "LOG_DIR", logs_dir), \
         patch.object(bot_watchdog, "STDOUT_LOG", logs_dir / "bot_stdout_utf8.log"), \
         patch.object(bot_watchdog, "SUPERVISOR_LOG", logs_dir / "bot_supervisor.log"), \
         patch.object(bot_watchdog, "HEARTBEAT_LOG", logs_dir / "bot_heartbeat.json"), \
         patch.object(bot_watchdog, "BOT_LOCK", tmp_path / "bot.lock"), \
         patch.object(bot_watchdog, "BOT_RESTART_PATH", tmp_path / "bot.restart"), \
         patch.object(sys, "_base_executable", "C:\\BasePython\\python.exe", create=True), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen, \
         patch.object(bot_watchdog, "_pump_child_output"):
        bot_watchdog._start_child()

    args, kwargs = mock_popen.call_args
    assert args[0][0] == str(venv_python)
    assert args[0][0] != "C:\\BasePython\\python.exe"
    assert kwargs["env"]["VIRTUAL_ENV"] == str(venv_dir)
    assert str(scripts_dir) in kwargs["env"]["PATH"]


def test_watchdog_excludes_site_tgach_and_uvicorn_from_bot_pid():
    """site_tgach/main.py and uvicorn processes must NEVER be identified as bot zombies."""
    fake_site_proc = MagicMock()
    fake_site_proc.info = {
        "pid": 7777,
        "name": "python.exe",
        "cmdline": ["C:\\dev\\dvachbot\\venv\\Scripts\\python.exe", "C:\\dev\\dvachbot\\site_tgach\\main.py"],
    }
    fake_uvicorn_proc = MagicMock()
    fake_uvicorn_proc.info = {
        "pid": 8888,
        "name": "python.exe",
        "cmdline": ["python.exe", "-m", "uvicorn", "site_tgach.main:app", "--host", "127.0.0.1"],
    }

    fake_psutil_proc_site = MagicMock()
    fake_psutil_proc_site.name.return_value = "python.exe"
    fake_psutil_proc_site.cmdline.return_value = fake_site_proc.info["cmdline"]

    with patch("psutil.pid_exists", return_value=True), \
         patch("psutil.Process", return_value=fake_psutil_proc_site), \
         patch("psutil.process_iter", return_value=[fake_site_proc, fake_uvicorn_proc]), \
         patch.object(bot_watchdog, "_read_lock_pid", return_value=7777):
        assert bot_watchdog._is_bot_process(7777) is False
        assert bot_watchdog._locked_live_bot_pid() is None

    fake_bot_proc = MagicMock()
    fake_bot_proc.info = {
        "pid": 9999,
        "name": "python.exe",
        "cmdline": ["C:\\dev\\dvachbot\\venv\\Scripts\\python.exe", "-u", "C:\\dev\\dvachbot\\main.py"],
    }
    with patch("psutil.process_iter", return_value=[fake_site_proc, fake_uvicorn_proc, fake_bot_proc]), \
         patch.object(bot_watchdog, "_read_lock_pid", return_value=None):
        assert bot_watchdog._locked_live_bot_pid() == 9999


def test_watchdog_bot_stop_uses_controlled_drain_grace_930s(tmp_path: Path):
    """When bot.stop exists, watchdog must wait up to CONTROLLED_STOP_GRACE_SEC (930s), not 140s."""
    stop_file = tmp_path / "bot.stop"
    stop_file.write_text("stop", encoding="utf-8")
    hb_file = tmp_path / "bot_heartbeat.json"
    hb_file.write_text(json.dumps({"pid": 5555, "ts": 1005.0, "is_shutting_down": True}), encoding="utf-8")

    mock_child = MagicMock(spec=subprocess.Popen)
    mock_child.pid = 5555
    mock_child.poll.side_effect = [None, None, None, None, 0]
    mock_child.wait.return_value = 0

    # At t=1000 start; t=1010 armed; t=1200 (190s elapsed > 140s soft grace, < 930s stop grace) -> must NOT kill!
    times = iter([1000.0, 1005.0, 1010.0, 1200.0, 1500.0, 1800.0, 1850.0, 1900.0])

    with patch.object(bot_watchdog, "STOP_REQUEST", stop_file), \
         patch.object(bot_watchdog, "HEARTBEAT_LOG", hb_file), \
         patch.object(bot_watchdog, "BOT_RESTART_PATH", tmp_path / "bot.restart"), \
         patch.object(bot_watchdog, "BOT_LOCK", tmp_path / "bot.lock"), \
         patch.object(bot_watchdog, "SUPERVISOR_LOG", tmp_path / "bot_supervisor.log"), \
         patch.object(bot_watchdog, "LOG_DIR", tmp_path), \
         patch.object(bot_watchdog, "_kill_tree") as mock_kill, \
         patch.object(bot_watchdog, "_close_child_log"), \
         patch("time.time", side_effect=lambda: next(times, 1900.0)):
        should_exit = bot_watchdog._monitor_child(mock_child)

    assert should_exit is True
    mock_kill.assert_not_called()


def test_watchdog_taskkill_passes_timeout_15(tmp_path: Path):
    """_kill_pid_tree on Windows must pass timeout=15 to taskkill and handle TimeoutExpired."""
    with patch.object(bot_watchdog, "LOG_DIR", tmp_path), \
         patch.object(bot_watchdog, "SUPERVISOR_LOG", tmp_path / "bot_supervisor.log"), \
         patch.object(bot_watchdog.os, "name", "nt"), \
         patch("subprocess.run", side_effect=subprocess.TimeoutExpired("taskkill", 15)) as mock_run:
        bot_watchdog._kill_pid_tree(12345, "test_reason")

    assert mock_run.call_count == 1
    assert mock_run.call_args.kwargs.get("timeout") == 15


# ==============================================================================
# 2. common/token_pool.py
# ==============================================================================


def test_token_pool_remove_token_prevents_ban_expiry_resurrection():
    """A removed 401 token that previously had a temporary ban must NEVER resurrect."""
    rot = TokenRotator("bad401,goodkey")
    rot.ban_token("bad401", duration=0.05)
    rot.remove_token("bad401")
    time.sleep(0.07)

    assert rot.get_token() == "goodkey"
    assert rot.get_random() == "goodkey"
    assert rot.get_all_active_tokens() == ["goodkey"]
    assert "bad401" not in rot.tokens
    assert "bad401" not in rot._banned_until


def test_token_pool_set_tokens_prunes_stale_banned_until():
    """set_tokens must prune _banned_until for removed keys so they never reappear in pool."""
    rot = TokenRotator("old1,keep1")
    rot.ban_token("old1", duration=0.05)
    rot.set_tokens(["keep1", "new1"])
    time.sleep(0.07)

    assert set(rot.get_all_active_tokens()) == {"keep1", "new1"}
    assert "old1" not in rot._banned_until
    assert "old1" not in rot.tokens


def test_token_pool_get_random_prunes_expired_bans():
    """get_random must call _prune_expired_bans so expired banned tokens return to rotation."""
    rot = TokenRotator("tok_a")
    rot.ban_token("tok_a", duration=0.02)
    assert rot.get_random() is None
    time.sleep(0.04)
    assert rot.get_random() == "tok_a"


# ==============================================================================
# 3. common/bot_pool.py
# ==============================================================================


def test_bot_pool_mark_bot_cooldown_keeps_max_duration():
    pool = bot_pool_module.MultiStreamBotPool()
    pool.mark_bot_cooldown(101, duration_sec=120.0)
    long_until = pool.cooldown_bots[101]
    pool.mark_bot_cooldown(101, duration_sec=15.0)
    assert pool.cooldown_bots[101] == long_until


def test_bot_pool_get_next_bot_falls_back_to_main_bot_when_ru_empty():
    pool = bot_pool_module.MultiStreamBotPool()
    main_bot = MagicMock()
    pool._main_bot_id = 777
    pool._shared_bots[777] = main_bot
    pool.disabled_bot_ids.discard(777)
    pool.iterators.clear()

    with patch.object(pool, "init_stream"):
        bid, bot = pool.get_next_bot("en")

    assert bid == 777
    assert bot is main_bot


@pytest.mark.asyncio
async def test_bot_pool_download_no_double_fetch_on_wrong_bot_bad_request_or_timeout():
    pool = bot_pool_module.MultiStreamBotPool()
    pool._loaded_streams.update({"ru", "en", "jp"})

    bad_bot = MagicMock()
    bad_bot.id = 1
    bad_bot.download = AsyncMock(side_effect=TelegramBadRequest(method="getFile", message="wrong file_id"))
    bad_bot.get_file = AsyncMock()
    bad_bot.download_file = AsyncMock()

    timeout_bot = MagicMock()
    timeout_bot.id = 2
    timeout_bot.download = AsyncMock(side_effect=asyncio.TimeoutError())
    timeout_bot.get_file = AsyncMock()
    timeout_bot.download_file = AsyncMock()

    good_bot = MagicMock()
    good_bot.id = 3

    async def fake_download(fid, destination):
        destination.write(b"OK_MEDIA_BYTES")

    good_bot.download = AsyncMock(side_effect=fake_download)

    with patch.object(pool, "get_download_candidates", return_value=[bad_bot, timeout_bot, good_bot]):
        data = await pool.download_media_bytes_with_pool("file_abc", timeout_per_bot=1.0)

    assert data == b"OK_MEDIA_BYTES"
    bad_bot.get_file.assert_not_called()
    bad_bot.download_file.assert_not_called()
    timeout_bot.get_file.assert_not_called()
    timeout_bot.download_file.assert_not_called()


# ==============================================================================
# 4. common/db_pool.py
# ==============================================================================


@pytest.mark.asyncio
async def test_db_pool_safe_commit_and_rollback_preserve_caller_preheld_lock(tmp_path: Path):
    """When caller holds db_lock before safe_begin_immediate(), safe_commit/rollback must NOT release it."""
    db_file = str(tmp_path / "wave7_lock.db")
    db_pool_module.db_lock = LazyLock()
    conn = await aiosqlite.connect(db_file, isolation_level=None)
    try:
        await conn.execute("CREATE TABLE T (id INTEGER PRIMARY KEY, v TEXT)")
        async with db_pool_module.db_lock:
            started = await safe_begin_immediate(conn)
            assert started is True
            await conn.execute("INSERT INTO T (v) VALUES ('ok')")
            await safe_commit(conn, started_by_caller=started)
            assert db_pool_module.db_lock.is_owned_by_current_task(), "Caller's pre-held lock was stolen!"

            started2 = await safe_begin_immediate(conn)
            assert started2 is True
            await conn.execute("INSERT INTO T (v) VALUES ('rolled')")
            await safe_rollback(conn, started_by_caller=started2)
            assert db_pool_module.db_lock.is_owned_by_current_task(), "Caller's pre-held lock was stolen on rollback!"

        assert not db_pool_module.db_lock.locked()
        async with conn.execute("SELECT v FROM T") as cur:
            rows = await cur.fetchall()
        assert rows == [("ok",)]
    finally:
        await conn.close()
        db_pool_module.db_lock = LazyLock()


@pytest.mark.asyncio
async def test_db_pool_db_sleep_keeps_lock_inside_active_transaction(tmp_path: Path):
    """db_sleep() inside an active db_transaction must NOT yield db_lock to other tasks."""
    db_file = str(tmp_path / "wave7_sleep.db")
    db_pool_module.db_lock = LazyLock()
    conn = await aiosqlite.connect(db_file, isolation_level=None)
    events: list[str] = []
    try:
        async def tx_holder():
            async with db_transaction(conn):
                events.append("tx_enter")
                await db_sleep(0.05)
                assert db_pool_module.db_lock.is_owned_by_current_task()
                events.append("tx_after_sleep")

        async def contender():
            await asyncio.sleep(0.01)
            async with db_pool_module.db_lock:
                events.append("contender_acquired")

        await asyncio.gather(tx_holder(), contender())
        assert events == ["tx_enter", "tx_after_sleep", "contender_acquired"]
    finally:
        await conn.close()
        db_pool_module.db_lock = LazyLock()


@pytest.mark.asyncio
async def test_db_transaction_cancel_during_commit_does_not_rollback():
    """If CancelledError arrives while shielded COMMIT is in flight, no concurrent ROLLBACK may fire."""
    db_pool_module.db_lock = LazyLock()
    executed_sql: list[str] = []
    commit_entered = asyncio.Event()
    allow_commit_finish = asyncio.Event()

    class FakeConn:
        async def execute(self, sql: str, *args, **kwargs):
            executed_sql.append(sql)
            if sql == "COMMIT":
                commit_entered.set()
                await allow_commit_finish.wait()
            return MagicMock()

    conn = FakeConn()

    async def tx_task():
        async with db_transaction(conn):
            pass

    task = asyncio.create_task(tx_task())
    await commit_entered.wait()
    task.cancel()
    await asyncio.sleep(0.01)
    allow_commit_finish.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    # Initial reset_orphaned_transaction runs ROLLBACK before BEGIN IMMEDIATE; after COMMIT starts, NO ROLLBACK!
    commit_idx = executed_sql.index("COMMIT")
    assert "ROLLBACK" not in executed_sql[commit_idx + 1:], f"Unexpected ROLLBACK after COMMIT started: {executed_sql}"
    assert not db_pool_module.db_lock.locked()
    db_pool_module.db_lock = LazyLock()


# ==============================================================================
# 5. summarize.py
# ==============================================================================


@pytest.mark.asyncio
async def test_summarize_shared_http_client_uses_verify_true():
    await summarize.close_shared_http_client()
    with patch("summarize.httpx.AsyncClient") as mock_cls:
        mock_client = MagicMock(is_closed=False)
        mock_cls.return_value = mock_client
        summarize.get_shared_http_client()
        assert mock_cls.call_args.kwargs.get("verify") is True
    summarize._SHARED_HTTP_CLIENT = None


@pytest.mark.asyncio
async def test_summarize_single_flight_propagates_leader_exception():
    summarize._SUMMARY_CACHE.clear()
    summarize._IN_FLIGHT_REQUESTS.clear()

    async def failing_inner(*args, **kwargs):
        await asyncio.sleep(0.03)
        raise RuntimeError("upstream_exploded")

    with patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}), \
         patch.object(summarize, "_summarize_inner", side_effect=failing_inner):
        results = await asyncio.gather(
            summarize.dispatch_llm_completion("p", "dump text for coalescing error test"),
            summarize.dispatch_llm_completion("p", "dump text for coalescing error test"),
            return_exceptions=True,
        )

    assert all(isinstance(r, RuntimeError) and str(r) == "upstream_exploded" for r in results)
    assert not summarize._IN_FLIGHT_REQUESTS
    assert not summarize._SUMMARY_CACHE


@pytest.mark.asyncio
async def test_summarize_persona_refusal_returns_empty_str_not_none():
    with patch.object(summarize, "_summarize_inner", AsyncMock(return_value="I cannot fulfill this request")):
        res = await summarize.dispatch_llm_completion("persona prompt", "roast me", model_preference="persona")
    assert res == ""
    assert isinstance(res, str)


@pytest.mark.asyncio
async def test_summarize_groq_413_preserves_outer_dump_and_op_head_for_gemini():
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()

    op_head = "OP_POST_HEAD_MARKER: обсуждаем архитектуру"
    body = "\n".join(f"Анон {i}: длинное сообщение для теста 413 payload limit." for i in range(120))
    full_dump = f"{op_head}\n{body}\nTAIL_MARKER: итог"
    seen_dumps: list[tuple[str, str]] = []

    mock_client = AsyncMock()

    async def fake_create(**kwargs):
        model = kwargs["model"]
        content = kwargs["messages"][1]["content"]
        seen_dumps.append((model, content))
        if model == "qwen/qwen3.8-27b":
            raise RuntimeError("Error code: 413 Request Entity Too Large")
        if model == "openai/gpt-oss-120b":
            raise RuntimeError("503 Service Unavailable")
        if model.startswith("gemini-"):
            comp = MagicMock()
            comp.choices = [MagicMock(finish_reason="stop", message=MagicMock(content="Gemini OK"))]
            return comp
        raise RuntimeError("503 Service Unavailable")

    mock_client.chat.completions.create.side_effect = fake_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["g1"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gem1"]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Саммари", full_dump, model_preference="groq")

    assert res == "Gemini OK"
    groq2_dumps = [c for m, c in seen_dumps if m == "openai/gpt-oss-120b"]
    gemini_dumps = [c for m, c in seen_dumps if m.startswith("gemini-")]
    assert groq2_dumps and op_head in groq2_dumps[0] and len(groq2_dumps[0]) < len(full_dump)
    assert gemini_dumps and gemini_dumps[0] == full_dump


@pytest.mark.asyncio
async def test_summarize_openrouter_openai_errors_never_touch_groq_pool():
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()

    mock_client = AsyncMock()

    async def fake_create(**kwargs):
        model = kwargs["model"]
        if "mistral" in model:
            raise RuntimeError("401 Unauthorized")
        if "gpt-4o-mini" in model:
            raise RuntimeError("429 Too Many Requests")
        raise RuntimeError("403 Forbidden")

    mock_client.chat.completions.create.side_effect = fake_create

    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "or-secret-test", "OPENAI_API_KEY": "oa-secret-test"}), \
         patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.groq_pool.penalize_token") as mock_pen, \
         patch("summarize.groq_pool.ban_token") as mock_ban, \
         patch("summarize.groq_pool.remove_token") as mock_rem:
        await summarize.summarize_text_with_hf("Prompt", "Short")

    mock_pen.assert_not_called()
    mock_ban.assert_not_called()
    mock_rem.assert_not_called()


@pytest.mark.asyncio
async def test_summarize_agentrouter_responses_parser_handles_string_content_item():
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "output": [
            "unexpected-non-dict-entry",
            {"type": "message", "content": ["plain string reply", {"text": "fallback"}]},
        ]
    }
    fake_http = AsyncMock()
    fake_http.post = AsyncMock(return_value=fake_resp)

    with patch("summarize.get_shared_http_client", return_value=fake_http), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=["ar-key"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Prompt", "Dump text", model_preference="agentrouter")

    assert res == "plain string reply"


@pytest.mark.asyncio
async def test_summarize_429_threshold_scales_with_pool_size():
    """With 6 active keys, a model must NOT cool down after just 2 consecutive 429s."""
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()

    calls = {"qwen": 0}
    mock_client = AsyncMock()

    async def fake_create(**kwargs):
        if kwargs["model"] == "qwen/qwen3.8-27b":
            calls["qwen"] += 1
            if calls["qwen"] <= 2:
                raise RuntimeError("429 Too Many Requests")
            comp = MagicMock()
            comp.choices = [MagicMock(finish_reason="stop", message=MagicMock(content="Third key worked"))]
            return comp
        raise RuntimeError("unexpected model")

    mock_client.chat.completions.create.side_effect = fake_create

    keys_6 = [f"k{i}" for i in range(6)]
    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=keys_6), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Prompt", "Dump text", model_preference="groq")

    assert res == "Third key worked"
    assert calls["qwen"] == 3


# ==============================================================================
# 6. common/tts_engine.py
# ==============================================================================


def test_tts_piper_import_failure_logs_warning_once(caplog):
    tts_engine._PIPER_IMPORT_WARNED = False
    caplog.set_level(logging.WARNING, logger=tts_engine.logger.name)
    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "piper_tts":
            raise ImportError("No module named 'piper_tts'")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        assert tts_engine._check_piper_import() is False
        assert tts_engine._check_piper_import() is False

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "piper_tts" in r.message]
    assert len(warnings) == 1
    tts_engine._PIPER_IMPORT_WARNED = False


@pytest.mark.asyncio
async def test_tts_piper_lock_pileup_skipped_on_timeout():
    """If model 1 times out while holding _PIPER_SYNTH_LOCK, model 2 must be skipped immediately."""
    release_evt = threading.Event()
    attempted_models: list[str] = []

    def slow_synth(text: str, model_path: str) -> bytes:
        attempted_models.append(os.path.basename(model_path))
        if not tts_engine._PIPER_SYNTH_LOCK.acquire(timeout=0.1):
            raise tts_engine._PiperBusyError("busy")
        try:
            release_evt.wait(timeout=1.5)
            return b"OggS" + b"\x00" * 5000
        finally:
            tts_engine._PIPER_SYNTH_LOCK.release()

    models = [("m1.onnx", "/tmp/m1.onnx", 1.0), ("m2.onnx", "/tmp/m2.onnx", 0.8)]
    with patch.object(tts_engine, "_available_piper_models", return_value=models), \
         patch.object(tts_engine, "_check_piper_import", return_value=True), \
         patch.object(tts_engine, "PIPER_SYNTH_TIMEOUT", 0.05), \
         patch.object(tts_engine, "_synthesize_piper_wav_sync", side_effect=slow_synth):
        res = await tts_engine._try_piper_synthesis(
            "Тест", tts_engine.CYBERCHAD_PRESETS["classic"], True, "/tmp/out.ogg", None, 100, 0.05
        )
    release_evt.set()
    await asyncio.sleep(0.05)

    assert res is None
    assert len(attempted_models) == 1
    assert attempted_models[0] in ("m1.onnx", "m2.onnx")


def test_tts_disk_cache_eviction_caps_files_and_bytes(tmp_path: Path):
    base_ts = time.time() - 100
    for i in range(5):
        p = tmp_path / f"clip_{i}.ogg"
        p.write_bytes(b"X" * 100)
        os.utime(p, (base_ts + i, base_ts + i))

    removed = tts_engine._prune_disk_cache_sync(str(tmp_path), max_files=3, max_bytes=10_000)
    assert removed == 2
    remaining = sorted(f.name for f in tmp_path.glob("*.ogg"))
    assert remaining == ["clip_2.ogg", "clip_3.ogg", "clip_4.ogg"]

    removed_bytes = tts_engine._prune_disk_cache_sync(str(tmp_path), max_files=10, max_bytes=200)
    assert removed_bytes == 1
    assert sorted(f.name for f in tmp_path.glob("*.ogg")) == ["clip_3.ogg", "clip_4.ogg"]


def test_tts_semaphore_and_cache_lock_are_loop_aware():
    async def capture_ids():
        return id(tts_engine._get_tts_semaphore()), id(tts_engine._get_cache_lock())

    loop1 = asyncio.new_event_loop()
    loop2 = asyncio.new_event_loop()
    try:
        sem1, lock1 = loop1.run_until_complete(capture_ids())
        sem2, lock2 = loop2.run_until_complete(capture_ids())
        assert sem1 != sem2
        assert lock1 != lock2
    finally:
        loop1.close()
        loop2.close()


def test_tts_clean_text_strips_id_mentions_before_brackets():
    text = "Слышь [id12345|Вася Пупкин] и [club999|Двач], хватит ныть!"
    cleaned = tts_engine.clean_tts_text(text)
    assert "id12345" not in cleaned
    assert "Вася" not in cleaned
    assert "club999" not in cleaned
    assert "Двач" not in cleaned
    assert "Слышь" in cleaned and "хватит ныть!" in cleaned


def test_tts_clean_text_refusal_markers_no_false_positive_on_roasts():
    legit_roast_1 = "Ты заслуживаешь только оскорбления и насмешки за этот кринж, омежка."
    legit_roast_2 = "У тебя дома горячая линия только с мамкой и холодильником."
    assert "оскорбления" in tts_engine.clean_tts_text(legit_roast_1)
    assert "горячая линия" in tts_engine.clean_tts_text(legit_roast_2)

    from common.persona_roster import all_persona_fallback_lines

    real_refusal_1 = "Позвоните на горячая линия психологической помощи прямо сейчас."
    real_refusal_2 = "Я не генерирую оскорбления, простите."
    pool = all_persona_fallback_lines()
    assert tts_engine.clean_tts_text(real_refusal_1) in pool
    assert tts_engine.clean_tts_text(real_refusal_2) in pool
