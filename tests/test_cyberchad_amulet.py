# -*- coding: utf-8 -*-
"""
Tests for Cyberchad Amulet ('Оберег от Киберчеда'):
1. Shop price and activation in main.py.
2. Prompt switching to CYBERCHAD_AMULET_ADORATION_PROMPT when amulet is active.
3. Caption switching to '🧿 Благоговение Киберчеда перед Владыкой'.
4. Rate limit rejection using respectful adoring phrases for amulet owners.
"""

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

import shared_state
from common.tts_engine import CYBERCHAD_PRESETS
from common.cyberchad_guard import record_cyberchad_trigger_approved, reset_user_board_guard
from ai_manager import (
    AMULET_MODES,
    AMULET_MODE_LABELS,
    CYBERCHAD_AMULET_ADORATION_PROMPT,
    CYBERCHAD_AMULET_DEFENSE_PROMPT,
    CYBERCHAD_AMULET_DEFENSE_FALLBACK_ROASTS,
    register_post_and_maybe_trigger_cyberchad_intervention,
    schedule_persona_reply,
    transcribe_and_roast_voice_note,
    _BOARD_FIGHT_TRACKER,
    _LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION,
)
from handlers.message_router import (
    trigger_cyberchad_with_rate_limit,
    CYBERCHAD_AMULET_RATE_LIMIT_REJECTIONS as ROUTER_AMULET_REJECTIONS,
    _CYBERCHAD_USER_LAST_DIRECT,
    _CYBERCHAD_USER_LAST_REJECT,
)
from main import BASE_SHOP_PRICES


def test_cyberchad_amulet_shop_config():
    """Verify amulet price is configured in shop catalog."""
    assert "cyberchad_amulet" in BASE_SHOP_PRICES
    assert BASE_SHOP_PRICES["cyberchad_amulet"] == 2500


@pytest.mark.asyncio
@patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
@patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
@patch("ai_manager.build_cyberchad_context", new_callable=AsyncMock)
async def test_cyberchad_amulet_adoration_prompt_and_caption(
    mock_build_ctx, mock_process_post, mock_summarize, mock_synth_meta
):
    mock_bot = AsyncMock()
    mock_summarize.return_value = '{"reply": true, "text": "О солнцеликий Владыка, падаю ниц пред тобой!"}'
    mock_synth_meta.return_value = (b"MOCK_AMULET_VOICE", CYBERCHAD_PRESETS["classic"])
    mock_build_ctx.return_value = "=== КОНТЕКСТ ===\nВладыка заговорил"

    now = 1000000.0
    user_id = 777

    # Target post authored by Cyberchad
    shared_state.messages_storage[600] = {
        "post_num": 600,
        "author_id": 0,
        "content": {"type": "voice", "caption": "🔥 Разъёб от Киберчеда", "is_ai_roast": True}
    }

    # Mock user having active amulet
    mock_items = {
        "cyberchad_amulet": True,
        "cyberchad_amulet_expires": now + 86400 * 7
    }

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", new_callable=AsyncMock, return_value=mock_items), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):

        await register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, "b", user_id, "Киберчед, служи мне!",
            post_num=605, reply_to_post=600
        )

    assert mock_process_post.call_count == 1
    call_params = mock_process_post.call_args[0][0]

    # Verify adoration prompt and dynamic mood block were passed to LLM
    mock_summarize.assert_called_once()
    system_prompt_arg = mock_summarize.call_args[0][0]
    user_prompt_arg = mock_summarize.call_args[0][1]
    assert system_prompt_arg == CYBERCHAD_AMULET_ADORATION_PROMPT
    assert "ОТТЕНОК РЕАКЦИИ" in user_prompt_arg

    # Empty theatrical caption per pick_voice_caption SSOT; cyberchad flag preserved
    assert call_params.content["caption"] == ""
    assert call_params.content["is_cyberchad"] is True


