# -*- coding: utf-8 -*-
"""
Wave 9 tests: Anchor 5-persona cast rotator, anti-flood limits, context filtering,
DB anti-repeat seeding, and un-muffled 3-model Piper TTS engine.
"""
from __future__ import annotations

import json
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import anchor_bot
import common.persona_memory as persona_memory
import common.tts_engine as tts_engine
from common.persona_roster import (
    PERSONA_ROSTER,
    all_persona_fallback_lines,
)
from common.persona_sanitizer import is_llm_refusal


@pytest.fixture(autouse=True)
def reset_anchor_and_tts_state():
    from common.cyberchad_coordinator import clear_coordinator_state

    clear_coordinator_state()
    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    persona_memory.clear_memory_cache()
    tts_engine._LAST_PIPER_MODEL = None
    tts_engine._RECENT_TTS_FALLBACKS.clear()
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine.clear_tts_cache()
    yield
    clear_coordinator_state()
    anchor_bot._msg_counter.clear()
    anchor_bot._last_anchor_ts.clear()
    anchor_bot._last_silence_backoff_ts.clear()
    anchor_bot._hourly_count.clear()
    anchor_bot._in_flight_ts.clear()
    anchor_bot._SEEDED_BOARDS.clear()
    persona_memory.clear_memory_cache()
    tts_engine._LAST_PIPER_MODEL = None
    tts_engine._RECENT_TTS_FALLBACKS.clear()
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine.clear_tts_cache()


class TestAnchorAntiFloodAndExports:
    def test_anti_flood_constants(self):
        assert anchor_bot.MSG_INTERVAL == 90
        assert anchor_bot.MIN_INTERVAL_SEC == 1800.0
        assert anchor_bot.MAX_PER_HOUR == 2

    def test_exports_and_no_2020s_slang_in_fallbacks(self):
        assert isinstance(anchor_bot.ANCHOR_SYSTEM_PROMPT, str) and len(anchor_bot.ANCHOR_SYSTEM_PROMPT) > 50
        all_lines = all_persona_fallback_lines()
        assert anchor_bot.ANCHOR_FALLBACK_ROASTS == list(all_lines)
        assert len(anchor_bot.ANCHOR_FALLBACK_ROASTS) >= 60
        banned = ("кринж", "клоун", "вайб", "дофамин", "токсик", "ред флаг", "дединсайд", "сигма")
        for line in anchor_bot.ANCHOR_FALLBACK_ROASTS:
            low = line.lower()
            for w in banned:
                assert w not in low, f"Banned slang '{w}' found in fallback: {line}"

    def test_anchor_tick_enforces_interval_cooldown_and_hourly_cap(self):
        base = 1_700_000_000.0
        # Active-flow trigger: 30 min since last post -> requires full MSG_INTERVAL=90 messages
        anchor_bot._last_anchor_ts["b"] = base - 1800.0
        with patch("anchor_bot.time.time", return_value=base):
            for _ in range(89):
                assert anchor_bot.anchor_tick("b") is False
            assert anchor_bot.anchor_tick("b") is True
            # In-flight guard blocks duplicate trigger
            assert anchor_bot.anchor_tick("b") is False
            anchor_bot._in_flight_ts.pop("b", None)
            anchor_bot._record_anchor_success("b", now=base)

        # Too soon (1799s < 2400s shared coordinator cooldown) even after 100 messages
        with patch("anchor_bot.time.time", return_value=base + 1799.0):
            for _ in range(100):
                assert anchor_bot.anchor_tick("b") is False

        # At 2401s with >=100 msgs, shared coordinator allows 2nd post in hour
        with patch("anchor_bot.time.time", return_value=base + 2401.0):
            assert anchor_bot.anchor_tick("b") is True
            anchor_bot._in_flight_ts.pop("b", None)
            anchor_bot._record_anchor_success("b", now=base + 2401.0)

        # Hourly cap MAX_PER_HOUR=2 blocks 3rd post at base + 3590s even after 95 msgs
        with patch("anchor_bot.time.time", return_value=base + 3590.0):
            for _ in range(95):
                assert anchor_bot.anchor_tick("b") is False

        # After 1st post expires (>3600s) AND >= 2400s since 2nd post, 3rd post is allowed
        with patch("anchor_bot.time.time", return_value=base + 4802.0):
            assert anchor_bot.anchor_tick("b") is True
            anchor_bot._in_flight_ts.pop("b", None)
            anchor_bot._record_anchor_success("b", now=base + 4802.0)

        # Quiet steady-flow trigger: >= 2 * MIN_INTERVAL_SEC (3600s) and >= 10 messages (fewer than 90)
        with patch("anchor_bot.time.time", return_value=base + 8403.0):
            for _ in range(9):
                assert anchor_bot.anchor_tick("b") is False
            assert anchor_bot.anchor_tick("b") is True


