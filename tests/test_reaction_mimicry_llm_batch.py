# -*- coding: utf-8 -*-
"""
tests/test_reaction_mimicry_llm_batch.py — Unit & Integration Test Suite for Collective Anon Batch LLM & Jitter Queue

Covers:
1. build_collective_anon_batch_prompt:
   - 50-post batch corpus generation with board_ids, texts, vision tags, and media descriptions.
   - System prompt instructions covering all virtual anon archetypes (anime weeb, toxic hater, philosopher, normie).
2. parse_collective_anon_batch_response:
   - Robust parsing of raw JSON, markdown-wrapped JSON, mixed int/str keys, nested reactions, and junk filtering.
3. infer_persona_from_reactions:
   - Deterministic mapping of emoji sets to personas (horny_weeb, toxic_oldfag, clown_troll, deep_sych, based_chad).
4. evaluate_batch_llm:
   - Successful LLM response handling.
   - Graceful timeout (>20s) fallback to heuristics without throwing exceptions.
   - Graceful error / malformed response fallback to heuristics.
5. MimicryJitterQueue:
   - Smearing reactions over time with 30s-180s pauses between consecutive posts.
   - Sorted time-cursor ordering.
   - Consumer loop and drain_now fast execution.
   - Queue introspection (get_status).
6. MimicryBatchProcessor:
   - 50-post candidate collection with strict filtering:
     * Excludes already processed posts from state.
     * Excludes posts already reacted by virtual anon (770100001..770199999).
     * Excludes non-Cyberchad system posts.
     * Permits Cyberchad posts (author_id == 777 or is_cyberchad).
     * Excludes too fresh posts (< 10s old).
   - End-to-end execution of batch evaluation + jitter queue scheduling + state update.
7. reaction_mimicry_worker_loop:
   - Background loop start, batch triggering, and graceful cancellation.
"""

import asyncio
from datetime import datetime, timezone
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from reaction_mimicry_engine import (
    COLLECTIVE_ANON_SYSTEM_PROMPT,
    build_collective_anon_batch_prompt,
    parse_collective_anon_batch_response,
    infer_persona_from_reactions,
    evaluate_batch_llm,
    get_or_assign_virtual_reactor,
    VIRTUAL_ANON_BASE_ID,
    VIRTUAL_ANON_POOL_SIZE,
)
from reaction_mimicry_worker import (
    MimicryJitterTask,
    MimicryJitterQueue,
    MimicryBatchProcessor,
    global_jitter_queue,
    apply_mimic_reaction_to_post,
    run_reaction_mimicry_cycle,
    reaction_mimicry_worker_loop,
)
from shared_state import messages_storage, storage_lock


@pytest.fixture(autouse=True)
def clean_test_environment(tmp_path, monkeypatch):
    """Resets memory storage, state file, and jitter queue before each test."""
    test_state_file = str(tmp_path / "reaction_mimicry_state.json")
    monkeypatch.setattr("reaction_mimicry_engine.STATE_FILE_PATH", test_state_file)
    monkeypatch.setattr("reaction_mimicry_engine._ACTIVE_STATE", None)

    messages_storage.clear()
    global_jitter_queue._tasks.clear()
    global_jitter_queue._total_executed = 0
    yield
    messages_storage.clear()
    global_jitter_queue._tasks.clear()


# =============================================================================
# PART 1: BATCH PROMPT GENERATION (50 POSTS CORPUS)
# =============================================================================