@pytest.mark.asyncio
@patch("handlers.message_router.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("handlers.message_router.process_new_post", new_callable=AsyncMock)
async def test_cyberchad_amulet_rate_limit_rejection(
    mock_process_post, mock_synth_meta
):
    mock_bot = AsyncMock()
    mock_synth_meta.return_value = (b"MOCK_REJECT_VOICE", CYBERCHAD_PRESETS["classic"])

    user_id = 888
    board_id = "b"
    now = 1000000.0

    reset_user_board_guard(board_id, user_id)
    _CYBERCHAD_USER_LAST_DIRECT[(board_id, user_id)] = now - 2.0
    _CYBERCHAD_USER_LAST_REJECT.clear()
    record_cyberchad_trigger_approved(board_id, user_id, "предыдущий вызов", now=now - 2.0)

    # User has active amulet
    mock_items = {
        "cyberchad_amulet": True,
        "cyberchad_amulet_expires": now + 86400 * 7
    }

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", new_callable=AsyncMock, return_value=mock_items), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):

        res = await trigger_cyberchad_with_rate_limit(
            bot=mock_bot,
            board_id=board_id,
            user_id=user_id,
            text="киберчед снова тут",
            post_num=701,
            reply_to_post=None
        )

    # Should be rate limited (returns False)
    assert res is False
    assert mock_process_post.call_count == 1
    call_params = mock_process_post.call_args[0][0]

    # Must use empty caption (pick_voice_caption SSOT) and respectful amulet rejection phrase
    assert call_params.content["caption"] == ""
    assert call_params.content["roast_text"] in ROUTER_AMULET_REJECTIONS


@pytest.mark.asyncio
@patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
@patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
@patch("ai_manager.build_cyberchad_context", new_callable=AsyncMock)
async def test_cyberchad_amulet_defense_when_opponent_attacks_owner(
    mock_build_ctx, mock_process_post, mock_summarize, mock_synth_meta
):
    """When an opponent attacks the amulet owner, Cyberchad defends the owner and roasts the opponent."""
    mock_bot = AsyncMock()
    mock_summarize.return_value = '{"reply": true, "text": "Мой Владыка прав, а ты, омежка, сиди молча у параши!"}'
    mock_synth_meta.return_value = (b"MOCK_DEFENSE_VOICE", CYBERCHAD_PRESETS["classic"])
    mock_build_ctx.return_value = "=== КОНТЕКСТ ===\nОппонент наехал на Владыку"

    now = 1000000.0
    owner_id = 111
    opponent_id = 222

    # Post 800 by Owner
    shared_state.messages_storage[800] = {
        "post_num": 800,
        "author_id": owner_id,
        "content": {"type": "text", "text": "Я утверждаю истину."}
    }

    async def mock_get_items(db, uid, bid):
        if uid == owner_id:
            return {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 86400 * 7}
        return {}

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", side_effect=mock_get_items), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):

        # Opponent calls Cyberchad against Owner in post 805
        await register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, "b", opponent_id, "Киберчед, глянь на этого дебила >>800",
            post_num=805, reply_to_post=800
        )

    assert mock_process_post.call_count == 1
    call_params = mock_process_post.call_args[0][0]

    # Verify defense prompt and mood block were passed to LLM
    mock_summarize.assert_called_once()
    system_prompt_arg = mock_summarize.call_args[0][0]
    user_prompt_arg = mock_summarize.call_args[0][1]
    assert system_prompt_arg == CYBERCHAD_AMULET_DEFENSE_PROMPT
    assert "ОТТЕНОК ЗАЩИТЫ" in user_prompt_arg

    # Empty caption (SSOT) and reply must target opponent
    assert call_params.content["caption"] == ""
    assert call_params.content["reply_to"] == 805
    assert call_params.reply_to_post == 805


