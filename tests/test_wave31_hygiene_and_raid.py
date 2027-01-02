# -*- coding: utf-8 -*-
"""Wave 31 tests: 7d active raid crew sizing, PII redaction, and FileRegistry reasoning-leak hygiene."""

import time

import aiosqlite
import pytest

import auction_engine
import common.database
from site_tgach.tagging_worker import get_tasks


async def _seed_user(db, uid: int, *, board: str = "b", balance: float = 100.0, posts_count: int = 30,
                     status: str = "active", is_isolated: int = 0) -> None:
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, is_isolated) VALUES (?, ?, ?, ?, ?, ?)",
        (uid, board, balance, posts_count, status, is_isolated),
    )


async def _seed_post(db, author_id: int, *, ts: float, board: str = "b",
                     is_shadow: int = 0, is_shadow_reject: int = 0) -> int:
    cols = {str(r[1]) for r in await (await db.execute("PRAGMA table_info(Posts)")).fetchall()}
    col_names = ["board_id", "author_id", "content", "timestamp"]
    values: list[object] = [board, author_id, '{"text": "ok"}', ts]
    if "is_shadow" in cols:
        col_names.append("is_shadow")
        values.append(is_shadow)
    if "is_shadow_reject" in cols:
        col_names.append("is_shadow_reject")
        values.append(is_shadow_reject)
    ph = ",".join("?" for _ in col_names)
    cur = await db.execute(
        f"INSERT INTO Posts ({', '.join(col_names)}) VALUES ({ph})",
        tuple(values),
    )
    return int(cur.lastrowid)


@pytest.mark.asyncio
async def test_get_required_raid_crew_counts_only_7d_eligible_active_users(isolated_test_db):
    """Inactive (>7d), isolated, blocked-everywhere, banned, system, shadow-only, and rich users are excluded."""
    db = isolated_test_db
    now = time.time()

    # 14 eligible 7d-active proletarians => crew must stay 3
    for uid in range(931001, 931015):
        await _seed_user(db, uid, balance=500.0, posts_count=30)
        await _seed_post(db, uid, ts=now - 3600.0)

    # Disqualified users who must NOT push the count to 15:
    await _seed_user(db, 931101, balance=500.0, posts_count=30)  # stale post (8d ago)
    await _seed_post(db, 931101, ts=now - 8 * 86400.0)

    await _seed_user(db, 931102, balance=500.0, posts_count=30, is_isolated=1)  # isolated
    await _seed_post(db, 931102, ts=now - 60.0)

    await _seed_user(db, 931103, balance=500.0, posts_count=30, status="blocked")  # blocked everywhere
    await _seed_post(db, 931103, ts=now - 60.0)

    await _seed_user(db, 931104, balance=500.0, posts_count=30, status="banned")  # banned
    await _seed_post(db, 931104, ts=now - 60.0)

    await _seed_user(db, 931105, balance=30_000.0, posts_count=30)  # too wealthy
    await _seed_post(db, 931105, ts=now - 60.0)

    await _seed_user(db, 931106, balance=500.0, posts_count=10)  # too few posts
    await _seed_post(db, 931106, ts=now - 60.0)

    # System user (author_id = 0) with fresh post must not count
    await _seed_post(db, 0, ts=now - 60.0)

    await db.commit()
    assert await auction_engine.get_required_raid_crew(db, "b") == 3

    # Shadow-only post (if column exists) must not qualify a 15th user
    await _seed_user(db, 931200, balance=500.0, posts_count=30)
    await _seed_post(db, 931200, ts=now - 60.0, is_shadow=1)
    await db.commit()
    cols = {str(r[1]) for r in await (await db.execute("PRAGMA table_info(Posts)")).fetchall()}
    if "is_shadow" in cols:
        assert await auction_engine.get_required_raid_crew(db, "b") == 3

    # User active on 'b' but blocked on secondary board 'a' counts as the 15th eligible active user
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('a', 'Anime', 'A')")
    await _seed_user(db, 931201, board="b", balance=500.0, posts_count=30, status="active")
    await _seed_user(db, 931201, board="a", balance=0.0, posts_count=0, status="blocked")
    await _seed_post(db, 931201, board="b", ts=now - 60.0)
    await db.commit()
    assert await auction_engine.get_required_raid_crew(db, "b") == 5


