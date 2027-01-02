# -*- coding: utf-8 -*-
"""Tests for the dedicated ~12h (+/-1h) 18+ promo broadcaster (overview + detail rotation)."""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import help_text
import hentai_promo_scheduler as hps


def test_select_promo_content_alternates_overview_and_detail_cycle():
    ru_pool = help_text.HENTAI_INFO_TEXT_RU
    assert len(ru_pool) >= 4

    t0, mode1, idx1 = hps.select_promo_content("ru", "overview", 0)
    assert t0 == ru_pool[0]
    assert mode1 == "detail" and idx1 == 0

    t1, mode2, idx2 = hps.select_promo_content("ru", mode1, idx1)
    assert t1 == ru_pool[1]
    assert mode2 == "overview" and idx2 == 1

    t2, mode3, idx3 = hps.select_promo_content("ru", mode2, idx2)
    assert t2 == ru_pool[0]
    assert mode3 == "detail" and idx3 == 1

    t3, mode4, idx4 = hps.select_promo_content("ru", mode3, idx3)
    assert t3 == ru_pool[2]
    assert mode4 == "overview" and idx4 == 2

    # All texts fit banner caption comfort limit
    for stream in ("ru", "en", "jp"):
        pool = hps._get_pool_for_stream(stream)
        for item in pool:
            assert len(item) <= 950


def test_promo_keyboards_use_valid_callbacks():
    ov_cbs = {b.callback_data for r in hps.build_promo_keyboard("ru", "overview").inline_keyboard for b in r}
    dt_cbs = {b.callback_data for r in hps.build_promo_keyboard("ru", "detail").inline_keyboard for b in r}
    assert {"menu_hent5", "menu_hent10", "menu_18hub", "menu_neko5", "menu_loli5", "help:hentai"} == ov_cbs
    assert {"menu_hent", "menu_neko", "menu_loli", "help:hentai"} == dt_cbs


@pytest.mark.asyncio
async def test_board_hentai_promo_worker_persists_retries_and_rotates(tmp_path):
    state_file = tmp_path / "hentai_promo_state.json"
    now_ts = time.time()
    # Last sent 14h ago (overdue), next_mode='detail', detail_idx=1
    state_file.write_text(
        json.dumps({
            "b": {"last_sent_ts": now_ts - 14 * 3600.0, "next_mode": "detail", "detail_idx": 1},
            "_last_global": now_ts - 14 * 3600.0,
        }),
        encoding="utf-8",
    )

    class _BusyQueue:
        def __init__(self, seq):
            self._seq = list(seq)

        def qsize(self):
            return self._seq.pop(0) if self._seq else 0

    sleeps = []
    enqueued = []

    async def _fake_sleep(sec):
        sleeps.append(sec)
        # stagger(60), due(0), backpressure(300), next loop wait -> stop
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    with patch.object(hps, "_PROMO_STATE_FILE", str(state_file)), \
         patch.object(hps.shared_state, "board_data", {"b": {"users": {"active": {101}, "banned": set()}}}), \
         patch.object(hps.shared_state, "ENABLE_MULTILANG", False), \
         patch.object(hps.shared_state, "message_queues", {"b": _BusyQueue([1, 0])}), \
         patch.object(hps.shared_state, "current_deliveries", set()), \
         patch.object(hps.shared_state, "GLOBAL_BOTS", {"b": MagicMock(id=55)}), \
         patch.object(hps.shared_state, "messages_storage", {}), \
         patch.object(hps.shared_state, "adjust_delay_for_msk_night", side_effect=lambda d, now_ts=None: d), \
         patch.object(hps.shared_state, "enqueue_board_message", side_effect=lambda b, p: enqueued.append(p)), \
         patch.object(hps.db_mod, "create_post", new=AsyncMock(return_value=9801)), \
         patch.object(hps.db_mod, "update_post_content", new=AsyncMock()), \
         patch.object(hps.post_helpers, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(hps.banner_manager, "get_banner_delivery_payload_async", new=AsyncMock(return_value=("p.jpg", "fid_p", None))), \
         patch.object(hps.banner_manager, "is_video_banner", return_value=False), \
         patch("asyncio.sleep", side_effect=_fake_sleep):
        await hps._board_hentai_promo_worker("b", bots={"b": MagicMock(id=55)}, get_activity_fn=AsyncMock(return_value=5))

    assert sleeps[0] == 60
    assert sleeps[1] == 0.0
    assert 300 in sleeps
    assert len(enqueued) == 1
    assert enqueued[0]["content"]["caption"] == help_text.HENTAI_INFO_TEXT_RU[2]
    assert enqueued[0]["content"]["is_sage"] is True

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["b"]["next_mode"] == "overview"
    assert saved["b"]["detail_idx"] == 2
    assert saved["_last_global"] >= now_ts - 5.0
    assert saved["b"]["last_sent_ts"] >= now_ts - 5.0
