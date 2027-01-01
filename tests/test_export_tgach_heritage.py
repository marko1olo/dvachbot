# -*- coding: utf-8 -*-
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tools import export_tgach_heritage as exp


def test_heritage_store_resume_and_oldest_first_jsonl(tmp_path):
    db_path = tmp_path / "heritage_archive.sqlite"
    jsonl_path = tmp_path / "messages_oldest_first.jsonl"
    conn = exp._init_store(db_path)
    try:
        msgs = [
            SimpleNamespace(
                id=30,
                chat=SimpleNamespace(id=-100123),
                from_user=SimpleNamespace(id=42),
                date=datetime(2027, 1, 2, 0, 0, 30, tzinfo=timezone.utc),
                reply_to_message_id=10,
                text="third",
                caption=None,
                photo=None,
                video=None,
                animation=None,
                document=None,
                voice=None,
                audio=None,
                sticker=None,
                video_note=None,
                forward_date=None,
            ),
            SimpleNamespace(
                id=10,
                chat=SimpleNamespace(id=-100123),
                from_user=None,
                date=datetime(2027, 1, 1, 0, 0, 10, tzinfo=timezone.utc),
                reply_to_message_id=None,
                text=None,
                caption="first photo",
                photo=SimpleNamespace(file_id="fid_10"),
                video=None,
                animation=None,
                document=None,
                voice=None,
                audio=None,
                sticker=None,
                video_note=None,
                forward_date=None,
            ),
        ]
        rows = []
        for m in msgs:
            d = exp._serialize_message(m)
            rows.append((
                d["chat_id"], d["message_id"], d["date_ts"], d["from_user_id"],
                d["reply_to_message_id"], d["text"], d["media_type"], d["media_file_id"],
                d["media_path"], json.dumps(d, ensure_ascii=False),
            ))
        conn.executemany(
            "INSERT OR IGNORE INTO HeritageMessages "
            "(chat_id, message_id, date_ts, from_user_id, reply_to_message_id, text, media_type, media_file_id, media_path, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        # Re-insert duplicate message_id 10 — must remain idempotent
        conn.execute(
            "INSERT OR IGNORE INTO HeritageMessages "
            "(chat_id, message_id, date_ts, from_user_id, reply_to_message_id, text, media_type, media_file_id, media_path, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows[1],
        )
        state = {
            "chat_id": -100123,
            "oldest_message_id": 10,
            "newest_message_id": 30,
            "total_saved": 2,
            "backfill_complete": 1,
        }
        exp._save_state(conn, "@dvach_chatbot", state)
        conn.commit()

        loaded = exp._load_state(conn, "@dvach_chatbot")
        assert loaded["oldest_message_id"] == 10
        assert loaded["newest_message_id"] == 30
        assert loaded["total_saved"] == 2
        assert loaded["backfill_complete"] == 1

        exported = exp._export_jsonl(conn, -100123, jsonl_path)
        assert exported == 2
        lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
        assert [x["message_id"] for x in lines] == [10, 30]
        assert lines[0]["media_type"] == "photo"
        assert lines[0]["text"] == "first photo"
        assert lines[1]["reply_to_message_id"] == 10
    finally:
        conn.close()


def test_heritage_refuses_dvach_bot_db():
    with pytest.raises(SystemExit):
        exp.main(["--peer", "@dvach_chatbot", "--out", "C:/dev/dvachbot/dvach_bot.db"])
