# -*- coding: utf-8 -*-
"""
tests/test_auction_anon_and_style.py
Deep audit regression tests for:
1. Anonymous-board-safe auto-auctions (ZERO custom_role/custom_badge/title/badge/nick sales).
2. Auction formatter contracts (copyable /bid commands, HTML escaping, zero raw user_id, zero RUB/₽,
   zero false header/nick claims, consistent 7-day vs 30-day legacy custom_role duration).
3. Whale economy burn math invariants unchanged (70% whale safe burn, 100% auction burn, 70/30 raid)
   and honest face_monocle description (no post-header badge leak claim).
4. Daily airdrop copy sanity (zero RUB/₽, zero vanity nick/title/badge sales).
"""

import re
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import auction_engine
import common.database
import daily_abu_airdrop_engine
import whale_economy_engine


FORBIDDEN_CURRENCY_RE = re.compile(r"\bRUB\b|₽|\bруб(?:\.|лей|ля|ль)?\b", re.IGNORECASE)
FORBIDDEN_VANITY_RE = re.compile(
    r"\b(?:титул\w*|бейдж\w*|префикс\w*|барон\w*|корон\w*|ник|ника|нику|ником|ники|ников|никам|никами|никах|у\s+ника)\b",
    re.IGNORECASE,
)


def test_auto_auction_lots_are_strictly_anonymous_board_pins():
    lots = daily_abu_airdrop_engine.AUTO_AUCTION_LOTS
    assert isinstance(lots, list) and len(lots) >= 1

    for item in lots:
        assert isinstance(item, tuple) and len(item) == 5
        lot_type, title, desc, start_price, min_step = item
        assert lot_type == "board_pin", f"Non-anonymous auto-auction lot found: {item!r}"
        assert 15_000.0 <= float(start_price) <= 35_000.0
        assert 0 < float(min_step) < float(start_price)

        combined = f"{title} {desc}"
        assert not FORBIDDEN_VANITY_RE.search(combined), f"Vanity wording leaked into auto-auction: {combined!r}"
        assert not FORBIDDEN_CURRENCY_RE.search(combined), f"Forbidden currency leaked into auto-auction: {combined!r}"
        assert "в заголовке постов" not in combined.lower()
        assert "VIP" not in combined.upper()


def test_auction_lot_labels_and_empty_listing_do_not_sell_vanity_on_anon_board():
    for lot_type, desc in auction_engine.LOT_TYPE_DEFAULT_DESCRIPTIONS.items():
        assert not FORBIDDEN_CURRENCY_RE.search(desc)
        assert "в профиле и постах" not in desc.lower()
        assert "у ника" not in desc.lower()
        if lot_type in ("custom_role", "custom_badge"):
            assert "снят с автоторгов" in desc.lower()
            assert "снят с автоторгов" in auction_engine.LOT_TYPE_LABELS[lot_type].lower()
        else:
            assert "VIP" not in auction_engine.LOT_TYPE_LABELS[lot_type].upper()
            assert "24ч" in auction_engine.LOT_TYPE_LABELS[lot_type]


@pytest.mark.asyncio
async def test_cmd_auction_empty_user_view_states_no_nick_or_title_sales(isolated_test_db):
    msg = MagicMock()
    msg.board_id = "b"
    msg.from_user.id = 777001
    msg.text = "/auction"
    msg.reply = AsyncMock()

    with (
        patch("auction_engine.get_pool", new_callable=AsyncMock, return_value=isolated_test_db),
        patch("common.config.ADMIN_IDS", {999999}),
    ):
        await auction_engine.cmd_auction(msg)

    reply_text = msg.reply.call_args[0][0]
    assert "АУКЦИОННЫЙ ДОМ ДВАЧА" in reply_text
    assert "титулы в профиль" not in reply_text.lower()
    assert "уникальные бейджи" not in reply_text.lower()
    assert "<code>/bid &lt;ID&gt; &lt;сумма&gt;</code>" in reply_text
    assert not FORBIDDEN_CURRENCY_RE.search(reply_text)


