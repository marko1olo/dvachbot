# -*- coding: utf-8 -*-
"""Wave 18 tests: safe_begin_immediate non-shared fail-fast & reaction_mimicry audit regressions."""
from __future__ import annotations

import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

import common.db_pool as db_pool_mod
import reaction_mimicry_engine as rme


@pytest.mark.asyncio
async def test_safe_begin_immediate_fails_fast_on_non_shared_interrupted_conn():
    """A caller-owned broken connection (not _db_connection) must raise immediately without spinning."""
    orig_conn = db_pool_mod._db_connection
    fake_shared = MagicMock()
    non_shared = MagicMock()
    non_shared.in_transaction = False
    non_shared._conn = MagicMock(in_transaction=False)
    non_shared.execute = AsyncMock(side_effect=sqlite3.OperationalError("interrupted"))
    db_pool_mod._db_connection = fake_shared
    try:
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            await db_pool_mod.safe_begin_immediate(non_shared, max_retries=5)
        assert non_shared.execute.await_count == 1
        assert not db_pool_mod.db_lock.locked()
    finally:
        db_pool_mod._db_connection = orig_conn


@pytest.mark.asyncio
async def test_safe_begin_immediate_cleans_lock_on_recycle_exhaustion(tmp_path):
    """If recycling a shared connection keeps failing with 'interrupted', db_lock must be released cleanly."""
    orig_conn = db_pool_mod._db_connection
    orig_db_name = db_pool_mod.DB_NAME
    try:
        db_pool_mod.DB_NAME = str(tmp_path / "always_intr.db")
        bad_conn = MagicMock()
        bad_conn.in_transaction = False
        bad_conn._conn = MagicMock(in_transaction=False)
        bad_conn.execute = AsyncMock(side_effect=sqlite3.OperationalError("interrupted"))
        bad_conn.close = AsyncMock()
        bad_conn.is_alive = MagicMock(return_value=False)
        db_pool_mod._db_connection = bad_conn

        orig_get_pool = db_pool_mod.get_pool

        async def _always_bad_pool():
            db_pool_mod._db_connection = bad_conn
            return bad_conn

        db_pool_mod.get_pool = _always_bad_pool
        try:
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                await db_pool_mod.safe_begin_immediate(bad_conn, max_retries=3)
            assert bad_conn.execute.await_count == 3
            assert not db_pool_mod.db_lock.locked()
        finally:
            db_pool_mod.get_pool = orig_get_pool
    finally:
        db_pool_mod._db_connection = orig_conn
        db_pool_mod.DB_NAME = orig_db_name


def test_mimicry_wave15_glyph_allowlist_and_normalization():
    """Wave 15 removed AI giveaway glyphs (🧐, 🤔, 🤯, 🥰, 🖕, 💯, 👌) and normalized VS16/😂."""
    assert rme.filter_allowed_mimicry_emojis(["❤️"]) == ["❤"]
    assert rme.filter_allowed_mimicry_emojis(["♥️"]) == ["❤"]
    assert rme.filter_allowed_mimicry_emojis(["😂"]) == ["🤣"]
    for giveaway in ("🧐", "🤔", "🤯", "🥰", "🖕", "💯", "👌", "👏"):
        assert rme.normalize_mimicry_emoji(giveaway) is None
    assert len(rme.ALLOWED_MIMICRY_EMOJIS) == 10
