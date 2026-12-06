import argparse
import contextlib

import json
import sqlite3
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
LIVE_DATA_DIR = ROOT / "live_data"
DB_PATH = ROOT / "dvach_bot.db"
LOCK_PATH = ROOT / "bot.lock"
STOP_PATH = ROOT / "bot.stop"
HEARTBEAT_PATH = LOG_DIR / "bot_heartbeat.json"
RUNTIME_LOG = LOG_DIR / "bot_runtime.log"
STDOUT_LOG = LOG_DIR / "bot_stdout_utf8.log"
SUPERVISOR_LOG = LOG_DIR / "bot_supervisor.log"
HEALTH_URL = "http://127.0.0.1:8080/"


def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _read_pid(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
        # isdecimal: int() принимает ровно его, isdigit шире
        return int(text) if text.isdecimal() else None
    except Exception:
        return None


def _pid_exists(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            process_query_limited_information = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                process_query_limited_information,
                False,
                int(pid),
            )
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:

        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _health() -> tuple[str, dict | str]:
    try:
        db = _read_json(LIVE_DATA_DIR / "metrics_db.json")
    except Exception as e:
        return ("error", str(e))
    return ("ok", db)


def _read_tail(path: Path, max_bytes: int = 512 * 1024) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _latest_runtime_snapshot() -> dict:
    text = _read_tail(RUNTIME_LOG)
    for line in reversed(text.splitlines()):
        marker = "runtime_snapshot "
        if marker not in line:
            continue
        raw = line.split(marker, 1)[1].strip()
        try:
            payload = json.loads(raw)
            return payload if isinstance(payload, dict) else {}
        except json.JSONDecodeError:
            continue
    return {}


def _latest_delivery_lines(limit: int = 5) -> list[str]:
    text = _read_tail(RUNTIME_LOG)
    lines = [
        line
        for line in text.splitlines()
        if "delivery_result " in line or "delivery_phase_budget_deferred " in line
    ]
    return lines[-limit:]


def _db_counts(run_quick_check: bool = False, timeout: float = 5.0) -> dict:
    if not DB_PATH.exists():
        return {"error": "db missing"}
    result: dict[str, object] = {}
    try:
        try:
            conn = sqlite3.connect(f"{DB_PATH.as_uri()}?mode=ro", uri=True, timeout=timeout)
        except Exception:
            conn = sqlite3.connect(DB_PATH, timeout=timeout)
        with contextlib.closing(conn) as conn:
            try:
                conn.execute("PRAGMA query_only = ON")
            except sqlite3.Error:
                pass
            try:
                conn.execute(f"PRAGMA busy_timeout={int(max(1.0, timeout) * 1000)}")
            except sqlite3.Error:
                pass
            cur = conn.cursor()
            if run_quick_check:
                result["quick_check"] = cur.execute("PRAGMA quick_check").fetchone()[0]
            else:
                result["quick_check"] = "skipped (pass --quick-check to run)"
            result["Users"] = cur.execute("SELECT COUNT(*) FROM Users").fetchone()[0]
            result["Posts"] = cur.execute("SELECT COUNT(*) FROM Posts").fetchone()[0]
            result["PostCopies"] = cur.execute("SELECT COUNT(*) FROM PostCopies").fetchone()[0]
            result["BroadcastQueue"] = cur.execute("SELECT COUNT(*) FROM BroadcastQueue").fetchone()[0]
            try:
                result["Users_active"] = cur.execute("SELECT COUNT(*) FROM Users WHERE status='active'").fetchone()[0]
                result["Users_banned"] = cur.execute("SELECT COUNT(*) FROM Users WHERE status='banned'").fetchone()[0]
            except sqlite3.OperationalError:
                import traceback; traceback.print_exc()
            try:
                result["BroadcastQueue_unsent"] = cur.execute(
                    "SELECT COUNT(*) FROM BroadcastQueue WHERE COALESCE(is_sent_to_tg, 0)=0"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                import traceback; traceback.print_exc()
            try:
                result["DeliveryQueue"] = cur.execute("SELECT COUNT(*) FROM DeliveryQueue WHERE status='pending'").fetchone()[0]
            except sqlite3.OperationalError:
                result["DeliveryQueue"] = "table_missing_until_new_build_starts"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def _fmt_age(ts: object) -> str:
    try:
        if not isinstance(ts, (int, float, str)):
            return "?"
        return f"{max(0.0, time.time() - float(ts)):.1f}s"
    except Exception:
        return "?"


def _runtime_age_sec(runtime: dict) -> float | None:
    try:
        raw = runtime.get("utc")
        if not isinstance(raw, str) or not raw:
            return None
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())
    except Exception:
        return None


def _fmt_runtime_age(runtime: dict) -> str:
    age = _runtime_age_sec(runtime)
    return "?" if age is None else f"{age:.1f}s"


def _runtime_pid(runtime: dict) -> int | None:
    try:
        memory = runtime.get("memory")
        if not isinstance(memory, dict):
            return None
        pid = memory.get("pid")
        return int(pid) if pid is not None else None
    except Exception:
        return None


def _print_json(run_quick_check: bool = False, skip_db: bool = False, db_timeout: float = 5.0) -> None:
    health_status, health_payload = _health()
    runtime = _latest_runtime_snapshot()
    lock_pid = _read_pid(LOCK_PATH)
    runtime_pid = _runtime_pid(runtime)
    db_info: dict[str, object] = (
        {"skipped": True}
        if skip_db
        else _db_counts(run_quick_check=run_quick_check, timeout=db_timeout)
    )
    payload = {
        "lock_pid": lock_pid,
        "lock_pid_exists": _pid_exists(lock_pid),
        "bot_stop_exists": STOP_PATH.exists(),
        "heartbeat": _read_json(HEARTBEAT_PATH),
        "health_status": health_status,
        "health": health_payload,
        "runtime_pid": runtime_pid,
        "runtime_pid_matches_lock": bool(lock_pid and runtime_pid == lock_pid),
        "runtime_age_sec": _runtime_age_sec(runtime),
        "runtime": runtime,
        "db": db_info,
        "logs": {
            "stdout": str(STDOUT_LOG),
            "runtime": str(RUNTIME_LOG),
            "supervisor": str(SUPERVISOR_LOG),
            "heartbeat": str(HEARTBEAT_PATH),
        },
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Single-shot live status reporter for TGACH bot."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON status.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single status check and exit immediately (default behavior).",
    )
    parser.add_argument(
        "--quick-check",
        action="store_true",
        help="Run PRAGMA quick_check on dvach_bot.db (can be slow on multi-GB DBs).",
    )
    parser.add_argument(
        "--skip-db",
        action="store_true",
        help="Skip SQLite queries and report only logs/heartbeat/lock/health.",
    )
    parser.add_argument(
        "--db-timeout",
        type=float,
        default=5.0,
        help="SQLite connect/busy timeout in seconds (default: 5.0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.json:
        _print_json(
            run_quick_check=args.quick_check,
            skip_db=args.skip_db,
            db_timeout=args.db_timeout,
        )
        return 0

    heartbeat = _read_json(HEARTBEAT_PATH)
    health_status, health_payload = _health()
    runtime = _latest_runtime_snapshot()
    queues = runtime.get("queues", {}) if isinstance(runtime, dict) else {}
    delivery_priority = runtime.get("delivery_priority", {}) if isinstance(runtime, dict) else {}
    durable = runtime.get("durable_delivery", {}) if isinstance(runtime, dict) else {}
    db = (
        {"skipped": True}
        if args.skip_db
        else _db_counts(run_quick_check=args.quick_check, timeout=args.db_timeout)
    )
    lock_pid = _read_pid(LOCK_PATH)
    runtime_pid = _runtime_pid(runtime)
    runtime_match_note = "matches lock" if lock_pid and runtime_pid == lock_pid else "STALE/OLD PID"

    print("TGACH BOT LIVE STATUS")
    print("=" * 72)
    print(f"bot.stop: {'EXISTS' if STOP_PATH.exists() else 'absent'}")
    print(f"bot.lock pid: {lock_pid} exists={_pid_exists(lock_pid)}")
    print(
        "heartbeat: "
        f"pid={heartbeat.get('pid')} age={_fmt_age(heartbeat.get('ts'))} "
        f"queues={heartbeat.get('queues_total')} top={heartbeat.get('queues_top')}"
    )
    print(f"health: {health_status} {health_payload}")
    print(
        "runtime snapshot: "
        f"utc={runtime.get('utc')} age={_fmt_runtime_age(runtime)} "
        f"pid={runtime_pid} {runtime_match_note}"
    )
    print(
        "runtime queues: "
        f"total={queues.get('total')} top={queues.get('top')} "
        f"oldest={queues.get('oldest')} in_flight={queues.get('in_flight')}"
    )
    print(
        "priority config from live runtime: "
        f"slice={delivery_priority.get('passive_slice_size')}/"
        f"{delivery_priority.get('passive_media_slice_size')} "
        f"pressure={delivery_priority.get('pressure_slice_age_sec')}:"
        f"{delivery_priority.get('pressure_passive_slice_size')}/"
        f"{delivery_priority.get('pressure_passive_media_slice_size')}"
    )
    print(f"durable delivery from live runtime: {durable or 'not deployed in current child'}")
    print(f"db: {db}")
    print("-" * 72)
    print("truth logs:")
    print(f"  stdout:     {STDOUT_LOG}")
    print(f"  runtime:    {RUNTIME_LOG}")
    print(f"  supervisor: {SUPERVISOR_LOG}")
    print(f"  heartbeat:  {HEARTBEAT_PATH}")
    print("-" * 72)
    print("last delivery facts:")
    for line in _latest_delivery_lines():
        print(line[:1000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
