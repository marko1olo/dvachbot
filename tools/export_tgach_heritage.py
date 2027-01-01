# -*- coding: utf-8 -*-
r"""
tools/export_tgach_heritage.py — Standalone Read-Only Heritage Archiver (Pyrogram Userbot).

Exports the full message history (oldest-to-newest JSONL + resumable SQLite store,
optional media download) from a Telegram bot dialog (e.g. @dvach_chatbot) or archive channel
using the owner's own MTProto user session.

Safety invariants:
- Strictly READ-ONLY against Telegram (never sends, edits, deletes, or reacts).
- Never touches dvach_bot.db — writes only to the explicit --out directory.
- Reads TG_API_ID / TG_API_HASH (or API_ID / API_HASH) from environment / .env only.
- Handles FloodWait safely with exponential margin and commits SQLite checkpoints per batch.
- Resumable: safe to Ctrl+C and re-run; deduplicates by (chat_id, message_id).

Usage:
    .\venv\Scripts\python.exe tools\export_tgach_heritage.py --peer @dvach_chatbot --out heritage_export
    .\venv\Scripts\python.exe tools\export_tgach_heritage.py --peer @tgchan_archive --out heritage_archive --with-media
    .\venv\Scripts\python.exe tools\export_tgach_heritage.py --peer @dvach_chatbot --out heritage_export --incremental
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS HeritageMessages (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    date_ts REAL,
    from_user_id INTEGER,
    reply_to_message_id INTEGER,
    text TEXT,
    media_type TEXT,
    media_file_id TEXT,
    media_path TEXT,
    raw_json TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS ExportState (
    peer_key TEXT PRIMARY KEY,
    chat_id INTEGER,
    oldest_message_id INTEGER DEFAULT 0,
    newest_message_id INTEGER DEFAULT 0,
    total_saved INTEGER DEFAULT 0,
    backfill_complete INTEGER DEFAULT 0,
    updated_at REAL NOT NULL
);
"""


def _init_store(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def _resolve_api_credentials() -> tuple[int, str]:
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / ".env")
    raw_id = os.getenv("TG_API_ID") or os.getenv("API_ID") or ""
    raw_hash = os.getenv("TG_API_HASH") or os.getenv("API_HASH") or ""
    raw_id = raw_id.strip()
    raw_hash = raw_hash.strip()
    if not (raw_id.isascii() and raw_id.isdigit() and raw_hash):
        raise SystemExit(
            "Missing TG_API_ID / TG_API_HASH (or API_ID / API_HASH) in environment or .env. "
            "Create them at https://my.telegram.org and add ONLY to .env (never commit!)."
        )
    return int(raw_id), raw_hash


def _extract_media_meta(msg: Any) -> tuple[Optional[str], Optional[str]]:
    for attr in ("photo", "video", "animation", "document", "voice", "audio", "sticker", "video_note"):
        media_obj = getattr(msg, attr, None)
        if media_obj is not None:
            return attr, getattr(media_obj, "file_id", None)
    return None, None


def _serialize_message(msg: Any, media_path: Optional[str] = None) -> dict[str, Any]:
    chat_obj = getattr(msg, "chat", None)
    from_obj = getattr(msg, "from_user", None)
    date_obj = getattr(msg, "date", None)
    date_ts = float(date_obj.timestamp()) if date_obj is not None and hasattr(date_obj, "timestamp") else None
    text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    media_type, media_file_id = _extract_media_meta(msg)
    return {
        "chat_id": int(getattr(chat_obj, "id", 0) or 0),
        "message_id": int(getattr(msg, "id", 0) or 0),
        "date_ts": date_ts,
        "date_iso": date_obj.isoformat() if date_obj is not None and hasattr(date_obj, "isoformat") else None,
        "from_user_id": int(getattr(from_obj, "id", 0) or 0) if from_obj is not None else None,
        "reply_to_message_id": getattr(msg, "reply_to_message_id", None),
        "text": text,
        "media_type": media_type,
        "media_file_id": media_file_id,
        "media_path": media_path,
        "forward_date": (
            msg.forward_date.isoformat()
            if getattr(msg, "forward_date", None) is not None and hasattr(msg.forward_date, "isoformat")
            else None
        ),
    }