def test_collective_anon_batch_prompt_generation_50_posts():
    """Verifies that a batch of 50 heterogeneous posts produces a complete, well-formed prompt and corpus."""
    posts = []
    for i in range(1, 51):
        if i % 4 == 0:
            # Anime / waifu post with vision tags
            p = {
                "post_num": 1000 + i,
                "board_id": "sex",
                "text": f"Зацените арт вайфу #{i}",
                "tags": ["anime", "waifu", "1girl", "blue_archive"],
                "content": {"description": "Девушка в школьной форме с нимбом"}
            }
        elif i % 4 == 1:
            # Toxic / cringe post
            p = {
                "post_num": 1000 + i,
                "board_id": "b",
                "text": f"Какое же соевое зумерское нытье #{i}",
                "tags": ["cringe", "normie"],
            }
        elif i % 4 == 2:
            # Deep philosophy pasta
            p = {
                "post_num": 1000 + i,
                "board_id": "b",
                "text": f"Ночной сычевальни тред #{i}. Одиночество и холодные звезды.",
            }
        else:
            # Meme / normie post
            p = {
                "post_num": 1000 + i,
                "board_id": "media",
                "text": f"Смешной мемчик с котиком #{i}",
                "tags": ["funny", "cat"],
            }
        posts.append(p)

    assert len(posts) == 50

    sys_prompt, corpus_text = build_collective_anon_batch_prompt(posts)

    # 1. System prompt assertions: contains all required virtual anon archetypes
    assert "коллективный анон борды" in sys_prompt.lower()
    assert "анимешник" in sys_prompt.lower()
    assert "хейтер" in sys_prompt.lower() or "токсик" in sys_prompt.lower()
    assert "философ" in sys_prompt.lower()
    assert "нормис" in sys_prompt.lower() or "нейтрал" in sys_prompt.lower()
    assert "{" in sys_prompt and "}" in sys_prompt

    # 2. Corpus text assertions: all 50 posts present with correct numbering
    for i in range(1, 51):
        p_num = 1000 + i
        assert f"Пост #{p_num}" in corpus_text

    # 3. Vision tags and descriptions injected
    assert "blue_archive" in corpus_text
    assert "Девушка в школьной форме с нимбом" in corpus_text
    assert "соевое зумерское нытье" in corpus_text


# =============================================================================
# PART 2: ROBUST JSON PARSER FOR BATCH RESPONSES
# =============================================================================

def test_parse_collective_anon_batch_response_formats():
    """Tests various LLM output formats: clean JSON, markdown-wrapped, mixed types, nested reactions."""
    # 1. Clean JSON with string keys (normalized & strictly capped to 1 emoji per virtual user)
    raw1 = '{"1001": ["❤️", "🔥"], "1002": ["💩"], "1003": []}'
    parsed1 = parse_collective_anon_batch_response(raw1)
    assert parsed1 == {1001: ["❤"], 1002: ["💩"]}
    assert 1003 not in parsed1  # Empty reaction list must be omitted

    # 2. Markdown fenced code block ```json ... ``` (alien emojis like 🤔/🤯 filtered out)
    raw2 = """
    Вот реакции от анона:
    ```json
    {
      "2001": ["🤡"],
      "2002": ["🤔", "😢"]
    }
    ```
    Надеюсь, помог.
    """
    parsed2 = parse_collective_anon_batch_response(raw2)
    assert parsed2 == {2001: ["🤡"], 2002: ["😢"]}

    # 3. Numeric keys and single emoji string normalization (😂 -> 🤣)
    raw3 = '{"3001": "👍", "3002": ["😍", "😂", "🔥"]}'
    parsed3 = parse_collective_anon_batch_response(raw3)
    assert parsed3[3001] == ["👍"]
    # Maximum 1 valid /b/ emoji per virtual user per post enforced
    assert len(parsed3[3002]) == 1
    assert parsed3[3002] == ["🤣"]

    # 4. Dict with "reactions" wrapper
    raw4 = '{"4001": {"reactions": ["🤮"]}, "4002": {"reactions": ["💯", "👎"]}}'
    parsed4 = parse_collective_anon_batch_response(raw4)
    assert parsed4 == {4001: ["🤮"], 4002: ["👎"]}

    # 5. Invalid / malformed inputs
    assert parse_collective_anon_batch_response("") == {}
    assert parse_collective_anon_batch_response("Невалидный текст без json") == {}
    assert parse_collective_anon_batch_response('{"invalid_num": ["👍"], "-5": ["💩"]}') == {}


# =============================================================================
# PART 3: PERSONA INFERENCE FROM EMOJIS
# =============================================================================

def test_infer_persona_from_reactions_archetypes():
    """Verifies that normalized /b/ emoji sets map deterministically to personas."""
    # Anime Weeb
    assert infer_persona_from_reactions(["❤"]) == "horny_weeb"
    assert infer_persona_from_reactions(["❤️", "🔥"]) == "horny_weeb"
    assert infer_persona_from_reactions(["🔥"]) == "horny_weeb"

    # Toxic Hater
    assert infer_persona_from_reactions(["💩"]) == "toxic_oldfag"
    assert infer_persona_from_reactions(["🤮"]) == "toxic_oldfag"
    assert infer_persona_from_reactions(["👎"]) == "toxic_oldfag"

    # Clown / Troll
    assert infer_persona_from_reactions(["🤡"]) == "clown_troll"
    assert infer_persona_from_reactions(["😂", "🤣"]) == "clown_troll"
    assert infer_persona_from_reactions(["😁"]) == "clown_troll"

    # Philosopher / Sych
    assert infer_persona_from_reactions(["😢"]) == "deep_sych"

    # Normie / Chad
    assert infer_persona_from_reactions(["👍"]) == "based_chad"
    assert infer_persona_from_reactions([]) == "based_chad"


