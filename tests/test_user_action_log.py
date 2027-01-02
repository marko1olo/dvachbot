# -*- coding: utf-8 -*-
"""Tests for common.user_action_log (isolated SQLite WAL test DB only)."""

import asyncio
import json
import sqlite3
import time
from unittest.mock import patch

import pytest

from common.user_action_log import (
    USER_ACTION_DETAIL_MAX_LEN,
    USER_ACTION_META_MAX_LEN,
    ensure_user_action_log_schema,
    format_user_action_report,
    get_user_action_history,
    get_user_action_summary,
    log_user_action_bg,
    prune_old_user_actions,
    record_user_action,
    sanitize_action_meta,
)


@pytest.mark.asyncio
async def test_record_history_summary_and_lazy_schema(isolated_test_db):
    base_ts = 1_800_000_000.0

    # Invalid user IDs are silently ignored
    assert await record_user_action(0, "cmd") is None
    assert await record_user_action(-5, "cmd") is None
    assert await record_user_action(None, "cmd") is None
    assert await record_user_action(True, "cmd") is None

    # First write lazily creates UserActionLogs + indices without raising
    row1 = await record_user_action(
        101,
        "msg_recv",
        board_id="b",
        status="ok",
        target_ref="post:1001",
        detail="hello world",
        meta={"kind": "text", "len": 11},
        created_at=base_ts - 60,
    )
    row2 = await record_user_action(
        101,
        "media_upload",
        board_id="sex",
        status="failed",
        target_ref="post:1002",
        detail="timeout on upload",
        meta={"mime": "image/jpeg"},
        created_at=base_ts - 30,
    )
    row3 = await record_user_action(
        101,
        "cmd",
        board_id="b",
        status="cooldown",
        target_ref="cmd:/buy",
        detail="wait 5s",
        created_at=base_ts - 3 * 86400,
    )
    row4 = await record_user_action(
        101,
        "shadow_reject",
        board_id="b",
        status="dropped",
        target_ref="post:1004",
        created_at=base_ts - 10 * 86400,
    )
    row5 = await record_user_action(
        101,
        "mute_block",
        board_id="b",
        status="blocked",
        target_ref="cmd:/post",
        detail="muted",
        created_at=base_ts - 10,
    )
    assert all(isinstance(r, int) and r > 0 for r in (row1, row2, row3, row4, row5))

    # Verify indices exist
    async with isolated_test_db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='UserActionLogs'"
    ) as cur:
        idx_names = {r[0] for r in await cur.fetchall()}
    assert {
        "idx_useractionlogs_user_ts",
        "idx_useractionlogs_action_status_ts",
        "idx_useractionlogs_created",
    }.issubset(idx_names)

    # Full history ordered newest-first
    hist = await get_user_action_history(101, limit=10)
    assert [h["id"] for h in hist] == [row5, row2, row1, row3, row4]

    # Filters: action, status, hours
    only_failed = await get_user_action_history(101, status="failed")
    assert len(only_failed) == 1 and only_failed[0]["action"] == "media_upload"
    only_cmd = await get_user_action_history(101, action="cmd")
    assert len(only_cmd) == 1 and only_cmd[0]["target_ref"] == "cmd:/buy"
    last_hour = await get_user_action_history(101, hours=1, now_ts=base_ts)
    assert len(last_hour) == 3

    # Unknown status returns empty cleanly
    assert await get_user_action_history(101, status="nonexistent") == []

    # Masked user_id mode does not return raw TG ID
    masked = await get_user_action_history(101, limit=1, mask_user_id=True)
    assert masked[0]["user_id"] != 101
    assert str(masked[0]["user_id"]).startswith("u-")

    # Summary counts 24h / 7d / total and latest failed/blocked issue
    summary = await get_user_action_summary(101, now_ts=base_ts)
    assert summary["counts_24h"] == {
        "ok": 1,
        "blocked": 1,
        "failed": 1,
        "cooldown": 0,
        "dropped": 0,
        "total": 3,
    }
    assert summary["counts_7d"] == {
        "ok": 1,
        "blocked": 1,
        "failed": 1,
        "cooldown": 1,
        "dropped": 0,
        "total": 4,
    }
    assert summary["total"] == 5
    assert summary["last_ts"] == base_ts - 10
    assert summary["last_issue"]["id"] == row5
    assert summary["last_issue"]["status"] == "blocked"


