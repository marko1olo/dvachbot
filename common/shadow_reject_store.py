"""
Isolated persistence and read helpers for shadow-rejected posts and media.

All dropped content (shadowmutes, shadow_ban_media/gif/sticker, spam-filter
autoshadowmutes, and media-group silent drops) is recorded ONLY in the
dedicated ``ShadowRejectLogs`` table so it can never leak into public feeds,
threads, ``PostsFTS``, archives, or ``site_tgach``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any

from common.anon_identity import generate_anon_name
from common.db_pool import db_lock, db_transaction, get_pool

logger = logging.getLogger("shadow_reject_store")

SHADOW_REJECT_TEXT_MAX_LEN = 8000
SHADOW_REJECT_RETENTION_DAYS = 14

_ENSURE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ShadowRejectLogs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fake_post_num INTEGER,
    user_id INTEGER NOT NULL,
    anon_name TEXT NOT NULL DEFAULT '',
    board_id TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'text',
    text_content TEXT NOT NULL DEFAULT '',
    file_id TEXT,
    reply_to_post INTEGER,
    drop_source TEXT NOT NULL DEFAULT '',
    drop_reason TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
"""

_ENSURE_INDICES_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_shadowreject_created ON ShadowRejectLogs(created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_shadowreject_user_ts ON ShadowRejectLogs(user_id, created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_shadowreject_board_ts ON ShadowRejectLogs(board_id, created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_shadowreject_post_num ON ShadowRejectLogs(fake_post_num);",
)


def _clip_text(val: str, max_len: int = SHADOW_REJECT_TEXT_MAX_LEN) -> str:
    if len(val) <= max_len:
        return val
    return val[: max_len - 16] + "\n...[truncated]"


def extract_shadow_reject_fields(user_id: int, content: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize a ShadowRejectContext/message payload into DB column values."""
    payload = content if isinstance(content, dict) else {}
    content_type = str(payload.get("type") or "text")[:64]

    raw_text = payload.get("raw_text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raw_text = payload.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raw_text = payload.get("caption")
    text_content = _clip_text(raw_text.strip()) if isinstance(raw_text, str) else ""

    file_id_raw = payload.get("file_id")
    file_id = str(file_id_raw) if file_id_raw else None

    meta: dict[str, Any] = {}
    media_list = payload.get("media")
    if isinstance(media_list, list) and media_list:
        compact_items: list[dict[str, str]] = []
        for item in media_list[:20]:
            if not isinstance(item, dict):
                continue
            item_fid = item.get("file_id")
            if item_fid:
                item_type = str(item.get("type") or "photo")
                compact_items.append({"type": item_type, "file_id": str(item_fid)})
                if not file_id:
                    file_id = str(item_fid)
        if compact_items:
            meta["media_items"] = compact_items

    for key in ("filename", "mime_type", "media_group_id", "repost_count", "is_forward", "is_sage"):
        val = payload.get(key)
        if val not in (None, "", False, 0):
            meta[key] = val

    return {
        "anon_name": generate_anon_name(user_id) if user_id else "",
        "content_type": content_type,
        "text_content": text_content,
        "file_id": file_id,
        "meta_json": json.dumps(meta, ensure_ascii=False) if meta else "{}",
    }


async def _resolve_drop_reason_in_db(
    db: Any,
    user_id: int,
    board_id: str,
    drop_source: str,
    drop_reason: str,
    now_ts: float,
) -> str:
    clean_reason = str(drop_reason or "").strip()
    if clean_reason and clean_reason not in ("shadow_mute (RAM)", "board_data.shadow_mutes"):
        return clean_reason[:500]

    try:
        async with db.execute(
            """
            SELECT reason FROM Mutes
            WHERE user_id = ? AND (board_id = ? OR board_id = 'ALL')
              AND mute_type = 'shadow' AND expires_at > ?
            ORDER BY expires_at DESC LIMIT 1
            """,
            (user_id, board_id, now_ts),
        ) as cur:
            row = await cur.fetchone()
            if row and row[0]:
                return str(row[0])[:500]
    except Exception:
        pass

    if drop_source == "early_drop:shadow_media":
        return "shadow_ban_media=1"
    if drop_source == "early_drop:shadow_gif":
        return "shadow_ban_gif=1"
    if drop_source == "early_drop:shadow_sticker":
        return "shadow_ban_sticker=1"
    return clean_reason[:500]


async def record_shadow_reject_log(
    user_id: int,
    board_id: str,
    content: dict[str, Any] | None,
    *,
    fake_post_num: int | None = None,
    reply_to_post: int | None = None,
    drop_source: str = "",
    drop_reason: str = "",
    created_at: float | None = None,
) -> int | None:
    """Persist a shadow-rejected post into ShadowRejectLogs safely."""
    if not user_id or user_id <= 0:
        return None
    fields = extract_shadow_reject_fields(user_id, content)
    ts = float(created_at if created_at is not None else time.time())
    src = str(drop_source or "shadow_reject")[:120]

    async with db_lock:
        for attempt in range(2):
            try:
                db = await get_pool()
                if not db:
                    return None
                resolved_reason = await _resolve_drop_reason_in_db(
                    db, user_id, board_id, src, drop_reason, ts
                )
                async with db_transaction(db, immediate=True, priority=False):
                    async with db.execute(
                        """
                        INSERT INTO ShadowRejectLogs (
                            fake_post_num, user_id, anon_name, board_id, content_type,
                            text_content, file_id, reply_to_post, drop_source, drop_reason,
                            meta_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            int(fake_post_num) if fake_post_num is not None else None,
                            int(user_id),
                            fields["anon_name"],
                            str(board_id),
                            fields["content_type"],
                            fields["text_content"],
                            fields["file_id"],
                            int(reply_to_post) if reply_to_post is not None else None,
                            src,
                            resolved_reason,
                            fields["meta_json"],
                            ts,
                        ),
                    ) as cur:
                        return int(cur.lastrowid) if cur.lastrowid else None
            except sqlite3.OperationalError as e:
                if attempt == 0 and "no such table: ShadowRejectLogs" in str(e):
                    try:
                        db = await get_pool()
                        async with db_transaction(db, immediate=True, priority=False):
                            await db.execute(_ENSURE_TABLE_SQL)
                            for idx_sql in _ENSURE_INDICES_SQL:
                                await db.execute(idx_sql)
                        continue
                    except Exception as init_err:
                        logger.debug("ShadowRejectLogs lazy init failed: %s", init_err)
                        return None
                logger.debug("ShadowRejectLogs OperationalError: %s", e)
                return None
            except Exception as e:
                logger.debug("ShadowRejectLogs write skipped: %s", e)
                return None
    return None


def _row_to_dict(row: Any) -> dict[str, Any]:
    meta = {}
    raw_meta = row[11]
    if raw_meta:
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            meta = {}
    return {
        "id": int(row[0]),
        "fake_post_num": row[1],
        "user_id": int(row[2]),
        "anon_name": row[3] or generate_anon_name(int(row[2])),
        "board_id": row[4],
        "content_type": row[5] or "text",
        "text_content": row[6] or "",
        "file_id": row[7],
        "reply_to_post": row[8],
        "drop_source": row[9] or "",
        "drop_reason": row[10] or "",
        "meta": meta,
        "created_at": float(row[12]),
    }


_SELECT_COLS = (
    "id, fake_post_num, user_id, anon_name, board_id, content_type, "
    "text_content, file_id, reply_to_post, drop_source, drop_reason, meta_json, created_at"
)


async def get_shadow_reject_logs(
    user_id: int | None = None,
    board_id: str | None = None,
    limit: int = 15,
    offset: int = 0,
    since_ts: float | None = None,
    media_only: bool = False,
) -> list[dict[str, Any]]:
    """Fetch recent shadow-rejected entries ordered newest-first."""
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(int(user_id))
    if board_id:
        clauses.append("board_id = ?")
        params.append(str(board_id))
    if since_ts is not None:
        clauses.append("created_at >= ?")
        params.append(float(since_ts))
    if media_only:
        clauses.append("file_id IS NOT NULL AND file_id != ''")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 100))
    safe_offset = max(0, int(offset))

    async with db_lock:
        try:
            db = await get_pool()
            if not db:
                return []
            sql = (
                f"SELECT {_SELECT_COLS} FROM ShadowRejectLogs "
                f"{where_sql} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
            )
            async with db.execute(sql, (*params, safe_limit, safe_offset)) as cur:
                rows = await cur.fetchall()
            return [_row_to_dict(r) for r in rows]
        except Exception as e:
            logger.debug("get_shadow_reject_logs failed: %s", e)
            return []