# =============================================================================
# PART 4: EVALUATE BATCH LLM (SUCCESS & RESILIENT FALLBACK)
# =============================================================================

@pytest.mark.asyncio
async def test_evaluate_batch_llm_success():
    """Verifies evaluate_batch_llm parses successful LLM completion."""
    posts = [
        {"post_num": 5001, "board_id": "sex", "text": "Тяночка вайфу", "tags": ["anime"]},
        {"post_num": 5002, "board_id": "b", "text": "Кринж нытье"},
    ]
    mock_llm_output = '{"5001": ["❤️", "🔥"], "5002": ["💩"]}'

    with patch("summarize.dispatch_llm_completion", new_callable=AsyncMock) as mock_dispatch:
        mock_dispatch.return_value = mock_llm_output
        result = await evaluate_batch_llm(posts, timeout_sec=5.0)

    assert result == {5001: ["❤"], 5002: ["💩"]}
    mock_dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_evaluate_batch_llm_timeout_fallback_to_heuristics():
    """Verifies evaluate_batch_llm falls back gracefully to heuristics when LLM times out."""
    posts = [
        {"post_num": 6001, "board_id": "sex", "text": "Вайфу хентай арт", "tags": ["anime", "hentai"]},
        {"post_num": 6002, "board_id": "b", "text": "Пиздец соевый кринж и блевота"},
    ]

    async def slow_llm(*args, **kwargs):
        await asyncio.sleep(1.0)
        return '{"6001": ["❤️"]}'

    with patch("summarize.dispatch_llm_completion", side_effect=slow_llm):
        # Set timeout to 0.05s to force timeout
        result = await evaluate_batch_llm(posts, timeout_sec=0.05)

    assert len(result) >= 1
    # Fallback heuristics should have evaluated post 6001 (anime) and 6002 (cringe)
    assert 6001 in result
    assert any(e in ["❤", "🔥"] for e in result[6001])
    assert 6002 in result
    assert any(e in ["💩", "🤮", "👎"] for e in result[6002])


@pytest.mark.asyncio
async def test_evaluate_batch_llm_error_fallback():
    """Verifies evaluate_batch_llm falls back gracefully when LLM raises HTTP/API error."""
    posts = [
        {"post_num": 7001, "board_id": "b", "text": "Базированный гигачад мем"},
    ]

    with patch("summarize.dispatch_llm_completion", side_effect=RuntimeError("Groq 429 Rate Limit")):
        result = await evaluate_batch_llm(posts, timeout_sec=5.0)

    assert 7001 in result
    assert any(e in ["👍", "🔥", "😁"] for e in result[7001])


# =============================================================================
# PART 5: JITTER QUEUE SCHEDULING & TIME SMEARING (30s - 3min)
# =============================================================================

@pytest.mark.asyncio
async def test_jitter_queue_scheduling_pauses():
    """
    Verifies that scheduling a batch across MimicryJitterQueue spreads tasks
    with random pauses between min_pause (30s) and max_pause (180s).
    """
    queue = MimicryJitterQueue()
    batch_reactions = {
        8001: ["❤️", "🔥"],
        8002: ["💩"],
        8003: ["🤡"],
        8004: ["😢"],
        8005: ["👍"],
        8006: ["🤮"],
        8007: ["🤣"],
    }
    board_map = {p: "b" for p in batch_reactions.keys()}

    now_before = time.time()
    min_pause = 30.0
    max_pause = 180.0
    initial_delay = 5.0

    tasks = await queue.schedule_batch(
        batch_reactions=batch_reactions,
        board_map=board_map,
        min_pause=min_pause,
        max_pause=max_pause,
        initial_delay=initial_delay
    )

    assert len(tasks) == 7
    assert queue.pending_count == 7

    # 1. Verify tasks are sorted in strictly increasing order of scheduled_at
    for i in range(len(tasks) - 1):
        t_curr = tasks[i]
        t_next = tasks[i + 1]
        assert t_next.scheduled_at > t_curr.scheduled_at

        pause = t_next.scheduled_at - t_curr.scheduled_at
        assert min_pause <= pause <= max_pause, f"Pause {pause} outside [{min_pause}, {max_pause}]"

    # 2. Verify initial delay
    assert tasks[0].scheduled_at >= now_before + initial_delay - 0.5

    # 3. Verify total duration: for 7 items (6 gaps of 30-180s), span is 180s to 1080s (3 - 18 minutes)
    total_span = tasks[-1].scheduled_at - tasks[0].scheduled_at
    assert 6 * min_pause <= total_span <= 6 * max_pause

    # 4. Verify virtual anon IDs assigned deterministically within valid pool
    for t in tasks:
        assert VIRTUAL_ANON_BASE_ID <= t.virtual_user_id <= VIRTUAL_ANON_BASE_ID + VIRTUAL_ANON_POOL_SIZE


