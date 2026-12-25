# -*- coding: utf-8 -*-
"""Wave 7 targeted regression tests for main.py fixes."""

import ast
import asyncio
import inspect
import io
from html.parser import HTMLParser
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from shared_state import board_data


_ALLOWED_TG_TAGS = {"b", "i", "u", "s", "code", "pre", "a", "blockquote", "tg-spoiler", "em", "strong"}


class _TelegramHTMLValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.text_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() not in _ALLOWED_TG_TAGS:
            self.errors.append(f"unexpected_tag:{tag}")
        self.stack.append(tag.lower())

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self.stack or self.stack[-1] != t:
            self.errors.append(f"mismatched_close:{t} stack={self.stack}")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if "<" in data or ">" in data:
            self.errors.append(f"unescaped_angle:{data!r}")
        self.text_chunks.append(data)


def _reset_board_modes(board_id: str = "b") -> dict[str, object]:
    b_data = board_data[board_id]
    snapshot = dict(b_data)
    for flag in main.MODE_FLAGS:
        b_data[flag] = False
    return snapshot


def _restore_board_modes(snapshot: dict[str, object], board_id: str = "b") -> None:
    board_data[board_id].clear()
    board_data[board_id].update(snapshot)


@pytest.mark.asyncio
async def test_mode_transformer_escapes_html_before_wrapping_transforms():
    snapshot = _reset_board_modes("b")
    try:
        board_data["b"]["matrix_mode"] = True
        captured: list[str] = []

        def fake_matrix(text: str, header: str | None = None):
            captured.append(text)
            return ("text", f"<i>{text}</i> <code>{text}</code> <s>{text}</s>")

        content = {"type": "text", "text": ">>123 привет 1 < 2 & 3 > 2"}
        with patch.object(main, "matrix_transform", side_effect=fake_matrix), \
             patch.object(main, "_maybe_punch_up_text", new_callable=AsyncMock, side_effect=lambda t, *_: t):
            transformer = main.ModeTransformer(content, "b")
            res = await transformer.apply()

        assert transformer.reply_to_post == 123
        assert len(captured) == 1
        assert "&gt;&gt;123" in captured[0]
        assert ">>123" not in captured[0]

        out = res["text"]
        validator = _TelegramHTMLValidator()
        validator.feed(out)
        assert not validator.errors, validator.errors
        assert not validator.stack, validator.stack
    finally:
        _restore_board_modes(snapshot, "b")


@pytest.mark.asyncio
async def test_mode_transformer_escapes_plain_text_without_double_escaping():
    snapshot = _reset_board_modes("b")
    try:
        board_data["b"]["holiday_mode"] = True
        captured: list[str] = []

        def fake_holiday(text: str, header: str | None = None):
            captured.append(text)
            return ("text", f"<i>«{text}»</i>")

        content = {"type": "text", "text": "&gt;&gt;456 &lt;script&gt;x&lt;/script&gt; &amp; ok"}
        with patch.object(main, "holiday_transform", side_effect=fake_holiday), \
             patch.object(main, "_maybe_punch_up_text", new_callable=AsyncMock, side_effect=lambda t, *_: t):
            res = await main.ModeTransformer(content, "b").apply()

            assert len(captured) == 1
            assert captured[0] == "&gt;&gt;456 &lt;script&gt;x&lt;/script&gt; &amp; ok"
            assert "&amp;gt;" not in res["text"]
            assert "&amp;lt;" not in res["text"]
            assert "&amp;amp;" not in res["text"]

            # Verify direct raw angle brackets in plain_text are escaped cleanly too
            transformer = main.ModeTransformer({"type": "text", "text": "ok"}, "b")
            transformer._determine_text_key()
            transformer.plain_text = ">>789 <b>x</b> & 1 < 2"
            captured.clear()
            await transformer._run_transformation()
            assert captured == ["&gt;&gt;789 &lt;b&gt;x&lt;/b&gt; &amp; 1 &lt; 2"]
    finally:
        _restore_board_modes(snapshot, "b")


@pytest.mark.asyncio
async def test_mode_transformer_residual_zaputin_escapes_plain_text():
    snapshot = _reset_board_modes("b")
    try:
        board_data["b"]["zaputin_mode"] = True
        captured: list[str] = []

        def fake_zaputin(text: str, header: str | None = None):
            captured.append(text)
            return f"<s>{text}</s>"

        transformer = main.ModeTransformer({"type": "text", "text": ">>42 & <tag"}, "b")
        transformer._determine_text_key()
        with patch.object(main, "zaputin_transform", side_effect=fake_zaputin):
            await transformer._apply_residual_modes()

        assert captured == ["&gt;&gt;42 &amp; &lt;tag"]
        assert transformer.modified_content["text"] == "<s>&gt;&gt;42 &amp; &lt;tag</s>"
    finally:
        _restore_board_modes(snapshot, "b")


@pytest.mark.asyncio
async def test_cmd_invite_wires_referral_link_and_share_button():
    msg = MagicMock()
    msg.from_user = MagicMock(id=555666)
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    with patch.object(main, "get_pool", new_callable=AsyncMock, return_value=MagicMock()), \
         patch("common.referral_engine.get_or_create_referral_code", new_callable=AsyncMock, return_value="Sholter7"):
        await main.cmd_invite(msg, "b", "ru")

    msg.answer.assert_awaited_once()
    sent_text = msg.answer.call_args.args[0]
    markup = msg.answer.call_args.kwargs["reply_markup"]
    all_buttons = [btn for row in markup.inline_keyboard for btn in row]

    assert "?start=ref_Sholter7" in sent_text
    assert "22,320" in sent_text
    assert "7,500" in sent_text
    share_buttons = [b for b in all_buttons if b.url and b.url.startswith("https://t.me/share/url?")]
    assert len(share_buttons) == 1
    assert "ref_Sholter7" in share_buttons[0].url


