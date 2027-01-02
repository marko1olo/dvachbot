# -*- coding: utf-8 -*-
"""
Lightweight, WAL-safe user action and attempt audit log.

Stores actions, blocked attempts, cooldowns, shadow drops, and errors in the
dedicated ``UserActionLogs`` table so admins can inspect full user timelines
without blocking hot message handlers or leaking secrets / binary payloads.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import html
import json
import logging
import sqlite3
import time
from typing import Any, Optional, Sequence

from common.db_pool import db_lock, db_transaction, get_pool
from common.secret_redaction import redact_secrets
from common.task_manager import spawn_task

logger = logging.getLogger("user_action_log")

USER_ACTION_DETAIL_MAX_LEN = 500
USER_ACTION_META_MAX_LEN = 1000
USER_ACTION_ACTION_MAX_LEN = 64
USER_ACTION_BOARD_MAX_LEN = 32
USER_ACTION_TARGET_MAX_LEN = 128
USER_ACTION_RETENTION_DAYS = 30
VALID_USER_ACTION_STATUSES = frozenset({"ok", "blocked", "failed", "cooldown", "dropped"})

_SECRET_META_KEY_SUBSTRINGS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "session",
    "private_key",
    "access_key",
    "bot_key",
    "credentials",
)

_ENSURE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS UserActionLogs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    board_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok',
    target_ref TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
"""

_ENSURE_INDICES_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_useractionlogs_user_ts ON UserActionLogs(user_id, created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_useractionlogs_action_status_ts ON UserActionLogs(action, status, created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_useractionlogs_created ON UserActionLogs(created_at DESC);",
)

_SELECT_COLS = (
    "id, user_id, board_id, action, status, target_ref, detail, meta_json, created_at"
)


def _normalize_user_id(user_id: Any) -> Optional[int]:
    if isinstance(user_id, bool) or user_id is None:
        return None
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    return uid if uid > 0 else None


def _clip_text(value: Any, max_len: int, *, redact: bool = False) -> str:
    if value is None:
        return ""
    text = redact_secrets(value) if redact else str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def _normalize_status(status: Any) -> str:
    raw = str(status or "").strip().lower()
    return raw if raw in VALID_USER_ACTION_STATUSES else "ok"


def _is_secret_key(key: str) -> bool:
    low = key.strip().lower()
    return any(part in low for part in _SECRET_META_KEY_SUBSTRINGS)


def _sanitize_meta_value(value: Any, depth: int = 0) -> Any:
    if depth >= 4:
        return _clip_text(value, 64, redact=True)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, str):
        return _clip_text(value, 200, redact=True)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 20:
                break
            ks = _clip_text(k, 48, redact=True)
            if not ks or _is_secret_key(ks):
                continue
            if isinstance(v, (bytes, bytearray, memoryview)):
                continue
            sv = _sanitize_meta_value(v, depth + 1)
            if sv is not None:
                cleaned[ks] = sv
        return cleaned
    if isinstance(value, (list, tuple, set)):
        items: list[Any] = []
        for elem in list(value)[:15]:
            if isinstance(elem, (bytes, bytearray, memoryview)):
                continue
            se = _sanitize_meta_value(elem, depth + 1)
            if se is not None:
                items.append(se)
        return items
    return _clip_text(value, 120, redact=True)


def sanitize_action_meta(meta: Any) -> str:
    """Serialize metadata dict into compact secret-free, binary-free JSON <= 1000 chars."""
    if not isinstance(meta, dict) or not meta:
        return "{}"
    cleaned = _sanitize_meta_value(meta, 0)
    if not isinstance(cleaned, dict) or not cleaned:
        return "{}"
    serialized = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) <= USER_ACTION_META_MAX_LEN:
        return serialized

    # Progressively shrink long string entries before dropping keys.
    shrunk: dict[str, Any] = {}
    for k, v in cleaned.items():
        if isinstance(v, str):
            shrunk[k] = _clip_text(v, 48, redact=False)
        else:
            shrunk[k] = v
        candidate = json.dumps(shrunk, ensure_ascii=False, separators=(",", ":"))
        if len(candidate) > USER_ACTION_META_MAX_LEN - 20:
            shrunk.pop(k, None)
            shrunk["_truncated"] = True
            break
    serialized = json.dumps(shrunk, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) <= USER_ACTION_META_MAX_LEN:
        return serialized
    return '{"_truncated":true}'


def _is_missing_table_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg and "useractionlogs" in msg


def _is_busy_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _mask_user_ref(user_id: int) -> str:
    digest = hashlib.blake2s(str(user_id).encode("utf-8"), digest_size=4).hexdigest()
    return f"u-{digest}"


