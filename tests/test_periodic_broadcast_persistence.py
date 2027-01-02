# -*- coding: utf-8 -*-
"""Regression tests for persistent broadcast scheduling, backpressure retry, and 18+ topic guarantee."""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_board_help_worker_persists_state_retries_backpressure_and_guarantees_18plus(tmp_path):
    import delivery_manager
    import help_text
    import main

    state_file = tmp_path / "help_broadcast_state.json"
    now_ts = time.time()
    # Last sent >12h ago and last 18+ >36h ago -> should fire promptly (0 delay) and force choice=7
    state_file.write_text(
        json.dumps({"b": {"last_sent_ts": now_ts - 50000.0, "last_choice": 1, "last_18plus_ts": now_ts - 40 * 3600.0}}),
        encoding="utf-8",
    )

    enqueued = []
    sleeps = []

    class _BusyQueue:
        def __init__(self, seq):
            self._seq = list(seq)

        def qsize(self):
            return self._seq.pop(0) if self._seq else 0

    busy_q = _BusyQueue([2, 0])

    async def _fake_sleep(sec):
        sleeps.append(sec)
        # stagger (0), due check (0), backpressure retry (300), next loop wait -> stop
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    with patch.object(delivery_manager, "_HELP_BROADCAST_STATE_FILE", str(state_file)), \
         patch.object(delivery_manager, "board_data", {"b": {"users": {"active": {101}, "banned": set()}}}), \
         patch.object(delivery_manager, "ENABLE_MULTILANG", False), \
         patch.object(delivery_manager, "message_queues", {"b": busy_q}), \
         patch.object(delivery_manager, "current_deliveries", set()), \
         patch.object(delivery_manager, "create_post", new=AsyncMock(return_value=9501)), \
         patch.object(delivery_manager, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(delivery_manager, "update_post_content", new=AsyncMock()), \
         patch.object(delivery_manager, "enqueue_board_message", side_effect=lambda b, p: enqueued.append(p)), \
         patch.object(delivery_manager.shared_state, "GLOBAL_BOTS", {"b": MagicMock(id=77)}), \
         patch.object(delivery_manager.shared_state, "adjust_delay_for_msk_night", side_effect=lambda d, now_ts=None: d), \
         patch.object(main, "get_board_activity_last_hours", new=AsyncMock(return_value=10)), \
         patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("h.jpg", "fid_h", None))), \
         patch("random.randint", side_effect=lambda a, b: 1), \
         patch("asyncio.sleep", side_effect=_fake_sleep):
        await delivery_manager.board_help_worker("b")

    # Backpressure retried after 300s WITHOUT sleeping a full 8-12h cycle!
    assert 300 in sleeps
    assert sleeps[1] == 0
    assert len(enqueued) == 1
    assert enqueued[0]["content"]["caption"] in help_text.HENTAI_INFO_TEXT_RU

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["b"]["last_choice"] == 7
    assert saved["b"]["last_18plus_ts"] >= now_ts - 5.0
    assert saved["b"]["last_sent_ts"] >= now_ts - 5.0


@pytest.mark.asyncio
async def test_stats_broadcaster_persists_last_sent_ts_across_restart(tmp_path):
    import stats_manager

    state_file = tmp_path / "board_stats_broadcast_state.json"
    now_ts = time.time()
    # Last sent 11h ago -> should sleep only ~1h (~3600s), NOT full 12h (43200s)
    state_file.write_text(json.dumps({"last_sent_ts": now_ts - 39600.0}), encoding="utf-8")

    sleeps = []
    enqueued = []

    async def _fake_sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    with patch.object(stats_manager, "_STATS_BROADCAST_STATE_FILE", str(state_file)), \
         patch.object(stats_manager, "BOARDS", ["b"]), \
         patch.object(stats_manager, "BOARD_CONFIG", {"b": {"name": "/b/", "username": "@dvach_chatbot"}}), \
         patch.object(stats_manager, "board_data", {"b": {"users": {"active": {11}, "banned": set()}, "board_post_count": 5}}), \
         patch.object(stats_manager, "GLOBAL_BOTS", {"b": MagicMock(id=77)}), \
         patch.object(stats_manager, "ENABLE_MULTILANG", False), \
         patch.object(stats_manager, "messages_storage", {}), \
         patch.object(stats_manager, "get_board_activity_last_hours", new=AsyncMock(return_value=120)), \
         patch.object(stats_manager, "get_banner_delivery_payload_async", new=AsyncMock(return_value=("s.jpg", "fid_s", None))), \
         patch.object(stats_manager, "create_post", new=AsyncMock(return_value=444)), \
         patch.object(stats_manager, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(stats_manager, "update_post_content", new=AsyncMock()), \
         patch.object(stats_manager, "enqueue_board_message", side_effect=lambda b, p: enqueued.append(p)), \
         patch.object(stats_manager.shared_state, "adjust_delay_for_msk_night", side_effect=lambda d, now_ts=None: d), \
         patch("asyncio.sleep", side_effect=_fake_sleep):
        try:
            await stats_manager.board_statistics_broadcaster()
        except asyncio.CancelledError:
            pass

    assert len(enqueued) == 1
    assert 3500.0 <= sleeps[1] <= 3700.0
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["last_sent_ts"] >= now_ts - 5.0
