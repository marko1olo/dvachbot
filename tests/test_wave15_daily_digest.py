# -*- coding: utf-8 -*-
"""Wave 15 tests for daily_digest.py: isolated crown exclusion, honesty, and /b/ tone."""
from __future__ import annotations

import json
import re
from unittest.mock import patch

import aiosqlite
import pytest

import daily_digest
from common.anon_identity import get_anon_id

BANNED_CLICHES_RE = re.compile(
    r"персонаж\w*\s+дня|местн\w*\s+сенсац|графоман|настроени\w*\s+толпы|"
    r"балансом\s+тянуть|новогодняя\s+дата\s+отключила|удивительно,\s*но",
    re.I,
)
SLANG_AND_LE_RE = re.compile(
    r"кринж|клоун|вайб|дофамин|токсик|токсич|ред[\s-]*флаг|эксперт\w*\s+диванн|отдел\s*к",
    re.I,
)


@pytest.mark.asyncio
async def test_collect_excludes_isolated_users_from_crowns_and_tracks_unique_reactors(
    isolated_test_db,
):
    db = isolated_test_db
    start_ts = 1798761600.0  # 2027-01-01T00:00:00Z
    end_ts = start_ts + 86400.0
    mid_ts = start_ts + 3600.0

    iso_op, iso_clown, pub_op, pub_clown, pub_pasta = 910001, 910002, 910003, 910004, 910005
    await db.execute(
        "INSERT INTO Users (user_id, board_id, is_isolated, status) VALUES (?, 'b', 1, 'active')",
        (iso_op,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, is_isolated, status) VALUES (?, 'b', 1, 'active')",
        (iso_clown,),
    )

    posts = [
        # Isolated leader has more positives + negatives + thinking
        (
            iso_op,
            "Isolated pos",
            {"users": {"801": ["👍"], "802": ["🔥"], "803": ["❤️"], "804": ["🤔"], "805": ["🤯"]}},
        ),
        (
            iso_clown,
            "Isolated neg",
            {"users": {"801": ["💩"], "802": ["🤮"], "803": ["🤡"], "804": ["👎"]}},
        ),
        # Public non-isolated winners must claim all 3 crowns
        (
            pub_op,
            "Public based post",
            {"users": {"801": ["👏"], "802": ["👍"], "770100005": ["🔥"]}},
        ),
        (
            pub_clown,
            "Public bad post",
            {"users": {"801": ["💩"], "806": ["🤮"]}},
        ),
        (
            pub_pasta,
            "Public deep pasta",
            {"users": {"801": ["🤔"], "802": ["🧐"]}},
        ),
    ]
    for idx, (aid, txt, rx) in enumerate(posts):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
            "VALUES ('b', ?, ?, ?, ?)",
            (aid, json.dumps({"text": txt, "reactions": rx}), txt, mid_ts + idx * 10),
        )
    await db.commit()

    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2027-01-01")

    # Isolated users excluded from crowns; public anons win
    assert stats.based_op_id == pub_op
    assert stats.based_op_reactions == 2  # 👏 + 👍 (mimic 770100005 excluded!)
    assert stats.clown_id == pub_clown
    assert stats.clown_reactions == 2
    assert stats.sacred_pasta_author_id == pub_pasta
    assert stats.sacred_pasta_reactions == 2

    # Board-level human totals and unique human reactors stay accurate
    assert stats.total_posts == 5
    assert stats.unique_human_reactors == 6  # 801..806, mimic 770100005 excluded
    assert stats.positive_reactions_total == 5  # iso 3 + pub 2 (including 👏)


@pytest.mark.asyncio
async def test_collect_all_negative_authors_isolated_yields_no_clown(isolated_test_db):
    db = isolated_test_db
    start_ts = 1798761600.0
    end_ts = start_ts + 86400.0

    await db.execute(
        "INSERT INTO Users (user_id, board_id, is_isolated, status) VALUES (920001, 'b', 1, 'active')"
    )
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 920001, ?, 'Iso neg only', ?)",
        (json.dumps({"text": "Iso neg only", "reactions": {"users": {"810": ["💩"], "811": ["🤮"]}}}), start_ts + 10),
    )
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
        "VALUES ('b', 920002, ?, 'Pub pos only', ?)",
        (json.dumps({"text": "Pub pos only", "reactions": {"users": {"810": ["👏"]}}}), start_ts + 20),
    )
    await db.commit()

    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2027-01-01")
    assert stats.based_op_id == 920002
    assert stats.based_op_reactions == 1
    assert stats.clown_id is None
    assert stats.clown_reactions == 0