@pytest.mark.asyncio
async def test_cmd_invite_pic_passes_bot_and_wires_referral_link():
    msg = MagicMock()
    msg.from_user = MagicMock(id=777888)
    msg.bot = MagicMock(name="invite_bot")
    msg.answer_photo = AsyncMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    mock_gen = AsyncMock(return_value=io.BytesIO(b"fake-jpg"))
    with patch.object(main, "get_pool", new_callable=AsyncMock, return_value=MagicMock()), \
         patch("common.referral_engine.get_or_create_referral_code", new_callable=AsyncMock, return_value="Kvasov9"), \
         patch("invite_image_generator.generate_invite_image_async", mock_gen):
        await main.cmd_invite_pic(msg, "b", "ru")

    mock_gen.assert_awaited_once()
    assert mock_gen.call_args.kwargs["bot"] is msg.bot

    msg.answer_photo.assert_awaited_once()
    caption = msg.answer_photo.call_args.kwargs["caption"]
    markup = msg.answer_photo.call_args.kwargs["reply_markup"]
    all_buttons = [btn for row in markup.inline_keyboard for btn in row]

    assert "?start=ref_Kvasov9" in caption
    share_buttons = [b for b in all_buttons if b.url and b.url.startswith("https://t.me/share/url?")]
    assert len(share_buttons) == 1
    assert "ref_Kvasov9" in share_buttons[0].url


@pytest.mark.asyncio
async def test_callback_gen_invite_pic_passes_bot_and_wires_referral_link():
    cb = MagicMock()
    cb.data = "gen_invite_pic:b"
    cb.from_user = MagicMock(id=999111)
    cb.bot = MagicMock(name="cb_bot")
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.answer_photo = AsyncMock()

    mock_gen = AsyncMock(return_value=io.BytesIO(b"fake-jpg"))
    with patch.object(main, "get_pool", new_callable=AsyncMock, return_value=MagicMock()), \
         patch("common.referral_engine.get_or_create_referral_code", new_callable=AsyncMock, return_value="Borov3"), \
         patch("invite_image_generator.generate_invite_image_async", mock_gen):
        await main.callback_gen_invite_pic(cb, "b", "ru")

    mock_gen.assert_awaited_once()
    assert mock_gen.call_args.kwargs["bot"] is cb.bot

    cb.message.answer_photo.assert_awaited_once()
    caption = cb.message.answer_photo.call_args.kwargs["caption"]
    markup = cb.message.answer_photo.call_args.kwargs["reply_markup"]
    all_buttons = [btn for row in markup.inline_keyboard for btn in row]

    assert "?start=ref_Borov3" in caption
    share_buttons = [b for b in all_buttons if b.url and b.url.startswith("https://t.me/share/url?")]
    assert len(share_buttons) == 1
    assert "ref_Borov3" in share_buttons[0].url


@pytest.mark.asyncio
async def test_auto_memory_cleaner_calls_prune_shared_state():
    async def controlled_sleep(delay):
        if delay >= 300:
            raise asyncio.CancelledError()

    prune_mock = MagicMock(return_value={"_stats_cache": 2})
    with patch.object(main.shared_state, "prune_shared_state", prune_mock), \
         patch("main.get_pool", AsyncMock(return_value=None)), \
         patch("asyncio.sleep", side_effect=controlled_sleep):
        try:
            await main.auto_memory_cleaner()
        except asyncio.CancelledError:
            pass

    prune_mock.assert_called_once()


@pytest.mark.asyncio
async def test_disabled_loli_command_explains_reason_and_alternatives():
    msg = MagicMock()
    msg.from_user = MagicMock(id=123456)
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()

    await main.handle_disabled_loli_command(msg, "b", "ru")
    msg.answer.assert_awaited_once()
    text = msg.answer.call_args.args[0]
    assert "политика безопасности платформы" in text
    assert "/anime" in text and "/waifu" in text and "/neko" in text


def test_duel_broadcast_uses_spawn_task_and_neo_allowlist_intact():
    import textwrap

    source = textwrap.dedent(inspect.getsource(main._handle_duel_create))
    tree = ast.parse(source)

    found_duel_spawn_task = False
    found_bare_duel_create_task = False
    for sub in ast.walk(tree):
        if isinstance(sub, ast.Call):
            if (
                isinstance(sub.func, ast.Name)
                and sub.func.id == "spawn_task"
                and sub.args
                and isinstance(sub.args[0], ast.Call)
                and isinstance(sub.args[0].func, ast.Name)
                and sub.args[0].func.id == "_do_duel_broadcast"
            ):
                found_duel_spawn_task = True
            if (
                isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "create_task"
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "asyncio"
            ):
                found_bare_duel_create_task = True

    assert found_duel_spawn_task is True
    assert found_bare_duel_create_task is False
    assert isinstance(main.NEO_ALLOWED_USERS, (set, frozenset)) and len(main.NEO_ALLOWED_USERS) >= 1
