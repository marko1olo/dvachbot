# -*- coding: utf-8 -*-
"""Wave 11 regression tests: multimodal chunker, Drama-Peak trigger,
in-chat expandable chronicle, hallucinated ref stripper, and extractive scoring.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from common import board_lore, extractive_summary
from post_helpers import _MEDIA_DESC_CACHE

UTC = timezone.utc


def _msk_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    """Convert MSK wall-clock time to UTC unix timestamp."""
    return (datetime(year, month, day, hour, minute, tzinfo=UTC) - timedelta(hours=3)).timestamp()


@pytest.fixture(autouse=True)
def _isolate_caches_and_lore():
    orig_msgs = dict(main.messages_storage)
    orig_cache = dict(main._SUMMARY_CACHE)
    orig_media = dict(_MEDIA_DESC_CACHE)
    orig_peak = dict(main._LAST_DRAMA_PEAK_META)
    main.messages_storage.clear()
    main._SUMMARY_CACHE.clear()
    _MEDIA_DESC_CACHE.clear()
    main._LAST_DRAMA_PEAK_META.clear()
    board_lore.clear_board_lore()
    try:
        yield
    finally:
        main.messages_storage.clear()
        main.messages_storage.update(orig_msgs)
        main._SUMMARY_CACHE.clear()
        main._SUMMARY_CACHE.update(orig_cache)
        _MEDIA_DESC_CACHE.clear()
        _MEDIA_DESC_CACHE.update(orig_media)
        main._LAST_DRAMA_PEAK_META.clear()
        main._LAST_DRAMA_PEAK_META.update(orig_peak)
        board_lore.clear_board_lore()


# =============================================================================
# 1. get_board_chunk / _build_board_chunk_with_meta
# =============================================================================


@pytest.mark.asyncio
async def test_chunk_passes_media_meta_and_album_descriptions():
    now_ts = time.time()
    main.messages_storage[631201] = {
        "board_id": "b",
        "author_id": 1001,
        "timestamp": now_ts - 60,
        "content": {"type": "photo", "file_id": "pic_single_1", "caption": "Зацените кадр"},
    }
    main.messages_storage[631202] = {
        "board_id": "b",
        "author_id": 1002,
        "timestamp": now_ts - 30,
        "content": {
            "type": "media_group",
            "media": [
                {"type": "photo", "file_id": "alb_1"},
                {"type": "photo", "file_id": "alb_2"},
            ],
            "caption": "Альбом с дачи",
        },
    }

    mock_cursor = AsyncMock()
    mock_cursor.fetchall.return_value = [
        ("pic_single_1", "cat, sofa", "Кот лежит на диване"),
        ("alb_1", "forest, summer", "Сосновый лес утром"),
        ("alb_2", "grill, meat", "Шашлыки на мангале"),
    ]
    mock_ctx = AsyncMock()
    mock_ctx.__aenter__.return_value = mock_cursor
    mock_db = MagicMock()
    mock_db.execute.return_value = mock_ctx

    with patch("common.database.get_pool", new=AsyncMock(return_value=mock_db)):
        chunk, valid_nums = await main._build_board_chunk_with_meta("b", hours=6)

    assert mock_db.execute.call_count == 1
    assert "FileRegistry" in mock_db.execute.call_args[0][0]
    assert "[Фото: Кот лежит на диване. Теги: cat, sofa] Зацените кадр" in chunk
    assert "[Фото: Сосновый лес утром. Теги: forest, summer]" in chunk
    assert "[Фото: Шашлыки на мангале. Теги: grill, meat]" in chunk
    assert "Альбом с дачи" in chunk
    assert valid_nums == {631201, 631202}


@pytest.mark.asyncio
async def test_chunk_voice_transcriptions_batched_and_chunked_500():
    now_ts = time.time()
    # Create 502 audio posts (exceeding SQLite chunk size 500) to verify chunking
    # Note get_board_chunk caps board window to last 200 posts; test thread mode with 505 voice posts
    post_nums = list(range(700001, 700506))
    for idx, pnum in enumerate(post_nums):
        main.messages_storage[pnum] = {
            "board_id": "b",
            "author_id": 2000 + (idx % 10),
            "timestamp": now_ts - 600 + idx,
            "content": {
                "type": "video_note" if idx == 0 else "voice",
                "file_id": f"voice_fid_{idx}",
            },
        }
    main.board_data.get("b")  # no mutation needed; patch get_thread_info below

    executed_queries = []

    def _fake_execute(sql, params=()):
        executed_queries.append((sql, list(params)))
        cur = AsyncMock()
        rows = []
        for fid in params:
            if fid == "voice_fid_0":
                rows.append((fid, "Привет из кружочка про сервер"))
            elif fid == "voice_fid_504":
                rows.append((fid, "Последнее голосовое про релиз"))
        cur.fetchall.return_value = rows
        ctx = AsyncMock()
        ctx.__aenter__.return_value = cur
        return ctx

    mock_db = MagicMock()
    mock_db.execute.side_effect = _fake_execute

    with patch("common.database.get_pool", new=AsyncMock(return_value=mock_db)), \
         patch.object(main, "get_thread_info", return_value={"posts": post_nums}):
        chunk, valid_nums = await main._build_board_chunk_with_meta("b", thread_id="t_voice")

    voice_queries = [(sql, params) for sql, params in executed_queries if "VoiceTranscriptions" in sql]
    assert len(voice_queries) == 2
    assert len(voice_queries[0][1]) == 500
    assert len(voice_queries[1][1]) == 5
    assert "[Кружочек: «Привет из кружочка про сервер»]" in chunk
    assert "[Голосовое: «Последнее голосовое про релиз»]" in chunk
    assert 700001 in valid_nums
    assert 700505 in valid_nums


@pytest.mark.asyncio
async def test_chunk_prefixes_post_num_reply_and_excludes_mimicry_reactions():
    now_ts = time.time()
    main.messages_storage[631190] = {
        "board_id": "b",
        "author_id": 1111,
        "timestamp": now_ts - 120,
        "content": {"type": "text", "text": "Исходный вброс про линукс"},
    }
    main.messages_storage[631204] = {
        "board_id": "b",
        "author_id": 2222,
        "timestamp": now_ts - 60,
        "reply_to_post_num": 631190,
        "content": {"type": "text", "text": "Арч лучше убунты [ContentType.TEXT]"},
        "reactions": {
            "users": {
                "3333": ["👍"],
                "4444": ["👍"],
                "5555": ["💩"],
                "770100001": ["🔥", "🔥", "🔥"],  # mimicry UID -> MUST be excluded!
                770199999: ["🤡"],                # mimicry UID int -> MUST be excluded!
                777: ["❤️"],                      # AI UID -> MUST be excluded!
            }
        },
    }
    # Pure ContentType noise post -> MUST be skipped
    main.messages_storage[631205] = {
        "board_id": "b",
        "author_id": 6666,
        "timestamp": now_ts - 30,
        "content": {"type": "text", "text": "[ContentType.STICKER]"},
    }

    chunk, valid_nums = await main._build_board_chunk_with_meta("b", hours=6)

    assert "#631190 " in chunk
    assert "#631204 " in chunk
    assert "↪#631190" in chunk
    assert "👍2" in chunk
    assert "💩1" in chunk
    assert "🔥" not in chunk
    assert "🤡" not in chunk
    assert "❤️" not in chunk
    assert "[ContentType." not in chunk
    assert 631205 not in valid_nums
    assert valid_nums == {631190, 631204}


@pytest.mark.asyncio
async def test_chunk_no_multiday_bleed_and_injects_board_lore():
    now_ts = time.time()
    # 30 stale posts from 3 days ago -> MUST NOT bleed into hours=6 window!
    for i in range(30):
        main.messages_storage[100 + i] = {
            "board_id": "b",
            "author_id": 500 + i,
            "timestamp": now_ts - (3 * 86400) - i,
            "content": {"type": "text", "text": f"Древний пост {i}"},
        }

    # Truly empty recent window -> empty string, zero bleed
    chunk_empty, nums_empty = await main._build_board_chunk_with_meta("b", hours=6)
    assert chunk_empty == ""
    assert nums_empty == set()

    # Add 2 fresh posts (<10 threshold) with a shared meme word + lore event
    board_lore.record_lore_event("b", "casino", "Анон слил 5000 шекелей в рулетке", anon_label="Анон [xyz]", now=now_ts)
    main.messages_storage[9001] = {
        "board_id": "b",
        "author_id": 1001,
        "timestamp": now_ts - 600,
        "content": {"type": "text", "text": "Опять тягачи обсуждаем весь вечер"},
    }
    main.messages_storage[9002] = {
        "board_id": "b",
        "author_id": 1002,
        "timestamp": now_ts - 300,
        "content": {"type": "text", "text": "Без тягачей сегодня никак нельзя"},
    }

    chunk, nums = await main._build_board_chunk_with_meta("b", hours=6)
    assert "Древний пост" not in chunk
    assert "БЛОК ЛОРА ДОСКИ" in chunk
    assert "5000 шекелей" in chunk
    assert "тягачи" in chunk.lower()
    assert nums == {9001, 9002}


# =============================================================================
# 2. Drama-Peak trigger & periodic_board_summary
# =============================================================================


@pytest.mark.asyncio
async def test_drama_peak_scoring_quiet_gap_hours_and_sex_scaling(tmp_path):
    state_file = str(tmp_path / "auto_summary_state.json")
    now_day = _msk_ts(2026, 12, 25, 23, 15)  # 23:15 MSK (daytime / allowed)
    now_night = _msk_ts(2026, 12, 25, 3, 30)  # 03:30 MSK (quiet hours 00-09 MSK)

    with patch.object(main, "_AUTO_SUMMARY_STATE_FILE", state_file):
        # 1. Quiet hours 00:00–09:00 MSK blocked
        can, reason, _ = await main._detect_board_drama_peak("b", 0.0, now_ts=now_night)
        assert can is False
        assert "quiet_hours_msk" in reason

        # 2. Populate /b/ with 10 real humans cooled >= 30m ago + 1 AI post 2m ago + mimicry reactions
        for i in range(10):
            ts = _msk_ts(2026, 12, 25, 21, 10) + i * 540  # 21:10 .. 22:31 MSK (44m ago)
            main.messages_storage[1000 + i] = {
                "board_id": "b",
                "author_id": 100 + i,
                "timestamp": ts,
                "reply_to_post_num": 1000 + i - 1 if i > 0 else None,
                "content": {
                    "type": "voice" if i == 0 else "text",
                    "text": f"Горячий спор #{i} про архитектуру и тесты",
                },
                "reactions": {
                    "users": {
                        "999": ["👍"],
                        "770100005": ["🤡", "🤡", "🤡"],  # mimicry -> excluded!
                    }
                } if i == 0 else {},
            }
        # Recent AI post 2m ago must NOT block human cool-down!
        main.messages_storage[1099] = {
            "board_id": "b",
            "author_id": 1488148800,
            "timestamp": now_day - 120,
            "content": {"type": "text", "text": "Комментарий киберчеда", "is_cyberchad": True},
        }

        can, reason, meta = await main._detect_board_drama_peak("b", 0.0, now_ts=now_day)
        assert can is True, reason
        assert meta["posts"] == 10
        assert meta["unique_authors"] == 10
        assert meta["reply_edges"] == 9
        assert meta["human_reactions"] == 1  # mimicry excluded!
        assert meta["voice_posts"] == 1
        # score = 10 + 2*10 + 1.5*9 + 2*1 + 1.5*1 = 47.0
        assert meta["score"] == pytest.approx(47.0)
        assert meta["peak_label"] == "21:10–22:31"

        # 3. Strict 25m cool-down even with only 1 post in the last hour (NO posts_last_hour > 2 bypass!)
        main.messages_storage[1050] = {
            "board_id": "b",
            "author_id": 555,
            "timestamp": now_day - 600,  # 10m ago, only 1 post in last hour
            "content": {"type": "text", "text": "Последнее сообщение человека"},
        }
        can, reason, _ = await main._detect_board_drama_peak("b", 0.0, now_ts=now_day)
        assert can is False
        assert "chat_currently_active" in reason

        # 4. /sex/ fires with lower threshold (4 distinct humans)
        for i in range(4):
            main.messages_storage[2000 + i] = {
                "board_id": "sex",
                "author_id": 300 + i,
                "timestamp": _msk_ts(2026, 12, 25, 22, 0 + i * 5),
                "content": {"type": "text", "text": f"Обсуждение отношений и свидания номер {i} в треде"},
            }
        can_sex, reason_sex, meta_sex = await main._detect_board_drama_peak("sex", 0.0, now_ts=now_day)
        assert can_sex is True, reason_sex
        assert meta_sex["unique_authors"] == 4

        # 5. Hard 6h cooldown
        can_cd, reason_cd, _ = await main._detect_board_drama_peak("sex", now_day - 5 * 3600, now_ts=now_day)
        assert can_cd is False
        assert "cooldown_active" in reason_cd

        # 6. Daily cap max 2/day/board (preserving float board key compatibility!)
        main._set_last_auto_summary_time("sex", now_day - 8 * 3600)
        main._record_auto_summary_daily_run("sex", _msk_ts(2026, 12, 25, 10, 0))
        main._record_auto_summary_daily_run("sex", _msk_ts(2026, 12, 25, 16, 30))
        assert main._get_last_auto_summary_time("sex") == now_day - 8 * 3600
        can_cap, reason_cap, _ = await main._detect_board_drama_peak("sex", now_day - 8 * 3600, now_ts=now_day)
        assert can_cap is False
        assert "daily_cap_reached" in reason_cap


@pytest.mark.asyncio
async def test_periodic_board_summary_posts_in_chat_chronicle_with_peak_header_and_button(tmp_path):
    state_file = str(tmp_path / "auto_summary_state.json")
    now_day = _msk_ts(2026, 12, 25, 23, 0)
    main._LAST_DRAMA_PEAK_META["b"] = {"peak_label": "21:10–22:30"}

    long_llm_body = (
        "<b>Главный замес</b>\n"
        + ("Аноны спорили про >>631204 и выдумывали >>999999 с <tg-spoiler>секретом</tg-spoiler>. " * 40)
    )
    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    with patch.object(main, "_AUTO_SUMMARY_STATE_FILE", state_file), \
         patch.object(main, "board_data", {"b": {"users": {"active": {1, 2}, "banned": set()}}}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "_get_eligible_auto_summary_boards", new=AsyncMock(return_value=["b"])), \
         patch.object(main, "_get_last_auto_summary_time", return_value=0.0), \
         patch.object(main, "_check_board_inactivity_for_auto_summary", new=AsyncMock(return_value=(True, "drama_peak_cooled"))), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("prompt", "info", "#631204 Анон [abc]: спор про линукс " * 20, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=AsyncMock(return_value=long_llm_body)), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value="https://telegra.ph/peak-1")), \
         patch.object(main, "create_post", new=AsyncMock(return_value=8888)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue), \
         patch("banner_manager.get_banner_delivery_payload", return_value=("", None, None)), \
         patch("time.time", return_value=now_day), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_board_summary()

    assert len(enqueued) == 1
    _bid, payload = enqueued[0]
    text = payload["content"]["text"]
    assert "21:10–22:30 MSK" in text
    assert "Пока вы спали" not in text
    assert "<blockquote expandable>" in text
    assert "<tg-spoiler>секретом</tg-spoiler>" in text
    assert "&gt;&gt;631204" in text
    assert "999999" not in text
    kb = payload["keyboard"]
    btn = kb.inline_keyboard[0][0]
    assert btn.text == "📜 Полный лонгрид"
    assert btn.url == "https://telegra.ph/peak-1"


# =============================================================================
# 3. _parse_summarize_args, hallucinated ref stripper, cmd_summarize, cmd_roast
# =============================================================================


def test_parse_summarize_args_defaults_to_crisp_medium():
    p_cnt, length_choice, _pref, tier = main._parse_summarize_args("/sum")
    assert tier == "medium"
    assert 2 <= p_cnt <= 4
    assert length_choice in ("short", "medium")

    p_long, _, _, tier_long = main._parse_summarize_args("/sum long")
    assert tier_long == "long"
    assert 7 <= p_long <= 9

    p_huge, _, _, tier_huge = main._parse_summarize_args("/sum huge")
    assert tier_huge == "huge"
    assert 15 <= p_huge <= 20


def test_strip_hallucinated_post_refs():
    raw = 'Разбор >>631204 и &gt;&gt;999888, плюс <a href="https://tgach.top/p/777777">&gt;&gt;777777</a> и <a href="https://tgach.top/p/631190">>>631190</a> (>>555555).'
    cleaned = main._strip_hallucinated_post_refs(raw, {631204, 631190})
    assert ">>631204" in cleaned
    assert ">>631190" in cleaned
    assert "999888" not in cleaned
    assert "777777" not in cleaned
    assert "555555" not in cleaned
    assert "()" not in cleaned


@pytest.mark.asyncio
async def test_cmd_summarize_cooldown_cache_exact_thread_and_newest():
    now_ts = time.time()
    main._SUMMARY_CACHE["thread:t_other:aaa:3:medium:False:False"] = (now_ts - 10, "WRONG OTHER THREAD")
    main._SUMMARY_CACHE["thread:t_mine:bbb:3:medium:False:False"] = (now_ts - 300, "STALE SAME THREAD")
    main._SUMMARY_CACHE["thread:t_mine:ccc:3:medium:False:False"] = (now_ts - 20, "NEWEST SAME THREAD")

    b_state = {
        "last_summarize_time": now_ts - 10,
        "users": {"active": {10}, "banned": set()},
        "user_state": {10: {"location": "t_mine"}},
        "threads_data": {"t_mine": {"title": "Мой тред", "subscribers": {10}}},
    }
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=10)
    msg.text = "/sum"
    msg.caption = None
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    with patch.object(main, "board_data", {"thread": b_state}), \
         patch.object(main, "THREAD_BOARDS", {"thread"}), \
         patch.object(main, "BOARD_CONFIG", {"thread": {"name": "/t/"}}), \
         patch.object(main, "get_thread_info", return_value={"title": "Мой тред", "subscribers": {10}}), \
         patch.object(main, "is_admin", return_value=False):
        await main.cmd_summarize(msg, board_id="thread", stream="ru")

    reply_text = msg.answer.call_args[0][0]
    assert "NEWEST SAME THREAD" in reply_text
    assert "WRONG OTHER THREAD" not in reply_text
    assert "STALE SAME THREAD" not in reply_text


@pytest.mark.asyncio
async def test_cmd_summarize_in_chat_chronicle_no_double_header_and_grammar():
    now_ts = time.time()
    b_state = {
        "last_summarize_time": 0,
        "users": {"active": {10}, "banned": set()},
    }
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=10)
    msg.chat = SimpleNamespace(id=-1001)
    msg.bot = AsyncMock()
    msg.text = "/sum"
    msg.caption = None
    msg.answer = AsyncMock()

    chunk = "\n".join(
        f"#63120{i} Анон [abc]: Важное сообщение про компилятор и базу данных номер {i}."
        for i in range(6)
    )
    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    # LLM returns refusal -> MUST activate extractive fallback with include_header=False (no double header!)
    with patch.object(main, "board_data", {"b": b_state}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "BOARD_CONFIG", {"b": {"name": "/b/"}}), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("Сделай саммари", "info", chunk, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=AsyncMock(return_value="I'm sorry, but I cannot assist with that.")), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock()) as mock_tgph, \
         patch.object(main, "create_post", new=AsyncMock(return_value=7771)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue):
        await main.cmd_summarize(msg, board_id="b", stream="ru")

    mock_tgph.assert_not_awaited()
    assert len(enqueued) == 1
    post_text = enqueued[0][1]["content"]["text"]
    assert "борды /b/" in post_text
    assert "доски /b/" not in post_text
    assert "АВТО-САММАРИ И СВОДКА ПАЛАТЫ" not in post_text
    assert "<blockquote expandable>" in post_text
    assert "I'm sorry" not in post_text
    # Cache stores the final formatted chronicle (dead else branch fixed!)
    assert any("борды /b/" in val[1] for val in main._SUMMARY_CACHE.values())


@pytest.mark.asyncio
async def test_cmd_roast_reuses_enriched_chunk_and_strips_bad_refs():
    now_ts = time.time()
    for i in range(6):
        main.messages_storage[500 + i] = {
            "board_id": "b",
            "author_id": 1000 + i,
            "timestamp": now_ts - 60 + i,
            "content": {"type": "photo" if i == 0 else "text", "file_id": f"r_fid_{i}" if i == 0 else None, "text": f"Тестовый пост {i}"},
            "reactions": {"users": {"8888": ["😂"], "770100002": ["🤡"]}} if i == 0 else {},
        }
    _MEDIA_DESC_CACHE["r_fid_0"] = {"description": "Смешной мем с котом", "tags": "cat"}

    captured_chunk = {}

    async def _fake_llm(prompt, chunk, **kwargs):
        captured_chunk["val"] = chunk
        return "Прожарка >>500 и фейк >>999999 кринж полный."

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=555)
    msg.chat = SimpleNamespace(id=-10099)
    msg.bot = AsyncMock()
    proc = AsyncMock()
    msg.reply = AsyncMock(return_value=proc)

    with patch.object(main, "board_data", {"b": {"last_roast_time": 0, "users": {"active": set(), "banned": set()}}}):
        with patch.object(main, "summarize_text_with_hf", side_effect=_fake_llm):
            await main.cmd_roast(msg, board_id="b", stream="ru")

    chunk_seen = captured_chunk["val"]
    assert "#500 " in chunk_seen
    assert "[Фото: Смешной мем с котом. Теги: cat]" in chunk_seen
    assert "😂1" in chunk_seen
    assert "🤡" not in chunk_seen
    assert "[Anon]:" not in chunk_seen

    out_html = proc.edit_text.call_args[0][0]
    assert "&gt;&gt;500" in out_html
    assert "999999" not in out_html
    assert "кринж" not in out_html.lower()


# =============================================================================
# 4. common/extractive_summary.py
# =============================================================================


def test_extractive_summary_scores_reactions_and_replies_over_spam_wall():
    spam_wall = " ".join(["спампаста"] * 120)
    dump = "\n".join([
        "=== [БЛОК ЛОРА ДОСКИ — упоминай ТОЛЬКО если смешно и в тему, не тяни за уши] ===",
        "• Анон слил баланс",
        "• Локальные мемы последних постов: тягачи",
        "",
        f"#101 Спамер: {spam_wall}",
        "#102 Анон [aaa] (👍5 💩2): Короткий меткий панч про сервер [ContentType.TEXT]",
        "#103 Анон [bbb] (↪#102): Согласен полностью насчет сервера",
        "#104 Анон [ccc] (↪#102): Подтверждаю сбой сервера в датацентре",
        "#105 Анон [ddd]: [ContentType.STICKER]",
    ])

    posts = extractive_summary._parse_dump_lines(dump)
    # Lore metadata & pure [ContentType.STICKER] must be ignored
    assert all("БЛОК ЛОРА" not in p["text"] and "слил баланс" not in p["text"] for p in posts)
    assert all("[ContentType." not in p["text"] for p in posts)
    p102 = next(p for p in posts if p["post_num"] == 102)
    assert p102["reaction_count"] == 7

    # Without header wrapper -> no conflicting АВТО-САММАРИ banner!
    body_only = extractive_summary.generate_extractive_summary(
        dump, prompt="Сделай саммари", lang="ru", paragraph_count=4, board_id="b", include_header=False
    )
    assert "АВТО-САММАРИ И СВОДКА ПАЛАТЫ" not in body_only
    assert "Короткий меткий панч про сервер" in body_only
    # Quote of the day MUST be #102 (high reactions+replies), NOT the giant spam wall #101!
    quote_section = body_only.split("Цитата палаты:")[1]
    assert "Короткий меткий панч про сервер" in quote_section
    assert "спампаста" not in quote_section


@pytest.mark.asyncio
async def test_cmd_summarize_long_keeps_in_chat_body_and_attaches_telegraph_button():
    b_state = {
        "last_summarize_time": 0,
        "users": {"active": {10}, "banned": set()},
    }
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=10)
    msg.chat = SimpleNamespace(id=-1001)
    msg.bot = AsyncMock()
    msg.text = "/sum long"
    msg.caption = None
    msg.answer = AsyncMock()

    chunk = "\n".join(
        f"#64000{i} Анон [abc]: Разговор про тесты и миграции номер {i}."
        for i in range(6)
    )
    long_body = "<b>Итоги срача</b>\n\n" + ("Подробный разбор аргументов #640001 >>640002 и фейк >>999111. " * 25)
    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    with patch.object(main, "board_data", {"b": b_state}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "BOARD_CONFIG", {"b": {"name": "/b/"}}), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("Сделай саммари", "info", chunk, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=AsyncMock(return_value=long_body)), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value="https://telegra.ph/long-1")) as mock_tgph, \
         patch.object(main, "create_post", new=AsyncMock(return_value=7772)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue):
        await main.cmd_summarize(msg, board_id="b", stream="ru")

    mock_tgph.assert_awaited_once()
    assert len(enqueued) == 1
    payload = enqueued[0][1]
    post_text = payload["content"]["text"]
    assert "Итоги срача" in post_text
    assert "<blockquote expandable>" in post_text
    assert "&gt;&gt;640002" in post_text
    assert "999111" not in post_text
    assert "Читать на Telegraph" not in post_text  # never a bare Telegraph shell!
    btn = payload["keyboard"].inline_keyboard[0][0]
    assert btn.text == "📜 Полный лонгрид"
    assert btn.url == "https://telegra.ph/long-1"