async def get_shadow_reject_log_by_id(log_id: int) -> dict[str, Any] | None:
    """Fetch one ShadowRejectLogs row by primary key."""
    async with db_lock:
        try:
            db = await get_pool()
            if not db:
                return None
            sql = f"SELECT {_SELECT_COLS} FROM ShadowRejectLogs WHERE id = ? LIMIT 1"
            async with db.execute(sql, (int(log_id),)) as cur:
                row = await cur.fetchone()
            return _row_to_dict(row) if row else None
        except Exception as e:
            logger.debug("get_shadow_reject_log_by_id failed: %s", e)
            return None


async def get_shadow_reject_user_summary(user_id: int, now_ts: float | None = None) -> dict[str, Any]:
    """Return 24h/7d/total shadow drop counts and latest reason for /whois & /shadowlog."""
    now = float(now_ts if now_ts is not None else time.time())
    c24 = now - 86400.0
    c7d = now - 7 * 86400.0
    empty = {"count_24h": 0, "count_7d": 0, "total": 0, "last_ts": None, "last_source": "", "last_reason": ""}
    async with db_lock:
        try:
            db = await get_pool()
            if not db:
                return empty
            async with db.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0),
                    COUNT(*)
                FROM ShadowRejectLogs WHERE user_id = ?
                """,
                (c24, c7d, int(user_id)),
            ) as cur:
                agg = await cur.fetchone()
            async with db.execute(
                "SELECT created_at, drop_source, drop_reason FROM ShadowRejectLogs WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (int(user_id),),
            ) as cur2:
                last_row = await cur2.fetchone()
            return {
                "count_24h": int(agg[0]) if agg else 0,
                "count_7d": int(agg[1]) if agg else 0,
                "total": int(agg[2]) if agg else 0,
                "last_ts": float(last_row[0]) if last_row else None,
                "last_source": str(last_row[1] or "") if last_row else "",
                "last_reason": str(last_row[2] or "") if last_row else "",
            }
        except Exception as e:
            logger.debug("get_shadow_reject_user_summary failed: %s", e)
            return empty


async def get_shadow_reject_stats(
    hours: int = 24,
    board_id: str | None = None,
    limit: int = 10,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Aggregate shadow-rejected volume per user over the trailing time window."""
    now = float(now_ts if now_ts is not None else time.time())
    cutoff = now - max(1, int(hours)) * 3600.0
    clauses = ["created_at >= ?"]
    params: list[Any] = [cutoff]
    if board_id:
        clauses.append("board_id = ?")
        params.append(str(board_id))
    where_sql = " AND ".join(clauses)
    safe_limit = max(1, min(int(limit), 30))

    async with db_lock:
        try:
            db = await get_pool()
            if not db:
                return []
            async with db.execute(
                f"""
                SELECT
                    s.user_id,
                    MAX(s.anon_name) AS anon_name,
                    COUNT(*) AS drop_count,
                    MAX(s.created_at) AS last_ts,
                    GROUP_CONCAT(DISTINCT s.board_id) AS boards
                FROM ShadowRejectLogs s
                WHERE {where_sql}
                GROUP BY s.user_id
                ORDER BY drop_count DESC, last_ts DESC
                LIMIT ?
                """,
                (*params, safe_limit),
            ) as cur:
                rows = await cur.fetchall()

            results: list[dict[str, Any]] = []
            for r in rows:
                uid = int(r[0])
                async with db.execute(
                    "SELECT drop_source, drop_reason FROM ShadowRejectLogs WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                    (uid,),
                ) as lcur:
                    lr = await lcur.fetchone()
                results.append(
                    {
                        "user_id": uid,
                        "anon_name": r[1] or generate_anon_name(uid),
                        "drop_count": int(r[2]),
                        "last_ts": float(r[3]),
                        "boards": str(r[4] or ""),
                        "last_source": str(lr[0] or "") if lr else "",
                        "last_reason": str(lr[1] or "") if lr else "",
                    }
                )
            return results
        except Exception as e:
            logger.debug("get_shadow_reject_stats failed: %s", e)
            return []