async def ensure_user_action_log_schema(db: Any) -> None:
    """Lazily create ``UserActionLogs`` table and hot query indices."""
    async with db_transaction(db, immediate=True, priority=False):
        await db.execute(_ENSURE_TABLE_SQL)
        for idx_sql in _ENSURE_INDICES_SQL:
            await db.execute(idx_sql)


async def record_user_action(
    user_id: Any,
    action: str,
    *,
    board_id: str = "",
    status: str = "ok",
    target_ref: str = "",
    detail: str = "",
    meta: Optional[dict[str, Any]] = None,
    created_at: Optional[float] = None,
) -> Optional[int]:
    """
    Persist one user action/attempt row safely without raising.

    Returns the inserted row ID or ``None`` if skipped (e.g. ``user_id <= 0``)
    or if SQLite was temporarily unavailable.
    """
    uid = _normalize_user_id(user_id)
    if uid is None:
        return None

    clean_action = _clip_text(action or "unknown", USER_ACTION_ACTION_MAX_LEN, redact=True) or "unknown"
    clean_board = _clip_text(board_id, USER_ACTION_BOARD_MAX_LEN, redact=False)
    clean_status = _normalize_status(status)
    clean_target = _clip_text(target_ref, USER_ACTION_TARGET_MAX_LEN, redact=True)
    clean_detail = _clip_text(detail, USER_ACTION_DETAIL_MAX_LEN, redact=True)
    meta_json = sanitize_action_meta(meta)
    ts = float(created_at if created_at is not None else time.time())

    schema_retried = False
    for attempt in range(3):
        try:
            async with db_lock:
                db = await get_pool()
                if not db:
                    return None
                async with db_transaction(db, immediate=True, priority=False):
                    async with db.execute(
                        """
                        INSERT INTO UserActionLogs (
                            user_id, board_id, action, status, target_ref, detail, meta_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            uid,
                            clean_board,
                            clean_action,
                            clean_status,
                            clean_target,
                            clean_detail,
                            meta_json,
                            ts,
                        ),
                    ) as cur:
                        return int(cur.lastrowid) if cur.lastrowid else None
        except sqlite3.OperationalError as exc:
            if not schema_retried and _is_missing_table_error(exc):
                schema_retried = True
                try:
                    async with db_lock:
                        db = await get_pool()
                        if not db:
                            return None
                        await ensure_user_action_log_schema(db)
                    continue
                except Exception as init_err:
                    logger.debug("UserActionLogs lazy init failed: %s", init_err)
                    return None
            if _is_busy_error(exc) and attempt < 2:
                await asyncio.sleep(0.05 * (attempt + 1))
                continue
            logger.debug("UserActionLogs OperationalError skipped: %s", exc)
            return None
        except Exception as exc:
            logger.debug("UserActionLogs write skipped: %s", exc)
            return None
    return None


def log_user_action_bg(
    user_id: Any,
    action: str,
    *,
    board_id: str = "",
    status: str = "ok",
    target_ref: str = "",
    detail: str = "",
    meta: Optional[dict[str, Any]] = None,
    created_at: Optional[float] = None,
) -> Optional[asyncio.Task]:
    """Schedule ``record_user_action`` in the background via ``spawn_task``."""
    if _normalize_user_id(user_id) is None:
        return None
    coro = record_user_action(
        user_id,
        action,
        board_id=board_id,
        status=status,
        target_ref=target_ref,
        detail=detail,
        meta=meta,
        created_at=created_at,
    )
    safe_name = f"user_action_log:{_clip_text(action or 'unknown', 24)}"
    try:
        return spawn_task(coro, name=safe_name)
    except RuntimeError:
        try:
            coro.close()
        except Exception:
            pass
        return None
    except Exception as exc:
        try:
            coro.close()
        except Exception:
            pass
        logger.debug("log_user_action_bg skipped: %s", exc)
        return None


def _row_to_entry(row: Any, *, mask_user_id: bool = False) -> dict[str, Any]:
    uid = int(row[1])
    raw_meta = row[7]
    meta: dict[str, Any] = {}
    if raw_meta:
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                meta = _sanitize_meta_value(parsed, 0)
        except Exception:
            meta = {}
    entry: dict[str, Any] = {
        "id": int(row[0]),
        "user_id": _mask_user_ref(uid) if mask_user_id else uid,
        "board_id": str(row[2] or ""),
        "action": _clip_text(row[3] or "", USER_ACTION_ACTION_MAX_LEN, redact=True),
        "status": _normalize_status(row[4]),
        "target_ref": _clip_text(row[5] or "", USER_ACTION_TARGET_MAX_LEN, redact=True),
        "detail": _clip_text(row[6] or "", USER_ACTION_DETAIL_MAX_LEN, redact=True),
        "meta": meta if isinstance(meta, dict) else {},
        "created_at": float(row[8]),
    }
    return entry


async def get_user_action_history(
    user_id: Any,
    *,
    limit: int = 30,
    action: Optional[str] = None,
    status: Optional[str] = None,
    hours: Optional[float] = None,
    mask_user_id: bool = False,
    now_ts: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Fetch recent action history for one user, ordered newest-first."""
    uid = _normalize_user_id(user_id)
    if uid is None:
        return []

    clauses = ["user_id = ?"]
    params: list[Any] = [uid]
    if action:
        clauses.append("action = ?")
        params.append(str(action).strip()[:USER_ACTION_ACTION_MAX_LEN])
    if status:
        norm_st = str(status).strip().lower()
        if norm_st not in VALID_USER_ACTION_STATUSES:
            return []
        clauses.append("status = ?")
        params.append(norm_st)
    if hours is not None:
        now = float(now_ts if now_ts is not None else time.time())
        cutoff = now - max(0.0, float(hours)) * 3600.0
        clauses.append("created_at >= ?")
        params.append(cutoff)

    safe_limit = max(1, min(int(limit), 200))
    sql = (
        f"SELECT {_SELECT_COLS} FROM UserActionLogs "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY created_at DESC, id DESC LIMIT ?"
    )
    async with db_lock:
        try:
            db = await get_pool()
            if not db:
                return []
            async with db.execute(sql, (*params, safe_limit)) as cur:
                rows = await cur.fetchall()
            return [_row_to_entry(r, mask_user_id=mask_user_id) for r in rows]
        except Exception as exc:
            logger.debug("get_user_action_history failed: %s", exc)
            return []


def _empty_status_counts() -> dict[str, int]:
    return {"ok": 0, "blocked": 0, "failed": 0, "cooldown": 0, "dropped": 0, "total": 0}


async def get_user_action_summary(
    user_id: Any,
    *,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Return 24h/7d counts by status plus the latest failed/blocked action."""
    empty: dict[str, Any] = {
        "counts_24h": _empty_status_counts(),
        "counts_7d": _empty_status_counts(),
        "total": 0,
        "last_ts": None,
        "last_issue": None,
    }
    uid = _normalize_user_id(user_id)
    if uid is None:
        return empty

    now = float(now_ts if now_ts is not None else time.time())
    c24 = now - 86400.0
    c7d = now - 7.0 * 86400.0

    async with db_lock:
        try:
            db = await get_pool()
            if not db:
                return empty
            async with db.execute(
                """
                SELECT
                    status,
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0),
                    COUNT(*),
                    MAX(created_at)
                FROM UserActionLogs
                WHERE user_id = ?
                GROUP BY status
                """,
                (c24, c7d, uid),
            ) as cur:
                rows = await cur.fetchall()

            counts_24h = _empty_status_counts()
            counts_7d = _empty_status_counts()
            total = 0
            last_ts: Optional[float] = None
            for r in rows:
                st = _normalize_status(r[0])
                n24 = int(r[1] or 0)
                n7d = int(r[2] or 0)
                ntot = int(r[3] or 0)
                rmax = float(r[4]) if r[4] is not None else None
                counts_24h[st] = counts_24h.get(st, 0) + n24
                counts_24h["total"] += n24
                counts_7d[st] = counts_7d.get(st, 0) + n7d
                counts_7d["total"] += n7d
                total += ntot
                if rmax is not None and (last_ts is None or rmax > last_ts):
                    last_ts = rmax

            async with db.execute(
                f"""
                SELECT {_SELECT_COLS} FROM UserActionLogs
                WHERE user_id = ? AND status IN ('failed', 'blocked')
                ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                (uid,),
            ) as cur2:
                issue_row = await cur2.fetchone()

            return {
                "counts_24h": counts_24h,
                "counts_7d": counts_7d,
                "total": total,
                "last_ts": last_ts,
                "last_issue": _row_to_entry(issue_row) if issue_row else None,
            }
        except Exception as exc:
            logger.debug("get_user_action_summary failed: %s", exc)
            return empty