@pytest.mark.asyncio
async def test_jitter_queue_drain_execution():
    """Verifies that drain_now() immediately executes all scheduled tasks via the callback."""
    queue = MimicryJitterQueue()
    mock_apply = AsyncMock(return_value=True)

    batch_reactions = {
        9001: ["👍"],
        9002: ["🔥"],
        9003: ["🤡"],
    }
    await queue.schedule_batch(batch_reactions=batch_reactions, min_pause=30.0, max_pause=60.0)

    assert queue.pending_count == 3
    status_before = queue.get_status()
    assert status_before["pending_count"] == 3

    # Fast drain
    drained_count = await queue.drain_now(apply_func=mock_apply)

    assert drained_count == 3
    assert queue.pending_count == 0
    assert mock_apply.await_count == 3

    # Check call arguments
    called_post_nums = {call[1]["post_num"] for call in mock_apply.call_args_list}
    assert called_post_nums == {9001, 9002, 9003}

    status_after = queue.get_status()
    assert status_after["pending_count"] == 0
    assert status_after["total_executed"] == 3


# =============================================================================
# PART 6: BATCH PROCESSOR CANDIDATE ACCUMULATION & FILTERING (50 POSTS)
# =============================================================================

@pytest.mark.asyncio
async def test_batch_processor_candidate_filtering():
    """
    Verifies MimicryBatchProcessor.collect_candidates correctly filters:
      - Too fresh posts (<10s)
      - Already processed posts
      - Already reacted posts (virtual anon 770100001..770199999)
      - Non-Cyberchad system posts
      - Allows Cyberchad posts (author_id == 777)
    """
    now = time.time()

    candidates = {
        # 1. Eligible user post (60s old)
        10001: {
            "author_id": 901,
            "board_id": "b",
            "timestamp": now - 60,
            "content": {"text": "Обычный пост анона"},
            "reactions": {"users": {}},
        },
        # 2. Too fresh post (4s old < 10s) -> EXCLUDED
        10002: {
            "author_id": 902,
            "board_id": "b",
            "timestamp": now - 4,
            "content": {"text": "Только что запостили"},
            "reactions": {"users": {}},
        },
        # 3. Virtual anon already reacted -> EXCLUDED
        10003: {
            "author_id": 903,
            "board_id": "b",
            "timestamp": now - 120,
            "content": {"text": "Пост с реакцией бота"},
            "reactions": {"users": {770100015: ["👍"]}},
        },
        # 4. Regular system post -> EXCLUDED
        10004: {
            "author_id": 0,
            "board_id": "b",
            "is_system": True,
            "timestamp": now - 80,
            "content": {"text": "Системное сообщение", "type": "system"},
            "reactions": {"users": {}},
        },
        # 5. Cyberchad / AI persona post -> EXCLUDED (Wave 9: stop bots reacting to bots)
        10005: {
            "author_id": 777,
            "board_id": "b",
            "is_cyberchad": True,
            "timestamp": now - 50,
            "content": {"text": "Киберчед выдает базу", "author": "Киберчед"},
            "reactions": {"users": {}},
        },
    }

    async with storage_lock:
        for p_num, p_data in candidates.items():
            messages_storage[p_num] = p_data

    eligible = await MimicryBatchProcessor.collect_candidates(limit=50)
    eligible_nums = {p["post_num"] for p in eligible}

    assert 10001 in eligible_nums
    assert 10005 not in eligible_nums  # AI/Cyberchad posts excluded from mimicry
    assert 10002 not in eligible_nums  # Too fresh
    assert 10003 not in eligible_nums  # Already reacted
    assert 10004 not in eligible_nums  # System post