@pytest.mark.asyncio
@patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
@patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
@patch("ai_manager.build_cyberchad_context", new_callable=AsyncMock)
async def test_cyberchad_amulet_defense_when_owner_points_at_opponent(
    mock_build_ctx, mock_process_post, mock_summarize, mock_synth_meta
):
    """When the amulet owner points Cyberchad at an opponent, Cyberchad crushes the opponent."""
    mock_bot = AsyncMock()
    mock_summarize.return_value = '{"reply": true, "text": "Мой Владыка прав во всем, а ты закрой пасть!"}'
    mock_synth_meta.return_value = (b"MOCK_DEFENSE_VOICE_2", CYBERCHAD_PRESETS["classic"])
    mock_build_ctx.return_value = "=== КОНТЕКСТ ===\nВладыка указал на смертного"

    now = 1000000.0
    owner_id = 111
    opponent_id = 222

    # Post 800 by Opponent
    shared_state.messages_storage[800] = {
        "post_num": 800,
        "author_id": opponent_id,
        "content": {"type": "text", "text": "Я тут главный."}
    }

    async def mock_get_items(db, uid, bid):
        if uid == owner_id:
            return {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 86400 * 7}
        return {}

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", side_effect=mock_get_items), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):

        # Owner calls Cyberchad against Opponent in post 805
        await register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, "b", owner_id, "Киберчед, поясни этому омежке >>800",
            post_num=805, reply_to_post=800
        )

    assert mock_process_post.call_count == 1
    call_params = mock_process_post.call_args[0][0]

    # Verify defense prompt was passed to LLM
    mock_summarize.assert_called_once()
    system_prompt_arg = mock_summarize.call_args[0][0]
    assert system_prompt_arg == CYBERCHAD_AMULET_DEFENSE_PROMPT

    # Empty caption (SSOT), and reply_to points to opponent post 800
    assert call_params.content["caption"] == ""
    assert call_params.content["reply_to"] == 800


@pytest.mark.asyncio
@patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
@patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
@patch("ai_manager.build_cyberchad_context", new_callable=AsyncMock)
async def test_cyberchad_amulet_defense_in_spontaneous_fight(
    mock_build_ctx, mock_process_post, mock_summarize, mock_synth_meta
):
    """In a spontaneous fight with an amulet owner, Cyberchad defends the owner and roasts the opponent."""
    mock_bot = AsyncMock()
    mock_summarize.return_value = '{"reply": true, "text": "Мой Владыка прав, а вы, омежки, сидите молча!"}'
    mock_synth_meta.return_value = (b"MOCK_FIGHT_VOICE", CYBERCHAD_PRESETS["classic"])
    mock_build_ctx.return_value = "=== КОНТЕКСТ СРАЧА ==="

    now = 1000000.0
    owner_id = 111
    opponent_id = 333

    _BOARD_FIGHT_TRACKER["b"] = [
        (now - 10.0, owner_id, "Моя позиция непоколебима >>800", 801),
        (now - 8.0, opponent_id, "Завали ебало клоун >>801", 802),
        (now - 5.0, owner_id, "Ты опущенный дурак >>802", 803),
        (now - 2.0, opponent_id, "Ты хуй и чмо >>803", 804),
    ]
    _LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION["b"] = 0.0

    async def mock_get_items(db, uid, bid):
        if uid == owner_id:
            return {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 86400 * 7}
        return {}

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", side_effect=mock_get_items), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):

        await register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, "b", opponent_id, "Сдохни от рака >>803",
            post_num=805, reply_to_post=None
        )

    assert mock_process_post.call_count == 1
    call_params = mock_process_post.call_args[0][0]

    # Verify defense prompt, empty caption (SSOT), and opponent targeting
    mock_summarize.assert_called_once()
    assert mock_summarize.call_args[0][0] == CYBERCHAD_AMULET_DEFENSE_PROMPT
    assert call_params.content["caption"] == ""
    # Target post must be an opponent post (805), not the owner post
    assert call_params.content["reply_to"] == 805