async def prune_old_user_actions(
    retention_days: float = USER_ACTION_RETENTION_DAYS,
    *,
    batch_size: int = 1000,
    max_batches: int = 20,
    now_ts: Optional[float] = None,
) -> int:
    """Delete rows older than ``retention_days`` in WAL-friendly batches."""
    now = float(now_ts if now_ts is not None else time.time())
    cutoff = now - max(0.0, float(retention_days)) * 86400.0
    safe_batch = max(1, min(int(batch_size), 5000))
    safe_batches = max(1, min(int(max_batches), 100))
    deleted_total = 0

    for _ in range(safe_batches):
        try:
            async with db_lock:
                db = await get_pool()
                if not db:
                    break
                async with db_transaction(db, immediate=True, priority=False):
                    async with db.execute(
                        """
                        DELETE FROM UserActionLogs
                        WHERE id IN (
                            SELECT id FROM UserActionLogs
                            WHERE created_at < ?
                            ORDER BY created_at ASC
                            LIMIT ?
                        )
                        """,
                        (cutoff, safe_batch),
                    ) as cur:
                        removed = int(cur.rowcount or 0)
            deleted_total += removed
            if removed < safe_batch:
                break
        except sqlite3.OperationalError as exc:
            if _is_missing_table_error(exc):
                break
            logger.debug("prune_old_user_actions OperationalError: %s", exc)
            break
        except Exception as exc:
            logger.debug("prune_old_user_actions failed: %s", exc)
            break
    return deleted_total


