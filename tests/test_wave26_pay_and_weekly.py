# -*- coding: utf-8 -*-
"""Wave 26 tests: /pay tipping stats, reaction broadcasts, daily digest /pay block, and Sunday Weekly Chronicle."""
from __future__ import annotations

import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.pay_stats as pay_stats
import daily_digest
import periodic_publisher
import reaction_broadcast_engine as rbe
import stats_generator as sg
from common.anon_identity import get_anon_id


def _check_balanced_html(text: str) -> None:
    for tag in ("b", "i", "code", "pre", "a"):
        opens = text.count(f"<{tag}>") + text.count(f"<{tag} ")
        closes = text.count(f"</{tag}>")
        assert opens == closes, f"Unbalanced <{tag}>: {opens} != {closes}"


def test_aggregate_pay_rows_pairs_fees_exclusions_and_privacy_mask():
    ts = 1798800000.0
    rows = [
        # Normal transfer 1000 (+50 fee) from 1001 -> 1002
        (1, 1001, -1050.0, "Перевод анону [B] (Налог Абу: 50.0 ₪)", ts),
        (2, 1002, 1000.0, "Перевод от анона [A]", ts),
        # Second transfer 500 (+25 fee) from 1003 (isolated) -> 1001
        (3, 1003, -525.0, "Перевод анону [A] (Налог Абу: 25.0 ₪)", ts + 10),
        (4, 1001, 500.0, "Перевод от анона [Iso]", ts + 10),
        # Self-transfer must be ignored
        (5, 1001, -105.0, "Перевод анону [A] (Налог Абу: 5.0 ₪)", ts + 20),
        (6, 1001, 100.0, "Перевод от анона [A]", ts + 20),
        # Virtual mimicry user must be ignored
        (7, 770100005, -210.0, "Перевод анону [A] (Налог Абу: 10.0 ₪)", ts + 30),
        (8, 1001, 200.0, "Перевод от анона [M]", ts + 30),
    ]
    st = pay_stats.aggregate_pay_rows(rows)
    assert st.transfer_count == 2
    assert st.total_volume == pytest.approx(1500.0)
    assert st.total_fee == pytest.approx(75.0)
    assert st.unique_senders == 2
    assert st.unique_receivers == 2
    assert st.top_sender_id == 1001
    assert st.top_sender_amount == pytest.approx(1000.0)
    assert st.top_receiver_id == 1002
    assert st.top_receiver_amount == pytest.approx(1000.0)
    assert st.biggest_tip_amount == pytest.approx(1000.0)

    # Masking: isolated user 1003 must never leak tag or raw ID
    block = pay_stats.format_pay_stats_html(
        st,
        isolated_user_ids={1003},
        heading="💸 <b>Меценаты (/pay):</b>",
        always_nudge=True,
    )
    _check_balanced_html(block)
    assert "1 500 ₪" in block
    assert "75 ₪" in block
    assert "1001" not in block and "1002" not in block and "1003" not in block
    assert get_anon_id(1003, "ru") not in block
    assert get_anon_id(1001, "ru") in block

    # If top sender is isolated, label becomes strictly "Анон"
    st_iso = pay_stats.aggregate_pay_rows([
        (1, 1003, -2100.0, "Перевод анону [X] (Налог Абу: 100.0 ₪)", ts),
        (2, 1002, 2000.0, "Перевод от анона [Iso]", ts),
    ])
    iso_block = pay_stats.format_pay_stats_html(st_iso, isolated_user_ids={1003})
    assert get_anon_id(1003, "ru") not in iso_block
    assert "Щедрейший донатер: <b>Анон</b>" in iso_block
    assert "Анон →" in iso_block

    # Empty state
    assert pay_stats.format_pay_stats_html(pay_stats.PayTipStats(), always_nudge=False) == ""
    nudge = pay_stats.format_pay_stats_html(pay_stats.PayTipStats(), always_nudge=True)
    assert "/pay 500" in nudge


