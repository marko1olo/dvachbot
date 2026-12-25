# -*- coding: utf-8 -*-
"""Wave 8 tests: Abu Fund transparency dashboard and surplus dividend valve."""

import time
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from abu_fund_lore import (
    _format_eta_ru,
    fetch_abu_fund_transparency,
    format_abu_fund_dashboard,
)
from daily_abu_airdrop_engine import (
    DAILY_INTERVAL_SECONDS,
    DAILY_PRIZE_MAX,
    DAILY_PRIZE_MIN,
    DAILY_SURPLUS_DIVIDEND_CAP,
    DAILY_SURPLUS_DIVIDEND_RATE,
    SURPLUS_DIVIDEND_THRESHOLD,
    calculate_daily_surplus_dividend,
    execute_daily_airdrop,
    format_daily_board_announcement,
    format_daily_pm,
)
from weekly_airdrop_engine import (
    MAX_WEEKLY_POOL,
    WEEKLY_INTERVAL_SECONDS,
    WEEKLY_SURPLUS_DIVIDEND_CAP,
    WEEKLY_SURPLUS_DIVIDEND_RATE,
    calculate_weekly_pool,
    calculate_weekly_surplus_dividend,
    execute_weekly_airdrop,
    format_airdrop_board_announcement,
)

LIVE_FUND = 85_373_195.0


def test_surplus_dividend_zero_below_or_equal_threshold():
    for fund in (-100.0, 0.0, 500_000.0, 15_700_000.0, SURPLUS_DIVIDEND_THRESHOLD):
        assert calculate_daily_surplus_dividend(fund) == 0
        assert calculate_weekly_surplus_dividend(fund) == 0.0
        assert (
            calculate_weekly_pool(1000, abu_fund_total=fund, include_surplus_dividend=True)
            == calculate_weekly_pool(1000, abu_fund_total=fund, include_surplus_dividend=False)
        )


def test_surplus_dividend_proportional_and_capped():
    expected_daily = int((LIVE_FUND - SURPLUS_DIVIDEND_THRESHOLD) * DAILY_SURPLUS_DIVIDEND_RATE)
    expected_weekly = round((LIVE_FUND - SURPLUS_DIVIDEND_THRESHOLD) * WEEKLY_SURPLUS_DIVIDEND_RATE, 2)
    assert calculate_daily_surplus_dividend(LIVE_FUND) == expected_daily
    assert calculate_weekly_surplus_dividend(LIVE_FUND) == expected_weekly
    assert 0 < expected_daily < DAILY_SURPLUS_DIVIDEND_CAP
    assert 0 < expected_weekly < WEEKLY_SURPLUS_DIVIDEND_CAP

    # Base calculate_weekly_pool keeps legacy MAX_WEEKLY_POOL contract unless opted in
    assert calculate_weekly_pool(0, abu_fund_total=LIVE_FUND) == MAX_WEEKLY_POOL
    assert (
        calculate_weekly_pool(0, abu_fund_total=LIVE_FUND, include_surplus_dividend=True)
        == round(MAX_WEEKLY_POOL + expected_weekly, 2)
    )

    # Hard caps protect against hyperinflation at extreme fund sizes
    assert calculate_daily_surplus_dividend(500_000_000.0) == DAILY_SURPLUS_DIVIDEND_CAP
    assert calculate_weekly_surplus_dividend(500_000_000.0) == WEEKLY_SURPLUS_DIVIDEND_CAP
    assert (
        calculate_weekly_pool(10_000, abu_fund_total=500_000_000.0, include_surplus_dividend=True)
        == MAX_WEEKLY_POOL + WEEKLY_SURPLUS_DIVIDEND_CAP
    )


def test_format_eta_ru_variants():
    assert _format_eta_ru(None) == "по расписанию"
    assert _format_eta_ru(0) == "скоро"
    assert _format_eta_ru(300) == "~5 мин."
    assert _format_eta_ru(7200) == "~2.0 ч."
    assert _format_eta_ru(3 * 86400 + 5 * 3600) == "3 д. 5 ч."
    assert _format_eta_ru(2 * 86400) == "2 д."


