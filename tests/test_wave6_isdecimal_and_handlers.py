# -*- coding: utf-8 -*-
"""Wave 6 targeted tests: strict ASCII isdecimal() guards and cb_create_thread_cancel dedup."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.filters import StateFilter

import japanese_translator as jt
import main
from common import board_config, bot_helpers, database, referral_engine


class _FakeCursor:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = list(rows or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return self._rows


class _RecordingDB:
    def __init__(self, found_user_id: int | None = None, alias_user_id: int | None = None):
        self.queries: list[tuple[str, tuple]] = []
        self._found_user_id = found_user_id
        self._alias_user_id = alias_user_id

    def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params)))
        if "SELECT 1 FROM Users" in sql:
            if self._found_user_id is not None and params == (self._found_user_id,):
                return _FakeCursor(row=(1,))
            return _FakeCursor(row=None)
        if "ReferralAliases" in sql:
            if self._alias_user_id is not None:
                return _FakeCursor(row=(self._alias_user_id,))
            return _FakeCursor(row=None)
        return _FakeCursor(row=None, rows=[])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12345, 67890", {12345, 67890}),
        (" 42 , 007 ", {42, 7}),
        ("², ①, ٠, ٥, ١٢٣٤٥, 123², 12345", {12345}),
        ("², ①, ٠", set()),
        ("", set()),
    ],
)
def test_parse_admins_accepts_only_ascii_decimal(raw: str, expected: set[int]):
    assert board_config.parse_admins(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_target", ["²²²²²²", "①①①①①①", "٠٠٠٠٠٠", "١٢٣٤٥٦"])
async def test_resolve_target_user_id_rejects_non_ascii_and_unicode_digits(bad_target: str):
    for fn in (bot_helpers.resolve_target_user_id, main._resolve_target_user_id):
        db = _RecordingDB(found_user_id=123456)
        assert await fn(db, bad_target) is None
        assert not any("SELECT 1 FROM Users" in sql for sql, _ in db.queries)


@pytest.mark.asyncio
async def test_resolve_target_user_id_accepts_ascii_digits():
    for fn in (bot_helpers.resolve_target_user_id, main._resolve_target_user_id):
        db = _RecordingDB(found_user_id=123456)
        assert await fn(db, "123456") == 123456
        assert any("SELECT 1 FROM Users" in sql and params == (123456,) for sql, params in db.queries)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_code", ["²²²²²²²", "①①①①①①①", "٠٠٠٠٠٠٠", "١٢٣٤٥٦٧"])
async def test_get_user_id_by_referral_code_rejects_unicode_digits(bad_code: str):
    db = _RecordingDB(alias_user_id=None)
    assert await database.get_user_id_by_referral_code(db, bad_code) is None
    assert any("ReferralAliases" in sql for sql, _ in db.queries)


@pytest.mark.asyncio
async def test_get_user_id_by_referral_code_accepts_ascii_digits():
    db = _RecordingDB(alias_user_id=None)
    assert await database.get_user_id_by_referral_code(db, "1234567") == 1234567
    assert db.queries == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_code", ["²²²²²²²", "①①①①①①①", "٠٠٠٠٠٠٠", "ref_١٢٣٤٥٦٧", "ref_²²²²²²²"])
async def test_resolve_referral_code_rejects_unicode_digits(bad_code: str):
    db = _RecordingDB(alias_user_id=None)
    assert await referral_engine.resolve_referral_code(db, bad_code) is None
    assert any("ReferralAliases" in sql for sql, _ in db.queries)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["1234567", "ref_1234567"])
async def test_resolve_referral_code_accepts_ascii_digits(payload: str):
    db = _RecordingDB(alias_user_id=None)
    assert await referral_engine.resolve_referral_code(db, payload) == 1234567


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        ("1000000000", True),
        ("1700000000", False),
        ("²", False),
        ("①", False),
        ("٠", False),
        ("١٠٠٠٠٠٠٠٠٠", False),
    ],
)
def test_post_is_too_old_handles_unicode_digits(created_at: str, expected: bool):
    assert jt._post_is_too_old({"created_at": created_at}) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_minutes", ["²", "①", "٠", "١٠"])
async def test_on_admin_action_wipe_rejects_unicode_digits(bad_minutes: str):
    cb = MagicMock()
    cb.data = f"admin_action:wipe:12345:b:{bad_minutes}"
    cb.from_user = MagicMock(id=999)
    cb.message = MagicMock()
    cb.answer = AsyncMock()

    with patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "execute_wipe", new_callable=AsyncMock) as mock_wipe:
        await main.on_admin_action(cb)

    mock_wipe.assert_not_awaited()
    cb.answer.assert_awaited_once_with("Ошибка: не указано время вайпа")


@pytest.mark.asyncio
async def test_on_admin_action_wipe_accepts_ascii_digits():
    cb = MagicMock()
    cb.data = "admin_action:wipe:12345:b:30"
    cb.from_user = MagicMock(id=999)
    cb.message = MagicMock()
    cb.answer = AsyncMock()

    with patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "execute_wipe", new_callable=AsyncMock) as mock_wipe:
        await main.on_admin_action(cb)

    mock_wipe.assert_awaited_once_with(cb.bot, cb.message, 12345, "b", 999, 30)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_offset", ["²", "①", "٠", "٢٠"])
async def test_cb_prof_ledger_defaults_offset_on_unicode_digits(bad_offset: str):
    cb = MagicMock()
    cb.data = f"prof_ledger:{bad_offset}"
    cb.from_user = MagicMock(id=777)
    cb.message = MagicMock(chat=MagicMock(id=1), message_id=999999)
    cb.answer = AsyncMock()

    with patch.object(main, "get_pool", new_callable=AsyncMock, return_value=MagicMock()), \
         patch.object(main, "get_user_global_balance", new_callable=AsyncMock, return_value=100), \
         patch.object(main, "get_user_recent_transactions", new_callable=AsyncMock, return_value=[]) as mock_tx, \
         patch.object(main, "get_user_transaction_summary", new_callable=AsyncMock, return_value={}), \
         patch.object(main, "_format_ledger_view", return_value=("ledger", None)), \
         patch.object(main, "_render_shop_subview", new_callable=AsyncMock), \
         patch.object(main, "safe_callback_answer", new_callable=AsyncMock):
        await main.cb_prof_ledger(cb, "b")

    assert mock_tx.call_args.kwargs["offset"] == 0


@pytest.mark.asyncio
async def test_cb_prof_ledger_accepts_ascii_offset():
    cb = MagicMock()
    cb.data = "prof_ledger:20"
    cb.from_user = MagicMock(id=777)
    cb.message = MagicMock(chat=MagicMock(id=1), message_id=999999)
    cb.answer = AsyncMock()

    with patch.object(main, "get_pool", new_callable=AsyncMock, return_value=MagicMock()), \
         patch.object(main, "get_user_global_balance", new_callable=AsyncMock, return_value=100), \
         patch.object(main, "get_user_recent_transactions", new_callable=AsyncMock, return_value=[]) as mock_tx, \
         patch.object(main, "get_user_transaction_summary", new_callable=AsyncMock, return_value={}), \
         patch.object(main, "_format_ledger_view", return_value=("ledger", None)), \
         patch.object(main, "_render_shop_subview", new_callable=AsyncMock), \
         patch.object(main, "safe_callback_answer", new_callable=AsyncMock):
        await main.cb_prof_ledger(cb, "b")

    assert mock_tx.call_args.kwargs["offset"] == 20


@pytest.mark.asyncio
async def test_cb_create_thread_cancel_registered_once_before_expired():
    handlers = list(main.dp.callback_query.handlers)
    cancel_indices = [
        i for i, h in enumerate(handlers) if getattr(h.callback, "__name__", None) == "cb_create_thread_cancel"
    ]
    expired_indices = [
        i for i, h in enumerate(handlers) if getattr(h.callback, "__name__", None) == "cb_create_thread_expired"
    ]

    assert len(cancel_indices) == 1
    assert len(expired_indices) == 1
    assert cancel_indices[0] < expired_indices[0]

    cancel_handler = handlers[cancel_indices[0]]
    state_filters = [f.callback for f in cancel_handler.filters if isinstance(f.callback, StateFilter)]
    assert len(state_filters) == 1
    state_filter = state_filters[0]

    fake_event = MagicMock()
    assert await state_filter(fake_event, raw_state=main.ThreadCreateStates.waiting_for_confirmation.state)
    assert await state_filter(fake_event, raw_state=main.ThreadCreateStates.waiting_for_op_post.state)
    assert not await state_filter(fake_event, raw_state=None)
    assert not await state_filter(fake_event, raw_state="OtherStates:idle")