@pytest.mark.asyncio
@patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
@patch("ai_manager.NewPostProcessor")
@patch("ai_manager.build_cyberchad_context", new_callable=AsyncMock)
async def test_schedule_persona_reply_defense_and_adoration(
    mock_build_ctx, mock_npp_cls, mock_summarize, mock_synth_meta
):
    """Persona reply adores owner if target is owner, or defends owner if target replies to owner."""
    mock_bot = AsyncMock()
    mock_synth_meta.return_value = (b"MOCK_PERSONA_VOICE", CYBERCHAD_PRESETS["classic"])
    mock_build_ctx.return_value = "=== КОНТЕКСТ ПЕРСОНЫ ==="
    mock_processor = AsyncMock()
    mock_npp_cls.return_value = mock_processor

    now = 1000000.0
    owner_id = 111
    opponent_id = 222

    # Post 900 by Owner
    shared_state.messages_storage[900] = {
        "post_num": 900,
        "author_id": owner_id,
        "content": {"type": "text", "text": "Я Владыка Двача."}
    }
    # Post 905 by Opponent replying to Owner
    shared_state.messages_storage[905] = {
        "post_num": 905,
        "author_id": opponent_id,
        "reply_to": 900,
        "content": {"type": "text", "text": "Ты обычный клоун >>900", "reply_to": 900}
    }

    async def mock_get_items(db, uid, bid):
        if uid == owner_id:
            return {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 86400 * 7}
        return {}

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", side_effect=mock_get_items), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):

        # 1. Target is Owner -> Adoration mode!
        mock_summarize.return_value = '{"reply": true, "text": "Славься, о великий Владыка!"}'
        await schedule_persona_reply(
            mock_bot, "b", target_post_num=900, context_text="Я Владыка Двача.",
            stream="ru", is_admin_trigger=True
        )

        assert mock_summarize.call_count == 1
        call_prompt = mock_summarize.call_args[0][0] if mock_summarize.call_args[0] else mock_summarize.call_args.kwargs["prompt"]
        assert call_prompt == CYBERCHAD_AMULET_ADORATION_PROMPT
        ctx_arg = mock_npp_cls.call_args[0][0]
        assert ctx_arg.content["caption"] == ""

        mock_summarize.reset_mock()
        mock_npp_cls.reset_mock()

        # 2. Target is Opponent attacking Owner -> Defense mode!
        mock_summarize.return_value = '{"reply": true, "text": "Мой Владыка прав, а ты заткнись, омежка!"}'
        await schedule_persona_reply(
            mock_bot, "b", target_post_num=905, context_text="Ты обычный клоун >>900",
            stream="ru", is_admin_trigger=True
        )

        assert mock_summarize.call_count == 1
        call_prompt2 = mock_summarize.call_args[0][0] if mock_summarize.call_args[0] else mock_summarize.call_args.kwargs["prompt"]
        assert call_prompt2 == CYBERCHAD_AMULET_DEFENSE_PROMPT
        ctx_arg2 = mock_npp_cls.call_args[0][0]
        assert ctx_arg2.content["caption"] == ""
        assert ctx_arg2.reply_to_post == 905


@pytest.mark.asyncio
@patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
@patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
@patch("ai_manager.build_cyberchad_context", new_callable=AsyncMock)
async def test_cyberchad_amulet_defense_fallback_when_model_refuses(
    mock_build_ctx, mock_process_post, mock_summarize, mock_synth_meta
):
    """When LLM returns reply=False in defense mode, fallback defense phrase is used."""
    mock_bot = AsyncMock()
    # LLM refuses
    mock_summarize.return_value = '{"reply": false, "reason_if_skipped": "too offensive"}'
    mock_synth_meta.return_value = (b"MOCK_FALLBACK_VOICE", CYBERCHAD_PRESETS["classic"])
    mock_build_ctx.return_value = "=== КОНТЕКСТ ==="

    now = 1000000.0
    owner_id = 111
    opponent_id = 222

    shared_state.messages_storage[800] = {
        "post_num": 800,
        "author_id": owner_id,
        "content": {"type": "text", "text": "Я Владыка."}
    }

    async def mock_get_items(db, uid, bid):
        if uid == owner_id:
            return {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 86400 * 7}
        return {}

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", side_effect=mock_get_items), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):

        await register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, "b", opponent_id, "Киберчед, глянь на него >>800",
            post_num=805, reply_to_post=800
        )

    assert mock_process_post.call_count == 1
    call_params = mock_process_post.call_args[0][0]

    # Must use empty caption (SSOT) and one of the defense fallback phrases
    assert call_params.content["caption"] == ""
    assert call_params.content["roast_text"] in CYBERCHAD_AMULET_DEFENSE_FALLBACK_ROASTS