@pytest.mark.asyncio
async def test_collect_handles_minimal_db_without_is_isolated_column():
    async with aiosqlite.connect(":memory:") as db:
        await db.execute(
            "CREATE TABLE Posts (post_num INTEGER PRIMARY KEY, author_id INTEGER, "
            "content TEXT, text_content TEXT, timestamp REAL)"
        )
        await db.execute(
            "CREATE TABLE Users (user_id INTEGER, board_id TEXT, PRIMARY KEY (user_id, board_id))"
        )
        await db.execute(
            "INSERT INTO Posts (post_num, author_id, content, text_content, timestamp) VALUES (?, ?, ?, ?, ?)",
            (1, 5001, json.dumps({"text": "ok", "reactions": {"users": {"6001": ["👏"]}}}), "ok", 100.0),
        )
        await db.commit()

        stats = await daily_digest.collect_daily_reaction_stats(db, 0.0, 200.0, "2027-01-01")
        assert stats.based_op_id == 5001
        assert stats.based_op_reactions == 1
        assert stats.unique_human_reactors == 1


def test_format_card_honesty_low_neg_and_safeguards():
    low_stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-01",
        start_ts=1798761600.0,  # 01.01 03:00 МСК
        end_ts=1798848000.0,    # 02.01 03:00 МСК
        total_posts=1507,
        total_reactions=132,
        positive_reactions_total=59,
        laugh_reactions_total=29,
        negative_reactions_total=38,
        thinking_reactions_total=0,
        drama_reactions_total=6,
        based_op_id=444001,
        based_op_reactions=14,
        clown_id=444002,
        clown_reactions=4,
        unique_human_reactors=17,
    )
    card_low = daily_digest.format_daily_digest_card(low_stats, stream="ru")
    assert "окно 01.01 03:00–02.01 03:00 МСК · только живые реакции без ботов" in card_low
    assert "от <b>17</b> живых анонов, без ботов/мимиков" in card_low
    assert "<b>4</b>" in card_low
    assert any(daily_digest._format_digest_count_line(tpl, 4) in card_low for tpl in daily_digest.DIGEST_CLOWN_LINE_LOW_TEMPLATES)
    assert "━━━" not in card_low
    assert get_anon_id(444001, "ru") in card_low
    assert get_anon_id(444002, "ru") in card_low

    # High negative count uses high-count phrasing; isolated_user_ids defense-in-depth still masks tags
    high_stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-01",
        start_ts=1798761600.0,
        end_ts=1798848000.0,
        total_posts=200,
        total_reactions=50,
        based_op_id=444001,
        based_op_reactions=20,
        clown_id=444002,
        clown_reactions=12,
        unique_human_reactors=0,
    )
    card_high = daily_digest.format_daily_digest_card(
        high_stats, stream="ru", isolated_user_ids={444001, 444002}
    )
    assert "(без ботов/мимиков)" in card_high
    assert any(daily_digest._format_digest_count_line(tpl, 12) in card_high for tpl in daily_digest.DIGEST_CLOWN_LINE_HIGH_TEMPLATES)
    assert get_anon_id(444001, "ru") not in card_high
    assert get_anon_id(444002, "ru") not in card_high


def test_card_templates_rotate_across_dates_and_stay_clean():
    for name, pool in (
        ("angles", daily_digest.DIGEST_EDITORIAL_ANGLES),
        ("leads", daily_digest.DIGEST_LEAD_TEMPLATES),
        ("footers", daily_digest.DIGEST_FOOTER_TEMPLATES),
        ("op_lines", daily_digest.DIGEST_OP_LINE_TEMPLATES),
        ("clown_low", daily_digest.DIGEST_CLOWN_LINE_LOW_TEMPLATES),
        ("clown_high", daily_digest.DIGEST_CLOWN_LINE_HIGH_TEMPLATES),
        ("pasta_lines", daily_digest.DIGEST_PASTA_LINE_TEMPLATES),
    ):
        assert len(pool) >= 5, name
        assert len(pool) == len(set(pool)), name
        for line in pool:
            assert BANNED_CLICHES_RE.search(line) is None, f"Banned cliché in {name}: {line}"
            assert SLANG_AND_LE_RE.search(line) is None, f"Slang in {name}: {line}"

    cards = [
        daily_digest.format_daily_digest_card(
            daily_digest.DailyReactionStats(
                digest_date=f"2027-01-{d:02d}",
                start_ts=1798761600.0 + (d - 1) * 86400.0,
                end_ts=1798848000.0 + (d - 1) * 86400.0,
                total_posts=100,
                total_reactions=20,
                based_op_id=101,
                based_op_reactions=10,
                clown_id=102,
                clown_reactions=3,
                unique_human_reactors=7,
            )
        )
        for d in range(1, 8)
    ]
    leads_seen = {next(line for line in daily_digest.DIGEST_LEAD_TEMPLATES if line in c) for c in cards}
    footers_seen = {next(line for line in daily_digest.DIGEST_FOOTER_TEMPLATES if line in c) for c in cards}
    assert len(leads_seen) >= 3
    assert len(footers_seen) >= 3