@pytest.mark.asyncio
async def test_get_required_raid_crew_fallback_without_posts_table():
    """Minimal mock DBs lacking Posts table safely fall back to Users-only eligibility."""
    async with aiosqlite.connect(":memory:") as db:
        await db.execute(
            "CREATE TABLE Users (user_id INTEGER, board_id TEXT, balance REAL, posts_count INTEGER, status TEXT, is_isolated INTEGER)"
        )
        for uid in range(1, 16):
            await db.execute(
                "INSERT INTO Users VALUES (?, 'b', 100.0, 30, 'active', 0)",
                (uid,),
            )
        await db.commit()
        assert await auction_engine.get_required_raid_crew(db, "b") == 5


@pytest.mark.asyncio
async def test_get_required_raid_crew_excludes_shadow_reject_posts(isolated_test_db):
    """When Posts has legacy is_shadow_reject column, shadow-rejected posts do not count as 7d activity."""
    db = isolated_test_db
    now = time.time()
    await db.execute("ALTER TABLE Posts ADD COLUMN is_shadow_reject INTEGER DEFAULT 0")
    for uid in range(932001, 932015):
        await _seed_user(db, uid, balance=100.0, posts_count=30)
        await _seed_post(db, uid, ts=now - 60.0)
    await _seed_user(db, 932099, balance=100.0, posts_count=30)
    await _seed_post(db, 932099, ts=now - 60.0, is_shadow_reject=1)
    await db.commit()
    assert await auction_engine.get_required_raid_crew(db, "b") == 3


@pytest.mark.asyncio
async def test_redact_shadow_reject_logs_pii_is_idempotent_and_preserves_3plus(isolated_test_db):
    """Masks phone numbers and raw TG IDs while leaving non-PII '3+' rows untouched."""
    db = isolated_test_db
    now = time.time()
    rows = [
        ("Слив телефонного номера (Anti-Dox): +380501234331", "early_drop:shadow_mute"),
        ("Сетка ботов / Sybil Raid: дубль длинного текста от пользователя 1234567563", "handle_message:shadow_mute"),
        ("Порог срабатывания: 3+ поста за 10 секунд", "early_drop:flood"),
    ]
    for reason, src in rows:
        await db.execute(
            "INSERT INTO ShadowRejectLogs (user_id, board_id, drop_source, drop_reason, created_at) VALUES (1, 'b', ?, ?, ?)",
            (src, reason, now),
        )
    await db.commit()

    changed_first = await common.database.redact_shadow_reject_logs_pii(db)
    assert changed_first == 2

    fetched = [r[0] for r in await (await db.execute("SELECT drop_reason FROM ShadowRejectLogs ORDER BY id ASC")).fetchall()]
    assert "+380501234331" not in fetched[0]
    assert "+380****331" in fetched[0]
    assert "1234567563" not in fetched[1]
    assert "***563" in fetched[1]
    assert fetched[2] == "Порог срабатывания: 3+ поста за 10 секунд"

    # Second call is a complete no-op
    assert await common.database.redact_shadow_reject_logs_pii(db) == 0