def test_reaction_broadcast_includes_pay_tipping_promos():
    pay_texts = [t for t in rbe.REACTION_MOTIVATION_TEXTS if "/pay" in t]
    assert len(pay_texts) >= 4
    assert any("монетку" in t.lower() or "чаевые" in t.lower() for t in pay_texts)
    assert any("дайджест" in t.lower() and "воскрес" in t.lower() for t in pay_texts)
    # Existing wave13 requirement stays intact
    assert any("💩×2" in t and "/buy говно 5" in t and "/extinguish" in t for t in rbe.REACTION_MOTIVATION_TEXTS)

    # Check spotlight rotation can pick /pay entries
    with patch.object(rbe, "_load_state", return_value={"last_text_index": 0}), \
         patch.object(rbe.random, "random", return_value=0.10):
        idx, text = rbe.get_next_motivation_text()
        assert 0 <= idx < len(rbe.REACTION_MOTIVATION_TEXTS)
        assert any(tok in text for tok in ("/court", "/bet", "/battle", "/amulet", "/pay"))


@pytest.mark.asyncio
async def test_daily_digest_collects_and_renders_pay_tips_with_isolation(isolated_test_db):
    db = isolated_test_db
    now = 1798800000.0
    start_ts = now - 3600
    end_ts = now + 3600
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) "
        "VALUES (501, 'b', 2001, ?, ?, 0)",
        (
            json.dumps({
                "text": "годная паста дня",
                "reactions_users": {"2002": ["👍", "🔥"]},
            }),
            now,
        ),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (2002, -525.0, 'pay', 'Перевод анону [OP] (Налог Абу: 25.0 ₪)', ?)",
        (now + 5,),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (2001, 500.0, 'pay', 'Перевод от анона [Donor]', ?)",
        (now + 5,),
    )
    await db.commit()

    st = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, digest_date="2027-01-01")
    assert st.pay_transfers_count == 1
    assert st.pay_volume_total == pytest.approx(500.0)
    assert st.pay_fee_total == pytest.approx(25.0)
    assert st.pay_top_sender_id == 2002
    assert st.pay_top_receiver_id == 2001

    card = daily_digest.format_daily_digest_card(st, stream="ru", isolated_user_ids={2002})
    _check_balanced_html(card)
    assert "Меценаты суток (/pay):" in card
    assert "500 ₪" in card
    assert "25 ₪" in card
    assert get_anon_id(2002, "ru") not in card
    assert get_anon_id(2001, "ru") in card
    assert "/pay 500" in card