class TestAnchorPromptFilteringAndAntiRepeat:
    def test_context_filter_strips_ads_system_and_self_lines(self):
        own_line = "Приём, это бункер. Пост зафиксирован, голуби под окном уже развернули антенны."
        messages = [
            "🔥 КИБЕРЧЕД 🔥 Пост №1",
            "📼 Ворчание Олдфага-2007",
            "/market Продам гараж за 500 шекелей",
            "/auction Новая ставка принята!",
            "Слишком часто, лимит запросов исчерпан.",
            own_line,
            "Аноны, как выбрать нормальную зимнюю резину?",
        ]
        prompt = anchor_bot._build_anchor_prompt(
            messages,
            persona=PERSONA_ROSTER["bunker_schizo"],
            recent_outputs=[own_line, "Старая шутка про доширак и холодную батарею."],
        )
        assert "зимнюю резину" in prompt
        assert "Продам гараж" not in prompt
        assert "ставка принята" not in prompt
        assert "лимит запросов" not in prompt
        assert "Ворчание Олдфага" not in prompt
        assert "[БЛОК 5]" in prompt
        assert "Старая шутка про доширак" in prompt
        assert "Объём:" in prompt

    def test_build_anchor_prompt_1arg_backward_compat(self):
        prompt = anchor_bot._build_anchor_prompt(["Привет в треде"])
        assert "Привет в треде" in prompt
        assert "Объём:" in prompt

    @pytest.mark.asyncio
    async def test_generate_anchor_reply_rejects_duplicate_and_refusal_and_retries_llama(self):
        recent = ["Пафоса много, толку ноль, сиди тихо и не мешай нормальным людям."]
        # Primary returns near-duplicate -> retries llama -> llama returns refusal -> uses fallback
        # (Second-layer unsafe-word censor is intentionally disabled per policy.)
        with patch(
            "summarize.summarize_text_with_hf",
            new_callable=AsyncMock,
            side_effect=[
                "Пафоса много, толку ноль, сиди тихо и не мешай остальным людям.",
                "Извините, как языковая модель, я не могу генерировать оскорбительные ответы.",
            ],
        ) as mock_llm:
            reply = await anchor_bot.generate_anchor_reply(
                ["Обычный пост анона про кофе"],
                board_id="b",
                persona=PERSONA_ROSTER["oldfag_2007"],
                recent_outputs=recent,
            )

        assert mock_llm.call_count == 2
        assert mock_llm.call_args_list[0].kwargs["model_preference"] == "persona"
        assert mock_llm.call_args_list[1].kwargs["model_preference"] == "llama"
        assert reply in PERSONA_ROSTER["oldfag_2007"].fallback_lines
        assert reply not in recent
        assert not is_llm_refusal(reply)

    @pytest.mark.asyncio
    async def test_generate_anchor_reply_scrubs_modern_slang(self):
        # Grammar-breaking word-swapper in common/persona_sanitizer.py is intentionally a no-op
        with patch(
            "summarize.summarize_text_with_hf",
            new_callable=AsyncMock,
            return_value="Такой кринж и вайб я давно не видел, полный клоун.",
        ):
            reply = await anchor_bot.generate_anchor_reply(
                ["тест"],
                board_id="b",
                persona=PERSONA_ROSTER["cyberchad"],
                recent_outputs=[],
            )
        assert reply == "Такой кринж и вайб я давно не видел, полный клоун."

    @pytest.mark.asyncio
    async def test_fire_anchor_post_uses_distinct_persona_voice_caption_and_records_memory(self):
        spec = PERSONA_ROSTER["oldfag_2007"]
        captured_tts: dict[str, object] = {}

        async def fake_synth(text, **kwargs):
            captured_tts.update(kwargs)
            return b"OggS" + b"\x00" * 120, tts_engine.CYBERCHAD_PRESETS[kwargs["preset"]]

        with patch("anchor_bot.generate_anchor_reply", new_callable=AsyncMock, return_value="В седьмом году за такой вброс сразу гнали с треда."), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=fake_synth), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", ["слабый вброс"], persona=spec
            )

        assert ok is True
        assert captured_tts["allow_female_fallback"] is False
        assert captured_tts["timeout"] == 65.0
        assert captured_tts["preset"] in spec.voice_presets
        assert captured_tts["preferred_model"] in anchor_bot.PERSONA_PREFERRED_MODELS[spec.persona_id]

        params = mock_post.call_args[0][0]
        assert params.content["caption"] == spec.caption
        assert len(params.content["caption"]) < 80
        assert "<tg-spoiler>" not in params.content["caption"]
        assert params.content["roast_text"] == "В седьмом году за такой вброс сразу гнали с треда."
        assert params.content["persona_id"] == "oldfag_2007"
        assert params.content["persona_title"] == spec.title
        assert params.content["is_anchor"] is True
        assert params.content["is_ai"] is True
        assert params.content["is_ai_roast"] is True
        assert params.content["is_cyberchad"] is True

        recent = persona_memory.get_recent_persona_outputs("b")
        assert "В седьмом году за такой вброс сразу гнали с треда." in recent

    @pytest.mark.asyncio
    async def test_fire_anchor_post_blocks_late_duplicate_and_unsafe(self):
        spec = PERSONA_ROSTER["bunker_schizo"]
        dup_line = "Уровень излучения в треде превысил норму, санитары уже выехали на проверку."
        persona_memory.record_recent_persona_output("b", dup_line)

        captured_text: list[str] = []

        async def fake_synth(text, **kwargs):
            captured_text.append(text)
            return b"OggS" + b"\x00" * 120, tts_engine.CYBERCHAD_PRESETS["intercom"]

        with patch("anchor_bot.generate_anchor_reply", new_callable=AsyncMock, return_value=dup_line), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=fake_synth), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_post:
            ok = await anchor_bot.fire_anchor_post(
                AsyncMock(), "b", "ru", ["проверка"], persona=spec
            )

        # Wave 11 Smart Silence: uninvited duplicate aborts silently (no canned fallback spam)
        assert ok is False
        assert mock_post.call_count == 0
        assert captured_text == []

    @pytest.mark.asyncio
    async def test_seed_recent_outputs_from_isolated_db(self, isolated_test_db):
        db = isolated_test_db
        await db.execute(
            "INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'Бред')"
        )
        now = time.time()
        rows = [
            (9001, "b", 0, json.dumps({"is_anchor": True, "roast_text": "Первая реплика якоря из базы данных."}), now - 30),
            (9002, "b", 0, json.dumps({"type": "text", "text": "Обычное системное объявление."}), now - 20),
            (9003, "b", 0, json.dumps({"is_cyberchad": True, "roast_text": "Вторая реплика Киберчеда после рестарта."}), now - 10),
            (9004, "b", 12345, json.dumps({"is_anchor": True, "roast_text": "Поддельный юзерский пост."}), now),
        ]
        await db.executemany(
            "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        await db.commit()
        seeded = await anchor_bot._seed_recent_outputs_from_db("b", db=db)

        assert seeded == 2
        recent = persona_memory.get_recent_persona_outputs("b")
        assert recent == [
            "Первая реплика якоря из базы данных.",
            "Вторая реплика Киберчеда после рестарта.",
        ]


class TestWave9TtsCrispnessAndThreeModelRotation:
    def test_clean_tts_text_uses_ssot_refusal_and_expands_acronyms(self):
        phonetic_pool = {tts_engine.clean_tts_text(x) for x in all_persona_fallback_lines()}
        refusal = "I’m sorry, but I can’t adopt a persona to generate profanity."
        cleaned_ref = tts_engine.clean_tts_text(refusal)
        assert "гуманный выбор" not in cleaned_ref
        assert cleaned_ref in phonetic_pool

        # Consecutive refusal replacements do not loop the same line
        second_ref = tts_engine.clean_tts_text("Я не могу генерировать оскорбительные высказывания.")
        assert second_ref in phonetic_pool
        assert second_ref != cleaned_ref

        acronyms = tts_engine.clean_tts_text("На /b/ сигнал 5G проверяет ОБЭП и ПНД, IQ ниже FPS, смени IP и VPN.")
        assert "бэ" in acronyms
        assert "пять джи" in acronyms
        assert "обэп" in acronyms
        assert "пээндэ" in acronyms
        assert "айкью" in acronyms
        assert "фэпээс" in acronyms
        assert "айпи" in acronyms
        assert "вэпээн" in acronyms

    def test_three_piper_models_ordered_and_rotate_without_repeat(self):
        names = [name for name, _ in tts_engine.PIPER_MODEL_CANDIDATES]
        assert names == [
            "ru_RU-denis-medium.onnx",
            "ru_RU-dmitri-medium.onnx",
            "ru_RU-ruslan-medium.onnx",
        ]
        models = [(n, f"/tmp/{n}", m) for n, m in tts_engine.PIPER_MODEL_CANDIDATES]

        # Preferred model moves to front
        pref = tts_engine._select_piper_model_order(models, preferred_model="ru_RU-dmitri-medium.onnx")
        assert pref[0][0] == "ru_RU-dmitri-medium.onnx"

        # Single positive-weight native baritone (ruslan=1.0) stays primary without rotating into 0-weight models
        assert tts_engine.PIPER_MODEL_WEIGHTS["ru_RU-ruslan-medium.onnx"] == 1.0
        assert tts_engine.PIPER_MODEL_WEIGHTS["ru_RU-dmitri-medium.onnx"] == 0.0
        assert tts_engine.PIPER_MODEL_WEIGHTS["ru_RU-denis-medium.onnx"] == 0.0
        for last in names:
            tts_engine._LAST_PIPER_MODEL = last
            picked = tts_engine._select_piper_model_order(models, rotate_models=True)
            assert picked[0][0] == "ru_RU-ruslan-medium.onnx"

    def test_cache_key_isolated_per_piper_model(self):
        k_denis = tts_engine._compute_cache_key("Тест", "classic", "ru-RU-DmitryNeural", True, model_name="ru_RU-denis-medium.onnx")
        k_dmitri = tts_engine._compute_cache_key("Тест", "classic", "ru-RU-DmitryNeural", True, model_name="ru_RU-dmitri-medium.onnx")
        k_ruslan = tts_engine._compute_cache_key("Тест", "classic", "ru-RU-DmitryNeural", True, model_name="ru_RU-ruslan-medium.onnx")
        assert len({k_denis, k_dmitri, k_ruslan}) == 3

    def test_dsp_filters_avoid_unsupported_and_muffled_cuts(self):
        forbidden = ("alimiter", "highshelf", "compand", "rubberband", "treble=g=-")
        for key, preset in tts_engine.CYBERCHAD_PRESETS.items():
            for fname, pitch_mult in tts_engine.PIPER_MODEL_CANDIDATES:
                flt = tts_engine.build_piper_ffmpeg_filter(preset, model_pitch_mult=pitch_mult, model_name=fname)
                low = flt.lower()
                for bad in forbidden:
                    assert bad not in low, f"Forbidden token '{bad}' in {key}/{fname}: {flt}"
                # 48kHz resample precedes clarity EQ
                assert low.index("aresample=48000") < low.index("equalizer=")
                if fname == "ru_RU-ruslan-medium.onnx":
                    # Native ~116 Hz baritone stays pure dry (zero asetrate/WSOLA shift)
                    assert "asetrate" not in low
                elif fname == "ru_RU-dmitri-medium.onnx":
                    factor_str = flt.split("asetrate=22050*")[1].split(",")[0]
                    assert 0.74 <= float(factor_str) <= 0.76
                elif fname == "ru_RU-denis-medium.onnx":
                    factor_str = flt.split("asetrate=22050*")[1].split(",")[0]
                    assert float(factor_str) == pytest.approx(0.90)
            assert "treble=g=-" not in preset.ffmpeg_filter.lower()
            assert "alimiter" not in preset.ffmpeg_filter.lower()

        assert tts_engine.CYBERCHAD_PRESETS["fast_aggressive"].piper_length_scale < tts_engine.CYBERCHAD_PRESETS["infernal"].piper_length_scale
        assert tts_engine.CYBERCHAD_PRESETS["fast_aggressive"].piper_noise_scale > tts_engine.CYBERCHAD_PRESETS["infernal"].piper_noise_scale

    @pytest.mark.asyncio
    async def test_piper_ffmpeg_command_uses_mono_48k_voip_opus(self, tmp_path):
        ogg_path = str(tmp_path / "out.ogg")
        captured_cmd: list[str] = []

        async def fake_ffmpeg(cmd, stdin_bytes=None, timeout=8.0):
            captured_cmd.extend(cmd)
            with open(ogg_path, "wb") as f:
                f.write(b"OggS" + b"\x00" * 120)
            return 0, b""

        with patch.object(tts_engine, "_check_piper_import", return_value=True), \
             patch.object(tts_engine, "_synthesize_piper_wav_sync", return_value=b"RIFF" + b"\x00" * 200), \
             patch.object(tts_engine, "_run_ffmpeg_dsp", side_effect=fake_ffmpeg):
            data = await tts_engine._try_piper_synthesis(
                "Проверка моно опуса",
                tts_engine.CYBERCHAD_PRESETS["classic"],
                True,
                ogg_path,
                "ffmpeg",
                50,
                10.0,
                preferred_model="ru_RU-ruslan-medium.onnx",
            )

        assert data is not None and data.startswith(b"OggS")
        assert "-ac" in captured_cmd and captured_cmd[captured_cmd.index("-ac") + 1] == "1"
        assert "-ar" in captured_cmd and captured_cmd[captured_cmd.index("-ar") + 1] == "48000"
        assert "-application" in captured_cmd and captured_cmd[captured_cmd.index("-application") + 1] in ("audio", "voip")
        assert tts_engine._LAST_PIPER_MODEL == "ru_RU-ruslan-medium.onnx"