@pytest.mark.asyncio
async def test_clean_file_registry_reasoning_leaks_preserves_postfiles_and_queues_retag(isolated_test_db):
    """Resets leaked tags to '[разное]' (picked up by get_tasks), clears leaked descriptions, keeps PostFiles & FTS consistent."""
    db = isolated_test_db
    now = time.time()
    post_num = await _seed_post(db, 1, ts=now)
    await db.execute(
        "INSERT INTO PostFiles (post_num, original_file_id, file_type) VALUES (?, 'fid_tag_leak', 'photo')",
        (post_num,),
    )
    entries = [
        ("sha_1", "abcd1234", "fid_tag_leak", "photo", "The user wants tags for this photo", None, now - 500),
        ("sha_2", "abcd5678", "fid_tag_leak2", "video", "Okay, let's analyze this frame", "I need to inspect", now - 400),
        ("sha_3", "abcd9999", "fid_desc_only", "photo", "parse_error", "<think>\nThe user wants JSON", now - 300),
        ("sha_4", "abcd0000", "fid_clean", "photo", "anime, catgirl, 2d", "Clean description", now - 200),
        ("sha_5", "abcd1111", "fid_let_me", "photo", "Let me analyze the image", None, now - 100),
        ("sha_6", "abcd2222", "fid_lets", "photo", "Let's analyze the composition", None, now - 50),
    ]
    await db.executemany(
        "INSERT INTO FileRegistry (sha256, phash, file_id, file_type, tags, description, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        entries,
    )
    await db.commit()

    res1 = await common.database.clean_file_registry_reasoning_leaks(db)
    assert res1 == {"tags_reset": 4, "descriptions_cleared": 1}

    by_fid = {
        r[0]: (r[1], r[2], r[3])
        for r in await (await db.execute("SELECT file_id, tags, description, phash FROM FileRegistry")).fetchall()
    }
    assert by_fid["fid_tag_leak"] == ("[разное]", None, "abcd1234")
    assert by_fid["fid_tag_leak2"] == ("[разное]", None, "abcd5678")
    assert by_fid["fid_desc_only"] == ("parse_error", None, "abcd9999")
    assert by_fid["fid_clean"] == ("anime, catgirl, 2d", "Clean description", "abcd0000")
    assert by_fid["fid_let_me"] == ("[разное]", None, "abcd1111")
    assert by_fid["fid_lets"] == ("[разное]", None, "abcd2222")

    # PostFiles link preserved intact
    pf_cnt = (await (await db.execute("SELECT COUNT(*) FROM PostFiles WHERE original_file_id = 'fid_tag_leak'")).fetchone())[0]
    assert pf_cnt == 1

    # FTS updated cleanly (no leaked phrase remains)
    fts_cnt = (await (await db.execute("SELECT COUNT(*) FROM FileTagsFTS WHERE tags MATCH 'wants'")).fetchone())[0]
    assert fts_cnt == 0

    # tagging_worker.get_tasks picks up reset '[разное]' rows and skips terminal 'parse_error'
    tasks = await get_tasks(db, limit=10)
    task_fids = {t["fid"] for t in tasks}
    assert {"fid_tag_leak", "fid_tag_leak2", "fid_let_me", "fid_lets"}.issubset(task_fids)
    assert "fid_desc_only" not in task_fids
    assert "fid_clean" not in task_fids

    # Second run is a complete no-op
    res2 = await common.database.clean_file_registry_reasoning_leaks(db)
    assert res2 == {"tags_reset": 0, "descriptions_cleared": 0}


@pytest.mark.asyncio
async def test_one_time_hygiene_runner_sets_flags_and_skips_rescan(isolated_test_db):
    """_run_one_time_db_hygiene executes once, persists SystemSettings flags, and skips subsequent scans."""
    db = isolated_test_db
    now = time.time()
    await db.execute(
        "INSERT INTO ShadowRejectLogs (user_id, board_id, drop_source, drop_reason, created_at) VALUES (1, 'b', 's', 'Anti-Dox: +79991234567', ?)",
        (now,),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, phash, file_id, file_type, tags, created_at) VALUES ('sha_r', 'p1', 'fid_r', 'photo', 'I need to describe', ?)",
        (now,),
    )
    await db.commit()

    first = await common.database._run_one_time_db_hygiene(db)
    assert first["shadow_reject_redacted"] == 1
    assert first["fileregistry_cleaned"] == {"tags_reset": 1, "descriptions_cleared": 0}

    # Insert new rows after flags are set — second invocation must skip scanning entirely
    await db.execute(
        "INSERT INTO ShadowRejectLogs (user_id, board_id, drop_source, drop_reason, created_at) VALUES (1, 'b', 's', 'Anti-Dox: +79997654321', ?)",
        (now,),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, phash, file_id, file_type, tags, created_at) VALUES ('sha_r2', 'p2', 'fid_r2', 'photo', 'The user wants skip', ?)",
        (now,),
    )
    await db.commit()

    second = await common.database._run_one_time_db_hygiene(db)
    assert second == {"shadow_reject_redacted": None, "fileregistry_cleaned": None}

    flags = {
        r[0]: r[1]
        for r in await (await db.execute(
            "SELECT key, value FROM SystemSettings WHERE key IN (?, ?)",
            (
                common.database._HYGIENE_SHADOW_REJECT_PII_KEY,
                common.database._HYGIENE_FILEREGISTRY_LEAKS_KEY,
            ),
        )).fetchall()
    }
    assert flags == {
        common.database._HYGIENE_SHADOW_REJECT_PII_KEY: "1",
        common.database._HYGIENE_FILEREGISTRY_LEAKS_KEY: "1",
    }
