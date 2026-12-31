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


def test_auto_auction_lots_are_strictly_anonymous_chaos_lots():
    lots = daily_abu_airdrop_engine.AUTO_AUCTION_LOTS
    assert isinstance(lots, list) and len(lots) == 4
    expected_types = {"cyberchad_hit", "diplomatic_passport", "extinguisher_pack", "lootbox_bundle"}
    seen_types = set()

    for item in lots:
        assert isinstance(item, tuple) and len(item) == 5
        lot_type, title, desc, start_price, min_step = item
        assert lot_type in expected_types, f"Unexpected auto-auction lot found: {item!r}"
        seen_types.add(lot_type)
        assert 15_000.0 <= float(start_price) <= 35_000.0
        assert 0 < float(min_step) < float(start_price)

        combined = f"{title} {desc}"
        assert not FORBIDDEN_VANITY_RE.search(combined), f"Vanity wording leaked into auto-auction: {combined!r}"
        assert not FORBIDDEN_CURRENCY_RE.search(combined), f"Forbidden currency leaked into auto-auction: {combined!r}"
        assert "в заголовке постов" not in combined.lower()
        assert "VIP" not in combined.upper()
        assert "board_pin" not in combined.lower()
    assert seen_types == expected_types


def test_auction_lot_labels_and_empty_listing_do_not_sell_vanity_on_anon_board():
    for lot_type, desc in auction_engine.LOT_TYPE_DEFAULT_DESCRIPTIONS.items():
        assert not FORBIDDEN_CURRENCY_RE.search(desc)
        assert "в профиле и постах" not in desc.lower()
        assert "у ника" not in desc.lower()
        if lot_type in ("custom_role", "custom_badge", "board_pin"):
            assert "снят с автоторгов" in desc.lower()
            assert "конвертируется" in auction_engine.LOT_TYPE_LABELS[lot_type].lower()
        else:
            assert "VIP" not in auction_engine.LOT_TYPE_LABELS[lot_type].upper()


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
    assert start_txt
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


def test_legacy_auction_winner_dm_converts_without_vanity_or_pins():
    dm_role = auction_engine.format_auction_winner_dm({
        "auction_id": 2,
        "lot_type": "custom_role",
        "effective_lot_type": "cyberchad_hit",
        "reward_converted_from": "custom_role",
        "title": "Титул дня",
        "description": "Legacy",
        "winning_bid": 25000,
    })
    assert "/chad_hit" in dm_role
    assert "префикс" not in dm_role.lower()

    dm_pin = auction_engine.format_auction_winner_dm({
        "auction_id": 3,
        "lot_type": "board_pin",
        "effective_lot_type": "extinguisher_pack",
        "reward_converted_from": "board_pin",
        "title": "Legacy Pin",
        "description": "Legacy",
        "winning_bid": 50000,
    })
    assert "Огнетушитель ОБЭП" in dm_pin
    assert "VIP-ваучер" not in dm_pin


@pytest.mark.asyncio
async def test_finish_active_auctions_converts_legacy_rows_with_100pct_burn_no_prefix(isolated_test_db):
    import json as _json
    db = isolated_test_db
    await whale_economy_engine.ensure_auction_schema(db)

    now = time.time()
    winner_role = 880101
    winner_pin = 880102
    await db.execute(
        """
        INSERT INTO Auctions (
            lot_type, title, description, start_price, min_bid_step, current_bid,
            current_winner_id, current_winner_name, board_id, status, starts_at, ends_at, created_at
        ) VALUES ('custom_role', 'Legacy Role', 'Old desc', 25000.0, 2500.0, 30000.0, ?, 'Anon', 'b', 'active', ?, ?, ?)
        """,
        (winner_role, now - 3600, now - 5, now - 3600),
    )
    await db.execute(
        """
        INSERT INTO Auctions (
            lot_type, title, description, start_price, min_bid_step, current_bid,
            current_winner_id, current_winner_name, board_id, status, starts_at, ends_at, created_at
        ) VALUES ('board_pin', 'Legacy Pin', 'Old pin', 20000.0, 2000.0, 25000.0, ?, 'Anon', 'b', 'active', ?, ?, ?)
        """,
        (winner_pin, now - 3600, now - 5, now - 3600),
    )
    await common.database.add_user_global_balance(db, winner_role, "b", 1000.0)
    await common.database.add_user_global_balance(db, winner_pin, "b", 1000.0)
    fund_before = await common.database.get_abu_fund_total(db)

    finished = await whale_economy_engine.finish_active_auctions(db)
    assert len(finished) == 2

    fund_after = await common.database.get_abu_fund_total(db)
    assert fund_after == pytest.approx(fund_before + 55000.0, abs=0.01)

    async with db.execute("SELECT custom_prefix, active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (winner_role,)) as cur:
        prefix_val, raw_ai = await cur.fetchone()
        assert not prefix_val
        ai = _json.loads(raw_ai)
        assert ai.get("cyberchad_hit_vouchers") == 1
        assert "custom_title" not in ai

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (winner_pin,)) as cur:
        (raw_ai_pin,) = await cur.fetchone()
        ai_pin = _json.loads(raw_ai_pin)
        assert ai_pin.get("extinguisher_obep") is True
        assert ai_pin.get("extinguisher_obep_charges") == 2
        assert "pin_vouchers" not in ai_pin and "vip_pin_voucher" not in ai_pin


