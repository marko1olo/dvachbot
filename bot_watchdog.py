import atexit
import io
import json
import os
import queue as _queue_mod
import re
import signal
import subprocess
import sys
import traceback
try:
    if sys.platform == "win32":
        for _stream in (sys.stdout, sys.stderr):
            _reconf = getattr(_stream, "reconfigure", None)
            if callable(_reconf):
                _reconf(encoding='utf-8')
except Exception:
    import traceback; traceback.print_exc()
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Disable Windows QuickEdit / Select mode on the console input handle so that
# an accidental mouse click in the terminal window never freezes stdout output
# (QuickEdit freeze → pipe buffer full → child print() blocks → event loop dead).
# ---------------------------------------------------------------------------
def _disable_quickedit() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes, ctypes.wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ENABLE_QUICK_EDIT = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080
        STD_INPUT_HANDLE = -10
        handle = kernel32.GetStdHandle(ctypes.wintypes.DWORD(STD_INPUT_HANDLE))
        mode = ctypes.wintypes.DWORD()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            new_mode = (mode.value & ~ENABLE_QUICK_EDIT) | ENABLE_EXTENDED_FLAGS
            kernel32.SetConsoleMode(handle, ctypes.wintypes.DWORD(new_mode))
    except Exception:
        pass

_disable_quickedit()


ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
STDOUT_LOG = LOG_DIR / "bot_stdout_utf8.log"
SUPERVISOR_LOG = LOG_DIR / "bot_supervisor.log"
HEARTBEAT_LOG = LOG_DIR / "bot_heartbeat.json"
BOT_LOCK = ROOT / "bot.lock"
STOP_REQUEST = ROOT / "bot.stop"
BOT_RESTART_PATH = ROOT / "bot.restart"
SOFT_RESTART_RSS_GB = max(1.2, float(os.environ.get("BOT_WATCHDOG_MAX_RSS_GB", "2.6")))
SOFT_RESTART_RSS_BYTES = SOFT_RESTART_RSS_GB * 1024 * 1024 * 1024
RSS_HIGH_CONSECUTIVE_POLLS = max(1, int(os.environ.get("BOT_WATCHDOG_RSS_CONSECUTIVE_POLLS", "3")))
SCHEDULED_RESTART_HOUR_UTC = int(os.environ.get("BOT_WATCHDOG_SCHEDULED_RESTART_HOUR_UTC", "5"))
SOFT_RESTART_GRACE_SEC = float(os.environ.get("BOT_WATCHDOG_SOFT_RESTART_GRACE_SEC", "140"))
CONTROLLED_STOP_GRACE_SEC = float(os.environ.get("BOT_WATCHDOG_STOP_GRACE_SEC", "930"))
HEALTH_URL = os.environ.get("BOT_HEALTH_URL", "http://127.0.0.1:8080")
HEALTH_TIMEOUT_SEC = float(os.environ.get("BOT_WATCHDOG_HEALTH_TIMEOUT_SEC", "8"))
HEALTH_FAIL_LIMIT = int(os.environ.get("BOT_WATCHDOG_HEALTH_FAIL_LIMIT", "4"))
FORCE_FAIL_LIMIT = int(os.environ.get("BOT_WATCHDOG_FORCE_FAIL_LIMIT", "12"))
SAFE_RESTART_QUEUE_LIMIT = int(
    os.environ.get("BOT_WATCHDOG_SAFE_RESTART_QUEUE_LIMIT", "0")
)
POLL_SEC = float(os.environ.get("BOT_WATCHDOG_POLL_SEC", "15"))
WARMUP_SEC = float(os.environ.get("BOT_WATCHDOG_WARMUP_SEC", "75"))
LOG_STALE_SEC = float(os.environ.get("BOT_WATCHDOG_LOG_STALE_SEC", "120"))
RESTART_DELAY_SEC = float(os.environ.get("BOT_WATCHDOG_RESTART_DELAY_SEC", "5"))
TAIL_READ_BYTES = int(os.environ.get("BOT_WATCHDOG_TAIL_READ_BYTES", "262144"))
HEARTBEAT_STALE_SEC = float(os.environ.get("BOT_WATCHDOG_HEARTBEAT_STALE_SEC", "45"))
EXIT_CODE_DEADLOCK = 42
STDOUT_LOG_MAX_BYTES = 25 * 1024 * 1024
STDOUT_LOG_BACKUP_COUNT = 5
RAPID_CRASH_UPTIME_SEC = float(os.environ.get("BOT_WATCHDOG_RAPID_CRASH_UPTIME_SEC", "30"))
MAX_RESTART_BACKOFF_SEC = float(os.environ.get("BOT_WATCHDOG_MAX_RESTART_BACKOFF_SEC", "60"))
_last_heartbeat_err_log_mono = 0.0


def _get_child_memory_metrics(child: subprocess.Popen) -> tuple[int | None, int | None]:
    try:
        import psutil
        if not psutil.pid_exists(child.pid):
            return None, None
        p = psutil.Process(child.pid)
        mi = p.memory_info()
        total_rss = mi.rss
        total_private = getattr(mi, "private", None) or mi.rss
        for sub in p.children(recursive=True):
            try:
                smi = sub.memory_info()
                total_rss += smi.rss
                total_private += getattr(smi, "private", None) or smi.rss
            except Exception:
                pass
        return total_rss, total_private
    except Exception:
        return None, None