@pytest.mark.asyncio
async def test_cyberchad_amulet_expiration_and_toggle():
    """Verify amulet expires after expiration timestamp and respects cyberchad_amulet_enabled flag."""
    from ai_manager import check_user_has_cyberchad_amulet
    now = 2000000.0

    # 1. Active amulet
    mock_active = {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 3600, "cyberchad_amulet_enabled": True}
    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", AsyncMock(return_value=mock_active)), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):
        assert await check_user_has_cyberchad_amulet(12345, "b") is True

    # 2. Disabled/pocketed amulet (cyberchad_amulet_enabled = False)
    mock_disabled = {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 3600, "cyberchad_amulet_enabled": False}
    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", AsyncMock(return_value=mock_disabled)), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):
        assert await check_user_has_cyberchad_amulet(12345, "b") is False

    # 3. Expired amulet (now > expires) MUST return False even if cyberchad_amulet: True is present
    mock_expired = {"cyberchad_amulet": True, "cyberchad_amulet_expires": now - 100, "cyberchad_amulet_enabled": True}
    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", AsyncMock(return_value=mock_expired)), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):
        assert await check_user_has_cyberchad_amulet(12345, "b") is False


@pytest.mark.asyncio
async def test_cmd_amulet_and_callbacks():
    """Verify /amulet command and inline callbacks for toggling and discarding."""
    import main
    now = 2000000.0
    user_id = 99999

    db_items = {
        "cyberchad_amulet": True,
        "cyberchad_amulet_expires": now + 86400 * 3,
        "cyberchad_amulet_enabled": True
    }

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock()

    # 1. /amulet off
    msg_off = MagicMock()
    msg_off.from_user.id = user_id
    msg_off.text = "/amulet off"
    msg_off.reply = AsyncMock()
    with patch("time.time", return_value=now), \
         patch("main.get_pool", AsyncMock(return_value=mock_db)), \
         patch("main._get_user_active_items", AsyncMock(return_value=db_items)):
        await main.cmd_amulet(msg_off, board_id="b")
        assert db_items["cyberchad_amulet_enabled"] is False
        assert "снят и убран в карман" in msg_off.reply.call_args[0][0]

    # 2. /amulet on
    msg_on = MagicMock()
    msg_on.from_user.id = user_id
    msg_on.text = "/amulet on"
    msg_on.reply = AsyncMock()
    with patch("time.time", return_value=now), \
         patch("main.get_pool", AsyncMock(return_value=mock_db)), \
         patch("main._get_user_active_items", AsyncMock(return_value=db_items)):
        await main.cmd_amulet(msg_on, board_id="b")
        assert db_items["cyberchad_amulet_enabled"] is True
        assert "надет" in msg_on.reply.call_args[0][0]

    # 3. cb_amulet_toggle
    cb = MagicMock()
    cb.from_user.id = user_id
    cb.message = MagicMock()
    cb.message.chat.id = -100123
    cb.message.message_id = 456
    cb.answer = AsyncMock()
    cb.message.edit_caption = AsyncMock()
    with patch("time.time", return_value=now), \
         patch("main.get_pool", AsyncMock(return_value=mock_db)), \
         patch("main._check_menu_owner", return_value=True), \
         patch("main._get_user_active_items", AsyncMock(return_value=db_items)):
        await main.cb_amulet_toggle(cb, board_id="b")
        assert db_items["cyberchad_amulet_enabled"] is False
        assert "снят в карман" in cb.answer.call_args[0][0]

    # 4. cb_amulet_discard
    db_items["cyberchad_amulet_mode"] = "kneel"
    with patch("time.time", return_value=now), \
         patch("main.get_pool", AsyncMock(return_value=mock_db)), \
         patch("main._check_menu_owner", return_value=True), \
         patch("main._get_user_active_items", AsyncMock(return_value=db_items)):
        await main.cb_amulet_discard(cb, board_id="b")
        assert "cyberchad_amulet" not in db_items
        assert "cyberchad_amulet_expires" not in db_items
        assert "cyberchad_amulet_mode" not in db_items
        assert "выброшен" in cb.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_amulet_rich_card_cli_modes_and_cb_amulet_mode():
    """Verify rich /amulet card, Russian/English CLI mode aliases, and cb_amulet_mode ownership/validation."""
    import main
    now = 2000000.0
    user_id = 424242
    db_items = {
        "cyberchad_amulet": True,
        "cyberchad_amulet_expires": now + 86400 * 5,
        "cyberchad_amulet_enabled": True,
        "cyberchad_amulet_mode": "mix",
    }
    mock_db = AsyncMock()
    mock_db.execute = AsyncMock()

    # 1. Rich card SSOT contains all 4 real mechanics and all 5 mode buttons
    card_text, card_kb = main._render_amulet_card(db_items, now)
    assert "/chad_hit" in card_text
    assert "Anchor" in card_text
    assert "Разворот стрелок" in card_text
    assert "5 стилей" in card_text
    assert "5.0 дн." in card_text
    assert "RUB" not in card_text
    btn_callbacks = [btn.callback_data for row in card_kb.inline_keyboard for btn in row]
    assert "amulet_toggle" in btn_callbacks
    assert "amulet_discard" in btn_callbacks
    for m in AMULET_MODES:
        assert f"amulet_mode:{m}" in btn_callbacks
    mix_btn = next(b for row in card_kb.inline_keyboard for b in row if b.callback_data == "amulet_mode:mix")
    assert mix_btn.text.startswith("✅ ")

    # 2. CLI aliases update cyberchad_amulet_mode
    for arg, expected in [
        ("kneel", "kneel"),
        ("ниц", "kneel"),
        ("база", "based"),
        ("серьёзно", "serious"),
        ("серьезно", "serious"),
        ("неохота", "grudge"),
        ("микс", "mix"),
    ]:
        msg = MagicMock()
        msg.from_user.id = user_id
        msg.text = f"/amulet {arg}"
        msg.reply = AsyncMock()
        with patch("time.time", return_value=now), \
             patch("main.get_pool", AsyncMock(return_value=mock_db)), \
             patch("main._get_user_active_items", AsyncMock(return_value=db_items)):
            await main.cmd_amulet(msg, board_id="b")
        assert db_items["cyberchad_amulet_mode"] == expected
        assert AMULET_MODE_LABELS[expected] in msg.reply.call_args[0][0]

    # 3. cb_amulet_mode rejects non-owner
    cb_foreign = MagicMock()
    cb_foreign.data = "amulet_mode:kneel"
    cb_foreign.from_user.id = 111
    cb_foreign.answer = AsyncMock()
    with patch("main._check_menu_owner", return_value=False):
        await main.cb_amulet_mode(cb_foreign, board_id="b")
    assert cb_foreign.answer.called
    assert "чужое" in cb_foreign.answer.call_args[0][0].lower()

    # 4. cb_amulet_mode rejects invalid mode
    cb_bad = MagicMock()
    cb_bad.data = "amulet_mode:bogus"
    cb_bad.from_user.id = user_id
    cb_bad.answer = AsyncMock()
    with patch("main._check_menu_owner", return_value=True):
        await main.cb_amulet_mode(cb_bad, board_id="b")
    assert "Неизвестный" in cb_bad.answer.call_args[0][0]

    # 5. cb_amulet_mode updates mode and re-renders active checkmark
    cb_ok = MagicMock()
    cb_ok.data = "amulet_mode:serious"
    cb_ok.from_user.id = user_id
    cb_ok.answer = AsyncMock()
    cb_ok.message = MagicMock()
    cb_ok.message.photo = [MagicMock()]
    cb_ok.message.caption = "old"
    cb_ok.message.edit_caption = AsyncMock()
    with patch("time.time", return_value=now), \
         patch("main.get_pool", AsyncMock(return_value=mock_db)), \
         patch("main._check_menu_owner", return_value=True), \
         patch("main._get_user_active_items", AsyncMock(return_value=db_items)):
        await main.cb_amulet_mode(cb_ok, board_id="b")
    assert db_items["cyberchad_amulet_mode"] == "serious"
    new_kb = cb_ok.message.edit_caption.call_args.kwargs["reply_markup"]
    ser_btn = next(b for row in new_kb.inline_keyboard for b in row if b.callback_data == "amulet_mode:serious")
    assert ser_btn.text.startswith("✅ ")