def test_auction_and_daily_airdrop_mask_isolated_users():
    iso_uid = 990077
    norm_uid = 990088
    from common.anon_identity import get_anon_id

    pub = auction_engine.format_auction_public_announcement({
        "auction_id": 11,
        "lot_type": "cyberchad_hit",
        "title": "Test",
        "winning_bid": 20000,
        "winner_id": iso_uid,
        "winner_name": "Анон [Кек1]",
        "winner_is_isolated": True,
    })
    assert get_anon_id(iso_uid) not in pub
    assert "Кек1" not in pub
    assert "<b>Анон</b>" in pub

    daily_txt = daily_abu_airdrop_engine.format_daily_board_announcement(
        winners=[iso_uid, norm_uid],
        pool_size=20,
        payout=5000,
        isolated_ids={iso_uid},
    )
    assert get_anon_id(iso_uid) not in daily_txt
    assert "[Анон]" in daily_txt
    assert get_anon_id(norm_uid) in daily_txt

    listing_txt = auction_engine._format_auction_listing_text(
        [{
            "id": 11,
            "lot_type": "cyberchad_hit",
            "title": "Hit",
            "description": "desc",
            "start_price": 20000,
            "current_bid": 25000,
            "min_bid_step": 2000,
            "time_left": 1800,
            "current_winner_id": iso_uid,
            "current_winner_name": f"Анон [{get_anon_id(iso_uid)}]",
            "current_winner_is_isolated": True,
        }],
        page=1, total_pages=1, total_count=1,
    )
    assert get_anon_id(iso_uid) not in listing_txt
    assert "(<b>Анон</b>)" in listing_txt

    rem_txt = auction_engine.format_auction_ending_soon_reminder({
        "id": 11,
        "lot_type": "cyberchad_hit",
        "title": "Hit",
        "time_left": 1800,
        "start_price": 20000,
        "current_bid": 25000,
        "min_bid_step": 2000,
        "current_winner_id": iso_uid,
        "current_winner_name": f"Анон [{get_anon_id(iso_uid)}]",
        "current_winner_is_isolated": True,
    })
    assert get_anon_id(iso_uid) not in rem_txt
    assert "лидер: <b>Анон</b>" in rem_txt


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


@pytest.mark.asyncio
async def test_cmd_chad_hit_no_voucher_hides_internal_key(isolated_test_db):
    db = isolated_test_db
    caller_id = 778001
    target_id = 778002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, '{}')",
        (caller_id,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, '{}')",
        (target_id,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (7781, 'b', ?, '{\"text\":\"x\"}', ?)",
        (target_id, time.time()),
    )
    await db.execute(
        "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (7781, ?, 801)",
        (caller_id,),
    )
    await db.commit()

    msg = MagicMock()
    msg.board_id = "b"
    msg.from_user.id = caller_id
    msg.text = "/chad_hit"
    msg.reply_to_message = MagicMock()
    msg.reply_to_message.message_id = 801
    msg.reply_to_message.text = "x"
    msg.reply_to_message.from_user = None
    msg.reply = AsyncMock()

    with (
        patch("auction_engine.get_pool", AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=False)),
    ):
        await auction_engine.cmd_chad_hit(msg, board_id="b")

    reply_text = msg.reply.call_args[0][0]
    assert "cyberchad_hit_vouchers" not in reply_text
    assert "«Разъёб от Киберчеда»" in reply_text


def test_auction_user_strings_do_not_leak_internal_db_keys():
    assert "extinguisher_obep" not in auction_engine.LOT_TYPE_DEFAULT_DESCRIPTIONS["extinguisher_pack"]
    dm_bundle = auction_engine.format_auction_winner_dm({
        "auction_id": 15,
        "lot_type": "lootbox_bundle",
        "title": "Мешок",
        "winning_bid": 20000,
    })
    assert "lootbox_gold" not in dm_bundle
    assert "lootbox_trash" not in dm_bundle

    dm_conv = auction_engine.format_auction_winner_dm({
        "auction_id": 16,
        "lot_type": "custom_role",
        "effective_lot_type": "cyberchad_hit",
        "reward_converted_from": "custom_role",
        "title": "Legacy",
        "winning_bid": 25000,
    })
    assert "custom_role" not in dm_conv
