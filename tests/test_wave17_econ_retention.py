# -*- coding: utf-8 -*-
"""Wave 17 regression tests for economy retention upgrades."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.work_engine as work_engine
import daily_abu_airdrop_engine
import market_engine


def test_bottom_four_career_shifts_uplifted():
    v = work_engine.WORK_VACANCIES
    assert v["bottles"]["reward_range"] == (40, 80)
    assert v["bottles"]["item_drop_chance"] == pytest.approx(0.10)
    assert v["sweeper"]["reward_range"] == (75, 140)
    assert v["sweeper"]["item_drop_chance"] == pytest.approx(0.08)
    assert v["shoplifter"]["reward_range"] == (110, 200)
    assert v["shoplifter"]["risk_pct"] == pytest.approx(0.12)
    assert v["courier"]["reward_range"] == (140, 260)
    assert work_engine.MAX_SHIFT_REWARD_CAP == 45000


def test_market_suggested_price_and_dynamic_presets():
    # knife = 300 -> 50%=150, 70%=210, 90%=270
    assert market_engine.get_suggested_market_price("knife") == 210
    assert market_engine.get_market_price_presets("knife") == [150, 210, 270]
    assert market_engine.get_suggested_market_price("knife_gun") == 210

    # partyvan = 1500 -> 50%=750, 70%=1050, 90%=1350
    assert market_engine.get_suggested_market_price("partyvan") == 1050
    assert market_engine.get_market_price_presets("partyvan") == [750, 1050, 1350]

    # pills = 60 -> rounded & clamped to min 50, deduped
    assert market_engine.get_suggested_market_price("pills") == 50
    assert market_engine.get_market_price_presets("pills") == [50]

    # clothing catalog lookup: hat_helmet = 600 -> 300 / 420 / 540
    assert market_engine.get_suggested_market_price("hat_helmet") == 420
    assert market_engine.get_market_price_presets("hat_helmet") == [300, 420, 540]

    # unknown item -> legacy 5 fallback presets
    assert market_engine.get_suggested_market_price("nonexistent_item_xyz") == 100
    assert market_engine.get_market_price_presets("nonexistent_item_xyz") == [50, 100, 250, 500, 1000]


@pytest.mark.asyncio
async def test_cb_market_sell_item_renders_dynamic_presets():
    cb = MagicMock()
    cb.from_user.id = 12345
    cb.data = "market_sell_item:partyvan"
    cb.answer = AsyncMock()
    captured = {}

    async def _fake_render(_target, text, kb, category="market", prefer_banner=True):
        captured["text"] = text
        captured["kb"] = kb

    with patch("market_engine._render_market_view", side_effect=_fake_render):
        await market_engine.cb_market_sell_item(cb, board_id="b")

    cbs = [btn.callback_data for row in captured["kb"].inline_keyboard for btn in row]
    assert "market_do_sell:partyvan:750" in cbs
    assert "market_do_sell:partyvan:1050" in cbs
    assert "market_do_sell:partyvan:1350" in cbs
    assert "market_do_sell:partyvan:50" not in cbs
    assert "1,500 ₪" in captured["text"]


@pytest.mark.asyncio
async def test_cb_market_sell_item_unknown_item_uses_fallback():
    cb = MagicMock()
    cb.from_user.id = 12345
    cb.data = "market_sell_item:mystery_widget"
    cb.answer = AsyncMock()
    captured = {}

    async def _fake_render(_target, text, kb, category="market", prefer_banner=True):
        captured["text"] = text
        captured["kb"] = kb

    with patch("market_engine._render_market_view", side_effect=_fake_render):
        await market_engine.cb_market_sell_item(cb, board_id="b")

    cbs = [btn.callback_data for row in captured["kb"].inline_keyboard for btn in row]
    for p in (50, 100, 250, 500, 1000):
        assert f"market_do_sell:mystery_widget:{p}" in cbs


def test_flash_auto_auctions_config():
    assert daily_abu_airdrop_engine.AUTO_AUCTION_DURATION_SEC == 10800.0
    by_type = {t[0]: t for t in daily_abu_airdrop_engine.AUTO_AUCTION_LOTS}
    assert set(by_type.keys()) == {
        "cyberchad_hit",
        "extinguisher_pack",
        "lootbox_bundle",
        "diplomatic_passport",
    }
    assert by_type["cyberchad_hit"][3:] == (2_000.0, 250.0)
    assert by_type["extinguisher_pack"][3:] == (3_000.0, 300.0)
    assert by_type["lootbox_bundle"][3:] == (1_800.0, 200.0)
    assert by_type["diplomatic_passport"][3:] == (5_000.0, 500.0)
