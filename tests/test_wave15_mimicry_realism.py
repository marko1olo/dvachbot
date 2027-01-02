# -*- coding: utf-8 -*-
"""
tests/test_wave15_mimicry_realism.py — Wave 15 Mimicry Realism & Safety Verification.

Covers:
1. Authentic /b/ emoji allowlist & normalization (❤️→❤, ♥️→❤, 😂→🤣; zero alien AI tells).
2. _SELF_HARM_BAIT_RE intentionally does NOT trigger on 'убейся' / 'сдохни'.
3. Symmetric DB-persisted 24h caps (+2 bonus / -1 penalty per author) surviving RAM clear,
   plus graceful fallback on minimal schemas lacking UserTransactions.
4. publish_to_best_channel is NOT fired by virtual mimics alone (requires human_positive >= 2).
5. Candidate quality: FileRegistry vision tag hydration, skip empty+tagless/sentinel-only media,
   skip 1-word/noise filler, attach compact reply_to_post_num parent snippet into batch prompt.
6. Day (2..5) vs MSK night (0..2) batch caps, stale mood refresh, skewed jitter spread,
   and INFO-level LLM vs heuristic fallback logging.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import reaction_mimicry_engine as rme
import reaction_mimicry_worker as rmw
from shared_state import messages_storage, storage_lock


@pytest.fixture(autouse=True)
def _isolate_mimicry_env(tmp_path, monkeypatch):
    state_file = str(tmp_path / "reaction_mimicry_state.json")
    monkeypatch.setattr(rme, "STATE_FILE_PATH", state_file)
    monkeypatch.setattr(rme, "_ACTIVE_STATE", None)
    monkeypatch.setattr(rmw, "load_mimicry_state", lambda: rme.load_mimicry_state())
    monkeypatch.setattr(rmw, "save_mimicry_state", lambda s: rme.save_mimicry_state(s))
    messages_storage.clear()
    rmw._daily_mimic_author_rewards.clear()
    rmw._daily_mimic_author_penalties.clear()
    rmw.global_jitter_queue._tasks.clear()
    yield
    messages_storage.clear()
    rmw._daily_mimic_author_rewards.clear()
    rmw._daily_mimic_author_penalties.clear()
    rmw.global_jitter_queue._tasks.clear()


# =============================================================================
# 1. EMOJI FINGERPRINT & SELF-HARM OWNER CONSTRAINT
# =============================================================================

def test_emoji_normalization_and_no_alien_tells():
    assert rme.normalize_mimicry_emoji("❤️") == "❤"
    assert rme.normalize_mimicry_emoji("♥️") == "❤"
    assert rme.normalize_mimicry_emoji("😂") == "🤣"
    assert rme.normalize_mimicry_emoji("❤") == "❤"
    assert rme.normalize_mimicry_emoji("🤣") == "🤣"

    alien_emojis = ("🧐", "🤔", "🤯", "😍", "🥰", "👌", "👏", "🖕", "🤢", "💯", "❤️", "😂")
    for bad in alien_emojis:
        assert bad not in rme.ALLOWED_MIMICRY_EMOJIS, f"Alien emoji leaked into allowlist: {bad}"
        assert bad not in rme.COLLECTIVE_ANON_SYSTEM_PROMPT, f"Alien emoji leaked into prompt: {bad}"

    assert rme.ALLOWED_MIMICRY_EMOJIS == frozenset({"❤", "🤣", "🤡", "👍", "🤮", "💩", "🔥", "👎", "😁", "😢"})


def test_self_harm_regex_respects_owner_constraint():
    # Owner explicitly mandated NOT triggering on 'убейся' / 'сдохни'
    assert rmw._SELF_HARM_BAIT_RE.search("убейся об стену ахах") is None
    assert rmw._SELF_HARM_BAIT_RE.search("ну и сдохни от смеха") is None
    # Genuine suicide-bait patterns stay protected
    assert rmw._SELF_HARM_BAIT_RE.search("покончи с собой") is not None


# =============================================================================
# 2. SYMMETRIC DB-PERSISTED CAPS (+2 BONUS / -1 PENALTY)
# =============================================================================

@pytest.mark.asyncio
async def test_symmetric_caps_persist_across_ram_clear(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    author_id = 995501

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500.0)", (author_id,))
    await db.commit()

    for i in range(1, 5):
        p_num = 71000 + i
        messages_storage[p_num] = {
            "author_id": author_id,
            "board_id": "b",
            "timestamp": now - 100,
            "content": {"text": f"Тестовый пост #{i}"},
            "reactions": {"users": {}},
        }

    with patch("reaction_mimicry_worker.get_pool", return_value=db), \
         patch("reaction_mimicry_worker.update_post_content", new=AsyncMock()):
        # 3 positive reactions, clearing RAM between each -> DB still caps at 2 bonuses
        for i in (1, 2, 3):
            rmw._daily_mimic_author_rewards.clear()
            assert await rmw._local_apply_mimic_reaction_to_post(71000 + i, 770100000 + i, ["❤"], board_id="b") is True

        # 2 negative reactions, clearing RAM between each -> DB still caps at 1 penalty
        for i in (1, 2):
            rmw._daily_mimic_author_penalties.clear()
            assert await rmw._local_apply_mimic_reaction_to_post(71000 + i, 770100010 + i, ["💩"], board_id="b") is True

    async with db.execute(
        "SELECT category, COUNT(*) FROM UserTransactions WHERE user_id = ? GROUP BY category",
        (author_id,),
    ) as cur:
        counts = dict(await cur.fetchall())

    assert counts.get("reaction_mimicry_bonus") == 2
    assert counts.get("reaction_mimicry_penalty") == 1


@pytest.mark.asyncio
async def test_minimal_schema_without_user_transactions_falls_back_gracefully():
    mock_db = MagicMock()
    mock_cm = AsyncMock()
    mock_cm.__aenter__.side_effect = RuntimeError("no such table: UserTransactions")
    mock_cm.__aexit__.return_value = None
    mock_db.execute.return_value = mock_cm

    assert await rmw._count_recent_mimic_tx(mock_db, 123, "reaction_mimicry_penalty", time.time()) is None


# =============================================================================
# 3. BEST CHANNEL GUARD (MIMICS ALONE NEVER PROMOTE TO ЛУЧШЕЕ)
# =============================================================================

@pytest.mark.asyncio
async def test_best_channel_blocked_for_mimics_alone_and_allowed_with_two_humans():
    now = time.time()
    p_mimics_only = 72001
    p_with_humans = 72002

    messages_storage[p_mimics_only] = {
        "author_id": 601,
        "board_id": "b",
        "timestamp": now - 100,
        "content": {"text": "Пост только с ботами"},
        "reactions": {"users": {770100001: ["❤"], 770100002: ["🔥"], 770100003: ["👍"]}},
        "forwarded_to_best": False,
    }
    messages_storage[p_with_humans] = {
        "author_id": 602,
        "board_id": "b",
        "timestamp": now - 100,
        "content": {"text": "Пост с реальными лайками"},
        "reactions": {"users": {11101: ["❤"], 11102: ["🔥"], 770100003: ["👍"]}},
        "forwarded_to_best": False,
    }

    mock_bot = AsyncMock()
    spawned = []

    def _capture_spawn(coro):
        task = asyncio.create_task(coro)
        spawned.append(task)
        return task

    with patch("reaction_mimicry_worker.update_post_content", new=AsyncMock()), \
         patch("reaction_mimicry_worker.get_pool", side_effect=RuntimeError("skip econ")), \
         patch("news_channel_publisher.publish_to_best_channel", new=AsyncMock()) as mock_best, \
         patch("reaction_mimicry_worker.execute_delayed_edit", new=AsyncMock()), \
         patch("reaction_mimicry_worker.spawn_task", side_effect=_capture_spawn):
        # 4th mimic reaction -> still 0 real humans -> MUST NOT publish
        await rmw._local_apply_mimic_reaction_to_post(p_mimics_only, 770100004, ["🤣"], bot_instance=mock_bot, board_id="b")
        await asyncio.sleep(0.01)
        mock_best.assert_not_called()

        # 2 real humans + 2 mimics (= 4 total) -> MUST publish
        await rmw._local_apply_mimic_reaction_to_post(p_with_humans, 770100004, ["🤣"], bot_instance=mock_bot, board_id="b")
        await asyncio.sleep(0.01)
        mock_best.assert_called_once()
        assert mock_best.call_args[0][2] == p_with_humans

    for t in spawned:
        t.cancel()


# =============================================================================
# 4. FILE REGISTRY TAG HYDRATION, NOISE SKIP & REPLY CONTEXT
# =============================================================================

@pytest.mark.asyncio
async def test_collect_candidates_hydrates_tags_skips_noise_and_attaches_parent_snippet(isolated_test_db):
    db = isolated_test_db
    now = time.time()

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, file_type, tags, description, created_at) "
        "VALUES ('sha_good', 'fid_good', 'photo', 'anime, 1girl, cosplay', 'Девушка в костюме', ?)",
        (now - 500,),
    )
    await db.execute(
        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, file_type, tags, description, created_at) "
        "VALUES ('sha_junk', 'fid_junk', 'photo', 'download_failed', '', ?)",
        (now - 500,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (?, 'b', 801, ?, ?, 0)",
        (73000, json.dumps({"text": "Сколько литров пива нужно на пятницу?"}), now - 300),
    )
    await db.commit()

    async with storage_lock:
        messages_storage.update({
            # Media with valid hydrated tags -> KEEP
            73001: {
                "post_num": 73001,
                "board_id": "b",
                "author_id": 802,
                "timestamp": now - 100,
                "content": {"type": "photo", "file_id": "fid_good", "caption": ""},
                "reactions": {"users": {}},
            },
            # Media with empty text and zero tags -> SKIP
            73002: {
                "post_num": 73002,
                "board_id": "b",
                "author_id": 803,
                "timestamp": now - 100,
                "content": {"type": "photo", "file_id": "fid_missing", "caption": ""},
                "reactions": {"users": {}},
            },
            # Media with only sentinel junk tag -> SKIP
            73003: {
                "post_num": 73003,
                "board_id": "b",
                "author_id": 804,
                "timestamp": now - 100,
                "content": {"type": "photo", "file_id": "fid_junk", "caption": ""},
                "reactions": {"users": {}},
            },
            # 1-word noise filler -> SKIP
            73004: {
                "post_num": 73004,
                "board_id": "b",
                "author_id": 805,
                "timestamp": now - 100,
                "content": {"type": "text", "text": "ага"},
                "reactions": {"users": {}},
            },
            73005: {
                "post_num": 73005,
                "board_id": "b",
                "author_id": 806,
                "timestamp": now - 100,
                "content": {"type": "text", "text": "I"},
                "reactions": {"users": {}},
            },
            # Short reply WITH parent snippet from DB -> KEEP + hydrate snippet
            73006: {
                "post_num": 73006,
                "board_id": "b",
                "author_id": 807,
                "timestamp": now - 100,
                "reply_to_post_num": 73000,
                "content": {"type": "text", "text": "Вообще то два."},
                "reactions": {"users": {}},
            },
        })

    with patch("reaction_mimicry_worker.get_pool", return_value=db):
        eligible = await rmw.MimicryBatchProcessor.collect_candidates(limit=50)

    by_num = {p["post_num"]: p for p in eligible}
    # 73000 is the real DB parent post (eligible too since raw_candidates < limit); 73002/73003/73004/73005 are filtered out
    assert set(by_num.keys()) == {73000, 73001, 73006}
    assert "anime" in " ".join(by_num[73001]["vision_tags"]).lower()
    assert by_num[73001]["description"] == "Девушка в костюме"
    assert by_num[73006]["reply_to_snippet"].startswith("Сколько литров пива")

    _, corpus = rme.build_collective_anon_batch_prompt(eligible, current_mood="troll")
    assert "Ответ на #73000: Сколько литров пива нужно на пятницу?" in corpus


# =============================================================================
# 5. NIGHT CAP, MOOD REFRESH, SKEWED JITTER & INFO LOGGING
# =============================================================================

@pytest.mark.asyncio
async def test_night_cap_mood_refresh_skewed_jitter_and_info_logs(caplog):
    night_dt = datetime(2027, 1, 2, 1, 30, tzinfo=timezone.utc)  # 04:30 MSK
    day_dt = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)    # 15:00 MSK
    assert rme.is_msk_low_activity_hours(night_dt) is True
    assert rme.is_msk_low_activity_hours(day_dt) is False

    for _ in range(25):
        assert 0 <= rme.compute_batch_reaction_cap(50, now_dt=night_dt) <= 2
        assert 2 <= rme.compute_batch_reaction_cap(50, now_dt=day_dt) <= 5

    # Stale mood (55h old) refreshes automatically in process_batch
    stale_state = rme.get_default_state()
    stale_state["current_mood"] = "toxic"
    stale_state["last_mood_update"] = time.time() - 55 * 3600
    rme.save_mimicry_state(stale_state)

    posts = [
        {"post_num": 74000 + i, "board_id": "b", "author_id": 900 + i, "text": f"Длинный пост для проверки #{i}"}
        for i in range(1, 51)
    ]

    with caplog.at_level(logging.INFO, logger="reaction_mimicry"):
        # 1. LLM success logged at INFO
        with patch("summarize.dispatch_llm_completion", new=AsyncMock(return_value='{"74001": ["❤"], "74002": ["🤣"]}')):
            res_llm = await rme.evaluate_batch_llm(posts, now_dt=day_dt)
        assert res_llm == {74001: ["❤"], 74002: ["🤣"]}

        # 2. Heuristic fallback logged at INFO
        with patch("summarize.dispatch_llm_completion", side_effect=RuntimeError("429")):
            await rme.evaluate_batch_llm(posts, now_dt=day_dt)

        # 3. process_batch refreshes stale last_mood_update
        with patch("reaction_mimicry_worker.evaluate_batch_llm", new=AsyncMock(return_value={74001: ["👍"]})):
            await rmw.MimicryBatchProcessor.process_batch(
                candidate_posts=posts, min_pause=0.0, max_pause=0.0, initial_delay=0.0
            )

    refreshed = rme.load_mimicry_state()
    assert (time.time() - refreshed["last_mood_update"]) < 10.0
    assert any("source=llm" in r.message for r in caplog.records)
    assert any("source=heuristic_fallback" in r.message for r in caplog.records)

    # Skewed jitter stays bounded and produces median well below uniform midpoint (105s)
    samples = sorted(rmw._sample_skewed_pause(30.0, 180.0) for _ in range(400))
    assert samples[0] >= 30.0
    assert samples[-1] <= 180.0
    assert samples[200] < 95.0