def test_announcement_and_pm_include_surplus_bonus_only_when_positive():
    daily_no_bonus = format_daily_board_announcement([1, 2, 3], pool_size=10, payout=5000, surplus_bonus=0)
    assert "Бонус-дивиденд казны" not in daily_no_bonus
    daily_with_bonus = format_daily_board_announcement([1, 2, 3], pool_size=10, payout=12000, surplus_bonus=65373)
    assert "Бонус-дивиденд казны" in daily_with_bonus
    assert "+65,373 ₪" in daily_with_bonus

    pm_no_bonus = format_daily_pm(payout=5000, winner_count=3, pool_size=10, surplus_bonus_per_winner=0)
    assert "бонус-дивиденд" not in pm_no_bonus.lower()
    pm_with_bonus = format_daily_pm(payout=12000, winner_count=3, pool_size=10, surplus_bonus_per_winner=7000)
    assert "бонус-дивиденд" in pm_with_bonus.lower()
    assert "+7,000 ₪" in pm_with_bonus

    wk_no_bonus = format_airdrop_board_announcement(2_500_000, 10, 500, [{"user_id": 1, "payout": 250000, "posts_count": 10}])
    assert "Бонус-дивиденд казны" not in wk_no_bonus
    wk_with_bonus = format_airdrop_board_announcement(
        3_153_732, 10, 500, [{"user_id": 1, "payout": 315373, "posts_count": 10}], surplus_bonus=653_732
    )
    assert "Бонус-дивиденд казны" in wk_with_bonus
    assert "+653,732 ₪" in wk_with_bonus


@pytest.mark.asyncio
async def test_dashboard_transparency_real_7d_aggregates_and_countdowns(isolated_test_db):
    db = isolated_test_db
    now_ts = 1_750_000_000.0
    in_window = int(now_ts - 86400)
    too_old = int(now_ts - 9 * 86400)

    tx_rows = [
        (1, -100_000.0, "tax", "wallet tax", in_window),
        (2, -50_000.0, "bank_wealth_tax", "bank tax", in_window),
        (3, -25_000.0, "bank_haircut", "haircut", in_window),
        (4, -30_000.0, "fine", "fine", in_window),
        (5, -40_000.0, "confiscation", "raid", in_window),
        (6, -120_000.0, "shop", "lootbox", in_window),
        (7, -80_000.0, "auction", "bid 1", in_window),
        (7, 80_000.0, "auction_refund", "outbid refund", in_window),
        (8, -150_000.0, "auction", "winning bid", in_window),
        (1, -999_999.0, "tax", "stale old tax", too_old),
        (1, 130_000.0, "daily_airdrop", "daily", in_window),
        (2, 2_500_000.0, "airdrop", "weekly", in_window),
        (3, 500.0, "newbie_grant", "newbie", in_window),
        (4, 10_000.0, "daily_digest_reward", "digest", in_window),
        (5, 777_777.0, "airdrop", "stale old airdrop", too_old),
    ]
    await db.executemany(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (?, ?, ?, ?, ?)",
        tx_rows,
    )
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('last_daily_airdrop_run', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(now_ts - 6 * 3600),),
    )
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('last_weekly_airdrop_run', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(now_ts - 2 * 86400),),
    )
    await db.commit()

    breakdown = await fetch_abu_fund_transparency(db, current_fund=LIVE_FUND, now_ts=now_ts)
    assert breakdown["has_tx_data"] is True
    assert breakdown["inflows"] == {
        "taxes": 100_000,
        "wealth": 75_000,
        "fines": 70_000,
        "shop_market": 270_000,  # 120k shop + (80k + 150k - 80k refunded)
    }
    assert breakdown["outflows"] == {
        "daily_airdrop": 130_000,
        "weekly_airdrop": 2_500_000,
        "newbie_grant": 500,
        "digest_reward": 10_000,
    }
    assert breakdown["daily_eta_sec"] == pytest.approx(DAILY_INTERVAL_SECONDS - 6 * 3600, abs=1.0)
    assert breakdown["weekly_eta_sec"] == pytest.approx(WEEKLY_INTERVAL_SECONDS - 2 * 86400, abs=1.0)
    assert breakdown["daily_surplus_bonus"] == calculate_daily_surplus_dividend(LIVE_FUND)
    assert breakdown["weekly_surplus_bonus"] == int(round(calculate_weekly_surplus_dividend(LIVE_FUND)))
    assert breakdown["weekly_expected_pool"] == int(round(MAX_WEEKLY_POOL + calculate_weekly_surplus_dividend(LIVE_FUND)))

    card = format_abu_fund_dashboard(int(LIVE_FUND), breakdown=breakdown)
    assert len(card) < 4096
    assert "85,373,195 ₪" in card
    assert "Притоки за 7 дн." in card
    assert "100,000 ₪" in card
    assert "75,000 ₪" in card
    assert "70,000 ₪" in card
    assert "270,000 ₪" in card
    assert "Выплаты анонам за 7 дн." in card
    assert "130,000 ₪" in card
    assert "2,500,000 ₪" in card
    assert "График ближайших возвратов" in card
    assert "~18.0 ч." in card
    assert "5 д." in card
    assert "Бонус-дивиденд казны" in card
    assert "+65,373 ₪/сут." in card
    assert "+653,732 ₪/нед." in card


