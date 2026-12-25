# -*- coding: utf-8 -*-
"""
Wave 9 guards:
1. Reaction mimicry excludes ALL AI / bot / anchor / newspaper / game / rate-limit / system posts
   while still allowing genuine human posts (even when mentioning Cyberchad in post text).
2. 2020s slang scrub across reaction_mimicry_engine prompts/descriptions, new_modes, and router rate-limit rejections.
3. CYBERCHAD_DIRECT_TRIGGER_REGEX & _is_direct_cyberchad_trigger detect all 5 persona_roster cast members
   and replies to persona_id / is_anchor posts without matching legacy negatives.
4. Amulet rate-limit rejection voice calls synthesize_cyberchad_voice_with_meta with allow_female_fallback=False.
5. persona_favorites enforces 24h TTL and max 500 entries while preserving dict membership compatibility.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import new_modes
import reaction_mimicry_engine as rme
import reaction_mimicry_worker as rmw
import shared_state
from handlers import message_router as mr

_BANNED_SLANG_RE = re.compile(r"(?i)(?:кринж|клоун|вайб|дофамин|токсик|токсич)")


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    state_file = str(tmp_path / "mimicry_state.json")
    jitter_file = str(tmp_path / "jitter_queue.json")
    monkeypatch.setattr(rme, "STATE_FILE_PATH", state_file)
    monkeypatch.setattr(rme, "_ACTIVE_STATE", None)
    monkeypatch.setattr(rmw, "load_mimicry_state", lambda: rme.load_mimicry_state())
    monkeypatch.setattr(rmw, "save_mimicry_state", lambda s: rme.save_mimicry_state(s))
    monkeypatch.setattr(rmw.global_jitter_queue, "state_file", jitter_file, raising=False)
    shared_state.messages_storage.clear()
    mr._CYBERCHAD_USER_LAST_DIRECT.clear()
    mr._CYBERCHAD_USER_LAST_REJECT.clear()
    yield
    shared_state.messages_storage.clear()
    mr._CYBERCHAD_USER_LAST_DIRECT.clear()
    mr._CYBERCHAD_USER_LAST_REJECT.clear()


# =============================================================================
# 1. REACTION MIMICRY AI / BOT / SYSTEM EXCLUSIONS
# =============================================================================

@pytest.mark.parametrize(
    "post",
    [
        {"post_num": 1, "author_id": 0, "content": {"text": "sys"}},
        {"post_num": 2, "author_id": 777, "content": {"text": "bot"}},
        {"post_num": 3, "author_id": 1488148800, "content": {"text": "cyber"}},
        {"post_num": 4, "author_id": -5, "content": {"text": "neg"}},
        {"post_num": 5, "author_id": None, "content": {"text": "none"}},
        {"post_num": 6, "author_id": True, "content": {"text": "bool"}},
        {"post_num": 7, "author_id": 5001, "is_ai": True, "content": {"text": "x"}},
        {"post_num": 8, "author_id": 5001, "content": {"is_ai_roast": True, "text": "x"}},
        {"post_num": 9, "author_id": 5001, "content": {"is_ai_persona": True, "text": "x"}},
        {"post_num": 10, "author_id": 5001, "content": {"is_cyberchad": True, "text": "x"}},
        {"post_num": 11, "author_id": 5001, "content": {"is_anchor": True, "text": "x"}},
        {"post_num": 12, "author_id": 5001, "content": {"is_system_message": True, "text": "x"}},
        {"post_num": 13, "author_id": 5001, "content": {"is_newspaper": True, "text": "x"}},
        {"post_num": 14, "author_id": 5001, "content": {"is_game": True, "text": "x"}},
        {"post_num": 15, "author_id": 5001, "content": {"is_rate_limit_rejection": True, "text": "x"}},
        {"post_num": 16, "author_id": 5001, "content": {"persona_id": "night_doomer", "text": "x"}},
        {"post_num": 17, "author_id": 5001, "content": {"voice_note_roast_text": "roast", "type": "voice"}},
        {"post_num": 18, "author_id": 5001, "content": json.dumps({"roast_text": "roast"})},
        {"post_num": 19, "author_id": 5001, "content": {"caption": "🔥 Разъёб от Киберчеда", "type": "voice"}},
        {"post_num": 20, "author_id": 5001, "content": {"caption": "📻 Сводка Дежурного по 5G", "type": "voice"}},
        {"post_num": 21, "author_id": 5001, "content": {"author": "Киберчед", "text": "hello"}},
        {"post_num": 22, "author_id": 5001, "content": {"type": "system", "text": "notice"}},
        {"post_num": 23, "author_id": 5001, "is_bot": True, "content": {"text": "x"}},
    ],
)
def test_excluded_ai_and_system_posts_helper(post):
    assert rmw._is_excluded_ai_or_system_post(post) is True


def test_human_post_mentioning_cyberchad_stays_eligible():
    human = {
        "post_num": 42,
        "author_id": 987654,
        "board_id": "b",
        "content": {"text": "Вчера киберчед смешно ответил в треде", "type": "text"},
    }
    assert rmw._is_excluded_ai_or_system_post(human) is False


@pytest.mark.asyncio
async def test_collect_candidates_excludes_all_ai_posts_including_cyberchad():
    now = time.time()
    posts = {
        20001: {
            "author_id": 424242,
            "board_id": "b",
            "timestamp": now - 60,
            "content": {"text": "Нормальный пост анона про киберчед", "type": "text"},
            "reactions": {"users": {}},
        },
        20002: {
            "author_id": 777,
            "board_id": "b",
            "is_cyberchad": True,
            "timestamp": now - 60,
            "content": {"text": "Киберчед вещает", "author": "Киберчед"},
            "reactions": {"users": {}},
        },
        20003: {
            "author_id": 1488148800,
            "board_id": "b",
            "timestamp": now - 60,
            "content": {"text": "Анкор", "is_anchor": True},
            "reactions": {"users": {}},
        },
        20004: {
            "author_id": 0,
            "board_id": "b",
            "timestamp": now - 60,
            "content": {"text": "Газета", "is_newspaper": True},
            "reactions": {"users": {}},
        },
        20005: {
            "author_id": 99999,
            "board_id": "b",
            "timestamp": now - 60,
            "content": {"text": "роаст", "roast_text": "роаст"},
            "reactions": {"users": {}},
        },
    }
    async with shared_state.storage_lock:
        shared_state.messages_storage.update(posts)

    eligible = await rmw.MimicryBatchProcessor.collect_candidates(limit=50)
    eligible_nums = {p["post_num"] for p in eligible}
    assert eligible_nums == {20001}


@pytest.mark.asyncio
async def test_router_cycle_and_apply_guards_block_ai_and_rate_limit_posts():
    now = time.time()
    candidates = [
        {
            "post_num": 30001,
            "board_id": "b",
            "author_id": 808080,
            "timestamp": now - 120,
            "content": {"text": "Обычный годный пост", "type": "text"},
            "reactions": {"users": {}},
        },
        {
            "post_num": 30002,
            "board_id": "b",
            "author_id": 777,
            "is_cyberchad": True,
            "timestamp": now - 120,
            "content": {"text": "Киберчед", "author": "Киберчед"},
            "reactions": {"users": {}},
        },
        {
            "post_num": 30003,
            "board_id": "b",
            "author_id": 808081,
            "timestamp": now - 120,
            "content": {"text": "У тебя кулдаун, остынь. Раз в минуту рот открывать разрешено, сиди пока тихо."},
            "reactions": {"users": {}},
        },
    ]
    async with shared_state.storage_lock:
        for c in candidates:
            shared_state.messages_storage[c["post_num"]] = c

    mock_bot = AsyncMock()
    with patch("handlers.message_router.update_post_content", new=AsyncMock()), \
         patch("handlers.message_router.spawn_task", side_effect=lambda coro: asyncio.create_task(coro)):
        results = await mr.run_reaction_mimicry_cycle(candidate_posts=candidates, bot_instance=mock_bot)
        assert {r["post_num"] for r in results} == {30001}

        assert await mr.apply_mimic_reaction_to_post(30002, 770100001, ["🤡"], mock_bot, "b") is False
        assert await mr.apply_mimic_reaction_to_post(30003, 770100001, ["💩"], mock_bot, "b") is False
        assert await rmw._local_apply_mimic_reaction_to_post(30002, 770100001, ["🤮"], mock_bot, "b") is False


@pytest.mark.asyncio
async def test_process_batch_filters_excluded_posts_when_passed_directly():
    now = time.time()
    posts = [
        {
            "post_num": 40001,
            "board_id": "b",
            "author_id": 777,
            "is_cyberchad": True,
            "timestamp": now - 60,
            "content": {"text": "ai post"},
            "reactions": {"users": {}},
        },
        {
            "post_num": 40002,
            "board_id": "b",
            "author_id": 1488148800,
            "timestamp": now - 60,
            "content": {"text": "anchor", "is_anchor": True},
            "reactions": {"users": {}},
        },
    ]
    res = await rmw.MimicryBatchProcessor.process_batch(candidate_posts=posts, use_llm=False)
    assert res == []


# =============================================================================
# 2. 2020s SLANG SCRUBBING
# =============================================================================

def test_slang_scrubbed_from_prompts_descriptions_modes_and_rejections():
    assert not _BANNED_SLANG_RE.search(rme.COLLECTIVE_ANON_SYSTEM_PROMPT)
    assert set(rme.PERSONAS.keys()) == {
        "horny_weeb", "toxic_oldfag", "clown_troll", "based_chad", "deep_sych"
    }
    for key, conf in rme.PERSONAS.items():
        assert not _BANNED_SLANG_RE.search(conf["desc"]), f"Slang in PERSONAS[{key}].desc"

    for phrase in new_modes.ABU_PHRASES_START:
        assert not _BANNED_SLANG_RE.search(phrase), f"Slang in ABU_PHRASES_START: {phrase}"
    for line in new_modes._JEWISH_PERSONAS["izya"]["lines"]:
        assert not _BANNED_SLANG_RE.search(line), f"Slang in izya lines: {line}"

    assert len(mr.CYBERCHAD_RATE_LIMIT_REJECTIONS) == 20
    for line in mr.CYBERCHAD_RATE_LIMIT_REJECTIONS + mr._EXTRA_RATE_LIMIT_REJECTIONS:
        assert not re.search(r"(?i)(?:кринж|клоун)", line), f"Slang in rejection: {line}"


# =============================================================================
# 3. FULL 5-CAST PERSONA TRIGGERS & REPLY METADATA
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "киберпидор выходи",
        "киберпидар поясни",
        "гигачад оцени этот тред",
        "анкор сюда",
        "дежурный по 5g докладывай",
        "шизик поясни что происходит",
        "олдфаг-2007 расскажи как раньше было",
        "батя-дознаватель разберись",
        "дознаватель проверь показания",
        "товарищ майор сюда",
        "ночной думер выйди на связь",
        "думер поясни за жизнь",
    ],
)
async def test_all_five_cast_members_trigger(text):
    assert mr.CYBERCHAD_DIRECT_TRIGGER_REGEX.search(text), f"Regex missed: {text}"
    assert await mr._is_direct_cyberchad_trigger(text, None) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["чед", "гигачед", "мегачед", "очередь", "человек", "сыр чеддер", "chad"],
)
async def test_cast_regex_preserves_legacy_negatives(text):
    assert not mr.CYBERCHAD_DIRECT_TRIGGER_REGEX.search(text), f"Regex falsely matched: {text}"
    assert await mr._is_direct_cyberchad_trigger(text, None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target_post",
    [
        {"post_num": 50001, "author_id": 999, "content": {"persona_id": "night_doomer", "text": "Четыре утра"}},
        {"post_num": 50002, "author_id": 999, "content": {"is_anchor": True, "text": "Пост от ведущего"}},
        {"post_num": 50003, "author_id": 999, "persona_id": "oldfag_2007", "content": {"text": "Ворчание"}},
        {"post_num": 50004, "author_id": 999, "content": json.dumps({"is_anchor": True, "text": "json anchor"})},
    ],
)
async def test_reply_to_persona_id_or_anchor_triggers(target_post):
    async with shared_state.storage_lock:
        shared_state.messages_storage[target_post["post_num"]] = target_post
    assert await mr._is_direct_cyberchad_trigger("согласен", target_post["post_num"]) is True


# =============================================================================
# 4. TTS allow_female_fallback=False ON AMULET RATE-LIMIT VOICE
# =============================================================================

@pytest.mark.asyncio
async def test_amulet_rate_limit_voice_disables_female_fallback():
    t0 = 1_700_000_000.0
    mr._CYBERCHAD_USER_LAST_DIRECT[("b", 555)] = t0
    mock_bot = MagicMock()

    with patch("common.db_pool.get_pool", new=AsyncMock()), \
         patch("common.bot_helpers._get_user_active_items", new=AsyncMock(return_value={"cyberchad_amulet": True})), \
         patch("common.cyberchad_guard.check_cyberchad_abuse_and_suppress", return_value=(True, "cooldown", True)), \
         patch("handlers.message_router.synthesize_cyberchad_voice_with_meta", new=AsyncMock(return_value=(b"OggS", MagicMock()))) as mock_tts, \
         patch("handlers.message_router.process_new_post", new=AsyncMock(return_value=7777)), \
         patch("handlers.message_router.time.time", return_value=t0 + 20.0):
        res = await mr.trigger_cyberchad_with_rate_limit(
            mock_bot, "b", 555, "киберчед", post_num=111, debounce=False
        )

    assert res is False
    mock_tts.assert_awaited_once()
    assert mock_tts.call_args.kwargs.get("allow_female_fallback") is False


# =============================================================================
# 5. persona_favorites BOUNDED 24H TTL + MAX 500 ENTRIES
# =============================================================================

def test_persona_favorites_ttl_and_max_entries_and_legacy_set():
    t0 = 1_700_000_000.0
    b_data: dict = {}

    # Records and expires after 24h
    mr._record_persona_favorite(b_data, 101, now_ts=t0)
    assert 101 in b_data["persona_favorites"]
    assert mr._is_persona_favorite(b_data, 101, now_ts=t0 + 86399.0) is True
    assert mr._is_persona_favorite(b_data, 101, now_ts=t0 + 86401.0) is False
    assert 101 not in b_data["persona_favorites"]

    # Bounded to 500 entries, keeping newest 500
    for uid in range(1, 651):
        mr._record_persona_favorite(b_data, uid, now_ts=t0 + uid)
    assert len(b_data["persona_favorites"]) == 500
    assert 1 not in b_data["persona_favorites"]
    assert 150 not in b_data["persona_favorites"]
    assert 151 in b_data["persona_favorites"]
    assert 650 in b_data["persona_favorites"]

    # Legacy set conversion
    legacy = {"persona_favorites": {7771, 7772}}
    assert mr._is_persona_favorite(legacy, 7771, now_ts=t0) is True
    assert isinstance(legacy["persona_favorites"], dict)
