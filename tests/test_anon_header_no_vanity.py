# -*- coding: utf-8 -*-
"""Regression tests for anonymity policy (no vanity nicks/titles/colors in public headers),
vanity prefix shop refusal, hat_crown wardrobe-only purchase, and _strip_hallucinated_post_refs edge cases.
"""
from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.database
import main
from post_helpers import _get_author_prefix, format_header, format_thread_post_header
from summarize import sanitize_summary_html


@pytest.mark.asyncio
async def test_get_author_prefix_strips_vanity_keeps_debuffs(isolated_test_db):
    """Public anonymous headers MUST strip custom_prefix, badge_color, and wardrobe emojis
    while keeping punitive debuffs (shit, vomit, flags).
    """
    db = isolated_test_db
    user_id = 88001
    board_id = "b"
    now_ts = int(time.time())
    active_items = {
        "badge_color": "gold",
        "badge_color_active": True,
        "badge_color_expires": now_ts + 3600,
        "equipped_head": "hat_crown",
        "hat_crown_is_permanent": True,
        "equipped_face": "face_monocle",
        "face_monocle_is_permanent": True,
        "equipped_wrist": "luxury_watch",
        "luxury_watch": True,
        "shit_until": now_ts + 3600,
        "vomit_until": now_ts + 3600,
        "flag_ua_until": now_ts + 3600,
        "flag_ru_until": now_ts + 3600,
    }
    await db.execute(
        "INSERT INTO Users (user_id, board_id, active_items, custom_prefix, prefix_expires_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (user_id, board_id, json.dumps(active_items), "[VIP Анон]", now_ts + 3600),
    )
    await db.commit()

    prefix = await _get_author_prefix(user_id, board_id)
    assert "💩" in prefix
    assert "🤮" in prefix
    assert "🇺🇦" in prefix
    assert "🇷🇺" in prefix
    for banned in ("[VIP Анон]", "VIP", "🟡", "👑", "⚜️", "Олигарх", "⌚"):
        assert banned not in prefix

    hdr = await format_header(board_id=board_id, post_num=123456, author_id=user_id, stream="ru")
    assert "💩" in hdr
    for banned in ("[VIP Анон]", "🟡", "👑", "⚜️", "⌚"):
        assert banned not in hdr

    th_hdr = await format_thread_post_header(
        board_id=board_id,
        local_post_num=5,
        author_id=user_id,
        thread_info={"op_id": 999},
        stream="ru",
    )
    assert "💩" in th_hdr
    for banned in ("[VIP Анон]", "🟡", "👑", "⚜️", "⌚"):
        assert banned not in th_hdr


@pytest.mark.asyncio
async def test_get_author_prefix_only_vanity_returns_empty(isolated_test_db):
    """Author with only vanity prefix and badge_color gets an empty public prefix."""
    db = isolated_test_db
    user_id = 88002
    now_ts = int(time.time())
    active_items = {
        "badge_color": "purple",
        "badge_color_active": True,
        "badge_color_expires": now_ts + 3600,
    }
    await db.execute(
        "INSERT INTO Users (user_id, board_id, active_items, custom_prefix, prefix_expires_at) "
        "VALUES (?, 'b', ?, ?, ?)",
        (user_id, json.dumps(active_items), "[Владелец]", now_ts + 3600),
    )
    await db.commit()

    assert await _get_author_prefix(user_id, "b") == ""


@pytest.mark.asyncio
async def test_buy_prefix_refuses_without_deduction_or_db_write(isolated_test_db):
    """Calling execute_shop_purchase(..., 'prefix') refuses sharply without charging or writing custom_prefix."""
    db = isolated_test_db
    user_id = 88003
    board_id = "b"
    start_bal = 5000.0
    await common.database.add_user_global_balance(db, user_id, board_id, start_bal)

    ok, msg, new_bal = await main.execute_shop_purchase(db, user_id, board_id, "prefix")
    assert ok is False
    assert new_bal == pytest.approx(start_bal)
    assert "анонимн" in msg.lower()
    assert "/buy shit" in msg or "/buy janitor" in msg

    async with db.execute(
        "SELECT balance, custom_prefix, prefix_expires_at FROM Users WHERE user_id = ? AND board_id = ?",
        (user_id, board_id),
    ) as c:
        row = await c.fetchone()
    assert row[0] == pytest.approx(start_bal)
    assert row[1] is None
    assert not row[2]


