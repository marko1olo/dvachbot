# -*- coding: utf-8 -*-
"""Tests for admin-only /userlog <user_id> [limit] command in admin_manager."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import admin_manager
from common.user_action_log import record_user_action


def _make_message(uid: int | None, text: str) -> MagicMock:
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=uid, is_bot=False) if uid is not None else None
    msg.chat = SimpleNamespace(id=uid or 1, type="private")
    msg.text = text
    msg.caption = None
    msg.answer = AsyncMock()
    return msg


def test_userlog_registered_on_mounted_archive_admin_router():
    callbacks = {h.callback for h in admin_manager.archive_admin_router.message.handlers}
    assert admin_manager.cmd_userlog in callbacks


@pytest.mark.asyncio
async def test_userlog_denies_non_admin_and_missing_user():
    msg_user = _make_message(555001, "/userlog 777001")
    with patch.object(admin_manager, "is_admin", return_value=False), \
         patch("common.config.ADMIN_IDS", set()), \
         patch("common.user_action_log.get_user_action_history", new_callable=AsyncMock) as mock_hist, \
         patch("common.user_action_log.get_user_action_summary", new_callable=AsyncMock) as mock_sum:
        await admin_manager.cmd_userlog(msg_user, board_id="b")

    msg_user.answer.assert_not_awaited()
    mock_hist.assert_not_awaited()
    mock_sum.assert_not_awaited()

    msg_no_from = _make_message(None, "/userlog 777001")
    await admin_manager.cmd_userlog(msg_no_from, board_id="b")
    msg_no_from.answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "/userlog",
        "/userlog   ",
        "/userlog notanid",
        "/userlog @username",
        "/userlog @",
        "/userlog -42",
        "/userlog 0",
        "/userlog 777001 abc",
        "/userlog 12.34",
    ],
)
async def test_userlog_invalid_or_missing_args_shows_usage(text: str):
    msg = _make_message(111, text)
    with patch.object(admin_manager, "is_admin", return_value=True):
        await admin_manager.cmd_userlog(msg, board_id="b")

    msg.answer.assert_awaited_once()
    reply_text = msg.answer.call_args.args[0]
    assert "/userlog" in reply_text
    assert "user_id" in reply_text
    assert msg.answer.call_args.kwargs.get("parse_mode") == "HTML"


@pytest.mark.asyncio
async def test_userlog_valid_admin_returns_formatted_escaped_report(isolated_test_db):
    target_uid = 777001
    now = time.time()
    fake_tg = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789"

    await record_user_action(
        target_uid,
        "cmd",
        board_id="b",
        status="ok",
        target_ref="cmd:/start",
        detail="first action",
        created_at=now - 120,
    )
    await record_user_action(
        target_uid,
        "msg_recv",
        board_id="po",
        status="blocked",
        target_ref="post:55",
        detail=f"<script>alert(1)</script> {fake_tg}",
        created_at=now - 60,
    )
    await record_user_action(
        target_uid,
        "media_upload",
        board_id="b",
        status="failed",
        target_ref="post:56",
        detail="timeout err",
        created_at=now - 10,
    )

    msg = _make_message(999, f"/userlog {target_uid}")
    with patch.object(admin_manager, "is_admin", return_value=True):
        await admin_manager.cmd_userlog(msg, board_id="b")

    msg.answer.assert_awaited_once()
    report = msg.answer.call_args.args[0]
    assert msg.answer.call_args.kwargs.get("parse_mode") == "HTML"
    assert len(report) <= 4000
    assert str(target_uid) in report
    assert "24ч: всего 3" in report
    assert "blocked 1" in report
    assert "failed 1" in report
    assert "media_upload" in report
    assert "msg_recv" in report
    assert "cmd:/start" in report
    assert "<script>" not in report
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in report
    assert fake_tg not in report


@pytest.mark.asyncio
async def test_userlog_strips_at_prefix_and_clamps_limit(isolated_test_db):
    target_uid = 777002
    now = time.time()
    for idx in range(55):
        await record_user_action(
            target_uid,
            f"act_{idx:02d}",
            board_id="b",
            status="ok",
            detail=("x" * 90) + f" #{idx:02d}",
            created_at=now - (60 - idx),
        )

    # @ prefix + explicit small limit=2
    msg_small = _make_message(888, f"/userlog @{target_uid} 2")
    with patch.object(admin_manager, "is_admin", return_value=False), \
         patch("common.config.ADMIN_IDS", {888}):
        await admin_manager.cmd_userlog(msg_small, board_id=None)

    report_small = msg_small.answer.call_args.args[0]
    assert "act_54" in report_small
    assert "act_53" in report_small
    assert "act_52" not in report_small
    assert "24ч: всего 55" in report_small

    # Limit clamped high (999 -> 50) and report bounded <= 4000 chars
    msg_high = _make_message(888, f"/userlog {target_uid} 999")
    with patch.object(admin_manager, "is_admin", return_value=True), \
         patch(
             "common.user_action_log.get_user_action_history",
             wraps=__import__("common.user_action_log", fromlist=["get_user_action_history"]).get_user_action_history,
         ) as spy_hist:
        await admin_manager.cmd_userlog(msg_high, board_id="b")

    assert spy_hist.call_args.kwargs.get("limit") == 50
    report_high = msg_high.answer.call_args.args[0]
    assert len(report_high) <= 4000

    # Limit clamped low (0 -> 1, -5 -> 1)
    for raw_lim in ("0", "-5"):
        msg_low = _make_message(888, f"/userlog {target_uid} {raw_lim}")
        with patch.object(admin_manager, "is_admin", return_value=True), \
             patch(
                 "common.user_action_log.get_user_action_history",
                 wraps=__import__("common.user_action_log", fromlist=["get_user_action_history"]).get_user_action_history,
             ) as spy_low:
            await admin_manager.cmd_userlog(msg_low, board_id="b")
        assert spy_low.call_args.kwargs.get("limit") == 1
        rep_low = msg_low.answer.call_args.args[0]
        assert "act_54" in rep_low
        assert "act_53" not in rep_low


@pytest.mark.asyncio
async def test_userlog_defensive_html_truncation_over_4000():
    oversized = "<b>" + ("A" * 4500) + "</b>"
    msg = _make_message(777, "/userlog 777003 10")
    with patch.object(admin_manager, "is_admin", return_value=True), \
         patch("common.user_action_log.get_user_action_history", new_callable=AsyncMock, return_value=[]), \
         patch("common.user_action_log.get_user_action_summary", new_callable=AsyncMock, return_value={}), \
         patch("common.user_action_log.format_user_action_report", return_value=oversized):
        await admin_manager.cmd_userlog(msg, board_id="b")

    report = msg.answer.call_args.args[0]
    assert len(report) <= 4000
    assert report.endswith("</b>")