# =============================================================================
# PART 7: END-TO-END BATCH PROCESSOR WITH JITTER QUEUE & PERSISTENCE
# =============================================================================

@pytest.mark.asyncio
async def test_batch_processor_end_to_end_flow():
    """
    Verifies full pipeline:
      50 candidates -> evaluate_batch_llm -> scheduled in MimicryJitterQueue -> state updated.
    """
    now = time.time()
    candidates = []
    for i in range(1, 51):
        candidates.append({
            "post_num": 20000 + i,
            "board_id": "b",
            "author_id": 1000 + i,
            "timestamp": now - 100,
            "content": {"text": f"Пост в батче #{i}"},
            "reactions": {"users": {}},
        })

    mock_llm_resp = '{"20001": ["❤️", "🔥"], "20005": ["💩"], "20010": ["😢"], "20025": ["🤡"], "20050": ["👍"]}'
    mock_apply = AsyncMock(return_value=True)

    with patch("summarize.dispatch_llm_completion", new_callable=AsyncMock) as mock_dispatch, \
         patch("reaction_mimicry_worker.apply_mimic_reaction_to_post", mock_apply), \
         patch("reaction_mimicry_engine.is_msk_low_activity_hours", return_value=False), \
         patch("reaction_mimicry_worker.is_msk_low_activity_hours", return_value=False):

        mock_dispatch.return_value = mock_llm_resp

        scheduled_results = await MimicryBatchProcessor.process_batch(
            candidate_posts=candidates,
            min_pause=30.0,
            max_pause=180.0,
            initial_delay=5.0
        )

        assert len(scheduled_results) == 5
        scheduled_nums = {r["post_num"] for r in scheduled_results}
        assert scheduled_nums == {20001, 20005, 20010, 20025, 20050}

        # Check persona classification
        personas_by_num = {r["post_num"]: r["persona"] for r in scheduled_results}
        assert personas_by_num[20001] == "horny_weeb"
        assert personas_by_num[20005] == "toxic_oldfag"
        assert personas_by_num[20010] == "deep_sych"
        assert personas_by_num[20025] == "clown_troll"
        assert personas_by_num[20050] == "based_chad"

        # Check jitter queue status
        status = global_jitter_queue.get_status()
        assert status["pending_count"] == 5

        # Drain the jitter queue
        drained = await global_jitter_queue.drain_now(apply_func=mock_apply)
        assert drained == 5
        assert global_jitter_queue.pending_count == 0


# =============================================================================
# PART 8: WORKER LOOP LIFECYCLE & GRACEFUL CANCELLATION
# =============================================================================

@pytest.mark.asyncio
async def test_worker_loop_graceful_cancellation():
    """Verifies reaction_mimicry_worker_loop starts and stops cleanly upon cancellation."""
    mock_bot = AsyncMock()
    worker_task = asyncio.create_task(
        reaction_mimicry_worker_loop(
            bots_provider=lambda: {"b": mock_bot},
            batch_size=50,
            check_interval_sec=0.05
        )
    )

    await asyncio.sleep(0.05)
    assert not worker_task.done()

    # Cancel task
    worker_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker_task

    # Verify jitter queue stopped
    assert not global_jitter_queue.get_status()["is_running"]


# =============================================================================
# PART 9: REGRESSION TESTS (50-POST BATCHING, PROCESSED TRACKING, 5-10 CAP)
# =============================================================================

