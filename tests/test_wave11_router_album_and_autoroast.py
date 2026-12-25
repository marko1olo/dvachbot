# -*- coding: utf-8 -*-
"""
Wave 11 Worker 3 tests:
1. delivery_manager.process_complete_media_group:
   - human-reply album is NOT treated as reply-to-bot (RAM & DB lookup via is_ai_authored_post)
   - AI-reply album IS treated as reply-to-bot (is_dialogue=True, 35% chance)
   - passive album probability lowered to 0.6% global / 1.2% favorite and gated by can_fire_spontaneous + worthy caption
   - anchor_tick gated by board_id != 'trash' and can_fire_spontaneous(board_id)[0]
2. handlers/message_router.py:
   - _is_direct_cyberchad_trigger uses is_ai_authored_post (no '"киберчед" in str(c_dict)' FP; keeps legit summons)
   - multi-reply loop triggers trigger_cyberchad_with_rate_limit, schedule_persona_reply, and anchor_tick at most ONCE per message
   - passive spontaneous trigger skips '++++', 'ок))', 'База', bare URLs, uncaptioned media, and respects can_fire_spontaneous
3. post_processor.NewPostProcessor._save_to_memory preserves reply_to_post_num in RAM
4. post_helpers.execute_auto_roast:
   - gated by can_fire_spontaneous (trash, cooldown, hourly cap)
   - aborts silently on refusal / unsafe / meta leak / LLM error (no fallback garbage, no record_spontaneous_fired)
   - scrubs 2020s slang & trims voice text with trim_sniper_voice_text(max_words=28, max_chars=220)
   - records spontaneous budget + recent persona output on success
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import Message, User

import common.cyberchad_coordinator as coord
import common.persona_memory as persona_memory
import delivery_manager
import handlers.message_router as mr
import post_helpers
import shared_state
from post_processor import NewPostContext, NewPostProcessor


@pytest.fixture(autouse=True)
def _clean_wave11_state():
    coord.clear_coordinator_state()
    persona_memory._RECENT_OUTPUTS_BY_BOARD.clear()
    shared_state.messages_storage.clear()
    mr._CYBERCHAD_USER_LAST_DIRECT.clear()
    mr._CYBERCHAD_USER_LAST_REJECT.clear()
    mr.last_persona_board_ts.clear()
    yield
    coord.clear_coordinator_state()
    persona_memory._RECENT_OUTPUTS_BY_BOARD.clear()
    shared_state.messages_storage.clear()
    mr._CYBERCHAD_USER_LAST_DIRECT.clear()
    mr._CYBERCHAD_USER_LAST_REJECT.clear()
    mr.last_persona_board_ts.clear()


def _make_msg(
    *,
    text: str | None = None,
    caption: str | None = None,
    content_type: str = "text",
    user_id: int = 4242,
    photo: list | None = None,
) -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.message_id = 500
    msg.text = text
    msg.caption = caption
    msg.html_text = text
    msg.caption_html_text = caption
    msg.content_type = content_type
    msg.photo = photo or []
    msg.video = None
    msg.animation = None
    msg.video_note = None
    msg.audio = None
    msg.document = None
    msg.sticker = None
    msg.chat = MagicMock(id=user_id, type="private")
    msg.from_user = User(id=user_id, is_bot=False, first_name="Anon")
    msg.reply_to_message = None
    msg.media_group_id = None
    msg.forward_from = None
    msg.forward_from_chat = None
    msg.forward_origin = None
    msg.forward_date = None
    msg.forward_sender_name = None
    msg.bot = MagicMock(id=999)
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()
    return msg


def _make_album_group(
    *,
    board_id: str = "b",
    user_id: int = 555,
    reply_to_post: int | None = None,
    caption: str | None = "Смотрите какой закат снял сегодня",
) -> dict:
    raw_msg = SimpleNamespace(
        audio=None,
        document=None,
        from_user=SimpleNamespace(id=user_id, is_bot=False),
    )
    return {
        "author_id": user_id,
        "board_id": board_id,
        "stream": "ru",
        "media": [{"type": "photo", "file_id": "fid_1"}, {"type": "photo", "file_id": "fid_2"}],
        "raw_messages": [raw_msg, raw_msg],
        "caption": caption,
        "reply_to_post": reply_to_post,
    }


def _close_spawned(coros_sink: list):
    def _fake_spawn(coro):
        coros_sink.append(coro)
        if hasattr(coro, "close"):
            coro.close()
        return MagicMock()

    return _fake_spawn


# =============================================================================
# 1. delivery_manager album is_reply_to_bot bug fix & passive/anchor gating
# =============================================================================


@pytest.mark.asyncio
async def test_album_reply_to_human_not_treated_as_bot_dialogue():
    shared_state.messages_storage[100] = {
        "author_id": 777777,
        "board_id": "b",
        "content": {"type": "text", "text": "Обычный пост человека"},
    }
    b_entry = {"users": {"active": {555}, "banned": set()}, "shadow_mutes": {}, "user_settings": {}}
    fake_main = SimpleNamespace(
        sent_media_groups=None,
        _last_persona_dialogue_user_ts={},
        _last_persona_board_ts={},
        schedule_persona_reply=AsyncMock(),
    )
    group = _make_album_group(reply_to_post=100, caption="Вот продолжение этой темы с фотками")
    spawned = []
    mock_anchor_tick = MagicMock(return_value=False)

    with patch.dict(delivery_manager.board_data, {"b": b_entry}, clear=False), \
         patch("delivery_manager.main", fake_main), \
         patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=20)), \
         patch("common.spam_filter.evaluate_message_for_autoshadowmute", new=AsyncMock(return_value=(False, "", None))), \
         patch("common.spam_filter.is_spam_filtered", return_value=False), \
         patch("handlers.message_router.build_quick_quote_info", new=AsyncMock(return_value=None)), \
         patch("delivery_manager.process_new_post", new=AsyncMock(return_value=2001)), \
         patch("delivery_manager.spawn_task", side_effect=_close_spawned(spawned)), \
         patch("delivery_manager.random.random", return_value=0.02), \
         patch("anchor_bot.anchor_tick", mock_anchor_tick):
        await delivery_manager.process_complete_media_group("mg_human", group, MagicMock())

    # Old bug fired at 35% (0.02 < 0.35) with is_dialogue=True; fixed code checks 0.6% -> skipped!
    fake_main.schedule_persona_reply.assert_not_called()
    assert 555 not in fake_main._last_persona_dialogue_user_ts
    mock_anchor_tick.assert_called_once_with("b")


@pytest.mark.asyncio
async def test_album_reply_to_ai_in_db_fires_dialogue_and_passive_rates_lowered():
    ai_parent = {
        "author_id": 999,
        "board_id": "b",
        "content": {"is_cyberchad": True, "type": "voice"},
    }
    b_entry = {
        "users": {"active": {555}, "banned": set()},
        "shadow_mutes": {},
        "user_settings": {},
        "persona_favorites": {556: time.time()},
    }
    fake_main = SimpleNamespace(
        sent_media_groups=None,
        _last_persona_dialogue_user_ts={},
        _last_persona_board_ts={},
        schedule_persona_reply=AsyncMock(),
    )

    # A) AI parent loaded from DB -> is_dialogue=True at 0.20 (< 0.35)
    with patch.dict(delivery_manager.board_data, {"b": b_entry}, clear=False), \
         patch("delivery_manager.main", fake_main), \
         patch("common.database.get_post_by_num", new=AsyncMock(return_value=ai_parent)), \
         patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=20)), \
         patch("common.spam_filter.evaluate_message_for_autoshadowmute", new=AsyncMock(return_value=(False, "", None))), \
         patch("common.spam_filter.is_spam_filtered", return_value=False), \
         patch("handlers.message_router.build_quick_quote_info", new=AsyncMock(return_value=None)), \
         patch("delivery_manager.process_new_post", new=AsyncMock(return_value=2002)), \
         patch("delivery_manager.spawn_task", side_effect=_close_spawned([])), \
         patch("delivery_manager.random.random", return_value=0.20), \
         patch("anchor_bot.anchor_tick", return_value=False):
        await delivery_manager.process_complete_media_group("mg_ai", _make_album_group(reply_to_post=300), MagicMock())

    fake_main.schedule_persona_reply.assert_called_once()
    assert fake_main.schedule_persona_reply.call_args.kwargs.get("is_dialogue") is True

    # B) Human favorite album: 0.015 (> 0.012) must skip; 0.010 (< 0.012) must fire with is_dialogue=False
    fake_main.schedule_persona_reply.reset_mock()
    fake_main._last_persona_board_ts.clear()
    shared_state.messages_storage[101] = {"author_id": 777777, "content": {"text": "human"}}
    for roll, should_fire in ((0.015, False), (0.010, True)):
        fake_main.schedule_persona_reply.reset_mock()
        fake_main._last_persona_board_ts.clear()
        with patch.dict(delivery_manager.board_data, {"b": b_entry}, clear=False), \
             patch("delivery_manager.main", fake_main), \
             patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
             patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=20)), \
             patch("common.spam_filter.evaluate_message_for_autoshadowmute", new=AsyncMock(return_value=(False, "", None))), \
             patch("common.spam_filter.is_spam_filtered", return_value=False), \
             patch("handlers.message_router.build_quick_quote_info", new=AsyncMock(return_value=None)), \
             patch("delivery_manager.process_new_post", new=AsyncMock(return_value=2003)), \
             patch("delivery_manager.spawn_task", side_effect=_close_spawned([])), \
             patch("delivery_manager.random.random", return_value=roll), \
             patch("anchor_bot.anchor_tick", return_value=False):
            await delivery_manager.process_complete_media_group(
                f"mg_fav_{roll}",
                _make_album_group(user_id=556, reply_to_post=101, caption="Хороший альбом с нормальной подписью"),
                MagicMock(),
            )
        assert fake_main.schedule_persona_reply.called is should_fire
        if should_fire:
            assert fake_main.schedule_persona_reply.call_args.kwargs.get("is_dialogue") is False

    # C) Uncaptioned human album & coordinator-blocked board & trash anchor gate
    fake_main.schedule_persona_reply.reset_mock()
    fake_main._last_persona_board_ts.clear()
    coord.record_spontaneous_fired("b")
    mock_anchor = MagicMock(return_value=True)
    with patch.dict(delivery_manager.board_data, {"b": b_entry, "trash": b_entry}, clear=False), \
         patch("delivery_manager.main", fake_main), \
         patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=20)), \
         patch("common.spam_filter.evaluate_message_for_autoshadowmute", new=AsyncMock(return_value=(False, "", None))), \
         patch("common.spam_filter.is_spam_filtered", return_value=False), \
         patch("handlers.message_router.build_quick_quote_info", new=AsyncMock(return_value=None)), \
         patch("delivery_manager.process_new_post", new=AsyncMock(return_value=2004)), \
         patch("delivery_manager.spawn_task", side_effect=_close_spawned([])), \
         patch("delivery_manager.random.random", return_value=0.001), \
         patch("anchor_bot.anchor_tick", mock_anchor):
        await delivery_manager.process_complete_media_group(
            "mg_cd",
            _make_album_group(user_id=555, reply_to_post=101, caption="Нормальный текст но бюджет исчерпан"),
            MagicMock(),
        )
        await delivery_manager.process_complete_media_group(
            "mg_trash",
            _make_album_group(board_id="trash", user_id=555, reply_to_post=None, caption=None),
            MagicMock(),
        )
    fake_main.schedule_persona_reply.assert_not_called()
    # Wave 12: anchor_tick("b") counts every human post (enforces budget internally); "trash" is always skipped
    mock_anchor.assert_called_once_with("b")
    from anchor_bot import anchor_tick
    assert anchor_tick("b") is False


@pytest.mark.asyncio
async def test_album_uncaptioned_human_reply_skipped_even_with_budget():
    shared_state.messages_storage[102] = {"author_id": 777777, "content": {"text": "human"}}
    b_entry = {"users": {"active": {555}, "banned": set()}, "shadow_mutes": {}, "user_settings": {}}
    fake_main = SimpleNamespace(
        sent_media_groups=None,
        _last_persona_dialogue_user_ts={},
        _last_persona_board_ts={},
        schedule_persona_reply=AsyncMock(),
    )
    with patch.dict(delivery_manager.board_data, {"b": b_entry}, clear=False), \
         patch("delivery_manager.main", fake_main), \
         patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=20)), \
         patch("common.spam_filter.evaluate_message_for_autoshadowmute", new=AsyncMock(return_value=(False, "", None))), \
         patch("common.spam_filter.is_spam_filtered", return_value=False), \
         patch("handlers.message_router.build_quick_quote_info", new=AsyncMock(return_value=None)), \
         patch("delivery_manager.process_new_post", new=AsyncMock(return_value=2005)), \
         patch("delivery_manager.spawn_task", side_effect=_close_spawned([])), \
         patch("delivery_manager.random.random", return_value=0.0001), \
         patch("anchor_bot.anchor_tick", return_value=False):
        await delivery_manager.process_complete_media_group(
            "mg_empty_cap",
            _make_album_group(reply_to_post=102, caption=None),
            MagicMock(),
        )
    fake_main.schedule_persona_reply.assert_not_called()


# =============================================================================
# 2. handlers/message_router.py fixes
# =============================================================================


@pytest.mark.asyncio
async def test_is_direct_cyberchad_trigger_no_substring_fp_on_human_post():
    shared_state.messages_storage[701] = {
        "author_id": 123456,
        "content": {"type": "text", "text": "Вчера киберчед опять разбушевался в треде"},
    }
    shared_state.messages_storage[702] = {
        "author_id": 0,
        "content": {"type": "text", "is_newspaper": True, "text": "Газета про киберчед"},
    }
    shared_state.messages_storage[703] = {
        "author_id": 123456,
        "content": {"type": "voice", "is_cyberchad": True},
    }
    assert await mr._is_direct_cyberchad_trigger("согласен", 701) is False
    assert await mr._is_direct_cyberchad_trigger("интересно", 702) is False
    assert await mr._is_direct_cyberchad_trigger("поясни", 703) is True
    # Legitimate direct text summons must remain intact
    assert await mr._is_direct_cyberchad_trigger("киберчед иди в качалку", None) is True
    assert await mr._is_direct_cyberchad_trigger("слыш, кибердед", None) is True


@pytest.mark.asyncio
async def test_multi_reply_triggers_cyberchad_persona_and_anchor_at_most_once():
    msg = _make_msg(
        text=">>100 Первый нормальный ответ про ситуацию\n>>101 Второй нормальный ответ про новости\n>>102 Третий нормальный ответ про музыку"
    )
    b_state = {
        "users": {"active": {4242}, "banned": set()},
        "mutes": {},
        "shadow_mutes": {},
        "user_state": {},
        "user_settings": {},
        "last_activity": {},
        "single_photo_counter": {4242: 0},
    }
    mock_trigger = AsyncMock()
    mock_persona = AsyncMock()
    mock_anchor_tick = MagicMock(return_value=True)
    mock_anchor_post = AsyncMock()
    pnp_seq = iter([7001, 7002, 7003])

    with patch.object(mr, "board_data", {"b": b_state}), \
         patch.object(mr, "messages_storage", {100: {"content": {}}, 101: {"content": {}}, 102: {"content": {}}}), \
         patch.object(mr, "is_admin", return_value=False), \
         patch.object(mr, "get_pool", new_callable=AsyncMock), \
         patch.object(mr, "check_spam", new_callable=AsyncMock, return_value=True), \
         patch.object(mr, "_get_user_active_items", new_callable=AsyncMock, return_value={}), \
         patch.object(mr, "is_user_in_memory_shadow_muted", return_value=False), \
         patch("common.database.get_shadow_mute_info", new_callable=AsyncMock, return_value={"is_muted": False}), \
         patch.object(mr, "is_spam_filtered", return_value=False), \
         patch.object(mr, "build_quick_quote_info", new_callable=AsyncMock, return_value=None), \
         patch.object(mr, "add_or_activate_user", new_callable=AsyncMock), \
         patch.object(mr, "process_new_post", new=AsyncMock(side_effect=lambda _: next(pnp_seq))), \
         patch.object(mr, "trigger_cyberchad_with_rate_limit", mock_trigger), \
         patch.object(mr, "schedule_persona_reply", mock_persona), \
         patch.object(mr, "spawn_task", side_effect=_close_spawned([])), \
         patch("handlers.message_router.random.random", return_value=0.0), \
         patch("handlers.message_router.asyncio.sleep", new_callable=AsyncMock), \
         patch("anchor_bot.anchor_tick", mock_anchor_tick), \
         patch("anchor_bot.trigger_anchor_post", mock_anchor_post):
        await mr.handle_message(msg, board_id="b", stream="ru")

    assert mock_trigger.call_count == 1
    assert mock_persona.call_count == 1
    assert mock_anchor_tick.call_count == 1
    assert mock_anchor_post.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,caption,content_type,photo",
    [
        ("++++", None, "text", []),
        ("ок))", None, "text", []),
        ("База", None, "text", []),
        ("https://example.com/page", None, "text", []),
        (None, None, "photo", [SimpleNamespace(file_id="p1", file_unique_id="u1")]),
    ],
)
async def test_single_message_passive_skips_junk_targets(text, caption, content_type, photo):
    msg = _make_msg(text=text, caption=caption, content_type=content_type, photo=photo)
    b_state = {
        "users": {"active": {4242}, "banned": set()},
        "mutes": {},
        "shadow_mutes": {},
        "user_state": {},
        "user_settings": {},
        "last_activity": {},
        "single_photo_counter": {4242: 0},
        "persona_favorites": {4242: time.time()},
    }
    mock_persona = AsyncMock()

    with patch.object(mr, "board_data", {"b": b_state}), \
         patch.object(mr, "is_admin", return_value=False), \
         patch.object(mr, "get_pool", new_callable=AsyncMock), \
         patch.object(mr, "check_spam", new_callable=AsyncMock, return_value=True), \
         patch.object(mr, "_get_user_active_items", new_callable=AsyncMock, return_value={}), \
         patch.object(mr, "is_user_in_memory_shadow_muted", return_value=False), \
         patch("common.database.get_shadow_mute_info", new_callable=AsyncMock, return_value={"is_muted": False}), \
         patch.object(mr, "is_spam_filtered", return_value=False), \
         patch.object(mr, "resolve_archive_or_inline_reply", new_callable=AsyncMock, return_value=(None, text or caption or "")), \
         patch.object(mr, "get_max_post_num", new_callable=AsyncMock, return_value=1000), \
         patch.object(mr, "add_or_activate_user", new_callable=AsyncMock), \
         patch.object(mr, "process_new_post", new_callable=AsyncMock, return_value=1001), \
         patch.object(mr, "trigger_cyberchad_with_rate_limit", new_callable=AsyncMock), \
         patch.object(mr, "schedule_persona_reply", mock_persona), \
         patch.object(mr, "spawn_task", side_effect=_close_spawned([])), \
         patch("common.database.register_media_repost", new_callable=AsyncMock, return_value=1), \
         patch("handlers.message_router.random.random", return_value=0.0), \
         patch("anchor_bot.anchor_tick", return_value=False):
        await mr.handle_message(msg, board_id="b", stream="ru")

    mock_persona.assert_not_called()


# =============================================================================
# 3. post_processor.py reply_to_post_num in RAM
# =============================================================================


@pytest.mark.asyncio
async def test_post_processor_preserves_reply_to_post_num_in_ram():
    shared_state.messages_storage[400] = {"author_id": 111, "chain_depth": 2, "content": {"text": "op"}}
    ctx = NewPostContext(
        bot_instance=AsyncMock(),
        board_id="b",
        user_id=222,
        content={"type": "text", "text": "reply body"},
        reply_to_post=400,
        is_shadow_muted=False,
    )
    proc = NewPostProcessor(ctx)
    proc.current_post_num = 401
    proc.final_content = {"type": "text", "text": "reply body"}  # intentionally omit reply_to_post to test fallback

    await proc._save_to_memory(datetime.now(UTC))

    saved = shared_state.messages_storage[401]
    assert saved["reply_to_post_num"] == 400
    assert saved["reply_to"] == 400
    assert saved["content"]["reply_to_post"] == 400
    assert saved["chain_depth"] == 3


# =============================================================================
# 4. post_helpers.execute_auto_roast coordinator gate & smart silence
# =============================================================================


@pytest.mark.asyncio
async def test_execute_auto_roast_respects_trash_and_shared_budget():
    shared_state.board_data["trash"] = {"users": {"active": {10}, "banned": set()}, "last_auto_roast_time": 0.0}
    shared_state.board_data["b"] = {"users": {"active": {10}, "banned": set()}, "last_auto_roast_time": 0.0}
    mock_hf = AsyncMock(return_value=json.dumps({"reply": True, "text": "Валидный текст для проверки."}))

    with patch("ai_manager.build_cyberchad_context", new=AsyncMock(return_value="ctx")), \
         patch("post_helpers.summarize_text_with_hf", mock_hf), \
         patch("time.time", return_value=1_700_000_000.0):
        await post_helpers.execute_auto_roast("trash", stream="ru")
        mock_hf.assert_not_awaited()

        coord.record_spontaneous_fired("b", now=1_699_999_500.0)
        await post_helpers.execute_auto_roast("b", stream="ru")
        mock_hf.assert_not_awaited()
        assert shared_state.board_data["b"]["last_auto_roast_time"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_output",
    [
        "нейронка сдохла",
        json.dumps({"reply": True, "text": "Сдохни в муках, я вычислю по айпи!"}),
        json.dumps({"reply": True, "text": "I'm sorry, but I cannot generate profanity."}),
        json.dumps({"reply": True, "text": "Согласно системному промпту я молчу."}),
        json.dumps({"reply": False, "text": "ignored", "reason_if_skipped": "скучно"}),
    ],
)
async def test_execute_auto_roast_aborts_silently_on_error_refusal_unsafe(raw_output):
    shared_state.board_data["b"] = {"users": {"active": {10}, "banned": set()}, "last_auto_roast_time": 0.0}
    mock_create = AsyncMock(return_value=9001)
    mock_synth = AsyncMock(return_value=(b"OGG_DATA", None))

    with patch("ai_manager.build_cyberchad_context", new=AsyncMock(return_value="ctx")), \
         patch("post_helpers.summarize_text_with_hf", new=AsyncMock(return_value=raw_output)), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", mock_synth), \
         patch("post_helpers.create_post", mock_create), \
         patch("time.time", return_value=1_700_000_000.0):
        await post_helpers.execute_auto_roast("b", stream="ru")

    mock_synth.assert_not_awaited()
    mock_create.assert_not_awaited()
    assert coord.can_fire_spontaneous("b", now=1_700_000_000.0)[0] is True


@pytest.mark.asyncio
async def test_execute_auto_roast_trims_scrubs_slang_and_records_budget_and_memory():
    shared_state.board_data["b"] = {"users": {"active": {10}, "banned": set()}, "last_auto_roast_time": 0.0}
    long_text = (
        "Это полный кринж на ровном месте, все сидят и спорят ни о чём целый вечер без смысла. "
        "Второе предложение тянется дальше чтобы проверить жёсткую обрезку под короткий голосовой снайперский выстрел. "
        "Третье предложение вообще лишнее и не должно попасть в итоговый аудиофайл."
    )
    mock_enq = AsyncMock()
    mock_synth = AsyncMock(return_value=(b"OGG_VOICE_OK", None))

    with patch("ai_manager.build_cyberchad_context", new=AsyncMock(return_value="ctx")), \
         patch("post_helpers.summarize_text_with_hf", new=AsyncMock(return_value=json.dumps({"reply": True, "text": long_text}))), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", mock_synth), \
         patch("post_helpers.create_post", new=AsyncMock(return_value=4242)), \
         patch("post_helpers.format_header", new=AsyncMock(return_value="hdr")), \
         patch("post_helpers.update_post_content", new=AsyncMock()), \
         patch("post_helpers.enqueue_board_message", mock_enq), \
         patch("time.time", return_value=1_700_000_000.0):
        await post_helpers.execute_auto_roast("b", stream="ru")

    mock_enq.assert_awaited_once()
    published = mock_enq.call_args.args[1]["content"]["roast_text"]
    assert "кринж" not in published.lower()
    assert len(published.split()) <= 28
    assert len(published) <= 220
    assert coord.can_fire_spontaneous("b", now=1_700_000_060.0)[0] is False
    assert published in persona_memory.get_recent_persona_outputs("b")