def _export_jsonl(conn: sqlite3.Connection, chat_id: int, out_jsonl: Path) -> int:
    """Writes messages strictly oldest -> newest (ORDER BY message_id ASC) into JSONL."""
    count = 0
    tmp_path = out_jsonl.with_suffix(".jsonl.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        cur = conn.execute(
            "SELECT raw_json FROM HeritageMessages WHERE chat_id = ? ORDER BY message_id ASC",
            (chat_id,),
        )
        for (raw_json,) in cur:
            fh.write(raw_json)
            fh.write("\n")
            count += 1
    tmp_path.replace(out_jsonl)
    return count


def _safe_peer(raw_peer: str) -> str | int:
    s = raw_peer.strip()
    if s.lstrip("-").isascii() and s.lstrip("-").isdigit():
        return int(s)
    return s


def _load_state(conn: sqlite3.Connection, peer_key: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT chat_id, oldest_message_id, newest_message_id, total_saved, backfill_complete "
        "FROM ExportState WHERE peer_key = ?",
        (peer_key,),
    ).fetchone()
    if not row:
        return {
            "chat_id": 0,
            "oldest_message_id": 0,
            "newest_message_id": 0,
            "total_saved": 0,
            "backfill_complete": 0,
        }
    return {
        "chat_id": int(row[0] or 0),
        "oldest_message_id": int(row[1] or 0),
        "newest_message_id": int(row[2] or 0),
        "total_saved": int(row[3] or 0),
        "backfill_complete": int(row[4] or 0),
    }