@pytest.mark.asyncio
async def test_50_post_batch_marks_all_posts_as_processed():
    """
    Regression test:
    A 50-post batch must mark ALL 50 evaluated posts in processed_post_nums
    (not just the 5-10 reacted posts), so collect_candidates() never re-scans
    un-reacted posts in an endless loop.
    """
    from reaction_mimicry_engine import load_mimicry_state

    now = time.time()
    candidates = []
    async with storage_lock:
        for i in range(1, 51):
            p_num = 30000 + i
            post_obj = {
                "post_num": p_num,
                "board_id": "b",
                "author_id": 2000 + i,
                "timestamp": now - 120,
                "content": {"text": f"Обычный пост #{i}"},
                "reactions": {"users": {}},
            }
            candidates.append(post_obj)
            messages_storage[p_num] = post_obj

    # LLM reacts to only 5 posts out of 50
    mock_llm_resp = '{"30001": ["👍"], "30010": ["🤡"], "30020": ["💩"], "30030": ["❤️"], "30040": ["😢"]}'

    with patch("summarize.dispatch_llm_completion", new_callable=AsyncMock, return_value=mock_llm_resp), \
         patch("reaction_mimicry_engine.is_msk_low_activity_hours", return_value=False), \
         patch("reaction_mimicry_worker.is_msk_low_activity_hours", return_value=False):
        scheduled = await MimicryBatchProcessor.process_batch(
            candidate_posts=candidates,
            min_pause=0.0,
            max_pause=0.0,
            initial_delay=0.0,
        )

    assert len(scheduled) == 5

    state = load_mimicry_state()
    processed_set = set(state["processed_post_nums"])
    expected_all_50 = {30000 + i for i in range(1, 51)}
    assert expected_all_50.issubset(processed_set)
    assert state["last_batch_max_post_num"] == 30050

    # Subsequent collect_candidates() must return 0 posts (un-reacted 45 posts must NOT reappear)
    with patch("reaction_mimicry_worker.get_pool", side_effect=RuntimeError("no db needed")):
        next_candidates = await MimicryBatchProcessor.collect_candidates(limit=50)
    assert next_candidates == []

    # Even if LLM returns 0 reactions ({}) on a new 50-post batch, all 50 must still be marked processed
    candidates_zero = []
    async with storage_lock:
        for i in range(1, 51):
            p_num = 31000 + i
            post_obj = {
                "post_num": p_num,
                "board_id": "b",
                "author_id": 2100 + i,
                "timestamp": now - 120,
                "content": {"text": f"Скучный пост #{i}"},
                "reactions": {"users": {}},
            }
            candidates_zero.append(post_obj)
            messages_storage[p_num] = post_obj

    with patch("reaction_mimicry_worker.evaluate_batch_llm", new_callable=AsyncMock, return_value={}):
        scheduled_zero = await MimicryBatchProcessor.process_batch(
            candidate_posts=candidates_zero,
            min_pause=0.0,
            max_pause=0.0,
            initial_delay=0.0,
        )

    assert scheduled_zero == []
    state_after_zero = load_mimicry_state()
    assert {31000 + i for i in range(1, 51)}.issubset(set(state_after_zero["processed_post_nums"]))
    assert state_after_zero["last_batch_max_post_num"] == 31050


@pytest.mark.asyncio
async def test_50_post_batch_strict_cap_2_to_5_reactions():
    """
    Regression test:
    A 50-post daytime batch must NEVER schedule more than 5 reactions (2..5 range;
    0..2 during 02:00-09:00 MSK) even when LLM returns 40 reactions or falls back to heuristics.
    """
    day_dt = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)  # 15:00 MSK
    now = time.time()
    posts = [
        {
            "post_num": 40000 + i,
            "board_id": "b",
            "author_id": 3000 + i,
            "timestamp": now - 100,
            "text": f"Кринж база мем вайфу #{i}",
            "content": {"text": f"Кринж база мем вайфу #{i}"},
            "reactions": {"users": {}},
        }
        for i in range(1, 51)
    ]

    # Case 1: LLM returns 40 reactions for a 50-post batch -> capped at 2..5 (day)
    forty_reactions = {str(40000 + i): ["👍"] for i in range(1, 41)}
    with patch("summarize.dispatch_llm_completion", new_callable=AsyncMock, return_value=json.dumps(forty_reactions)):
        llm_res = await evaluate_batch_llm(posts, timeout_sec=5.0, now_dt=day_dt)
    assert 2 <= len(llm_res) <= 5

    # Case 2: LLM fails -> heuristic fallback on 50 posts -> capped at 2..5 (day)
    with patch("summarize.dispatch_llm_completion", side_effect=RuntimeError("429 Too Many Requests")):
        fallback_res = await evaluate_batch_llm(posts, timeout_sec=5.0, now_dt=day_dt)
    assert 2 <= len(fallback_res) <= 5

    # Case 3: MimicryBatchProcessor.process_batch with use_llm=False -> capped at 2..5 (day)
    with patch("reaction_mimicry_engine.is_msk_low_activity_hours", return_value=False), \
         patch("reaction_mimicry_worker.is_msk_low_activity_hours", return_value=False):
        scheduled_heuristics = await MimicryBatchProcessor.process_batch(
            candidate_posts=posts,
            use_llm=False,
            min_pause=0.0,
            max_pause=0.0,
            initial_delay=0.0,
        )
        assert 2 <= len(scheduled_heuristics) <= 5

        # Case 4: MimicryBatchProcessor.process_batch even if evaluate_batch_llm returns 40 items -> capped at 2..5
        forty_int_reactions = {40000 + i: ["🔥"] for i in range(1, 41)}
        with patch("reaction_mimicry_worker.evaluate_batch_llm", new_callable=AsyncMock, return_value=forty_int_reactions):
            scheduled_llm = await MimicryBatchProcessor.process_batch(
                candidate_posts=posts,
                use_llm=True,
                min_pause=0.0,
                max_pause=0.0,
                initial_delay=0.0,
            )
        assert 2 <= len(scheduled_llm) <= 5