def test_auction_formatters_preserve_bid_syntax_escape_html_and_currency():
    xss_title = "<script>alert(1)</script>"
    xss_desc = "<img src=x onerror=alert(2)>"
    raw_uid = 987654321

    start_txt = auction_engine.format_auction_start_announcement(
        auc_id=7,
        lot_type="board_pin",
        title=xss_title,
        description=xss_desc,
        start_price=15000,
        min_bid_step=1500,
        duration_sec=86400,
    )
    assert "<script>" not in start_txt and "&lt;script&gt;alert(1)&lt;/script&gt;" in start_txt
    assert "<img " not in start_txt and "&lt;img src=x onerror=alert(2)&gt;" in start_txt
    assert "<code>/bid 7 15000</code>" in start_txt
    assert "<code>/auction</code>" in start_txt
    assert "100%" in start_txt
    assert not FORBIDDEN_CURRENCY_RE.search(start_txt)

    reminder_txt = auction_engine.format_auction_ending_soon_reminder({
        "id": 7,
        "lot_type": "board_pin",
        "title": xss_title,
        "time_left": 1800,
        "start_price": 15000,
        "current_bid": 20000,
        "min_bid_step": 1500,
        "current_winner_id": raw_uid,
        "current_winner_name": str(raw_uid),
    })
    assert str(raw_uid) not in reminder_txt
    assert "<script>" not in reminder_txt
    assert "<code>/bid 7 21500</code>" in reminder_txt
    assert "<code>/auction</code>" in reminder_txt
    assert not FORBIDDEN_CURRENCY_RE.search(reminder_txt)

    outbid_txt = auction_engine.format_outbid_notification(
        auction_id=7,
        lot_title=xss_title,
        refunded_amount=20000,
        new_bid=21500,
        new_leader_name=str(raw_uid),
        min_bid_step=1500,
    )
    assert str(raw_uid) not in outbid_txt
    assert "<script>" not in outbid_txt
    assert "<code>/bid 7 23000</code>" in outbid_txt
    assert "100% эскроу-возврат" in outbid_txt
    assert "автоматически и в полном объёме возвращена" not in outbid_txt
    assert not FORBIDDEN_CURRENCY_RE.search(outbid_txt)

    listing_txt = auction_engine._format_auction_listing_text(
        page_auctions=[{
            "id": 7,
            "lot_type": "board_pin",
            "title": xss_title,
            "description": xss_desc,
            "start_price": 15000,
            "current_bid": 15000,
            "min_bid_step": 1500,
            "time_left": 3600,
            "current_winner_id": None,
        }],
        page=1,
        total_pages=1,
        total_count=1,
    )
    assert "<script>" not in listing_txt and "<img " not in listing_txt
    assert "<code>/bid 7 15000</code>" in listing_txt
    assert not FORBIDDEN_CURRENCY_RE.search(listing_txt)

    pub_txt = auction_engine.format_auction_public_announcement({
        "auction_id": 7,
        "lot_type": "board_pin",
        "title": xss_title,
        "winning_bid": 30000,
        "winner_id": raw_uid,
        "winner_name": str(raw_uid),
    })
    assert str(raw_uid) not in pub_txt
    assert "<script>" not in pub_txt
    assert "30 000 ₪" in pub_txt
    assert "100%" in pub_txt
    assert not FORBIDDEN_CURRENCY_RE.search(pub_txt)

    snipe_txt = auction_engine.format_anti_sniping_notice(300)
    assert "АНТИ-СНАЙПИНГ" in snipe_txt
    assert "+5 мин." in snipe_txt and "+300 сек." in snipe_txt
    assert "исключить снайпинг в последнюю секунду" in snipe_txt
    assert "дать честный шанс всем участникам" not in snipe_txt


def test_legacy_custom_role_dm_matches_7_vs_30_day_duration():
    dm_7 = auction_engine.format_auction_winner_dm({
        "auction_id": 2,
        "lot_type": "custom_role",
        "title": "Титул дня [Барон /b/]",
        "description": "Уникальный кастомный титул на 7 дней",
        "winning_bid": 25000,
    })
    assert "на 7 дней" in dm_7
    assert "на 30 дней" not in dm_7

    dm_30 = auction_engine.format_auction_winner_dm({
        "auction_id": 3,
        "lot_type": "custom_role",
        "title": "Архив",
        "description": "Олигарх /b/",
        "winning_bid": 50000,
    })
    assert "на 30 дней" in dm_30
    assert "на 7 дней" not in dm_30


