# -*- coding: utf-8 -*-
"""Wave 31 regression tests: 4th-wall guard (#643896), peak_label window sync (#643965),
and file_unique_id preservation in main.py media handlers.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from common import persona_sanitizer

UTC = timezone.utc


def _make_cmd_msg(
    *,
    user_id: int = 10,
    chat_id: int = -1001,
    text: str = "/sum",
) -> MagicMock:
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=user_id, is_bot=False, first_name="Anon")
    msg.chat = SimpleNamespace(id=chat_id, type="private")
    msg.text = text
    msg.caption = None
    msg.bot = AsyncMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()
    return msg


# ---------------------------------------------------------------------------
# 1. Narrow 4th-wall leak detector (#643896)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "leak_text",
    [
        "Слушай сюда, ты кусок кода, который даже не понимает, что его серверы горят в синем пламени.",
        "Ты — жалкий кусок кода и ничего больше.",
        "Я кусок кода, не способный понять твой юмор.",
        "У меня серверы горят от ваших сообщений.",
        "Мои серверы дымятся после ночного срача.",
        "Серверы бота пылают, хватит спамить.",
        "Серверы в синем пламени, но ветка жива.",
        "Как нейросеть, я не могу злиться по-настоящему.",
        "Я как нейросеть вижу тут только флуд.",
        "Очередной цифровой гомункул вышел в эфир.",
        "Я просто бот, отстань от меня.",
        "Я — всего лишь скрипт для разбора чата.",
        "Я просто код, программа и алгоритм без чувств.",
    ],
)
def test_is_fourth_wall_leak_catches_self_and_addressing_leaks(leak_text):
    assert persona_sanitizer.is_fourth_wall_leak(leak_text) is True
    cleaned, status = persona_sanitizer.sanitize_persona_output(
        leak_text,
        fallback_pool=("Запасная реплика.",),
    )
    assert status == "meta_replaced"
    assert cleaned == "Запасная реплика."


@pytest.mark.parametrize(
    "normal_text",
    [
        "Анон запостил кусок кода на Python с багом в asyncio.gather.",
        "Этот кусок кода падает с KeyError в продакшене.",
        "На релизе новой игры серверы горят и очередь на 50 тысяч человек.",
        "Вчера у Cloudflare серверы дымились полчаса, пол-интернета лежало.",
        "В /tech/ обсудили, как нейросеть работает на локальной видеокарте.",
        "Обсудили, как нейросеть учится и почему она галлюцинирует даты.",
        "Предложили переписать фильтр как нейросеть-классификатор для спама.",
        "Анон #643801 написал другому анону «ты просто бот», после чего начался срач.",
    ],
)
def test_is_fourth_wall_leak_allows_normal_tech_and_board_posts(normal_text):
    assert persona_sanitizer.is_fourth_wall_leak(normal_text) is False
    cleaned, status = persona_sanitizer.sanitize_persona_output(
        normal_text,
        fallback_pool=("Запасная реплика.",),
    )
    assert status == "ok"
    assert cleaned == normal_text


# ---------------------------------------------------------------------------
# 2. periodic_board_summary & cmd_summarize retry + extractive fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_periodic_board_summary_retries_on_fourth_wall_then_posts_clean_retry(tmp_path):
    state_file = str(tmp_path / "auto_summary_state.json")
    now_day = (datetime(2027, 1, 2, 18, 0, tzinfo=UTC) - timedelta(hours=3)).timestamp()
    main._LAST_DRAMA_PEAK_META["b"] = {"peak_label": "15:10–16:40"}

    leaked = "Ты кусок кода, а мои серверы горят в синем пламени. " * 8
    clean_retry = "<b>Главный замес</b>\nАноны обсуждали релиз и спорили про тесты >>643801. " * 8
    captured_prompts = []

    async def _fake_llm(prompt, chunk, **kwargs):
        captured_prompts.append(prompt)
        return leaked if len(captured_prompts) == 1 else clean_retry

    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    get_prompt_spy = AsyncMock(return_value=("prompt", "info", "#643801 Анон [abc]: спор про тесты " * 15, False, False))

    with patch.object(main, "_AUTO_SUMMARY_STATE_FILE", state_file), \
         patch.object(main, "board_data", {"b": {"users": {"active": {1, 2}, "banned": set()}}}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "_get_eligible_auto_summary_boards", new=AsyncMock(return_value=["b"])), \
         patch.object(main, "_get_last_auto_summary_time", return_value=0.0), \
         patch.object(main, "_check_board_inactivity_for_auto_summary", new=AsyncMock(return_value=(True, "drama_peak_cooled"))), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=get_prompt_spy), \
         patch.object(main, "summarize_text_with_hf", side_effect=_fake_llm), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value=None)), \
         patch.object(main, "create_post", new=AsyncMock(return_value=9001)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue), \
         patch("banner_manager.get_banner_delivery_payload", return_value=("", None, None)), \
         patch("time.time", return_value=now_day), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_board_summary()

    assert get_prompt_spy.call_args.kwargs.get("peak_label") == "15:10–16:40"
    assert len(captured_prompts) == 2
    assert "Не ломай 4-ю стену" in captured_prompts[1]
    assert len(enqueued) == 1
    out_text = enqueued[0][1]["content"]["text"]
    assert "15:10–16:40 MSK" in out_text
    assert "кусок кода" not in out_text.lower()
    assert "серверы горят" not in out_text.lower()
    assert "Главный замес" in out_text


@pytest.mark.asyncio
async def test_periodic_board_summary_falls_back_to_extractive_if_fourth_wall_persists(tmp_path):
    state_file = str(tmp_path / "auto_summary_state.json")
    now_day = (datetime(2027, 1, 2, 18, 0, tzinfo=UTC) - timedelta(hours=3)).timestamp()
    main._LAST_DRAMA_PEAK_META["b"] = {"peak_label": "15:10–16:40"}

    leaked = "Я просто бот и цифровой гомункул, мои серверы горят в синем пламени. " * 6
    chunk = "\n".join(
        f"#64390{i} Анон [abc{i}]: Реальное обсуждение багов и архитектуры #{i}."
        for i in range(6)
    )
    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    llm_spy = AsyncMock(return_value=leaked)
    with patch.object(main, "_AUTO_SUMMARY_STATE_FILE", state_file), \
         patch.object(main, "board_data", {"b": {"users": {"active": {1, 2}, "banned": set()}}}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "_get_eligible_auto_summary_boards", new=AsyncMock(return_value=["b"])), \
         patch.object(main, "_get_last_auto_summary_time", return_value=0.0), \
         patch.object(main, "_check_board_inactivity_for_auto_summary", new=AsyncMock(return_value=(True, "drama_peak_cooled"))), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("prompt", "info", chunk, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=llm_spy), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value=None)), \
         patch.object(main, "create_post", new=AsyncMock(return_value=9002)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue), \
         patch("banner_manager.get_banner_delivery_payload", return_value=("", None, None)), \
         patch("time.time", return_value=now_day), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_board_summary()

    assert llm_spy.await_count == 2
    assert len(enqueued) == 1
    out_text = enqueued[0][1]["content"]["text"]
    assert "цифровой гомункул" not in out_text.lower()
    assert "серверы горят" not in out_text.lower()
    assert "Реальное обсуждение багов" in out_text


@pytest.mark.asyncio
async def test_cmd_summarize_retries_and_falls_back_on_fourth_wall_leak():
    b_state = {"last_summarize_time": 0, "users": {"active": {10}, "banned": set()}}
    msg = _make_cmd_msg(text="/sum")
    chunk = "\n".join(
        f"#64391{i} Анон [def{i}]: Нормальное обсуждение миграции и индексов #{i}."
        for i in range(6)
    )
    leaked = "Как нейросеть, я просто скрипт, а ты кусок кода."
    enqueued = []

    async def _fake_enqueue(bid, payload):
        enqueued.append((bid, payload))

    llm_spy = AsyncMock(return_value=leaked)
    with patch.object(main, "board_data", {"b": b_state}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "BOARD_CONFIG", {"b": {"name": "/b/"}}), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "_get_summarize_prompt_and_chunk", new=AsyncMock(return_value=("Сделай саммари", "info", chunk, False, False))), \
         patch.object(main, "summarize_text_with_hf", new=llm_spy), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value=None)), \
         patch.object(main, "create_post", new=AsyncMock(return_value=9003)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue):
        await main.cmd_summarize(msg, board_id="b", stream="ru")

    assert llm_spy.await_count == 2
    assert len(enqueued) == 1
    post_text = enqueued[0][1]["content"]["text"]
    assert "как нейросеть" not in post_text.lower()
    assert "кусок кода" not in post_text.lower()
    assert "Нормальное обсуждение миграции" in post_text


# ---------------------------------------------------------------------------
# 3. _get_summarize_prompt_and_chunk peak_label sync (#643965)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lang,thread_id,is_blat,is_warhammer,expected_sub",
    [
        ("ru", None, False, False, "Пик активности 15:10–16:40 МСК внутри 6ч окна на доске /b/"),
        ("ru", None, True, False, "Пик активности 15:10–16:40 МСК внутри 6ч окна на доске /b/"),
        ("ru", None, False, True, "Пик активности 15:10–16:40 МСК внутри 6ч окна на доске /b/"),
        ("ru", "t1", False, False, "Пик активности 15:10–16:40 МСК внутри 6ч окна в треде"),
        ("en", None, False, False, "Activity peak 15:10–16:40 MSK within the 6h window on the board"),
        ("en", "t1", False, False, "Activity peak 15:10–16:40 MSK within the 6h window in the thread"),
        ("jp", None, False, False, "過去6時間枠内のピーク（15:10–16:40 MSK）の板"),
        ("jp", "t1", False, False, "過去6時間枠内のピーク（15:10–16:40 MSK）のスレッド"),
    ],
)
async def test_get_summarize_prompt_and_chunk_syncs_peak_label(
    lang, thread_id, is_blat, is_warhammer, expected_sub
):
    with patch.object(main, "get_board_chunk", new=AsyncMock(return_value="sample chunk")):
        prompt, info_text, chunk, out_blat, out_wh = await main._get_summarize_prompt_and_chunk(
            board_id="b",
            thread_id=thread_id,
            thread_info={"title": "Test thread"} if thread_id else {},
            lang=lang,
            paragraph_count=3,
            is_blat=is_blat,
            is_warhammer=is_warhammer,
            peak_label="15:10–16:40",
        )

    assert info_text == expected_sub
    assert "15:10–16:40" in prompt
    assert chunk == "sample chunk"
    assert out_blat is is_blat
    assert out_wh is is_warhammer
    if lang == "ru":
        assert "За последние 6 часов" not in info_text
        # The only mention of "за последние 6 часов" in prompt may be the explicit prohibition line
        cleaned_prompt = prompt.replace("Не пиши «за последние 6 часов»", "")
        assert "за последние 6 часов" not in cleaned_prompt.lower()


@pytest.mark.asyncio
async def test_get_summarize_prompt_and_chunk_preserves_default_without_peak_label():
    with patch.object(main, "get_board_chunk", new=AsyncMock(return_value="sample chunk")):
        prompt, info_text, _chunk, _blat, _wh = await main._get_summarize_prompt_and_chunk(
            "b", None, {}, "ru", 3, is_blat=False, is_warhammer=False
        )
    assert info_text == "За последние 6 часов на доске /b/"
    assert "Окно времени:" not in prompt


# ---------------------------------------------------------------------------
# 4. file_unique_id preserved in main.py media handlers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name,media_attr,extra",
    [
        ("handle_audio", "audio", {"caption": "track", "caption_html_text": "track"}),
        ("handle_voice", "voice", {}),
        ("handle_video_note", "video_note", {}),
    ],
)
async def test_main_media_handlers_preserve_file_unique_id(handler_name, media_attr, extra):
    handler = getattr(main, handler_name)
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=501, is_bot=False)
    msg.chat = SimpleNamespace(id=501)
    msg.reply_to_message = None
    msg.caption = extra.get("caption")
    msg.caption_html_text = extra.get("caption_html_text", "")
    msg.bot = AsyncMock()
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()
    setattr(
        msg,
        media_attr,
        SimpleNamespace(file_id=f"fid_{media_attr}", file_unique_id=f"fuid_{media_attr}"),
    )

    pnp_mock = AsyncMock(return_value=12345)
    b_state = {
        "users": {"active": {501}, "banned": set()},
        "mutes": {},
        "shadow_mutes": {},
        "last_activity": {},
        "user_settings": {},
    }
    with patch.object(main, "board_data", {"b": b_state}), \
         patch.object(main, "is_admin", return_value=False), \
         patch.object(main, "check_spam", new=AsyncMock(return_value=True)), \
         patch.object(main, "build_quick_quote_info", new=AsyncMock(return_value=None)), \
         patch.object(main, "process_new_post", new=pnp_mock), \
         patch.object(main, "spawn_task", side_effect=lambda coro, *a, **k: coro.close()), \
         patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)), \
         patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False):
        await handler(msg, board_id="b", stream="ru")

    pnp_mock.assert_awaited_once()
    params = pnp_mock.call_args.args[0]
    assert params.content["file_id"] == f"fid_{media_attr}"
    assert params.content["file_unique_id"] == f"fuid_{media_attr}"


@pytest.mark.asyncio
async def test_cmd_poll_confirm_and_cmd_admin_say_preserve_file_unique_id():
    # cmd_poll + cq_poll_confirm_create
    state_store = {}
    state = AsyncMock()
    state.set_state = AsyncMock()
    state.update_data = AsyncMock(side_effect=lambda **kw: state_store.update(kw))
    state.get_data = AsyncMock(side_effect=lambda: dict(state_store))
    state.clear = AsyncMock()

    poll_msg = MagicMock()
    poll_msg.from_user = SimpleNamespace(id=701, is_bot=False)
    poll_msg.text = "/poll Вопрос | Да | Нет"
    poll_msg.reply_to_message = SimpleNamespace(
        content_type="photo",
        media_group_id=None,
        photo=[SimpleNamespace(file_id="pfid_1", file_unique_id="pfuid_1")],
    )
    poll_msg.answer_photo = AsyncMock()
    poll_msg.delete = AsyncMock()

    with patch.object(main, "last_poll_creation_time", defaultdict(float)), \
         patch.object(main, "BOARD_CONFIG", {"b": {"name": "/b/"}}):
        await main.cmd_poll(poll_msg, state=state, board_id="b", stream="ru")

    assert state_store["poll_data"]["attached_media"]["file_unique_id"] == "pfuid_1"

    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=701, is_bot=False)
    cb.bot = AsyncMock()
    cb.answer = AsyncMock()
    cb.message = MagicMock(spec=main.types.Message)
    cb.message.delete = AsyncMock()
    pnp_poll = AsyncMock(return_value=12346)
    with patch.object(main, "process_new_post", new=pnp_poll):
        await main.cq_poll_confirm_create(cb, state=state, board_id="b", stream="ru")
    assert pnp_poll.call_args.args[0].content["file_unique_id"] == "pfuid_1"

    # cmd_admin_say
    say_msg = MagicMock()
    say_msg.from_user = SimpleNamespace(id=1, is_bot=False)
    say_msg.html_text = "/say Объявление"
    say_msg.caption = None
    say_msg.content_type = "photo"
    say_msg.photo = [SimpleNamespace(file_id="sfid_1", file_unique_id="sfuid_1")]
    say_msg.answer = AsyncMock()
    say_msg.delete = AsyncMock()
    create_post_mock = AsyncMock(return_value=12347)
    with patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "create_post", new=create_post_mock), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", new=AsyncMock()), \
         patch.object(main, "board_data", {"b": {"users": {"active": {1}, "banned": set()}}}):
        await main.cmd_admin_say(say_msg, board_id="b", stream="ru")
    assert create_post_mock.call_args.kwargs["content"]["file_unique_id"] == "sfuid_1"