@pytest.mark.asyncio
async def test_worker_loop_waits_for_50_posts_no_early_trigger():
    """
    Regression test:
    reaction_mimicry_worker_loop must NOT trigger early on 5 or 10 posts
    even after 30+ minutes; it must wait strictly until 50 unseen posts accumulate.
    """
    mock_bot = AsyncMock()
    simulated_time = [1_000_000.0]

    def fake_time():
        return simulated_time[0]

    # Sequence of candidate counts returned across loop ticks:
    # Tick 1 (t=0): 5 posts -> must NOT trigger
    # Tick 2 (t=+1900s, >30 min): 10 posts -> must NOT trigger
    # Tick 3 (t=+3600s, 60 min): 49 posts -> must NOT trigger
    # Tick 4 (t=+3660s): 50 posts -> MUST trigger once
    ticks_candidates = [
        [{"post_num": 50000 + i} for i in range(5)],
        [{"post_num": 50000 + i} for i in range(10)],
        [{"post_num": 50000 + i} for i in range(49)],
        [{"post_num": 50000 + i} for i in range(50)],
    ]
    tick_idx = [0]

    async def fake_collect_candidates(limit=50, board_id=None):
        idx = tick_idx[0]
        tick_idx[0] += 1
        if idx < len(ticks_candidates):
            return ticks_candidates[idx]
        raise asyncio.CancelledError()

    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        # Advance simulated clock beyond 30 minutes between ticks
        if delay >= 60.0:
            simulated_time[0] += 1900.0
        await real_sleep(0)

    mock_process_batch = AsyncMock(return_value=[])

    with patch("reaction_mimicry_worker.time.time", side_effect=fake_time), \
         patch("reaction_mimicry_worker.asyncio.sleep", side_effect=fake_sleep), \
         patch("reaction_mimicry_worker.MimicryBatchProcessor.collect_candidates", side_effect=fake_collect_candidates), \
         patch("reaction_mimicry_worker.MimicryBatchProcessor.process_batch", mock_process_batch), \
         patch.object(global_jitter_queue, "start", MagicMock()), \
         patch.object(global_jitter_queue, "stop", new_callable=AsyncMock):

        with pytest.raises(asyncio.CancelledError):
            await reaction_mimicry_worker_loop(
                bots_provider=lambda: {"b": mock_bot},
                batch_size=50,
                check_interval_sec=60.0,
            )

    # Must have triggered ONLY ONCE, and ONLY when 50 posts were reached
    assert mock_process_batch.await_count == 1
    called_candidates = mock_process_batch.call_args.kwargs["candidate_posts"]
    assert len(called_candidates) == 50


def test_parse_collective_anon_batch_response_thinking_tags_and_truncated_json():
    """Handles <think> leaks containing braces and truncated JSON mid-stream."""
    raw_with_think = (
        '<think>Consider {"9999": ["💩"]} vs other posts...</think>\n'
        '```json\n{"1001": ["❤️", "🔥"], "1002": ["🤡"]}\n```'
    )
    assert parse_collective_anon_batch_response(raw_with_think) == {
        1001: ["❤"],
        1002: ["🤡"],
    }

    raw_truncated = '{"2001": ["👍"], "2002": ["💩"], "2003": ["🔥"'
    assert parse_collective_anon_batch_response(raw_truncated) == {
        2001: ["👍"],
        2002: ["💩"],
    }
