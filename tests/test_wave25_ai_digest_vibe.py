# -*- coding: utf-8 -*-
"""Wave 25 tests: concrete digest posts, isolation, reaction accounting, news publisher, Anchor & CyberWaifu vibe."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ai_manager
import anchor_bot
import daily_digest
import news_channel_publisher
import reaction_mimicry_worker
from common.anon_identity import get_anon_id
from common.persona_roster import PERSONA_ROSTER
import shared_state


@pytest.mark.asyncio
async def test_digest_collects_concrete_top_posts_captions_other_and_mimicry_separately(isolated_test_db):
    db = isolated_test_db
    start_ts = 1798761600.0  # 2027-01-01 00:00 UTC
    end_ts = start_ts + 86400.0
    t = start_ts + 600.0

    op_uid, clown_uid, pasta_uid, iso_uid = 950001, 950002, 950003, 950004
    await db.execute(
        "INSERT INTO Users (user_id, board_id, is_isolated, status) VALUES (?, 'b', 1, 'active')",
        (iso_uid,),
    )
    rows = [
        # Winner photo post using caption (not text)
        (
            810001, op_uid,
            json.dumps({
                "type": "photo",
                "caption": "Чаевые на кассе самообслуживания <script>alert(1)</script>",
                "reactions": {"users": {"701": ["👍"], "702": ["🔥"], "703": ["🤣"], "770100011": ["❤"]}},
            }),
            "",
            t, 0,
        ),
        # Second smaller positive post by same author -> 810001 must win top post
        (
            810002, op_uid,
            json.dumps({"text": "Слабее", "reactions": {"users": {"704": ["👍"], "705": ["🤝"]}}}),
            "Слабее",
            t + 10, 0,
        ),
        # Clown winning post with HTML chars + extra emojis
        (
            810003, clown_uid,
            json.dumps({
                "text": "Я вообще не бухал & 'зуб даю'",
                "reactions": {"users": {"701": ["💩"], "702": ["🤡"], "703": ["🤮"]}},
            }),
            "Я вообще не бухал & 'зуб даю'",
            t + 20, 0,
        ),
        # Sacred pasta post
        (
            810004, pasta_uid,
            json.dumps({
                "text": "Ночная мысль о цене времени",
                "reactions": {"users": {"701": ["🤔"], "702": ["😢"], "706": ["💋"]}},
            }),
            "Ночная мысль о цене времени",
            t + 30, 0,
        ),
        # Isolated user with even higher scores -> excluded from crowns
        (
            810005, iso_uid,
            json.dumps({
                "text": "Изолированный хит",
                "reactions": {"users": {"701": ["👍"], "702": ["👍"], "703": ["🔥"], "704": ["❤"], "705": ["👍"]}},
            }),
            "Изолированный хит",
            t + 40, 0,
        ),
        # Shadow post -> excluded from total_posts
        (
            810006, op_uid,
            json.dumps({"text": "Теневой спам", "reactions": {"users": {"701": ["👍"]}}}),
            "Теневой спам",
            t + 50, 1,
        ),
    ]
    await db.executemany(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp, is_shadow) "
        "VALUES (?, 'b', ?, ?, ?, ?, ?)",
        rows,
    )
    await db.commit()

    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2027-01-01")

    assert stats.total_posts == 5  # shadow post excluded
    assert stats.based_op_id == op_uid
    assert stats.based_op_reactions == 4  # 810001 (3: 👍/🔥 + 🤣) + 810002 (1: 👍); mimic 770100011 excluded!
    assert stats.based_op_top_post_num == 810001
    assert stats.based_op_top_post_reactions == 3
    assert "Чаевые на кассе самообслуживания" in stats.based_op_snippet

    assert stats.clown_id == clown_uid
    assert stats.clown_reactions == 3
    assert stats.clown_top_post_num == 810003
    assert stats.clown_top_post_reactions == 3
    assert "Я вообще не бухал" in stats.clown_snippet

    assert stats.sacred_pasta_post_num == 810004
    assert stats.sacred_pasta_author_id == pasta_uid
    assert stats.sacred_pasta_reactions == 2

    # Telemetry tracks mimicry & unclassified human emojis without inflating awards or total_reactions
    assert stats.mimicry_reactions_total == 1
    assert stats.other_human_reactions_total == 2  # 🤝 + 💋
    assert stats.unique_human_reactors == 6  # 701..706, mimic excluded
    assert stats.total_reactions == (
        stats.positive_reactions_total
        + stats.laugh_reactions_total
        + stats.negative_reactions_total
        + stats.thinking_reactions_total
        + stats.drama_reactions_total
    )


def test_digest_card_shows_concrete_posts_respects_e8a1d64a_and_masks_isolated():
    assert daily_digest.DIGEST_SCHEDULE_HOUR_UTC == 6
    assert daily_digest.DIGEST_SCHEDULE_MINUTE_UTC == 30

    op_uid, clown_uid, pasta_uid = 410001, 410002, 410003
    stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-02",
        start_ts=1798848000.0,
        end_ts=1798934400.0,
        total_posts=100,
        total_reactions=50,
        positive_reactions_total=20,
        laugh_reactions_total=10,
        negative_reactions_total=15,
        thinking_reactions_total=3,
        drama_reactions_total=2,
        based_op_id=op_uid,
        based_op_reactions=12,
        based_op_top_post_num=644001,
        based_op_top_post_reactions=5,
        based_op_snippet="Годный пост <b>жирный</b> <script>x()</script> " + "слово " * 40,
        clown_id=clown_uid,
        clown_reactions=8,
        clown_top_post_num=644002,
        clown_top_post_reactions=4,
        clown_snippet="Сомнительный тейк & отмазки",
        sacred_pasta_post_num=644003,
        sacred_pasta_author_id=pasta_uid,
        sacred_pasta_reactions=4,
        sacred_pasta_snippet="Паста без тега автора",
        unique_human_reactors=10,
        other_human_reactions_total=3,
    )

    card_pub = daily_digest.format_daily_digest_card(stats)
    # Public winners keep [Tag] and show concrete >>#post_num + escaped truncated snippet
    assert get_anon_id(op_uid) in card_pub
    assert get_anon_id(clown_uid) in card_pub
    assert "&gt;&gt;#644001" in card_pub
    assert "&gt;&gt;#644002" in card_pub
    assert "<script>" not in card_pub and "&lt;script&gt;" in card_pub
    assert "&amp; отмазки" in card_pub
    assert "✨ Прочие: <b>3</b>" in card_pub
    # Sacred pasta MUST NOT leak author [Tag] (e8a1d64a)
    assert get_anon_id(pasta_uid) not in card_pub
    assert "#644003" in card_pub
    # Empty clown line stays backward-compatible with test_daily_reaction_digest.py
    empty_stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-02", start_ts=1798848000.0, end_ts=1798934400.0
    )
    empty_card = daily_digest.format_daily_digest_card(empty_stats)
    assert "обошлось без эпических сливов" in empty_card
    assert "<i><i>" not in empty_card

    # Empty media & deleted snippet render cleanly without nested <i><i> tags
    media_stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-02",
        start_ts=1798848000.0,
        end_ts=1798934400.0,
        based_op_id=op_uid,
        based_op_reactions=5,
        based_op_top_post_num=644010,
        based_op_top_post_reactions=2,
        based_op_snippet="",
        clown_id=clown_uid,
        clown_reactions=3,
        clown_top_post_num=644011,
        clown_top_post_reactions=2,
        clown_snippet="[ДАННЫЕ УДАЛЕНЫ АВТОРОМ]",
        sacred_pasta_post_num=644012,
        sacred_pasta_author_id=pasta_uid,
        sacred_pasta_reactions=2,
        sacred_pasta_snippet="",
    )
    media_card = daily_digest.format_daily_digest_card(media_stats)
    assert "<i><i>" not in media_card
    assert "</i></i>" not in media_card
    assert "[Медиаконтент]" in media_card
    assert "[пост удалён автором]" in media_card

    # If a caller explicitly passes isolated winner IDs, mask tag AND suppress post_num/snippet
    card_iso = daily_digest.format_daily_digest_card(stats, isolated_user_ids={op_uid, clown_uid})
    assert get_anon_id(op_uid) not in card_iso
    assert get_anon_id(clown_uid) not in card_iso
    assert "644001" not in card_iso
    assert "644002" not in card_iso
    assert "Годный пост" not in card_iso
    assert "Сомнительный тейк" not in card_iso


@pytest.mark.asyncio
async def test_digest_verdict_hydration_avoids_restart_repeats(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setattr(daily_digest, "_RECENT_DIGEST_VERDICTS", daily_digest.deque(maxlen=18))

    first_op = daily_digest.DIGEST_BASED_OP_COMMENTARY_POOL[0]
    first_cl = daily_digest.DIGEST_CLOWN_COMMENTARY_POOL[0]
    await db.execute(
        "INSERT INTO DailyDigestHistory ("
        "digest_date, total_posts, total_reactions, based_op_id, based_op_reactions, based_op_reward, "
        "clown_id, clown_reactions, clown_reward, sacred_pasta_post_num, sacred_pasta_author_id, "
        "sacred_pasta_reactions, sacred_pasta_reward, created_at, payload_json, is_published"
        ") VALUES (?, 10, 5, 1, 3, 25000.0, 2, 2, 1.0, NULL, NULL, 0, 0.0, 100.0, ?, 1)",
        ("2027-01-01", json.dumps({"commentary": {"based_op": first_op, "clown": first_cl}})),
    )
    await db.commit()

    loaded = await daily_digest._hydrate_recent_digest_verdicts(db)
    assert loaded == 2
    assert first_op in daily_digest._RECENT_DIGEST_VERDICTS

    stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-02", start_ts=1798848000.0, end_ts=1798934400.0,
        based_op_id=10, based_op_reactions=5, clown_id=11, clown_reactions=3,
    )
    picks = daily_digest.pick_digest_commentary_fallbacks(
        stats, recent_outputs=list(daily_digest._RECENT_DIGEST_VERDICTS)
    )
    assert picks["based_op"] != first_op
    assert picks["clown"] != first_cl


def test_news_channel_caption_truncation_preserves_footer_and_balances_html():
    header = "🔥 <b>ГОДНОТА С /b/</b> (Пост #999)"
    body = "<b>" + ("Длинный текст с 🔥 эмодзи " * 80) + "</b>"
    footer = '👉 <a href="https://t.me/tgach_bot?start=post_999">Открыть пост в боте</a>'

    result = news_channel_publisher._fit_channel_caption(header, body, footer, 1020)
    assert news_channel_publisher._utf16_len(result) <= 1020
    assert footer in result
    assert result.count("<b>") == result.count("</b>")
    assert "/bet" not in result and "/court" not in result


@pytest.mark.asyncio
async def test_news_channel_tag_fail_closed_and_no_promo_links():
    # Fail-closed when get_isolated_user_ids raises
    with patch("common.database.get_isolated_user_ids", AsyncMock(side_effect=RuntimeError("db down"))):
        assert await news_channel_publisher._format_public_anon_tag(123456) == "Анон"

    # Public vs isolated
    with patch("common.database.get_isolated_user_ids", AsyncMock(return_value={777001})):
        assert await news_channel_publisher._format_public_anon_tag(777001) == "Анон"
        assert get_anon_id(777002) in await news_channel_publisher._format_public_anon_tag(777002)

    # get_me failure fallback & escaping
    bad_bot = AsyncMock()
    bad_bot.get_me = AsyncMock(side_effect=RuntimeError("timeout"))
    assert await news_channel_publisher._get_bot_username(bad_bot) == "tgach_bot"

    # No /bet or /court promo links in casino/raid/whale/milestone news
    mock_bot = AsyncMock()
    mock_bot.get_me = AsyncMock(return_value=SimpleNamespace(username="tgach_bot"))
    with (
        patch("news_channel_publisher.get_target_channels", return_value=(-1001, -1001)),
        patch("news_channel_publisher.send_channel_content", AsyncMock(return_value=1)) as mock_send,
        patch("common.database.get_isolated_user_ids", AsyncMock(return_value=set())),
    ):
        await news_channel_publisher.publish_post_numeral_milestone(
            mock_bot, "b", 650000, {"label": "Гет"}, {"type": "text", "text": "Ура"}, 777002
        )
        hdr = mock_send.call_args.kwargs["header_text"]
        assert get_anon_id(777002) not in hdr
        assert "Аноним" in hdr

        await news_channel_publisher.publish_casino_jackpot_news(
            mock_bot, 777002, "slots", 50000, 350000, 7.0, "777"
        )
        await news_channel_publisher.publish_oligarch_raid_news(
            mock_bot, 777002, 100000, 500000, 400000
        )
        await news_channel_publisher.publish_whale_safe_rare_drop(
            mock_bot, 777002, "Gold", "Трон", 35000
        )
        for call in mock_send.call_args_list:
            combined = " ".join(str(call.kwargs.get(k, "")) for k in ("header_text", "body_text", "footer_text"))
            assert "/bet" not in combined and "/court" not in combined


@pytest.mark.asyncio
async def test_anchor_noise_filters_collision_guard_and_waifu_flag(monkeypatch):
    # Noise filtering drops totalizator & waifu self-lines
    lines = anchor_bot._filter_context_lines([
        ">>643548 Кибервайфу: Хи-хи, привет!",
        ">>643549 Анон: 🏆 ТОТАЛИЗАТОР /b/: ПОБЕДА «Нечёт»! Выпал пост #643547",
        ">>643550 Анон: Нормальный живой пост про кофе и ночь",
    ])
    assert len(lines) == 1
    assert "643550" in lines[0]

    # Collision guard blocks anchor_tick & fire_anchor_post while ai_manager board is active
    monkeypatch.setattr(ai_manager, "_ACTIVE_CHAD_BOARDS", {"wave25_test"})
    monkeypatch.setattr(anchor_bot, "_msg_counter", {"wave25_test": 100})
    monkeypatch.setattr(anchor_bot, "_last_anchor_ts", {"wave25_test": 0.0})
    assert anchor_bot.anchor_tick("wave25_test") is False
    assert await anchor_bot.fire_anchor_post(AsyncMock(), "wave25_test", "ru", [">>101 Анон: Проверка текста"]) is False

    # Waifu anchor post uses is_cyberchad=False yet remains excluded from mimicry
    monkeypatch.setattr(ai_manager, "_ACTIVE_CHAD_BOARDS", set())
    monkeypatch.setattr(anchor_bot, "_last_silence_backoff_ts", {})
    captured_posts: list[dict] = []

    async def _capture_post(params):
        captured_posts.append(params.content)
        return 999111

    with (
        patch("anchor_bot.can_fire_spontaneous", return_value=(True, "ok")),
        patch("anchor_bot.generate_anchor_decision", AsyncMock(return_value={
            "reply": True, "target_post_num": 101, "target_text": "Сижу с чаем",
            "text": "Уютный чай на ночь звучит отлично.", "length_profile": {"max_words": 40, "max_chars": 260},
        })),
        patch("anchor_bot._filter_eligible_worthy_candidates", AsyncMock(return_value=({101: "Сижу с чаем"}, "ok"))),
        patch("anchor_bot._has_existing_ai_reply", AsyncMock(return_value=False)),
        patch("anchor_bot._resolve_target_post_meta", AsyncMock(return_value=(12345, "Сижу с чаем", False))),
        patch("anchor_bot._author_disabled_ai_roasts", AsyncMock(return_value=False)),
        patch("anchor_bot._author_has_cyberchad_amulet", AsyncMock(return_value=False)),
        patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"OggS" + b"\x00" * 32, None, "gemini"))),
        patch("common.bot_helpers.process_new_post", side_effect=_capture_post),
        patch("anchor_bot._record_anchor_success"),
        patch("anchor_bot.record_recent_persona_output"),
        patch("anchor_bot.record_anon_interaction", AsyncMock()),
    ):
        ok = await anchor_bot.fire_anchor_post(
            AsyncMock(), "wave25_waifu", "ru",
            [">>101 Анон: Сижу с чаем в два ночи и листаю ленту"],
            persona=PERSONA_ROSTER["waifu"],
        )
    assert ok is True
    assert len(captured_posts) == 1
    assert captured_posts[0]["persona_id"] == "waifu"
    assert captured_posts[0]["is_cyberchad"] is False
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post(
        {"author_id": 0, "content": captured_posts[0]}
    ) is True


@pytest.mark.asyncio
async def test_cyberwaifu_context_suppresses_cyberchad_mood_and_aggro_prompt():
    board = "wave25_ctx"
    p_chad = 700101
    p_user = 700102
    async with shared_state.storage_lock:
        shared_state.messages_storage[p_chad] = {
            "board_id": board,
            "author_id": 0,
            "content": {"type": "voice", "persona_id": "cyberchad", "persona_title": "Киберчед", "roast_text": "Покраснел он"},
            "timestamp": 1798844800.0,
        }
        shared_state.messages_storage[p_user] = {
            "board_id": board,
            "author_id": 888999,
            "reply_to_post_num": p_chad,
            "content": {"type": "text", "text": "Ну ты и грубиян. Кибервайфу."},
            "timestamp": 1798844810.0,
        }
    try:
        waifu_ctx = await ai_manager.build_cyberchad_context(
            board_id=board,
            target_post_num=p_user,
            author_id=888999,
            limit_board=10,
            limit_author=0,
            limit_chad=3,
            persona_id="waifu",
        )
        assert "=== [БЛОК 0:" not in waifu_ctx
        assert "альфа-хозяином борды Киберчедом" not in waifu_ctx
        assert "кроя отборными хуями" not in waifu_ctx
        assert "ОТВЕТ КИБЕРВАЙФУ" in waifu_ctx
        assert "ЯКОРЬ ГОЛОСА: WAIFU" in waifu_ctx

        # Default CyberChad still keeps Block 0 intact
        chad_ctx = await ai_manager.build_cyberchad_context(
            board_id=board,
            target_post_num=p_user,
            author_id=888999,
            limit_board=10,
            limit_author=0,
            limit_chad=3,
            persona_id="cyberchad",
        )
        assert "=== [БЛОК 0:" in chad_ctx
    finally:
        async with shared_state.storage_lock:
            shared_state.messages_storage.pop(p_chad, None)
            shared_state.messages_storage.pop(p_user, None)


@pytest.mark.asyncio
async def test_voice_roast_uses_fallback_when_llm_returns_empty_without_raising():
    fake_msg = SimpleNamespace(
        content_type="voice",
        from_user=SimpleNamespace(id=555777, is_bot=False),
        chat=SimpleNamespace(id=555777),
        voice=SimpleNamespace(duration=5, file_id="fid_w25_empty", file_unique_id="fuid_w25", file_size=5000),
        caption="",
        message_id=321,
    )
    fake_bot = AsyncMock()
    fake_bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="voice/a.ogg"))
    fake_bot.download_file = AsyncMock(return_value=SimpleNamespace(read=lambda: b"OggS" + b"\x11" * 200))

    sent_texts: list[str] = []

    async def _capture_send(msg, txt, **kwargs):
        sent_texts.append(txt)

    with (
        patch("ai_manager._is_author_ai_disabled", return_value=False),
        patch("ai_manager.is_audio_silent_or_empty", AsyncMock(return_value=False)),
        patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=False)),
        patch("ai_manager.is_user_on_roast_cooldown", return_value=False),
        patch("ai_manager.try_reserve_voice_roast", return_value=True),
        patch("ai_manager._load_isolated_user_ids", AsyncMock(return_value=set())),
        patch("common.token_pool.google_pool.get_all_active_tokens", return_value=[]),
        patch("summarize._load_google_keys", return_value=[]),
        patch("common.token_pool.groq_pool.get_all_active_tokens", return_value=["fake_groq"]),
        patch("ai_manager.httpx.AsyncClient") as mock_httpx,
        patch("ai_manager.summarize_text_with_hf", AsyncMock(return_value="")),
        patch("ai_manager._safe_send_roast", side_effect=_capture_send),
        patch("ai_manager._safe_send_voice_roast", AsyncMock()),
        patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"", None, "none"))),
        patch("common.database.get_pool", AsyncMock(side_effect=RuntimeError("skip db"))),
    ):
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"text": "Привет, проверяю голосовуху"}))
        mock_httpx.return_value = mock_client

        await ai_manager.transcribe_and_roast_voice_note(fake_bot, fake_msg, board_id="wave25_v", stream="ru", post_num=None)

    assert len(sent_texts) == 1
    body_after_transcript = sent_texts[0].split("\n\n", 1)[-1].strip()
    assert len(body_after_transcript) >= 15
    assert re.search(r"[а-яА-ЯёЁ]", body_after_transcript)


@pytest.mark.asyncio
async def test_spontaneous_intervention_skips_when_anchor_in_flight(monkeypatch):
    board = "wave25_anchor_busy"
    monkeypatch.setattr(anchor_bot, "_in_flight_ts", {board: 9999999999.0})
    monkeypatch.setattr(ai_manager, "_LAST_SPONTANEOUS_CYBERCHAD_INTERVENTION", {})
    monkeypatch.setattr(ai_manager, "_BOARD_FIGHT_TRACKER", {
        board: [
            (1e9, 1001, "ты хуйня полная", 1),
            (1e9, 1002, "сам пошел нахуй уебок", 2),
            (1e9, 1001, "клоун ебучий завали ебало", 3),
        ]
    })
    with (
        patch("ai_manager.time.time", return_value=1e9 + 1.0),
        patch("ai_manager.can_fire_spontaneous", return_value=(True, "ok")),
        patch("ai_manager.is_target_worthy_for_spontaneous", return_value=(True, "ok")),
        patch("ai_manager.summarize_text_with_hf", AsyncMock()) as mock_llm,
    ):
        fired = await ai_manager.register_post_and_maybe_trigger_cyberchad_intervention(
            AsyncMock(), board, 1002, "иди нахуй чухан ебаный", post_num=4, reply_to_post=None, stream="ru"
        )
    assert fired is False
    mock_llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_digest_prefers_non_deleted_top_post_for_excerpt(isolated_test_db):
    db = isolated_test_db
    start_ts = 1798761600.0
    end_ts = start_ts + 86400.0
    uid = 960011
    await db.executemany(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp, is_shadow) "
        "VALUES (?, 'b', ?, ?, ?, ?, 0)",
        [
            (
                820001, uid,
                json.dumps({"text": "[ДАННЫЕ УДАЛЕНЫ АВТОРОМ]", "reactions": {"users": {"1": ["💩"], "2": ["🤮"]}}}),
                "[ДАННЫЕ УДАЛЕНЫ АВТОРОМ]",
                start_ts + 100,
            ),
            (
                820002, uid,
                json.dumps({"text": "Живой спорный тейк", "reactions": {"users": {"1": ["💩"]}}}),
                "Живой спорный тейк",
                start_ts + 200,
            ),
        ],
    )
    await db.commit()
    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2027-01-01")
    assert stats.clown_id == uid
    assert stats.clown_reactions == 3
    assert stats.clown_top_post_num == 820002
    assert stats.clown_snippet == "Живой спорный тейк"


def test_format_music_style_rating_strips_trailing_semicolon():
    raw = "8/10 🎧 (крепкий танцевальный хит эпохи с отличным настроением и фирменным стилем);"
    cleaned = ai_manager.format_music_style_rating(raw, style="critic")
    assert not cleaned.endswith(";")
    assert cleaned.endswith(")")


@pytest.mark.asyncio
async def test_schedule_persona_reply_skips_when_anchor_in_flight(monkeypatch):
    board = "wave25_sched_busy"
    monkeypatch.setattr(anchor_bot, "_in_flight_ts", {board: 9999999999.0})
    with (
        patch("ai_manager._is_system_immunity_banner", return_value=False),
        patch("ai_manager.is_user_on_roast_cooldown", return_value=False),
        patch("ai_manager.is_target_worthy_for_spontaneous", return_value=(True, "ok")),
        patch("ai_manager.can_fire_spontaneous", return_value=(True, "ok")),
        patch("ai_manager.build_cyberchad_context", AsyncMock()) as mock_ctx,
        patch("common.database.get_post_by_num", AsyncMock(return_value={"author_id": 123456})),
    ):
        await ai_manager.schedule_persona_reply(
            AsyncMock(), board, 888777, "Длинный осмысленный пост про кофе и работу", "ru",
            is_admin_trigger=False, is_dialogue=False,
        )
    mock_ctx.assert_not_awaited()