def _get_child_rss_bytes(child: subprocess.Popen) -> int | None:
    rss_bytes, _ = _get_child_memory_metrics(child)
    return rss_bytes


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(message: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    line = f"[{_now()}] {message}"
    print(line, flush=True)
    try:
        with SUPERVISOR_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as e:
        sys.stderr.write(f"[Watchdog] Warning: cannot write to bot_supervisor.log: {e}\n")


def _file_age_sec(path: Path) -> float | None:
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def _read_tail(path: Path, max_bytes: int = TAIL_READ_BYTES) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _safe_float_ts(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _read_heartbeat() -> dict | None:
    global _last_heartbeat_err_log_mono
    try:
        payload = json.loads(HEARTBEAT_LOG.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except FileNotFoundError:
        return None
    except Exception as exc:
        now_mono = time.monotonic()
        if now_mono - _last_heartbeat_err_log_mono >= 60.0:
            _last_heartbeat_err_log_mono = now_mono
            log(f"Warning: failed to read/parse {HEARTBEAT_LOG.name}: {type(exc).__name__}: {exc}")
        return None
    return None


SUPERVISOR_LOCK = ROOT / "supervisor.lock"


def _acquire_supervisor_lock() -> bool:
    if SUPERVISOR_LOCK.exists():
        try:
            old_pid_str = SUPERVISOR_LOCK.read_text(encoding="utf-8").strip()
            if old_pid_str.isdecimal():
                old_pid = int(old_pid_str)
                if old_pid != os.getpid():
                    import psutil
                    if psutil.pid_exists(old_pid):
                        p = psutil.Process(old_pid)
                        cmd = " ".join(p.cmdline()).lower()
                        if "bot_watchdog" in cmd:
                            log(f"Another supervisor instance is already active (PID={old_pid}). Exiting immediately to prevent duplicates.")
                            return False
        except Exception as exc:
            log(f"Warning: could not verify existing {SUPERVISOR_LOCK.name}: {type(exc).__name__}: {exc}")
    try:
        SUPERVISOR_LOCK.write_text(str(os.getpid()), encoding="utf-8")
        return True
    except Exception as exc:
        log(f"Warning: could not write {SUPERVISOR_LOCK.name}: {type(exc).__name__}: {exc}")
        return True


def _release_supervisor_lock() -> None:
    try:
        if SUPERVISOR_LOCK.exists():
            old_pid_str = SUPERVISOR_LOCK.read_text(encoding="utf-8").strip()
            if old_pid_str == str(os.getpid()):
                SUPERVISOR_LOCK.unlink(missing_ok=True)
    except Exception:
        pass


atexit.register(_release_supervisor_lock)


def _setup_signal_handlers() -> None:
    def _sig_handler(signum, frame):
        log(f"Supervisor received signal {signum}, initiating graceful exit...")
        raise KeyboardInterrupt(f"signal_{signum}")

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _sig_handler)
            except (ValueError, OSError, AttributeError):
                pass


def _read_lock_pid() -> int | None:
    try:
        text = BOT_LOCK.read_text(encoding="utf-8").strip()
        if text.isdecimal():
            return int(text)
    except OSError:
        return None
    return None


def _is_bot_process(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return False
        p = psutil.Process(pid)
        cmd = " ".join(p.cmdline()).lower()
        if "site_tgach" in cmd or "uvicorn" in cmd:
            return False
        return "python" in p.name().lower() and "main.py" in cmd
    except Exception:
        return False


def _locked_live_bot_pid() -> int | None:
    lock_pid = _read_lock_pid()
    if lock_pid is not None and _is_bot_process(lock_pid):
        return lock_pid
    try:
        import psutil
        for p in psutil.process_iter(['pid', 'name', 'cmdline']):
            try:
                if p.info['pid'] == os.getpid():
                    continue
                cmd = " ".join(p.info.get('cmdline') or []).lower()
                if "site_tgach" in cmd or "uvicorn" in cmd:
                    continue
                if "python" in (p.info.get('name') or '').lower() and "main.py" in cmd and ROOT.name.lower() in cmd:
                    return p.info['pid']
            except Exception:
                pass
    except Exception:
        pass
    return None


def _heartbeat_age_sec(payload: dict | None) -> float | None:
    if not payload:
        return None
    try:
        return max(0.0, time.time() - float(payload.get("ts", 0)))
    except Exception:
        return None


def _heartbeat_queue_total(payload: dict | None) -> int | None:
    if not payload:
        return None
    total = payload.get("queues_total")
    if isinstance(total, int):
        return total
    return None


def _heartbeat_is_fresh(payload: dict | None, expected_pid: int | None = None) -> bool:
    if not payload:
        return False
    if expected_pid is not None and payload.get("pid") is not None and payload.get("pid") != expected_pid:
        return False
    if bool(payload.get("is_shutting_down")) and not bool(payload.get("drain_shutdown_requested")):
        return False
    heartbeat_age = _heartbeat_age_sec(payload)
    return bool(
        heartbeat_age is not None
        and heartbeat_age <= HEARTBEAT_STALE_SEC
    )


def _extract_queue_total_from_log_text(text: str) -> int | None:
    latest: int | None = None
    for match in re.finditer(r"runtime_snapshot (\{.*\})", text):
        try:
            payload = json.loads(match.group(1))
            total = payload.get("queues", {}).get("total")
            if isinstance(total, int):
                latest = total
        except Exception:
            continue

    for match in re.finditer(r"\[runtime\].*?queues=(\d+).*?maps=", text):
        try:
            latest = int(match.group(1))
        except ValueError:
            continue

    return latest


def _extract_queue_total_from_logs() -> int | None:
    latest: int | None = None
    for path in (LOG_DIR / "bot_runtime.log", STDOUT_LOG):
        text = _read_tail(path)
        if not text:
            continue

        extracted = _extract_queue_total_from_log_text(text)
        if extracted is not None:
            latest = extracted

    return latest


def _extract_latest_queue_total() -> int | None:
    heartbeat = _read_heartbeat()
    if _heartbeat_is_fresh(heartbeat):
        heartbeat_total = _heartbeat_queue_total(heartbeat)
        if heartbeat_total is not None:
            return heartbeat_total

    return _extract_queue_total_from_logs()


def _health_probe() -> tuple[bool, str]:
    urls_to_try = [HEALTH_URL]
    if not HEALTH_URL.endswith("/healthz"):
        urls_to_try.append(f"{HEALTH_URL.rstrip('/')}/healthz")

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last_err = ""
    for url in urls_to_try:
        try:
            with opener.open(url, timeout=HEALTH_TIMEOUT_SEC) as response:
                body = response.read(4096).decode("utf-8", errors="replace")
                status_code = getattr(response, "status", 200)
                if status_code != 200:
                    last_err = f"http_{status_code} {body[:300]}"
                    continue
                try:
                    payload = json.loads(body)
                    status = payload.get("status")
                    if status != "ok":
                        return False, f"status={status} body={body[:300]}"
                    return True, body[:300]
                except json.JSONDecodeError:
                    if "bot is alive" in body.lower() or "ok" in body.lower():
                        return True, body[:300]
                    return False, f"bad_json {body[:300]}"
        except urllib.error.HTTPError as exc:
            body = exc.read(4096).decode("utf-8", errors="replace")
            last_err = f"http_error={exc.code} {body[:300]}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
    return False, last_err

def _kill_pid_tree(pid: int, reason: str) -> None:
    if pid <= 0:
        return
    log(f"Killing process tree pid={pid}; reason={reason}")
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
            if proc is not None and isinstance(getattr(proc, "returncode", None), int) and proc.returncode not in (0, 128):
                stderr_snip = (getattr(proc, "stderr", "") or "").strip()[:200]
                log(f"Warning: taskkill returned code={proc.returncode} for pid={pid} ({stderr_snip})")
        except subprocess.TimeoutExpired:
            log(f"taskkill timed out after 15s for pid={pid}")
        except OSError as exc:
            log(f"taskkill failed for pid={pid}: {exc}")
    else:
        try:
            import psutil
            if psutil.pid_exists(pid):
                p = psutil.Process(pid)
                for c in p.children(recursive=True):
                    try:
                        c.kill()
                    except Exception as exc:
                        log(f"Warning: failed killing child pid={getattr(c, 'pid', '?')}: {exc}")
                p.kill()
        except Exception as exc:
            log(f"Warning: POSIX kill tree failed for pid={pid}: {type(exc).__name__}: {exc}")


def _clear_bot_lock(context: str = "") -> None:
    try:
        BOT_LOCK.unlink()
        msg = f"Removed bot.lock {context}".strip()
        log(msg)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log(f"Could not remove bot.lock: {exc}")


def _kill_tree(process: subprocess.Popen, reason: str) -> None:
    pid = process.pid
    _kill_pid_tree(pid, reason)
    lock_pid = _read_lock_pid()
    if lock_pid and lock_pid != pid:
        _kill_pid_tree(lock_pid, f"{reason}_associated_lock_pid")
    _clear_bot_lock("after forced child stop")


def _clear_restart_request(context: str = "") -> None:
    try:
        if BOT_RESTART_PATH.is_file() or BOT_RESTART_PATH.is_symlink():
            BOT_RESTART_PATH.unlink(missing_ok=True)
            if context:
                log(f"Cleared {BOT_RESTART_PATH.name} {context}".strip())
    except OSError as exc:
        log(f"Could not remove {BOT_RESTART_PATH.name}: {exc}")
        # DO NOT write an empty file upon error! Writing "" creates a phantom 0-byte file that triggers false restarts.


def _is_restart_requested(child_start_time: float | None = None) -> bool:
    try:
        if not BOT_RESTART_PATH.is_file():
            return False
        st = BOT_RESTART_PATH.stat()
        if st.st_size == 0:
            # 0-byte file: remove cleanly, never treat as restart request
            try:
                BOT_RESTART_PATH.unlink(missing_ok=True)
            except OSError as exc:
                log(f"Warning: could not remove 0-byte {BOT_RESTART_PATH.name}: {exc}")
            return False
        if child_start_time is not None and st.st_mtime < child_start_time:
            # Stale restart request predating current child launch; ignore and clean up
            try:
                BOT_RESTART_PATH.unlink(missing_ok=True)
            except OSError as exc:
                log(f"Warning: could not remove stale {BOT_RESTART_PATH.name}: {exc}")
            return False
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log(f"Warning: could not check {BOT_RESTART_PATH.name}: {exc}")
        return False


def _clear_stale_heartbeat(context: str = "") -> None:
    try:
        HEARTBEAT_LOG.unlink(missing_ok=True)
        if context:
            log(f"Cleared {HEARTBEAT_LOG.name} {context}".strip())
    except OSError as exc:
        log(f"Could not remove {HEARTBEAT_LOG.name}: {exc}")
        try:
            HEARTBEAT_LOG.write_text("{}", encoding="utf-8")
        except OSError:
            pass


def _resolve_bot_python_exe() -> str:
    venv_win = ROOT / "venv" / "Scripts" / "python.exe"
    if venv_win.is_file():
        return str(venv_win)
    venv_posix = ROOT / "venv" / "bin" / "python"
    if venv_posix.is_file():
        return str(venv_posix)
    return sys.executable


def _rotate_stdout_log_files() -> bool:
    """Rotates STDOUT_LOG (.1 .. .STDOUT_LOG_BACKUP_COUNT) when size >= STDOUT_LOG_MAX_BYTES."""
    try:
        if not STDOUT_LOG.exists() or STDOUT_LOG.stat().st_size < STDOUT_LOG_MAX_BYTES:
            return False
        for i in range(STDOUT_LOG_BACKUP_COUNT - 1, 0, -1):
            old = STDOUT_LOG.with_name(f"{STDOUT_LOG.name}.{i}")
            new = STDOUT_LOG.with_name(f"{STDOUT_LOG.name}.{i+1}")
            if old.exists():
                try:
                    old.replace(new)
                except OSError as exc:
                    log(f"Warning: failed rotating {old.name} -> {new.name}: {exc}")
        target = STDOUT_LOG.with_name(f"{STDOUT_LOG.name}.1")
        STDOUT_LOG.replace(target)
        return True
    except OSError as exc:
        log(f"Warning: stdout log rotation failed for {STDOUT_LOG.name}: {exc}")
        return False


def _start_child() -> subprocess.Popen:
    _clear_restart_request("before child start")
    _clear_stale_heartbeat("before child start")
    lock_pid = _read_lock_pid()
    if lock_pid is not None and not _is_bot_process(lock_pid):
        _clear_bot_lock(f"stale PID {lock_pid} before child launch")
    elif lock_pid is None and BOT_LOCK.exists():
        _clear_bot_lock("empty or unreadable before child launch")

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    python_exe = _resolve_bot_python_exe()
    venv_scripts = Path(python_exe).parent
    venv_dir = venv_scripts.parent
    if (venv_dir / "pyvenv.cfg").is_file():
        env["VIRTUAL_ENV"] = str(venv_dir)
        env["PATH"] = str(venv_scripts) + os.pathsep + env.get("PATH", "")
    elif sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        env["VIRTUAL_ENV"] = sys.prefix
        scripts_dir = str(Path(sys.prefix) / "Scripts")
        env["PATH"] = scripts_dir + os.pathsep + env.get("PATH", "")
    LOG_DIR.mkdir(exist_ok=True)
    banner = (
        "\n======================================================\n"
        f"[{_now()}] START BOT CHILD\n"
        "======================================================\n"
    )
    try:
        print(banner, end="", flush=True)
    except Exception:
        pass

    # Rotate stdout log if it exceeds STDOUT_LOG_MAX_BYTES (25 MB)
    _rotate_stdout_log_files()

    stdout_fh = STDOUT_LOG.open("a", encoding="utf-8", buffering=1)
    stdout_fh.write(banner)
    try:
        child = subprocess.Popen(
            [python_exe, "-X", "utf8", "-u", "main.py"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except Exception:
        try:
            stdout_fh.close()
        except OSError:
            pass
        raise
    child._stdout_fh = stdout_fh  # type: ignore[attr-defined]
    pump_thread = threading.Thread(
        target=_pump_child_output,
        args=(child, stdout_fh),
        name=f"bot-child-log-pump-{child.pid}",
        daemon=True,
    )
    pump_thread.start()
    child._pump_thread = pump_thread  # type: ignore[attr-defined]
    log(f"Started bot child pid={child.pid} python={python_exe}")
    return child


def _stop_requested() -> bool:
    return STOP_REQUEST.exists()


def _console_writer_thread(console_queue: "_queue_mod.Queue[str | None]") -> None:
    """Drains the console_queue and writes to stdout.
    Runs in its own daemon thread so a frozen console (QuickEdit) never
    blocks the pipe-reading thread."""
    while True:
        try:
            item = console_queue.get(timeout=2)
        except _queue_mod.Empty:
            continue
        if item is None:
            break
        try:
            sys.stdout.write(item)
            sys.stdout.flush()
        except Exception:
            pass


def _pump_child_output(process: subprocess.Popen, stdout_fh) -> None:
    """Read from child's stdout pipe and:
      - always write to the log file (critical, never skip)
      - non-blocking enqueue for the console writer thread
    Keeping these two paths separate means a frozen Windows console
    (QuickEdit / Select mode) can never fill the pipe and deadlock the child."""
    stream = process.stdout
    if stream is None:
        return

    # Bounded queue: if the console is stuck, we drop lines rather than block.
    console_queue: _queue_mod.Queue = _queue_mod.Queue(maxsize=2000)
    writer = threading.Thread(
        target=_console_writer_thread,
        args=(console_queue,),
        name="bot-child-console-writer",
        daemon=True,
    )
    writer.start()

    try:
        from common.secret_redaction import redact_secrets as _redact_line
    except Exception as exc:
        _redact_line = None
        sys.stderr.write(f"[Watchdog] Warning: secret_redaction unavailable in log pump: {type(exc).__name__}: {exc}\n")

    can_rotate = isinstance(stdout_fh, io.IOBase) and getattr(stdout_fh, "name", None) == str(STDOUT_LOG)
    bytes_written = 0
    if can_rotate:
        try:
            bytes_written = STDOUT_LOG.stat().st_size
        except OSError:
            bytes_written = 0
    write_errors = 0
    redact_errors = 0

    try:
        for line in stream:
            if _redact_line is not None:
                try:
                    line = _redact_line(line)
                except Exception as exc:
                    redact_errors += 1
                    if redact_errors == 1 or redact_errors % 500 == 0:
                        sys.stderr.write(
                            f"[Watchdog] Warning: redact_secrets failed (#{redact_errors}): {type(exc).__name__}: {exc}\n"
                        )
                    line = "[REDACT_ERROR: log line suppressed to avoid leaking secrets]\n"
            # Always write to file — this must never be skipped.
            try:
                stdout_fh.write(line)
                if can_rotate:
                    bytes_written += len(line.encode("utf-8", errors="replace"))
                    if bytes_written >= STDOUT_LOG_MAX_BYTES:
                        try:
                            stdout_fh.flush()
                            stdout_fh.close()
                        except OSError:
                            pass
                        _rotate_stdout_log_files()
                        try:
                            stdout_fh = STDOUT_LOG.open("a", encoding="utf-8", buffering=1)
                            process._stdout_fh = stdout_fh  # type: ignore[attr-defined]
                            bytes_written = 0
                        except OSError as reopen_err:
                            sys.stderr.write(f"[Watchdog] Error reopening rotated stdout log: {reopen_err}\n")
                            can_rotate = False
            except OSError as exc:
                write_errors += 1
                if write_errors == 1 or write_errors % 500 == 0:
                    sys.stderr.write(f"[Watchdog] Error writing child stdout log (#{write_errors}): {exc}\n")
            # Non-blocking console enqueue: drop if queue is full (console frozen).
            try:
                console_queue.put_nowait(line)
            except _queue_mod.Full:
                pass  # console is frozen/blocked — drop, do not block
    except Exception as exc:
        log(f"Error in child stdout pump thread (pid={getattr(process, 'pid', '?')}): {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
    finally:
        try:
            stream.close()
        except OSError as exc:
            sys.stderr.write(f"[Watchdog] Warning: closing child stdout pipe failed: {exc}\n")
        # Signal console writer to flush and stop.
        try:
            console_queue.put_nowait(None)
        except _queue_mod.Full:
            pass


def _close_child_log(process: subprocess.Popen) -> None:
    pump_thread = getattr(process, "_pump_thread", None)
    pump_alive = False
    if pump_thread is not None:
        try:
            pump_thread.join(timeout=2)
            pump_alive = bool(pump_thread.is_alive())
        except RuntimeError:
            traceback.print_exc()
    fh = getattr(process, "_stdout_fh", None)
    if fh is not None:
        if pump_alive:
            try:
                fh.flush()
            except OSError:
                pass
            log(f"Warning: log pump thread still active for pid={getattr(process, 'pid', '?')}; skipping fh.close() to avoid closing active log handle")
            return
        try:
            fh.close()
        except OSError as exc:
            log(f"Warning: failed closing child stdout log handle: {exc}")


def _monitor_child(child: subprocess.Popen) -> bool:
    start_time = time.time()
    health_failures = 0
    rss_high_streak = 0
    last_heartbeat_notice = 0.0
    last_scheduled_restart_date: str | None = None
    soft_restart_requested_at: float | None = None
    active_grace_sec: float = SOFT_RESTART_GRACE_SEC
    known_child_pids: set[int] = {child.pid}
    try:
        while True:
            # Regularly track known child PIDs from bot.lock and psutil
            lock_pid = _read_lock_pid()
            if lock_pid:
                known_child_pids.add(lock_pid)
            try:
                import psutil
                if psutil.pid_exists(child.pid):
                    p = psutil.Process(child.pid)
                    for c in p.children(recursive=True):
                        known_child_pids.add(c.pid)
            except Exception:
                pass

            return_code = child.poll()
            if return_code is not None:
                child._last_exit_code = return_code  # type: ignore[attr-defined]
                if return_code == EXIT_CODE_DEADLOCK:
                    log(
                        f"🚨 Bot child pid={child.pid} exited with code={return_code} "
                        "(emergency event-loop deadlock restart triggered)!"
                    )
                elif return_code == 0:
                    log(f"Bot child exited cleanly pid={child.pid} code=0")
                else:
                    log(f"⚠️ Bot child crashed/exited unexpectedly pid={child.pid} code={return_code}")
                _close_child_log(child)
                if _stop_requested():
                    log("Stop request detected after child exit; supervisor exits")
                    _clear_bot_lock("after stop request")
                    return True
                live_pid = _locked_live_bot_pid()
                if live_pid and live_pid in known_child_pids:
                    # Our tracked child/worker process is finishing up. Wait briefly.
                    for _ in range(6):
                        if not _is_bot_process(live_pid):
                            break
                        time.sleep(0.5)
                    if _is_bot_process(live_pid):
                        log(f"Lingering child process pid={live_pid} did not exit in time; killing...")
                        _kill_pid_tree(live_pid, "lingering_child_shutdown")
                    _clear_bot_lock("after lingering child cleanup")
                elif live_pid and live_pid != child.pid:
                    is_descendant = False
                    try:
                        import psutil
                        if psutil.pid_exists(live_pid):
                            p = psutil.Process(live_pid)
                            parent = p.parent()
                            if parent and (parent.pid == child.pid or parent.pid in known_child_pids):
                                is_descendant = True
                    except Exception:
                        pass

                    if is_descendant:
                        log(f"Descendant process pid={live_pid} still alive; killing...")
                        _kill_pid_tree(live_pid, "descendant_child_cleanup")
                        _clear_bot_lock("after descendant cleanup")
                    else:
                        healthy, probe_details = _health_probe()
                        if not healthy:
                            log(
                                f"Stale/unhealthy bot process pid={live_pid} holding bot.lock ({probe_details}); "
                                "killing zombie process and restarting..."
                            )
                            _kill_pid_tree(live_pid, "unhealthy_zombie_cleanup")
                            _clear_bot_lock("after unhealthy zombie cleanup")
                        else:
                            log(
                                f"Child exited while another healthy bot is active pid={live_pid}; "
                                "supervisor exits to avoid split-brain"
                            )
                            return True
                else:
                    _clear_bot_lock("after child exit")

                log(f"Bot child exited (code={return_code}). Supervisor will restart the bot...")
                return False

            uptime = time.time() - start_time
            stdout_age = _file_age_sec(STDOUT_LOG)
            runtime_age = _file_age_sec(LOG_DIR / "bot_runtime.log")

            # Detect child-initiated or external graceful drain restart / controlled stop
            if soft_restart_requested_at is None:
                stop_requested = _stop_requested()
                heartbeat = _read_heartbeat()
                is_child_draining = bool(
                    heartbeat
                    and heartbeat.get("pid") == child.pid
                    and _safe_float_ts(heartbeat.get("ts", 0)) >= start_time
                    and (heartbeat.get("drain_shutdown_requested") or heartbeat.get("is_shutting_down"))
                )
                restart_requested = _is_restart_requested(child_start_time=start_time)
                if stop_requested or restart_requested or is_child_draining:
                    soft_restart_requested_at = time.time()
                    if stop_requested:
                        active_grace_sec = CONTROLLED_STOP_GRACE_SEC
                        reason = "bot.stop file"
                    else:
                        active_grace_sec = SOFT_RESTART_GRACE_SEC
                        reason = "child drain heartbeat" if is_child_draining else "bot.restart file"
                    log(
                        f"Detected graceful shutdown/restart ({reason}) for pid={child.pid}; "
                        f"armed grace period ({active_grace_sec:.0f}s)"
                    )
            elif _stop_requested() and active_grace_sec < CONTROLLED_STOP_GRACE_SEC:
                active_grace_sec = CONTROLLED_STOP_GRACE_SEC
                log(
                    f"Detected bot.stop during graceful drain for pid={child.pid}; "
                    f"extended grace period to {active_grace_sec:.0f}s"
                )

            # Check if soft restart / controlled stop was requested and has timed out
            if soft_restart_requested_at is not None:
                if time.time() - soft_restart_requested_at >= active_grace_sec:
                    stop_active = _stop_requested()
                    log(
                        f"Graceful drain timeout ({active_grace_sec:.0f}s) expired "
                        f"for pid={child.pid}. Forcing process kill..."
                    )
                    _kill_tree(child, "controlled_stop_timeout" if stop_active else "soft_restart_timeout")
                    _close_child_log(child)
                    return True if stop_active else False
                try:
                    child.wait(timeout=min(POLL_SEC, 5.0))
                except subprocess.TimeoutExpired:
                    pass
                continue

            if uptime >= WARMUP_SEC:
                # 1. Proactive Memory Monitoring (soft drain restart after sustained RSS >= threshold)
                rss_bytes, private_bytes = _get_child_memory_metrics(child)
                if rss_bytes is not None and rss_bytes >= SOFT_RESTART_RSS_BYTES:
                    rss_high_streak += 1
                    rss_gb = rss_bytes / (1024 ** 3)
                    priv_gb = (private_bytes or rss_bytes) / (1024 ** 3)
                    if rss_high_streak >= RSS_HIGH_CONSECUTIVE_POLLS:
                        log(
                            f"⚠️ Bot child RSS memory sustained high ({rss_high_streak}/{RSS_HIGH_CONSECUTIVE_POLLS}): "
                            f"rss={rss_gb:.2f} GB, private={priv_gb:.2f} GB >= {SOFT_RESTART_RSS_GB:.2f} GB threshold. "
                            "Initiating soft drain restart..."
                        )
                        soft_restart_requested_at = time.time()
                        try:
                            BOT_RESTART_PATH.write_text(f"rss_limit_exceeded {rss_gb:.2f}GB", encoding="utf-8")
                        except OSError as e:
                            log(f"Could not write {BOT_RESTART_PATH}: {e}")
                        try:
                            child.wait(timeout=min(POLL_SEC, 5.0))
                        except subprocess.TimeoutExpired:
                            pass
                        continue
                    else:
                        log(
                            f"⚠️ Bot child RSS memory high ({rss_high_streak}/{RSS_HIGH_CONSECUTIVE_POLLS}): "
                            f"rss={rss_gb:.2f} GB, private={priv_gb:.2f} GB >= {SOFT_RESTART_RSS_GB:.2f} GB"
                        )
                else:
                    rss_high_streak = 0

                # 2. Scheduled 24h Daily Maintenance Restart (at 05:00 UTC)
                now_utc = datetime.now(timezone.utc)
                current_date_str = now_utc.strftime("%Y-%m-%d")
                if (
                    now_utc.hour == SCHEDULED_RESTART_HOUR_UTC
                    and last_scheduled_restart_date != current_date_str
                    and uptime >= 3600
                ):
                    last_scheduled_restart_date = current_date_str
                    log(
                        f"⏰ Scheduled daily maintenance window reached ({SCHEDULED_RESTART_HOUR_UTC:02d}:00 UTC). "
                        "Initiating soft drain restart..."
                    )
                    soft_restart_requested_at = time.time()
                    try:
                        BOT_RESTART_PATH.write_text(f"scheduled_daily_maintenance {now_utc.isoformat()}", encoding="utf-8")
                    except OSError as e:
                        log(f"Could not write {BOT_RESTART_PATH}: {e}")
                    try:
                        child.wait(timeout=min(POLL_SEC, 5.0))
                    except subprocess.TimeoutExpired:
                        pass
                    continue
                heartbeat = _read_heartbeat()
                healthy, details = _health_probe()
                if not healthy:
                    heartbeat = _read_heartbeat()
                heartbeat_age = _heartbeat_age_sec(heartbeat)
                heartbeat_queue_total = _heartbeat_queue_total(heartbeat)
                heartbeat_fresh = _heartbeat_is_fresh(heartbeat, expected_pid=child.pid)
                if healthy:
                    if health_failures:
                        log(
                            f"Health restored after {health_failures} failures: {details}"
                        )
                    health_failures = 0
                elif heartbeat_fresh:
                    now = time.time()
                    if now - last_heartbeat_notice >= 60:
                        last_heartbeat_notice = now
                        age_str = f"{heartbeat_age:.1f}s" if heartbeat_age is not None else "n/a"
                        log(
                            "HTTP health failed, but event-loop heartbeat is fresh; "
                            f"heartbeat_age={age_str}; "
                            f"heartbeat_queue_total={heartbeat_queue_total}; details={details}"
                        )
                    if health_failures:
                        age_str = f"{heartbeat_age:.1f}s" if heartbeat_age is not None else "n/a"
                        log(
                            "Heartbeat restored watchdog confidence after "
                            f"{health_failures} HTTP failures; "
                            f"heartbeat_age={age_str}; "
                            f"heartbeat_queue_total={heartbeat_queue_total}"
                        )
                    health_failures = 0
                else:
                    health_failures += 1
                    log(
                        "Health failure "
                        f"{health_failures}/{HEALTH_FAIL_LIMIT}: {details}; "
                        f"stdout_age={stdout_age}; runtime_age={runtime_age}"
                    )
                    logs_stale = (
                        stdout_age is None or stdout_age >= LOG_STALE_SEC
                    ) and (runtime_age is None or runtime_age >= LOG_STALE_SEC)
                    stale_status = (
                        "status=stale" in details or "http_error=503" in details
                    )
                    queue_total = _extract_latest_queue_total()
                    deadlock_log_age = _file_age_sec(LOG_DIR / "bot_deadlock_watchdog.log")
                    recent_deadlock_dump = deadlock_log_age is not None and deadlock_log_age <= 90.0

                    # A true deadlock requires: heartbeat stale AND logs completely stale
                    deadlock_detected = (not heartbeat_fresh and logs_stale)

                    # Force restart unconditionally if health fails for FORCE_FAIL_LIMIT cycles (>= 12 cycles = 3 min)
                    force_restart = health_failures >= FORCE_FAIL_LIMIT

                    # If the bot is actively writing logs during a load spike (stdout_age < LOG_STALE_SEC),
                    # do NOT kill it prematurely unless force_restart is reached
                    if health_failures >= HEALTH_FAIL_LIMIT:
                        should_restart = force_restart or recent_deadlock_dump or deadlock_detected or (stale_status and logs_stale)
                        if should_restart:
                            restart_reason = (
                                f"event_loop_deadlock (heartbeat_age={heartbeat_age}s, logs_stale=True, failures={health_failures})"
                                if deadlock_detected
                                else (f"deadlock_dump_detected (failures={health_failures})"
                                if recent_deadlock_dump
                                else (f"force_restart_limit_reached (failures={health_failures})"
                                if force_restart
                                else details))
                            )
                            _kill_tree(child, restart_reason)
                            _close_child_log(child)
                            return False
                        else:
                            stdout_age_str = f"{stdout_age:.1f}s" if stdout_age is not None else "n/a"
                            runtime_age_str = f"{runtime_age:.1f}s" if runtime_age is not None else "n/a"
                            log(
                                f"Health probe failed ({health_failures}/{HEALTH_FAIL_LIMIT}: {details}), "
                                f"but child is actively working (stdout_age={stdout_age_str}, runtime_age={runtime_age_str}, queue_total={queue_total}). "
                                "Deferring restart to prevent killing active broadcast."
                            )

            try:
                child.wait(timeout=POLL_SEC)
            except subprocess.TimeoutExpired:
                pass
    except KeyboardInterrupt:
        log("Supervisor stopped by user (KeyboardInterrupt), waiting up to 5.0s for child shutdown...")
        try:
            child.wait(timeout=5.0)
            log(f"Child exited cleanly (pid={child.pid}) on KeyboardInterrupt")
        except subprocess.TimeoutExpired:
            log(f"Child pid={child.pid} did not exit within 5.0s on KeyboardInterrupt; killing process tree...")
            _kill_tree(child, "supervisor_keyboard_interrupt")
        _clear_bot_lock("on supervisor shutdown")
        _close_child_log(child)
        return True
    except Exception as exc:
        log(f"Supervisor loop error: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        _kill_tree(child, "supervisor_exception")
        _close_child_log(child)
        return False


def main() -> int:
    LOG_DIR.mkdir(exist_ok=True)
    _setup_signal_handlers()
    if not _acquire_supervisor_lock():
        return 0
    try:
        log("Supervisor started")
        rapid_crashes = 0
        while True:
            if _stop_requested():
                log("Stop request detected before child start; supervisor exits")
                _clear_bot_lock("before supervisor exit")
                return 0
            live_pid = _locked_live_bot_pid()
            if live_pid:
                healthy, details = _health_probe()
                if healthy:
                    log(
                        f"bot.lock/process table points to live pid={live_pid} (health probe OK: {details[:60]}); another bot is already running; supervisor exits"
                    )
                    log(
                        "Existing live bot stdout is not attached to this window; "
                        f"delivery stdout log={STDOUT_LOG}"
                    )
                    log(
                        f"Runtime JSON/health log={LOG_DIR / 'bot_runtime.log'}; heartbeat={HEARTBEAT_LOG}"
                    )
                    log(
                        "Use stop_bot.bat for controlled stop, or stop_bot.bat /force only if queue loss is accepted"
                    )
                    return 0
                else:
                    log(
                        f"bot.lock/process table points to pid={live_pid}, but health probe failed: {details}. "
                        "Treating existing process as stale/zombie; killing process tree and starting fresh child."
                    )
                    _kill_pid_tree(live_pid, f"startup_health_failed: {details}")
                    _clear_bot_lock("stale zombie on startup")
            try:
                child_started_mono = time.monotonic()
                child = _start_child()
            except Exception as exc:
                rapid_crashes += 1
                delay = min(MAX_RESTART_BACKOFF_SEC, RESTART_DELAY_SEC * (2 ** max(0, rapid_crashes - 1)))
                log(
                    f"Failed to start bot child (attempt={rapid_crashes}): {type(exc).__name__}: {exc}\n"
                    f"{traceback.format_exc()}"
                    f"Retrying in {delay:.1f}s..."
                )
                try:
                    time.sleep(delay)
                except KeyboardInterrupt:
                    log("Supervisor stopped by user during startup retry delay")
                    return 0
                continue
            should_exit = _monitor_child(child)
            if should_exit:
                return 0

            if _stop_requested():
                log("Stop request detected before restart; supervisor exits")
                _clear_bot_lock("before supervisor exit")
                return 0
            uptime_sec = max(0.0, time.monotonic() - child_started_mono)
            last_rc = getattr(child, "_last_exit_code", None)
            if uptime_sec < RAPID_CRASH_UPTIME_SEC and last_rc not in (None, 0):
                rapid_crashes += 1
                delay = min(MAX_RESTART_BACKOFF_SEC, RESTART_DELAY_SEC * (2 ** max(0, rapid_crashes - 1)))
                if rapid_crashes >= 3:
                    log(
                        f"⚠️ Rapid crash loop detected (streak={rapid_crashes}, last_code={last_rc}, uptime={uptime_sec:.1f}s)"
                    )
            else:
                rapid_crashes = 0
                delay = RESTART_DELAY_SEC
            log(f"Restarting after {delay:.1f}s (uptime={uptime_sec:.1f}s, last_code={last_rc})")
            try:
                time.sleep(delay)
            except KeyboardInterrupt:
                log("Supervisor stopped by user during restart delay")
                return 0
    finally:
        _release_supervisor_lock()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("Supervisor stopped by user (KeyboardInterrupt)")
        _release_supervisor_lock()
        raise SystemExit(0)