@pytest.mark.asyncio
@patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock)
@patch("ai_manager.summarize_text_with_hf", new_callable=AsyncMock)
@patch("common.bot_helpers.process_new_post", new_callable=AsyncMock)
@patch("ai_manager.build_cyberchad_context", new_callable=AsyncMock)
async def test_amulet_is_isolated_privacy_no_crosslink(
    mock_build_ctx, mock_process_post, mock_summarize, mock_synth_meta
):
    """Defense for an isolated amulet holder must not leak tags, author IDs, or cross-link posts."""
    mock_bot = AsyncMock()
    mock_summarize.return_value = '{"reply": true, "text": "По делу сказано, а ты владелец оберега, сиди ровно."}'
    mock_synth_meta.return_value = (b"MOCK_ISO_VOICE", CYBERCHAD_PRESETS["classic"])
    mock_build_ctx.return_value = "=== КОНТЕКСТ ==="

    now = 1000000.0
    iso_owner_id = 555001
    attacker_id = 555002
    shared_state.messages_storage[910] = {
        "post_num": 910,
        "author_id": iso_owner_id,
        "content": {"type": "text", "text": "Тезис без деанона."},
    }

    async def mock_get_items(db, uid, bid):
        if uid == iso_owner_id:
            return {"cyberchad_amulet": True, "cyberchad_amulet_expires": now + 86400, "cyberchad_amulet_mode": "serious"}
        return {}

    with patch("time.time", return_value=now), \
         patch("common.bot_helpers._get_user_active_items", side_effect=mock_get_items), \
         patch("ai_manager._load_isolated_user_ids", AsyncMock(return_value={iso_owner_id})), \
         patch("common.db_pool.get_pool", new_callable=AsyncMock):
        await register_post_and_maybe_trigger_cyberchad_intervention(
            mock_bot, "b", attacker_id, "Киберчед, глянь >>910",
            post_num=915, reply_to_post=910,
        )

    mock_summarize.assert_called_once()
    user_prompt_arg = mock_summarize.call_args[0][1]
    assert "[ПРИВАТНОСТЬ]" in user_prompt_arg
    assert "автор поста #910" not in user_prompt_arg.lower()
    assert str(iso_owner_id) not in user_prompt_arg
    assert "ГРУППА: serious" in user_prompt_arg

    call_params = mock_process_post.call_args[0][0]
    assert "владелец оберега" not in call_params.content["roast_text"].lower()