@pytest.mark.asyncio
async def test_dashboard_graceful_on_empty_missing_tables_and_mock_db():
    # 1. Completely missing tables in :memory: DB
    async with aiosqlite.connect(":memory:") as empty_db:
        bd = await fetch_abu_fund_transparency(empty_db, current_fund=10_000_000.0)
        assert bd["has_tx_data"] is False
        assert bd["daily_eta_sec"] is None
        assert bd["weekly_eta_sec"] is None
        assert bd["daily_surplus_bonus"] == 0
        assert bd["weekly_surplus_bonus"] == 0
        card = format_abu_fund_dashboard(10_000_000, breakdown=bd)
        assert "Притоки за 7 дн." not in card
        assert "Выплаты анонам за 7 дн." not in card
        assert "График ближайших возвратов" in card
        assert "по расписанию" in card
        assert "Бонус-дивиденд казны" not in card

    # 2. Plain AsyncMock DB (similar to unit tests mocking get_pool)
    mock_db = AsyncMock()
    bd_mock = await fetch_abu_fund_transparency(mock_db, current_fund=LIVE_FUND)
    assert bd_mock["has_tx_data"] is False
    card_mock = format_abu_fund_dashboard(int(LIVE_FUND), breakdown=bd_mock)
    assert "Бонус-дивиденд казны" in card_mock


@pytest.mark.asyncio
async def test_execute_daily_airdrop_applies_surplus_dividend_at_live_fund(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(LIVE_FUND),),
    )
    for uid in [9101, 9102, 9103, 9104]:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0, 10)",
            (uid,),
        )
        for i in range(3):
            await db.execute(
                "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) "
                "VALUES ('b', ?, '{\"text\": \"daily\"}', ?, 0)",
                (uid, now_ts - 600 - i * 10),
            )
    await db.commit()

    expected_bonus_pool = calculate_daily_surplus_dividend(LIVE_FUND)
    expected_bonus_per_winner = expected_bonus_pool // 4

    with (
        patch("common.db_pool.get_pool", return_value=db),
        patch("common.database.create_post", new=AsyncMock(return_value=990001)),
    ):
        res = await execute_daily_airdrop(db, {})

    assert res["status"] == "success"
    assert res["winner_count"] == 4
    assert res["surplus_bonus"] == expected_bonus_per_winner * 4
    assert (DAILY_PRIZE_MIN + expected_bonus_per_winner) <= res["payout_per_winner"] <= (DAILY_PRIZE_MAX + expected_bonus_per_winner)
    assert res["abu_fund_remaining"] == pytest.approx(LIVE_FUND - res["total_payout"], abs=0.01)


@pytest.mark.asyncio
async def test_execute_weekly_airdrop_applies_surplus_dividend_at_live_fund(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(LIVE_FUND),),
    )
    for uid in range(9201, 9211):
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0, 20)",
            (uid,),
        )
        for i in range(4):
            await db.execute(
                "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) "
                "VALUES ('b', ?, '{\"text\": \"wk\"}', ?, 0)",
                (uid, now_ts - 1000 - i * 10),
            )
    await db.commit()

    expected_surplus = calculate_weekly_surplus_dividend(LIVE_FUND)
    expected_total = MAX_WEEKLY_POOL + expected_surplus

    mock_create_post = AsyncMock(return_value=990002)
    with patch("common.database.create_post", new=mock_create_post):
        res = await execute_weekly_airdrop(db, {})

    assert res["status"] == "success"
    assert res["recipients_count"] == 10
    assert res["surplus_bonus"] == int(expected_surplus)
    assert abs(res["total_pool"] - expected_total) < 20
    # Board announcement mentions bonus dividend
    announcement = mock_create_post.call_args.kwargs["content"]["text"]
    assert "Бонус-дивиденд казны" in announcement
