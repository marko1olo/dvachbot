# -*- coding: utf-8 -*-
"""Wave 5 targeted regression tests for main.py and post_helpers.py."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

import main
import post_helpers
from shared_state import board_data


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
@pytest.mark.parametrize(
    "flag_name",
    ["is_system_message", "is_game", "is_newspaper"],
)
async def test_mode_transformer_skips_protected_content_flags(flag_name: str):
    snapshot = _reset_board_modes("b")
    try:
        board_data["b"]["suka_blyat_mode"] = True
        original = "Привет\nмир 123 https://example.com >>42 @user /help"
        content = {"type": "text", "text": original, flag_name: True}
        with patch.object(main.random, "random", return_value=0.0):
            res = await main.ModeTransformer(content, "b").apply()
        assert res["text"] == original
    finally:
        _restore_board_modes(snapshot, "b")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwarg_name",
    ["is_system_message", "is_game", "is_newspaper"],
)
async def test_mode_transformer_apply_skips_protected_kwargs(kwarg_name: str):
    snapshot = _reset_board_modes("b")
    try:
        board_data["b"]["suka_blyat_mode"] = True
        original = "Тестовый текст для проверки"
        content = {"type": "text", "text": original}
        with patch.object(main.random, "random", return_value=0.0):
            res = await main.ModeTransformer(content, "b").apply(**{kwarg_name: True})
        assert res["text"] == original
    finally:
        _restore_board_modes(snapshot, "b")


@pytest.mark.asyncio
async def test_mode_transformer_suka_blyat_preserves_newlines_tokens_and_html():
    snapshot = _reset_board_modes("b")
    try:
        board_data["b"]["suka_blyat_mode"] = True
        text = (
            "обычное слово\n"
            "вторая строка 42 3.14 100% https://example.com/a?x=1&y=2\n"
            ">>12345 @durov /help\n"
            '<a href="https://tgach.top">ссылка внутри</a>\n'
            "<code>код внутри</code>\n"
            "<blockquote>&gt;&gt;999 цитата</blockquote>"
        )
        content = {"type": "text", "text": text}
        with patch.object(main.random, "random", return_value=0.0), \
             patch.object(main.random, "choice", return_value="БЛЯДЬ"), \
             patch.object(main, "_maybe_punch_up_text", new_callable=AsyncMock, side_effect=lambda t, *_: t):
            res = await main.ModeTransformer(content, "b").apply()

        out = res["text"]
        assert out.count("\n") == text.count("\n")
        assert "42" in out
        assert "3.14" in out
        assert "100%" in out
        assert "https://example.com/a?x=1&y=2" in out
        assert ">>12345" in out
        assert "@durov" in out
        assert "/help" in out
        assert '<a href="https://tgach.top">ссылка внутри</a>' in out
        assert "<code>код внутри</code>" in out
        assert "<blockquote>&gt;&gt;999" in out
        assert "</blockquote>" in out
        assert "БЛЯДЬ" in out
    finally:
        _restore_board_modes(snapshot, "b")


def test_anime_command_map_supports_restored_loli_keys():
    lowered = {k.lower() for k in main.ANIME_COMMAND_MAP.keys()}
    for restored in ("loli", "lolicon", "lolis", "лоли", "лоликон"):
        assert restored in lowered


@pytest.mark.asyncio
async def test_loli_reward_and_risk_runs_safely(isolated_test_db):
    msg = MagicMock()
    msg.from_user = MagicMock(id=123456)
    msg.bot = AsyncMock()
    msg.bot.send_message = AsyncMock()
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()

    main.USER_LOLI_REWARD_COOLDOWN.pop(123456, None)
    with patch.object(main.random, "random", return_value=0.99):
        await main._process_loli_reward_and_risk(msg, "b", 123456, 5)
    msg.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_quick_menu_anime_accepts_loli_action():
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=123456)
    cb.bot = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=123456)
    search_msg = AsyncMock()
    cb.message.answer = AsyncMock(return_value=search_msg)
    cb.answer = AsyncMock()

    main.board_data.setdefault("b", {
        "users": {"active": set(), "banned": set()},
        "mutes": {},
        "shadow_mutes": {},
        "user_settings": {},
    })
    main.user_hourly_image_count[123456] = 0
    main.user_hourly_image_reset[123456] = 0.0

    fake_downloads = [(b"\xff\xd8\xff\xe0img1", "photo", "jpg")]
    with patch("main._collect_stacked_anime_downloads", new=AsyncMock(return_value=fake_downloads)), \
         patch("main.process_new_post", new=AsyncMock(return_value=999)) as mock_post:
        await main._handle_quick_menu_anime(cb, "b", "loli", "ru")

    mock_post.assert_awaited_once()
    search_msg.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_stacked_anime_bonus_drop_preserves_is_loli():
    msg = MagicMock()
    msg.from_user = MagicMock(id=123456)
    msg.chat = MagicMock(id=-1001)
    msg.delete = AsyncMock()
    msg.bot = MagicMock()
    working_msg = MagicMock(message_id=10)
    working_msg.delete = AsyncMock()
    msg.bot.send_message = AsyncMock(return_value=working_msg)

    mock_fetch = AsyncMock(return_value=["https://example.com/1.jpg"])
    with patch.object(main, "check_anime_cmd_cooldown", new_callable=AsyncMock, return_value=True), \
         patch.object(main, "_collect_stacked_anime_downloads", new_callable=AsyncMock, return_value=[(b"img", "jpg")]), \
         patch.object(main, "_prepare_anime_content", return_value={"type": "photo", "image_bytes": b"img"}), \
         patch.object(main, "_publish_anime_post", new_callable=AsyncMock), \
         patch.object(main, "get_event_anime_images", new_callable=AsyncMock, return_value=[]) as mock_events, \
         patch.object(main, "_process_loli_reward_and_risk", new_callable=AsyncMock) as mock_reward, \
         patch.object(main.random, "random", return_value=0.01):
        await main._process_stacked_anime_command(msg, "b", [mock_fetch], "", "ru", is_loli=True)

    mock_reward.assert_called_once()
    mock_events.assert_awaited_once()
    assert mock_events.call_args.kwargs["is_loli"] is True


@pytest.mark.asyncio
async def test_initialize_bots_client_timeout_aligned():
    captured_sessions = []

    class FakeSession(main.TrustEnvAiohttpSession):
        def __init__(self, *args, **kwargs):
            captured_sessions.append(kwargs)
            super().__init__(*args, **kwargs)

    with patch.object(main, "TrustEnvAiohttpSession", FakeSession), \
         patch.object(main, "BOARD_CONFIG", {}):
        bots, _session = await main.initialize_bots()

    assert bots == {}
    assert len(captured_sessions) == 1
    timeout = captured_sessions[0]["smart_timeout"]
    assert isinstance(timeout, aiohttp.ClientTimeout)
    assert timeout.total == 45
    assert timeout.connect <= 10
    assert timeout.sock_connect <= 10
    assert timeout.sock_read == 30


def test_initialize_bots_timeout_and_trust_env_guard_in_ast():
    source = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    # Verify use_trust_env = False inside TrustEnvAiohttpSession.create_session when self._proxy is not None
    found_trust_env_false = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "TrustEnvAiohttpSession":
            for item in node.body:
                if isinstance(item, ast.AsyncFunctionDef) and item.name == "create_session":
                    for sub in ast.walk(item):
                        if (
                            isinstance(sub, ast.Assign)
                            and any(isinstance(t, ast.Name) and t.id == "use_trust_env" for t in sub.targets)
                            and isinstance(sub.value, ast.Constant)
                            and sub.value.value is False
                        ):
                            found_trust_env_false = True
    assert found_trust_env_false is True


def test_post_helpers_has_no_loli_prefix():
    source = Path(post_helpers.__file__).read_text(encoding="utf-8")
    assert "Лоли - " not in source