@pytest.mark.asyncio
async def test_buy_hat_crown_stays_wardrobe_only(isolated_test_db):
    """Buying hat_crown equips it in wardrobe active_items without writing Users.custom_prefix."""
    db = isolated_test_db
    user_id = 88004
    board_id = "b"
    start_bal = 5000.0
    await common.database.add_user_global_balance(db, user_id, board_id, start_bal)

    ok, msg, new_bal = await main.execute_shop_purchase(db, user_id, board_id, "hat_crown")
    assert ok is True
    assert new_bal < start_bal
    assert "VIP Префикс" not in msg

    async with db.execute(
        "SELECT active_items, custom_prefix, prefix_expires_at FROM Users WHERE user_id = ? AND board_id = ?",
        (user_id, board_id),
    ) as c:
        row = await c.fetchone()
    active_items = json.loads(row[0])
    assert active_items.get("equipped_head") == "hat_crown"
    assert active_items.get("owned_hat_crown") is True
    assert row[1] is None
    assert not row[2]
    assert await _get_author_prefix(user_id, board_id) == ""


@pytest.mark.parametrize(
    "raw,valid_nums,expected,absent",
    [
        ("Финал (<>>999999>) конец", {631204}, "Финал конец", ("<>", "()", "999999")),
        ("Цитата «<>» конец", {631204}, "Цитата конец", ("<>", "«»")),
        ("Цитата «<>>999999>» конец", {631204}, "Цитата конец", ("<>", "«»", "999999")),
        ("Смотри >>999999, >>999998.", {631204}, "Смотри.", ("999999", "999998", ",.")),
        ("Смотри >>999999, >>999998", {631204}, "Смотри", ("999999", "999998", ",")),
        ("Смотри >>999999, >>631204.", {631204}, "Смотри >>631204.", ("999999", " ,")),
        ("Смотри >>631204, >>999998.", {631204}, "Смотри >>631204.", ("999998", ",.")),
        ("Срез <&gt;&gt;999999&gt; конец", {631204}, "Срез конец", ("&gt;", "999999", "<>")),
        ("Код <code>a <> b</code> и «<>» конец", {631204}, "Код <code>a <> b</code> и конец", ("«»",)),
    ],
)
def test_strip_hallucinated_post_refs_edge_cases(raw, valid_nums, expected, absent):
    cleaned = main._strip_hallucinated_post_refs(raw, valid_nums)
    assert cleaned == expected
    sanitized = sanitize_summary_html(cleaned)
    for bad in absent:
        assert bad not in cleaned
        assert bad not in sanitized


@pytest.mark.asyncio
async def test_cmd_summarize_escapes_thread_title_and_handles_none_info():
    """cmd_summarize must escape thread_title HTML so <script>/& in titles don't break Telegram parse."""
    b_state = {
        "last_summarize_time": 0,
        "users": {"active": {10}, "banned": set()},
        "user_state": {10: {"location": "t_1"}},
    }
    msg = MagicMock()
    msg.from_user = MagicMock(id=10)
    msg.chat = MagicMock(id=-1001)
    msg.text = "/sum"
    msg.caption = None
    msg.bot = AsyncMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append(payload)

    with patch.object(main, "board_data", {"thread": b_state}), \
         patch.object(main, "THREAD_BOARDS", {"thread"}), \
         patch.object(main, "BOARD_CONFIG", {"thread": {"name": "/t/"}}), \
         patch.object(main, "get_thread_info", return_value={"title": "<evil> & «тест»", "subscribers": {10}}), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("p", "info", "#635043 Анон: тест " * 15, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=AsyncMock(return_value="<b>Нормальный</b> " + ("текст разбора #635043 " * 15))), \
         patch.object(main, "create_post", new=AsyncMock(return_value=7788)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="Пост №7788")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue):
        await main.cmd_summarize(msg, board_id="thread", stream="ru")

    assert len(enqueued) == 1
    out = enqueued[0]["content"]["text"]
    assert "<evil>" not in out
    assert "&lt;evil&gt;" in out
    assert "&amp;" in out