def _save_state(conn: sqlite3.Connection, peer_key: str, state: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO ExportState (peer_key, chat_id, oldest_message_id, newest_message_id, total_saved, backfill_complete, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(peer_key) DO UPDATE SET "
        "chat_id=excluded.chat_id, oldest_message_id=excluded.oldest_message_id, "
        "newest_message_id=excluded.newest_message_id, total_saved=excluded.total_saved, "
        "backfill_complete=excluded.backfill_complete, updated_at=excluded.updated_at",
        (
            peer_key,
            state["chat_id"],
            state["oldest_message_id"],
            state["newest_message_id"],
            state["total_saved"],
            state["backfill_complete"],
            time.time(),
        ),
    )


async def _fetch_history(args: argparse.Namespace) -> int:
    from pyrogram import Client
    from pyrogram.errors import FloodWait

    api_id, api_hash = _resolve_api_credentials()
    out_dir = Path(args.out).resolve()
    media_dir = out_dir / "media"
    db_path = out_dir / "heritage_archive.sqlite"
    jsonl_path = out_dir / "messages_oldest_first.jsonl"
    session_path = Path(args.session).resolve() if args.session else (out_dir / "tgach_heritage_user")

    out_dir.mkdir(parents=True, exist_ok=True)
    if args.with_media:
        media_dir.mkdir(parents=True, exist_ok=True)

    conn = _init_store(db_path)
    peer = _safe_peer(args.peer)
    peer_key = str(peer)
    state = _load_state(conn, peer_key)

    client = Client(
        name=str(session_path),
        api_id=api_id,
        api_hash=api_hash,
        workdir=str(session_path.parent),
    )

    try:
        async with client:
            chat = await client.get_chat(peer)
            chat_id = int(chat.id)
            state["chat_id"] = chat_id
            print(f"[heritage] Connected to chat_id={chat_id} ({getattr(chat, 'username', None) or getattr(chat, 'title', '')})")

            if args.dry_run:
                total = await client.get_chat_history_count(chat_id)
                print(f"[heritage] DRY RUN: approx total messages = {total}, saved = {state['total_saved']}")
                return 0

            stop_at_id = state["newest_message_id"] if args.incremental and state["newest_message_id"] > 0 else 0
            offset_id = 0 if args.incremental else state["oldest_message_id"]
            if not args.incremental and state["backfill_complete"]:
                print("[heritage] Backfill already marked complete. Use --incremental for newer messages.")
                exported = _export_jsonl(conn, chat_id, jsonl_path)
                print(f"[heritage] Re-exported {exported} messages to {jsonl_path}")
                return 0

            batch: list[tuple[Any, ...]] = []
            fetched = 0
            reached_end = False

            while True:
                if args.limit and fetched >= args.limit:
                    break
                batch_limit = args.batch_size
                if args.limit:
                    batch_limit = min(batch_limit, args.limit - fetched)

                try:
                    page = []
                    async for msg in client.get_chat_history(chat_id, limit=batch_limit, offset_id=offset_id):
                        page.append(msg)
                except FloodWait as fw:
                    wait_s = int(getattr(fw, "value", 15)) + 3
                    print(f"[heritage] FloodWait {wait_s}s — sleeping cleanly...", flush=True)
                    await asyncio.sleep(wait_s)
                    continue

                if not page:
                    reached_end = True
                    break

                for msg in page:
                    mid = int(msg.id)
                    if stop_at_id and mid <= stop_at_id:
                        reached_end = True
                        break
                    media_path = None
                    if args.with_media and _extract_media_meta(msg)[0] is not None:
                        target_base = media_dir / f"{mid}"
                        for attempt in range(3):
                            try:
                                dl = await client.download_media(msg, file_name=str(target_base))
                                media_path = str(Path(dl).relative_to(out_dir)) if dl else None
                                break
                            except FloodWait as fw:
                                wait_s = int(getattr(fw, "value", 15)) + 3
                                print(f"[heritage] Media FloodWait {wait_s}s (msg {mid})...", flush=True)
                                await asyncio.sleep(wait_s)
                            except Exception as dl_err:
                                print(f"[heritage] Media download skipped for msg {mid}: {dl_err}", flush=True)
                                break
                    row_dict = _serialize_message(msg, media_path=media_path)
                    batch.append((
                        row_dict["chat_id"],
                        row_dict["message_id"],
                        row_dict["date_ts"],
                        row_dict["from_user_id"],
                        row_dict["reply_to_message_id"],
                        row_dict["text"],
                        row_dict["media_type"],
                        row_dict["media_file_id"],
                        row_dict["media_path"],
                        json.dumps(row_dict, ensure_ascii=False),
                    ))
                    if state["oldest_message_id"] == 0 or mid < state["oldest_message_id"]:
                        state["oldest_message_id"] = mid
                    if mid > state["newest_message_id"]:
                        state["newest_message_id"] = mid
                    offset_id = mid
                    fetched += 1

                if batch:
                    conn.executemany(
                        "INSERT OR IGNORE INTO HeritageMessages "
                        "(chat_id, message_id, date_ts, from_user_id, reply_to_message_id, text, media_type, media_file_id, media_path, raw_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    batch.clear()
                    state["total_saved"] = int(
                        conn.execute("SELECT COUNT(*) FROM HeritageMessages WHERE chat_id = ?", (chat_id,)).fetchone()[0]
                    )
                    _save_state(conn, peer_key, state)
                    conn.commit()
                    print(
                        f"[heritage] Saved total={state['total_saved']} "
                        f"(oldest={state['oldest_message_id']}, newest={state['newest_message_id']})",
                        flush=True,
                    )

                if reached_end:
                    break
                if args.sleep > 0:
                    await asyncio.sleep(args.sleep)

            if reached_end and not args.incremental:
                state["backfill_complete"] = 1
                _save_state(conn, peer_key, state)
                conn.commit()

            exported = _export_jsonl(conn, chat_id, jsonl_path)
            print(f"[heritage] Done. Exported {exported} messages (oldest->newest) to {jsonl_path}")
            return 0
    finally:
        conn.close()


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only Pyrogram heritage archiver for TGACH")
    parser.add_argument("--peer", required=True, help="Bot username/channel (e.g. @dvach_chatbot or numeric id)")
    parser.add_argument("--out", default="heritage_export", help="Output directory (never dvach_bot.db)")
    parser.add_argument("--session", default="", help="Optional Pyrogram session file path (default: <out>/tgach_heritage_user)")
    parser.add_argument("--batch-size", type=int, default=100, help="Messages per MTProto request (default: 100)")
    parser.add_argument("--sleep", type=float, default=1.0, help="Delay between batches in seconds (default: 1.0)")
    parser.add_argument("--limit", type=int, default=0, help="Optional max messages to fetch in this run (0 = all)")
    parser.add_argument("--with-media", action="store_true", help="Also download media files")
    parser.add_argument("--incremental", action="store_true", help="Fetch only messages newer than newest_message_id")
    parser.add_argument("--dry-run", action="store_true", help="Only print message count without downloading")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    if args.out.lower().endswith(".db") and "dvach_bot" in args.out.lower():
        raise SystemExit("Refusing to write into dvach_bot.db.")
    return asyncio.run(_fetch_history(args))


if __name__ == "__main__":
    raise SystemExit(main())