@pytest.mark.asyncio
async def test_finish_active_auctions_honors_legacy_7_day_custom_role_and_100pct_burn(isolated_test_db):
    db = isolated_test_db
    await whale_economy_engine.ensure_auction_schema(db)

    now = time.time()
    auc_id = await whale_economy_engine.create_auction(
        db=db,
        lot_type="custom_role",
        title="Титул дня [Барон /b/]",
        description="Уникальный кастомный титул на 7 дней",
        start_price=25000.0,
        min_bid_step=2500.0,
        duration_sec=60.0,
        board_id="b",
    )
    winner_id = 880101
    await common.database.add_user_global_balance(db, winner_id, "b", 100000.0)
    bid_res = await whale_economy_engine.place_auction_bid(db, auc_id, winner_id, "Anon", 30000.0, "b")
    assert bid_res["ok"] is True

    await db.execute("UPDATE Auctions SET ends_at = ? WHERE id = ?", (now - 5.0, auc_id))
    fund_before = await common.database.get_abu_fund_total(db)

    finished = await whale_economy_engine.finish_active_auctions(db)
    assert len(finished) == 1

    fund_after = await common.database.get_abu_fund_total(db)
    assert fund_after == pytest.approx(fund_before + 30000.0, abs=0.01)

    async with db.execute("SELECT prefix_expires_at FROM Users WHERE user_id = ? AND board_id = 'b'", (winner_id,)) as cur:
        row = await cur.fetchone()
        assert row is not None
        ttl_days = (float(row[0]) - now) / 86400.0
        assert 6.9 <= ttl_days <= 7.1, f"Expected 7-day expiry for legacy 7d lot, got {ttl_days:.2f} days"


def test_whale_safe_monocle_has_no_post_header_badge_claim_and_prices_unchanged():
    assert whale_economy_engine.calculate_whale_safe_price(0) == 50000
    assert whale_economy_engine.calculate_whale_safe_price(1) == 75000
    assert whale_economy_engine.calculate_whale_safe_price(2) == 112500

    # Deterministic roll hitting face_monocle (0.10 <= r < 0.225)
    with patch("whale_economy_engine.random.random", side_effect=[0.15, 0.50]):
        _, title, desc, payload, _ = whale_economy_engine.roll_whale_safe({})

    assert payload["item_id"] == "face_monocle"
    assert "Платиновый Монокль" in title
    assert "в заголовке постов" not in desc.lower()
    assert "[⚜️ Олигарх]" not in desc
    assert "+50 к Рассудку" in desc
    assert "+10 к Защите" in desc
    assert not FORBIDDEN_CURRENCY_RE.search(desc)


@pytest.mark.asyncio
async def test_whale_safe_and_raid_burn_rates_unchanged(isolated_test_db):
    db = isolated_test_db

    # 1. Whale safe: 70% burn to abu_yacht_fund
    whale_uid = 880201
    await common.database.add_user_global_balance(db, whale_uid, "b", 100000.0)
    fund_before = await common.database.get_abu_fund_total(db)
    ws_res = await whale_economy_engine.buy_whale_safe(db, whale_uid, "b")
    assert ws_res["ok"] is True
    assert ws_res["price"] == 50000
    assert ws_res["burned_to_abu"] == pytest.approx(35000.0, abs=0.01)
    fund_after_ws = await common.database.get_abu_fund_total(db)
    assert fund_after_ws == pytest.approx(fund_before + 35000.0, abs=0.01)

    # 2. Oligarch raid: 10% confiscated, 70% burn, 30% to 5 proletarians
    oligarch_uid = 880299
    workers = [880301 + i for i in range(5)]
    await common.database.add_user_global_balance(db, oligarch_uid, "b", 500000.0)
    for w_uid in workers:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 1000.0, 30)",
            (w_uid,),
        )
    await db.commit()

    raid_res = await whale_economy_engine.execute_oligarch_raid(db, workers, target_id=oligarch_uid, board_id="b")
    assert raid_res["ok"] is True
    assert raid_res["confiscated"] == pytest.approx(50000.0, abs=0.01)
    assert raid_res["burned_to_abu"] == pytest.approx(35000.0, abs=0.01)
    assert raid_res["distributed_total"] == pytest.approx(15000.0, abs=0.01)
    assert raid_res["per_voter"] == pytest.approx(3000.0, abs=0.01)


def test_daily_airdrop_templates_have_no_rub_or_vanity_sales():
    all_texts = []
    for tmpl in daily_abu_airdrop_engine.DAILY_BOARD_TEMPLATES:
        all_texts.extend(tmpl.values())
    all_texts.extend(daily_abu_airdrop_engine.DAILY_PM_TEMPLATES)
    all_texts.extend(daily_abu_airdrop_engine.NEWBIE_GRANT_MESSAGES)
    all_texts.append(daily_abu_airdrop_engine.format_daily_board_announcement([1, 2, 3], 10, 5000))
    all_texts.append(daily_abu_airdrop_engine.format_daily_pm(5000, 3, 10))

    for txt in all_texts:
        assert not FORBIDDEN_CURRENCY_RE.search(txt), f"Currency leak: {txt!r}"
        assert not FORBIDDEN_VANITY_RE.search(txt), f"Vanity leak: {txt!r}"