def test_weekly_summary_chronicle_captions_and_charts_29_39_40(tmp_path):
    db_path = tmp_path / "weekly_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sg.dict_factory
    now = time.time()
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE Boards (board_id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE Users (user_id INTEGER, board_id TEXT, balance REAL, posts_count INTEGER, is_isolated INTEGER DEFAULT 0, active_items TEXT DEFAULT '{}', created_at REAL DEFAULT 0);
        CREATE TABLE Posts (post_num INTEGER PRIMARY KEY, board_id TEXT, author_id INTEGER, reply_to_post_num INTEGER, content TEXT, text_content TEXT, reactions TEXT, timestamp REAL, is_shadow INTEGER DEFAULT 0);
        CREATE TABLE UserTransactions (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount REAL, category TEXT, description TEXT, timestamp REAL);
        CREATE TABLE GlobalStats (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE MoneyDrops (drop_id TEXT, donor_id INTEGER, board_id TEXT, amount REAL, status TEXT, created_at REAL);
        CREATE TABLE Votemutes (vote_id TEXT, board_id TEXT, created_at REAL);
        CREATE TABLE Auctions (id INTEGER, created_at REAL);
        CREATE TABLE MarketListings (id INTEGER, created_at REAL);
        CREATE TABLE VoiceTranscriptions (file_id TEXT, created_at REAL);
        CREATE TABLE MusicRoasts (id INTEGER, timestamp REAL);
        CREATE TABLE DailyDigestHistory (digest_date TEXT, total_posts INTEGER, created_at REAL);
        CREATE TABLE UserDailyLimits (user_id INTEGER, item TEXT, count INTEGER);
    """)
    cur.execute("INSERT INTO Boards VALUES ('b', '/b/')")
    cur.execute("INSERT INTO Users VALUES (3001, 'b', 50000, 30, 0, '{\"knife\":true}', ?)", (now - 10 * 86400,))
    cur.execute("INSERT INTO Users VALUES (3002, 'b', 20000, 20, 1, '{}', ?)", (now - 10 * 86400,))
    for i in range(6):
        cur.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, reactions, timestamp, is_shadow) VALUES (?, 'b', ?, ?, ?, ?, 0)",
            (100 + i, 3001 if i % 2 == 0 else 3002, json.dumps({"text": f"тредовый вброс номер {i}"}), json.dumps({"3001": ["👍"]}), now - 3600 * (i + 1)),
        )
    cur.execute("INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (3002, -2100.0, 'pay', 'Перевод анону [A] (Налог Абу: 100.0 ₪)', ?)", (now - 1200,))
    cur.execute("INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (3001, 2000.0, 'pay', 'Перевод от анона [Iso]', ?)", (now - 1200,))
    cur.execute("INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (3001, -500.0, 'shop', 'купил говно', ?)", (now - 2400,))
    cur.execute("INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (3001, 1500.0, 'work', 'смена', ?)", (now - 3600,))
    cur.execute("INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (3001, -250.0, 'court_bet', 'ставка', ?)", (now - 1800,))
    cur.execute("INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (3001, 100.0, 'achievements', 'ачивка', ?)", (now - 1800,))
    cur.execute("INSERT INTO GlobalStats VALUES ('abu_yacht_fund', '1234567')")
    cur.execute("INSERT INTO MoneyDrops VALUES ('d1', 3001, 'b', 500, 'claimed', ?)", (now - 1000,))
    cur.execute("INSERT INTO Votemutes VALUES ('vm1', 'b', ?)", (now - 1000,))
    cur.execute("INSERT INTO Auctions VALUES (1, ?)", (now - 1000,))
    cur.execute("INSERT INTO MarketListings VALUES (1, ?)", (now - 1000,))
    cur.execute("INSERT INTO VoiceTranscriptions VALUES ('vf1', ?)", (now - 1000,))
    cur.execute("INSERT INTO MusicRoasts (id, timestamp) VALUES (1, ?)", (now - 1000,))
    cur.execute("INSERT INTO DailyDigestHistory VALUES ('2027-01-01', 1507, ?)", (now - 1000,))
    cur.execute("INSERT INTO UserDailyLimits VALUES (3001, 'shit', 5)")
    cur.execute("INSERT INTO UserDailyLimits VALUES (3001, 'lootbox_trash', 3)")
    conn.commit()

    privacy = sg.load_stats_privacy_context(conn)
    cached_posts = sg.load_30d_posts_cache(cur, now - 30 * 86400, privacy)
    summary = sg._compute_weekly_summary(cached_posts, cur, privacy, now_ts=now)

    assert summary["posts_7d"] == 6
    assert summary["pay_count_7d"] == 1
    assert summary["pay_vol_7d"] == pytest.approx(2000.0)
    assert summary["pay_fee_7d"] == pytest.approx(100.0)
    assert summary["votemutes_7d"] == 1
    assert summary["auctions_7d"] == 1
    assert summary["market_7d"] == 1
    assert summary["voices_7d"] == 1
    assert summary["music_roasts_7d"] == 1
    assert summary["burn_7d"] == pytest.approx(600.0)  # 500 shop + 100 pay fee (court_bet is escrow, not 100% burn)
    assert summary["mint_7d"] == pytest.approx(1600.0)  # 1500 work + 100 achievements

    chronicle = sg.build_weekly_chronicle_text(summary)
    _check_balanced_html(chronicle)
    assert len(chronicle) <= 3950
    assert "ВОСКРЕСНАЯ ХРОНИКА ТГАЧ" in chronicle
    assert "Меценаты недели (/pay):" in chronicle
    assert "2 000 ₪" in chronicle
    assert get_anon_id(3002, "ru") not in chronicle
    assert get_anon_id(3001, "ru") in chronicle
    assert "3002" not in chronicle and "3001" not in chronicle

    captions = sg.build_weekly_captions(summary=summary)
    assert len(captions) == 4
    for cap in captions:
        assert len(cap) <= 1000
        _check_balanced_html(cap)
        for banned in ("qwen", "groq", "gemini", "msttr", "latency", "velocity map", "churned users", "bump chart", "github"):
            assert banned not in cap.lower()
    assert "/pay: 1" in captions[2]

    # Render Charts 29, 39, 40 cleanly
    sg.apply_dark_theme()
    images = []
    with patch.object(sg, "_generate_digest_narrative", return_value=None):
        sg._generate_chart_29(now - 30 * 86400, cur, images, privacy)
        sg._generate_chart_39(now - 30 * 86400, cur, images)
        sg._generate_chart_40(cached_posts, cur, images, privacy, summary=summary)
    names = [n for n, _ in images]
    assert names == ["29_abu_economy.png", "39_combat_lootboxes.png", "40_ai_digest.png"]
    for _n, buf in images:
        assert len(buf.getvalue()) > 5000
        buf.close()
    conn.close()


@pytest.mark.asyncio
async def test_periodic_publisher_sends_weekly_chronicle_silently():
    bot = MagicMock()
    bot.send_media_group = AsyncMock(return_value=[MagicMock(photo=[MagicMock(file_id="fid_1")])])
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=99))

    with patch.object(periodic_publisher, "_latest_chronicle_text", "<b>Хроника недели</b>"), \
         patch.object(periodic_publisher, "_latest_weekly_summary", {}), \
         patch.object(periodic_publisher, "BROADCAST_DELAY_BETWEEN_GROUPS", 0), \
         patch.object(periodic_publisher, "BROADCAST_DELAY_BETWEEN_USERS", 0):
        delivered, failed = await periodic_publisher._broadcast_to_users(bot, [777], [["fid_1"]])
    assert (delivered, failed) == (1, 0)
    bot.send_message.assert_awaited_once()
    kw = bot.send_message.call_args.kwargs
    assert kw["chat_id"] == 777
    assert kw["disable_notification"] is True
    assert kw["text"] == "<b>Хроника недели</b>"


def test_dynamic_pay_fee_windows_veteran_tiers_and_holiday():
    from common.database import calculate_transfer_fee
    from main import _parse_pay_amount

    # Default backward-compatible signature remains 5%
    assert calculate_transfer_fee(1000) == 50.0
    assert calculate_transfer_fee(1000, rate_pct=2.0) == 20.0
    assert calculate_transfer_fee(1000, rate_pct=0.0) == 0.0

    # Tax holiday forces 0% for everyone
    with patch("common.season_config.is_tax_holiday_active", return_value=True):
        q_new = pay_stats.get_pay_fee_quote(0, now_ts=1798800000.0)
        q_old = pay_stats.get_pay_fee_quote(1500, now_ts=1798800000.0)
        assert q_new.is_holiday is True and q_new.effective_pct == 0.0
        assert q_old.is_holiday is True and q_old.effective_pct == 0.0
        assert "0%" in pay_stats.format_pay_fee_summary(q_old)

    # Outside holiday: verify all 4 window rates appear across 200 deterministic slots
    with patch("common.season_config.is_tax_holiday_active", return_value=False):
        seen_bases = set()
        base_ts = 1799400000.0
        for slot_i in range(80):
            q = pay_stats.get_pay_fee_quote(0, now_ts=base_ts + slot_i * 6 * 3600)
            seen_bases.add(q.base_pct)
        assert seen_bases == {2.0, 3.0, 5.0, 7.0}

        # Pick a 5% window slot and check veteran discounts
        ts_5 = next(
            base_ts + i * 6 * 3600
            for i in range(80)
            if pay_stats.get_pay_window_rate(base_ts + i * 6 * 3600)[0] == 5.0
        )
        assert pay_stats.get_pay_fee_quote(10, now_ts=ts_5).effective_pct == 5.0
        assert pay_stats.get_pay_fee_quote(60, now_ts=ts_5).effective_pct == 4.0
        assert pay_stats.get_pay_fee_quote(300, now_ts=ts_5).effective_pct == 3.0
        q_old_5 = pay_stats.get_pay_fee_quote(1200, now_ts=ts_5)
        assert q_old_5.effective_pct == 2.0 and q_old_5.tier_label == "Олдфаг"
        assert "Олдфаг" in pay_stats.format_pay_fee_summary(q_old_5)

        # Pick a 2% window slot and verify floor (1.0% for <1000, 0.5% for >=1000)
        ts_2 = next(
            base_ts + i * 6 * 3600
            for i in range(80)
            if pay_stats.get_pay_window_rate(base_ts + i * 6 * 3600)[0] == 2.0
        )
        assert pay_stats.get_pay_fee_quote(10, now_ts=ts_2).effective_pct == 2.0
        assert pay_stats.get_pay_fee_quote(300, now_ts=ts_2).effective_pct == 1.0
        assert pay_stats.get_pay_fee_quote(1200, now_ts=ts_2).effective_pct == 0.5

    # _parse_pay_amount('all') respects dynamic fee_pct
    amt_0, _ = _parse_pay_amount("all", 1000, fee_pct=0.0)
    amt_2, _ = _parse_pay_amount("all", 1000, fee_pct=2.0)
    amt_7, _ = _parse_pay_amount("all", 1000, fee_pct=7.0)
    assert amt_0 == 1000
    assert amt_2 > amt_7
    assert amt_2 + calculate_transfer_fee(amt_2, rate_pct=2.0) <= 1000
    assert amt_7 + calculate_transfer_fee(amt_7, rate_pct=7.0) <= 1000


@pytest.mark.asyncio
async def test_cmd_pay_help_shows_dynamic_fee_and_veteran_discount(isolated_test_db):
    import main as main_mod

    db = isolated_test_db
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (9901, 'b', 5000, 1200, 0)")
    await db.commit()

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=9901)
    msg.reply_to_message = None
    msg.text = "/pay"
    msg.caption = None
    msg.reply = AsyncMock()

    with patch.object(main_mod, "get_pool", AsyncMock(return_value=db)), \
         patch("common.season_config.is_tax_holiday_active", return_value=False):
        await main_mod.cmd_pay(msg, board_id="b", stream="ru")
    txt = msg.reply.call_args.args[0]
    assert "Комиссия сейчас:" in txt
    assert "Скидка за стаж:" in txt
    assert "50+ постов" in txt and "1000+" in txt


@pytest.mark.asyncio
async def test_flash_ultra_resets_multiple_random_jobs_and_relieves_fatigue(isolated_test_db):
    import common.work_engine as we
    import economy_extension
    import shared_state

    db = isolated_test_db
    shared_state._GLOBAL_WORK_COOLDOWNS.clear()
    uid = 994411
    now = 1798800000
    vac_ids = list(we.WORK_VACANCIES.keys())[:5]
    items = {
        "work_shifts": 50,
        "energy": 1,
        "work_cooldowns": {jid: now for jid in vac_ids},
        "recent_shifts": {"bottles": [now - 1000 * i for i in range(1, 9)]},  # 8 shifts -> 85%
    }
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 1000, ?)", (uid, json.dumps(items)))
    await db.commit()

    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid)
    cb.data = "work_overtime"
    cb.answer = AsyncMock()
    cb.message = None

    with patch("time.time", return_value=now), \
         patch("random.randint", side_effect=[3, 3]), \
         patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch("common.bot_helpers.check_menu_owner", return_value=True), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)):
        await economy_extension.cb_work_action(cb, board_id="b", original_user_id=uid)

    ans = cb.answer.call_args.args[0]
    assert "сразу с 3 вакансий" in ans
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        saved = json.loads((await cur.fetchone())[0])
    cleared = [jid for jid in vac_ids if saved["work_cooldowns"].get(jid) == 0]
    assert len(cleared) == 3
    assert saved["energy"] == 4
    # 8 -> 6 shifts -> back to 100%!
    assert we.get_user_daily_fatigue_info(saved["recent_shifts"], now=now)["efficiency_pct"] == 100