@pytest.mark.asyncio
async def test_voice_roast_switches_prompt_when_cyberchad_amulet_active():
    """Voice/STT roast checks live amulet status and switches to a mode-matched non-insulting prompt."""
    import io
    mock_bot = AsyncMock()
    mock_file_info = MagicMock()
    mock_file_info.file_path = "voice/test.ogg"
    mock_bot.get_file = AsyncMock(return_value=mock_file_info)
    mock_bot.download_file = AsyncMock(return_value=io.BytesIO(b"OGG_FAKE_AUDIO_" + b"\x01" * 128))

    msg = MagicMock()
    msg.content_type = "voice"
    msg.caption = ""
    msg.is_system_message = False
    msg.is_ai_roast = False
    msg.is_cyberchad = False
    msg.message_id = 321
    msg.from_user = MagicMock()
    msg.from_user.id = 777001
    msg.from_user.is_bot = False
    msg.chat = MagicMock()
    msg.chat.id = 777001
    msg.voice = MagicMock()
    msg.voice.duration = 5
    msg.voice.file_id = "amulet_voice_test_fid_001"
    msg.voice.file_unique_id = "amulet_voice_test_uid_001"
    msg.voice.file_size = 512

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": "ТРАНСКРИПЦИЯ: Привет борда, тест оберега.\nВЕРДИКТ: Выронил кувалду и стелю дорожку, звучит достойно."
                }]
            }
        }]
    }
    captured_payloads = []

    async def fake_post(url, json=None, timeout=None):
        captured_payloads.append(json)
        return fake_resp

    fake_client = MagicMock()
    fake_client.post = AsyncMock(side_effect=fake_post)

    now = 1700000000.0
    mock_items = {
        "cyberchad_amulet": True,
        "cyberchad_amulet_expires": now + 86400,
        "cyberchad_amulet_enabled": True,
        "cyberchad_amulet_mode": "kneel",
    }
    mock_pool = MagicMock()
    mock_pool.get_all_active_tokens = MagicMock(return_value=["fake-key"])

    with patch("time.time", return_value=now), \
         patch("ai_manager._is_author_ai_disabled", return_value=False), \
         patch("ai_manager.is_audio_silent_or_empty", AsyncMock(return_value=False)), \
         patch("ai_manager.is_user_on_roast_cooldown", return_value=False), \
         patch("ai_manager.try_reserve_voice_roast", return_value=True), \
         patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=True)), \
         patch("ai_manager.get_user_cyberchad_amulet_mode", AsyncMock(return_value="kneel")), \
         patch("ai_manager._load_isolated_user_ids", AsyncMock(return_value=set())), \
         patch("common.token_pool.google_pool", mock_pool), \
         patch("summarize.get_shared_http_client", return_value=fake_client), \
         patch("common.database.get_pool", AsyncMock(return_value=AsyncMock())), \
         patch("common.db_pool.db_transaction") as mock_tx, \
         patch("ai_manager._safe_send_roast", AsyncMock()) as mock_send_roast, \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"VOICE_OK", CYBERCHAD_PRESETS["classic"]))), \
         patch("ai_manager._safe_send_voice_roast", AsyncMock()), \
         patch("ai_manager.record_anon_interaction", AsyncMock()) as mock_mem, \
         patch("ai_manager.record_used_persona_facts"), \
         patch("common.bot_helpers._get_user_active_items", AsyncMock(return_value=mock_items)):
        mock_tx.return_value.__aenter__ = AsyncMock(return_value=None)
        mock_tx.return_value.__aexit__ = AsyncMock(return_value=None)
        await transcribe_and_roast_voice_note(mock_bot, msg, board_id="b", stream="ru", post_num=None)

    assert len(captured_payloads) == 1
    sent_prompt = captured_payloads[0]["contents"][0]["parts"][1]["text"]
    assert "Оберег" in sent_prompt
    assert "НЕ оскорбляй его" in sent_prompt
    assert "группа: kneel" in sent_prompt
    assert "ТРАНСКРИПЦИЯ:" in sent_prompt
    assert "ВЕРДИКТ:" in sent_prompt
    assert mock_send_roast.call_count == 1
    assert mock_mem.call_args.kwargs["has_amulet"] is True