def _fmt_ts_utc(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc)
        return dt.strftime("%m-%d %H:%M:%S")
    except Exception:
        return "—"


def format_user_action_report(
    user_id: Any,
    entries: Sequence[dict[str, Any]],
    summary: Optional[dict[str, Any]] = None,
    *,
    max_entries: int = 15,
    max_chars: int = 3800,
) -> str:
    """Format a compact HTML admin card with strict escaping and secret redaction."""
    safe_uid = html.escape(redact_secrets(user_id), quote=True)
    sm = summary if isinstance(summary, dict) else {}
    c24 = sm.get("counts_24h") if isinstance(sm.get("counts_24h"), dict) else _empty_status_counts()
    c7d = sm.get("counts_7d") if isinstance(sm.get("counts_7d"), dict) else _empty_status_counts()

    lines = [
        f"<b>Лог действий пользователя <code>{safe_uid}</code></b>",
        (
            f"24ч: всего {int(c24.get('total', 0))} | "
            f"ok {int(c24.get('ok', 0))} | "
            f"blocked {int(c24.get('blocked', 0))} | "
            f"failed {int(c24.get('failed', 0))} | "
            f"cooldown {int(c24.get('cooldown', 0))} | "
            f"dropped {int(c24.get('dropped', 0))}"
        ),
        (
            f"7д: всего {int(c7d.get('total', 0))} | "
            f"blocked {int(c7d.get('blocked', 0))} | "
            f"failed {int(c7d.get('failed', 0))} | "
            f"dropped {int(c7d.get('dropped', 0))}"
        ),
    ]

    last_issue = sm.get("last_issue")
    if isinstance(last_issue, dict):
        issue_ts = _fmt_ts_utc(last_issue.get("created_at"))
        issue_act = html.escape(_clip_text(last_issue.get("action", ""), 48, redact=True), quote=True)
        issue_st = html.escape(_normalize_status(last_issue.get("status")), quote=True)
        issue_detail = html.escape(_clip_text(last_issue.get("detail", ""), 140, redact=True), quote=True)
        lines.append(f"Последний сбой: <code>{issue_ts}</code> {issue_act} [{issue_st}] {issue_detail}")

    lines.append("")
    if not entries:
        lines.append("<i>Записей пока нет.</i>")
    else:
        for entry in list(entries)[: max(1, int(max_entries))]:
            if not isinstance(entry, dict):
                continue
            ts_str = _fmt_ts_utc(entry.get("created_at"))
            act = html.escape(_clip_text(entry.get("action", ""), 48, redact=True), quote=True)
            st = html.escape(_normalize_status(entry.get("status")), quote=True)
            board = html.escape(_clip_text(entry.get("board_id", ""), 16, redact=False), quote=True)
            target = html.escape(_clip_text(entry.get("target_ref", ""), 64, redact=True), quote=True)
            detail = html.escape(_clip_text(entry.get("detail", ""), 120, redact=True), quote=True)
            board_part = f"/{board}/ " if board else ""
            target_part = f" {target}" if target else ""
            detail_part = f" — {detail}" if detail else ""
            row_line = f"<code>{ts_str}</code> [{st}] {board_part}<b>{act}</b>{target_part}{detail_part}"
            if sum(len(x) + 1 for x in lines) + len(row_line) > max_chars:
                lines.append("<i>...обрезано по лимиту Telegram</i>")
                break
            lines.append(row_line)

    return "\n".join(lines)