def test_digest_voice_channel_keyboard_deeplinks_preserved():
    kb = daily_digest._build_digest_voice_keyboard(is_channel=True, bot_username="tgach_test_bot")
    urls = [btn.url for row in kb.inline_keyboard for btn in row]
    assert urls == [
        "https://t.me/tgach_test_bot?start=bet",
        "https://t.me/tgach_test_bot?start=court",
        "https://t.me/tgach_test_bot?start=stats_hub",
    ]


def test_commentary_pools_no_banned_cliches_or_slang():
    for name, pool in (
        ("based_op", daily_digest.DIGEST_BASED_OP_COMMENTARY_POOL),
        ("clown", daily_digest.DIGEST_CLOWN_COMMENTARY_POOL),
        ("sacred_pasta", daily_digest.DIGEST_SACRED_PASTA_COMMENTARY_POOL),
    ):
        assert len(pool) >= 8
        assert len(pool) == len(set(pool))
        for line in pool:
            assert len(line) <= 220, f"{name} too long: {line}"
            assert BANNED_CLICHES_RE.search(line) is None, f"Banned cliché in {name}: {line}"
            assert SLANG_AND_LE_RE.search(line) is None, f"Slang in {name}: {line}"


@pytest.mark.asyncio
async def test_generate_commentary_prompt_fewshots_and_low_clown_roast(monkeypatch):
    from datetime import datetime as _dt, timezone as _tz

    stats_low = daily_digest.DailyReactionStats(
        digest_date="2027-01-01",
        start_ts=0.0,
        end_ts=86400.0,
        total_posts=1507,
        total_reactions=132,
        based_op_id=501,
        based_op_reactions=14,
        clown_id=502,
        clown_reactions=5,
        sacred_pasta_post_num=643407,
        sacred_pasta_author_id=503,
        sacred_pasta_reactions=3,
        sacred_pasta_snippet="Тестовая паста.",
        unique_human_reactors=17,
    )
    captured: dict[str, str] = {}

    async def _fake_llm(prompt, dump, **kwargs):
        captured["prompt"] = prompt
        captured["dump"] = dump
        return json.dumps({
            "based_op": "Высрал годный пост и забрал кассу.",
            "clown": "Пять минусов — борда вообще размякла.",
            "sacred_pasta": "Народ застыл и молча охуел.",
        }, ensure_ascii=False)

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with patch("summarize.dispatch_llm_completion", side_effect=_fake_llm):
        out = await daily_digest.generate_digest_commentary(stats_low)

    assert set(out.keys()) == {"based_op", "clown", "sacred_pasta"}
    prompt = captured["prompt"]
    dump = captured["dump"]
    assert f"Текущий год: {_dt.now(_tz.utc).year}" in prompt
    assert "НЕ упоминай 2023/2024 как текущий год" in prompt
    assert "Угол подачи на сегодня:" in prompt
    assert any(angle in prompt for angle in daily_digest.DIGEST_EDITORIAL_ANGLES)
    for banned in ("персонаж дня", "местная сенсация", "графоман", "настроение толпы", "балансом тянуть", "новогодняя дата отключила", "удивительно, но"):
        assert banned in prompt
    for key in ("based_op:", "clown:", "sacred_pasta:"):
        assert key in prompt
    assert "уникальных живых реакторов: 17" in dump
    assert "МАЛО!" in dump and "обленившийся /b/" in dump

    # High clown count omits the low-count roast instruction
    stats_high = daily_digest.DailyReactionStats(
        digest_date="2027-01-01",
        start_ts=0.0,
        end_ts=86400.0,
        total_posts=200,
        total_reactions=80,
        clown_id=502,
        clown_reactions=20,
    )
    with patch("summarize.dispatch_llm_completion", side_effect=_fake_llm):
        await daily_digest.generate_digest_commentary(stats_high)
    assert "МАЛО!" not in captured["dump"]