def test_secret_redaction_binary_stripping_and_length_caps():
    fake_tg = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789"
    fake_groq = "gsk_1234567890abcdefghijklmnop"
    meta_json = sanitize_action_meta(
        {
            "ok_key": "value",
            "api_token": "should-be-dropped",
            "Authorization": "Bearer secret",
            "raw_bytes": b"\x89PNG\r\n\x1a\n",
            "nested": {"msg": f"boom {fake_tg} {fake_groq}", "blob": bytearray(b"abc")},
            "big": "x" * 1500,
        }
    )
    assert len(meta_json) <= USER_ACTION_META_MAX_LEN
    parsed = json.loads(meta_json)
    assert "api_token" not in parsed
    assert "Authorization" not in parsed
    assert "raw_bytes" not in parsed
    assert fake_tg not in meta_json
    assert fake_groq not in meta_json
    if "nested" in parsed:
        assert "blob" not in parsed["nested"]


@pytest.mark.asyncio
async def test_detail_redacted_and_clipped_and_error_resilience(isolated_test_db):
    fake_key = "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz0123456"
    long_detail = f"err key={fake_key} " + ("z" * 900)
    rid = await record_user_action(
        202,
        "error",
        status="invalid_status_falls_back_ok",
        detail=long_detail,
        target_ref=f"https://example.invalid?key={fake_key}",
    )
    assert rid is not None
    rows = await get_user_action_history(202, limit=5)
    assert len(rows) == 1
    assert rows[0]["status"] == "ok"
    assert len(rows[0]["detail"]) <= USER_ACTION_DETAIL_MAX_LEN
    assert fake_key not in rows[0]["detail"]
    assert fake_key not in rows[0]["target_ref"]

    # OperationalError locked/busy never escapes record_user_action
    with patch("common.user_action_log.get_pool", side_effect=sqlite3.OperationalError("database is locked")):
        assert await record_user_action(202, "cmd", detail="locked test") is None


@pytest.mark.asyncio
async def test_prune_old_user_actions_batched(isolated_test_db):
    await ensure_user_action_log_schema(isolated_test_db)
    now = time.time()
    for i in range(5):
        await record_user_action(303, "msg_recv", created_at=now - (40 + i) * 86400)
    for i in range(2):
        await record_user_action(303, "msg_recv", created_at=now - 5 * 86400)

    deleted = await prune_old_user_actions(retention_days=30, batch_size=2, max_batches=10, now_ts=now)
    assert deleted == 5
    remaining = await get_user_action_history(303, limit=20)
    assert len(remaining) == 2


def test_format_user_action_report_escapes_html_and_redacts():
    fake_tg = "987654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ987654321"
    entries = [
        {
            "action": "cmd",
            "status": "failed",
            "board_id": "b<b>",
            "target_ref": f"cmd:/x?key=secret123",
            "detail": f"<script>alert(1)</script> {fake_tg}",
            "created_at": 1_800_000_000.0,
        }
    ]
    summary = {
        "counts_24h": {"ok": 2, "blocked": 1, "failed": 1, "cooldown": 0, "dropped": 0, "total": 4},
        "counts_7d": {"ok": 5, "blocked": 2, "failed": 1, "cooldown": 1, "dropped": 0, "total": 9},
        "last_issue": entries[0],
    }
    html_out = format_user_action_report(404, entries, summary)
    assert "<script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert "b&lt;b&gt;" in html_out
    assert fake_tg not in html_out
    assert "secret123" not in html_out
    assert "blocked 1" in html_out
    assert len(html_out) <= 4096


@pytest.mark.asyncio
async def test_log_user_action_bg_via_spawn_task(isolated_test_db):
    assert log_user_action_bg(0, "cmd") is None
    task = log_user_action_bg(505, "callback", board_id="b", target_ref="cb:bonus_daily", meta={"ok": True})
    assert isinstance(task, asyncio.Task)
    row_id = await task
    assert isinstance(row_id, int) and row_id > 0
    hist = await get_user_action_history(505, limit=5)
    assert len(hist) == 1 and hist[0]["target_ref"] == "cb:bonus_daily"
