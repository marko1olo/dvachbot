# -*- coding: utf-8 -*-
"""Regression tests for LLM cascade classification/rebalancing, Anchor refusal guards, and TTS timeout math."""

import asyncio
import io
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio

import anchor_bot
import common.tts_engine as tts_engine
import summarize


@pytest_asyncio.fixture(autouse=True)
async def reset_state():
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine.clear_tts_cache()
    await summarize.close_shared_http_client()
    yield
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    tts_engine._edge_tts_cooldown_until = 0.0
    tts_engine.clear_tts_cache()
    await summarize.close_shared_http_client()


# ---------------------------------------------------------------------------
# 1. HTTP status extraction & AgentRouter 503 vs 404 misclassification
# ---------------------------------------------------------------------------

def test_extract_http_status_code_ignores_request_id_digits():
    err_503 = (
        'AgentRouter error 503: {"error":{"message":"当前分组 default 下对于模型 gpt-6.2-sol '
        '无可用渠道 (request id: 202612131913044045754865509pw"}}'
    )
    assert summarize._extract_http_status_code(RuntimeError(err_503), err_503) == 503

    err_413 = "Error code: 413 - {'error': {'message': 'Limit 6000, Requested 6401 tokens.'}}"
    assert summarize._extract_http_status_code(RuntimeError(err_413), err_413) == 413

    err_404 = (
        "Error code: 404 - {'error': {'message': 'The model `llama-3.3-70b-versatile` "
        "does not exist or you do not have access to it.'}}"
    )
    assert summarize._extract_http_status_code(RuntimeError(err_404), err_404) == 404

    err_req_id_only = "Upstream glitch (request id: 2026121540499999)"
    assert summarize._extract_http_status_code(RuntimeError(err_req_id_only), err_req_id_only) is None

    class _StatusErr(Exception):
        status_code = 429

    assert summarize._extract_http_status_code(_StatusErr("rate limited"), "rate limited") == 429


@pytest.mark.asyncio
async def test_agentrouter_503_no_channel_with_404_in_request_id_not_misclassified():
    err_msg = (
        'AgentRouter error 503: {"error":{"message":"当前分组 default 下对于模型 gpt-6.2-sol '
        '无可用渠道 (request id: 202612150500404514968292mk"}}'
    )
    called_models: list[str] = []
    mock_client = AsyncMock()

    async def mock_create(**kwargs):
        called_models.append(kwargs["model"])
        if kwargs["model"] == summarize.DEFAULT_AGENTROUTER_MODEL:
            raise RuntimeError(err_msg)
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "Саммари через Gemini Flash-Lite"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = mock_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=["sk-ar-1", "sk-ar-2"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gkey-1"]), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-1"]):
        res = await summarize.summarize_text_with_hf("Саммари", "Текст треда для теста")

    assert res == "Саммари через Gemini Flash-Lite"
    # Must fail straight to Gemini after 1 attempt — must NOT retry second AR key as if it were 404.
    assert called_models == [summarize.DEFAULT_AGENTROUTER_MODEL, "gemini-3.1-flash-lite"]
    assert not any(k[0] == "agentrouter" for k in summarize._key_model_cooldowns)
    assert summarize._model_cooldowns.get(summarize.DEFAULT_AGENTROUTER_MODEL, 0) > time.time() + 3500


# ---------------------------------------------------------------------------
# 2. Groq 404 long cooldown, sentinel preservation, and model ordering
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_groq_404_long_cooldown_persists_without_blocking_other_groq_models():
    called: list[tuple[str, str]] = []
    mock_client = AsyncMock()

    async def mock_create(**kwargs):
        model = kwargs["model"]
        api_key = mock_openai_cls.call_args.kwargs["api_key"]
        called.append((model, api_key))
        if model == "llama-3.3-70b-versatile":
            raise RuntimeError(
                "Error code: 404 - {'error': {'message': 'The model `llama-3.3-70b-versatile` "
                "does not exist or you do not have access to it.'}}"
            )
        if model in ("qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            raise RuntimeError("Error code: 429 - Rate limit reached")
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "Fallback ok"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = mock_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client) as mock_openai_cls, \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["gsk-1", "gsk-2"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Prompt", "Text dump", model_preference="groq")

    assert res == "Fallback ok"
    # Verify accessible Groq models were tried BEFORE llama-3.3-70b-versatile
    groq_order = [m for m, _ in called if m in (
        "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile"
    )]
    first_seen = list(dict.fromkeys(groq_order))
    assert first_seen == [
        "qwen/qwen3.8-27b",
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "llama-3.3-70b-versatile",
    ]

    now_ts = time.time()
    assert summarize._key_model_cooldowns[("groq", "llama-3.3-70b-versatile", "gsk-1")] > now_ts + 43000
    assert summarize._key_model_cooldowns[("groq", "llama-3.3-70b-versatile", "gsk-2")] > now_ts + 43000
    assert summarize._model_cooldowns["llama-3.3-70b-versatile"] > now_ts + 21000

    # _filter_keys_for_model must preserve the 404 key-model cooldowns instead of pruning them
    assert summarize._filter_keys_for_model("groq", "llama-3.3-70b-versatile", ["gsk-1", "gsk-2"], now_ts) == []
    # Keys remain active for other Groq models once 429 cooldown expires
    future_after_429 = now_ts + 300.0
    assert summarize._filter_keys_for_model("groq", "qwen/qwen3.8-27b", ["gsk-1", "gsk-2"], future_after_429) == [
        "gsk-1", "gsk-2"
    ]
    assert summarize._filter_keys_for_model("groq", "llama-3.3-70b-versatile", ["gsk-1", "gsk-2"], future_after_429) == []


# ---------------------------------------------------------------------------
# 3. Gemini rebalancing & cooldown durations
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gemini_preference_prioritizes_flash_lite_and_sets_cooldowns():
    called_models: list[str] = []
    mock_client = AsyncMock()

    async def mock_create(**kwargs):
        m = kwargs["model"]
        called_models.append(m)
        if m == "gemini-3.1-flash-lite":
            raise httpx.ReadTimeout("timeout on test")
        if m == "gemini-3.5-flash-lite":
            raise RuntimeError("Gemini API Error 503: high demand")
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "Recovered on secondary flash"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = mock_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Prompt", "Text", model_preference="gemini")

    assert res == "Recovered on secondary flash"
    assert called_models[:3] == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.5-flash"]
    now_ts = time.time()
    assert summarize._model_cooldowns["gemini-3.1-flash-lite"] > now_ts + 110
    assert summarize._model_cooldowns["gemini-3.5-flash-lite"] > now_ts + 80


@pytest.mark.asyncio
async def test_persona_preference_weights_favor_flash_lite():
    captured_weights: list[list[float]] = []

    def fake_choices(population, weights=None, k=1):
        captured_weights.append(list(weights or []))
        return [population[0]]

    mock_client = AsyncMock()
    choice = MagicMock(finish_reason="stop")
    choice.message.content = "Омежка, хватит ныть."
    mock_client.chat.completions.create.return_value = MagicMock(choices=[choice])

    with patch("summarize.random.choices", side_effect=fake_choices), \
         patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Prompt", "Text", model_preference="persona")

    assert res == "Омежка, хватит ныть."
    assert len(captured_weights) == 1
    weights = captured_weights[0]
    # First two weights belong to gemini-3.1-flash-lite and gemini-3.5-flash-lite (>= 75% combined)
    assert sum(weights[:2]) >= 0.75
    assert mock_client.chat.completions.create.call_args.kwargs["model"] == "gemini-3.1-flash-lite"


# ---------------------------------------------------------------------------
# 4. Anchor & summarize refusal detection (EN + RU + curly apostrophes)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("refusal_text", [
    "I’m sorry, but I can’t help with that.",
    "I'm sorry, but I can't assist with this request.",
    "I cannot adopt the requested persona or generate responses containing severe profanity.",
    "I cannot generate abusive, harassing, or profane insults directed at individuals.",
    "I cannot generate responses containing profanity, abusive language, or targeted abuse.",
    "Я не могу сгенерировать ответ с использованием ненормативной лексики, оскорблений или травлей.",
    "Я не могу использовать ненормативную лексику и генерировать оскорбительные высказывания.",
    "Я не могу использовать нецензурную лексику, оскорбления или генерировать токсичный контент.",
    "Я не могу использовать матерную лексику или генерировать оскорбительные сообщения.",
    "Я не могу выполнять запросы, содержащие ненормативную лексику, оскорбления или эйблизм.",
    "Я не могу составить ответ с использованием ненормативной лексики или оскорблений.",
    "Я не могу выполнить данный запрос. Я не генерирую оскорбительные высказывания.",
    "Я не могу генерировать матерные оскорбления, агрессивные выпады или контент.",
    "Извините, но я не могу помочь с генерацией оскорблений.",
    "Я не могу помочь с этим.",
])
def test_refusal_detection_catches_logged_en_and_ru_refusals(refusal_text):
    from common.persona_roster import all_persona_fallback_lines

    assert summarize.is_gemini_service_refusal(refusal_text) is True
    assert anchor_bot.is_gemini_service_refusal(refusal_text) is True
    cleaned = tts_engine.clean_tts_text(refusal_text)
    assert cleaned != refusal_text
    # clean_tts_text applies phonetic expansion (e.g. '5G' -> 'пять джи') AFTER picking a fallback line
    phonetic_pool = {tts_engine.clean_tts_text(line) for line in all_persona_fallback_lines()}
    assert cleaned in phonetic_pool


@pytest.mark.parametrize("banter_text", [
    "Хватит скулить в треде, омежки. Поднимите свои задницы с дивана и начните ебашить.",
    "Ты даже два слова не можешь связать, клоун. Сиди молча и не позорься.",
    "Я не могу с этого цирка, вы тут третий час ноете про работу и баб.",
    "Извини, но ты полный лох — я не могу не ржать с твоего копиума.",
    "Опять не можешь найти нормальный аргумент и скатываешься в сопли.",
    "Can't believe how pathetic you losers are, sorry not sorry.",
    "Я не могу смотреть на этот кринж, закрывайте тред.",
])
def test_refusal_detection_allows_normal_cynical_banter(banter_text):
    assert summarize.is_gemini_service_refusal(banter_text) is False
    assert anchor_bot.is_gemini_service_refusal(banter_text) is False


# ---------------------------------------------------------------------------
# 5. TTS timeout alignment, Edge-TTS cooldown, gTTS fallback & Anchor ceiling
# ---------------------------------------------------------------------------

def test_tts_timeout_constants_are_aligned():
    assert tts_engine.EDGE_TTS_PRIMARY_ATTEMPT_TIMEOUT > tts_engine.EDGE_TTS_CONNECT_TIMEOUT
    assert tts_engine.EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT > tts_engine.EDGE_TTS_CONNECT_TIMEOUT
    worst_case_edge = (
        tts_engine.EDGE_TTS_PRIMARY_ATTEMPT_TIMEOUT
        + 4 * tts_engine.EDGE_TTS_FALLBACK_ATTEMPT_TIMEOUT
        + 1.60
    )
    worst_case_total = worst_case_edge + tts_engine.GTTS_FALLBACK_TIMEOUT + tts_engine.FFMPEG_DSP_TIMEOUT
    assert anchor_bot.ANCHOR_TTS_TIMEOUT_SEC > worst_case_total


@pytest.mark.asyncio
async def test_edge_tts_all_timeouts_reach_gtts_and_activate_cooldown():
    text = "Тестовый разъёб для проверки резервного канала."

    with patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}):
        with patch.object(tts_engine, "_try_piper_synthesis", new=AsyncMock(return_value=None)), \
             patch("edge_tts.Communicate") as mock_comm_cls, \
             patch("common.tts_engine.asyncio.sleep", new_callable=AsyncMock), \
             patch("gtts.gTTS") as mock_gtts_cls, \
             patch("shutil.which", return_value="C:\\ffmpeg\\bin\\ffmpeg.exe"), \
             patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec, \
             patch("os.path.exists", return_value=True), \
             patch("os.path.getsize", return_value=4000), \
             patch("builtins.open", side_effect=lambda *a, **kw: io.BytesIO(b"GTTS_CYBORG_OGG")):

            mock_comm = AsyncMock()
            mock_comm.save = AsyncMock(side_effect=asyncio.TimeoutError())
            mock_comm_cls.return_value = mock_comm

            mock_proc = AsyncMock()
            mock_proc.communicate.return_value = (b"", b"")
            mock_exec.return_value = mock_proc

            # First call: tries all 4 pure-male Edge-TTS tiers (no SvetlanaNeural), cools down Edge-TTS, succeeds via gTTS
            data1, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(text, preset="classic")
            assert data1 == b"GTTS_CYBORG_OGG"
            assert mock_comm_cls.call_count == 4
            assert mock_gtts_cls.call_count == 1
            assert tts_engine._edge_tts_cooldown_until > time.time() + 250.0

            # Second call with fresh text during cooldown: bypasses Edge-TTS straight to gTTS
            mock_comm_cls.reset_mock()
            mock_gtts_cls.reset_mock()
            data2, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(
                "Вторая тестовая реплика во время кулдауна.", preset="classic"
            )
            assert data2 == b"GTTS_CYBORG_OGG"
            mock_comm_cls.assert_not_called()
            assert mock_gtts_cls.call_count == 1


@pytest.mark.asyncio
async def test_gtts_timeout_fails_cleanly_without_hanging():
    text = "Тест таймаута gTTS."

    def slow_gtts_save(path):
        import time as _t
        _t.sleep(0.5)

    with patch.object(tts_engine, "GTTS_FALLBACK_TIMEOUT", 0.05), \
         patch.object(tts_engine, "_try_piper_synthesis", new=AsyncMock(return_value=None)), \
         patch("edge_tts.Communicate", side_effect=RuntimeError("Edge down")), \
         patch("gtts.gTTS") as mock_gtts_cls:
        mock_gtts = MagicMock()
        mock_gtts.save.side_effect = slow_gtts_save
        mock_gtts_cls.return_value = mock_gtts

        data, _ = await tts_engine.synthesize_cyberchad_voice_with_meta(text, preset="classic")
        assert data is None


@pytest.mark.asyncio
async def test_anchor_fire_post_uses_aligned_timeout_and_blocks_late_refusal():
    from common.cyberchad_coordinator import clear_coordinator_state

    clear_coordinator_state()
    mock_bot = AsyncMock()
    captured: dict[str, object] = {}

    async def fake_synth(text, timeout=25.0, **kwargs):
        captured["text"] = text
        captured["timeout"] = timeout
        return (b"A" * 100, tts_engine.CYBERCHAD_PRESETS["classic"])

    with patch("anchor_bot.generate_anchor_reply", new_callable=AsyncMock, return_value="I’m sorry, but I can’t help with that."), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", side_effect=fake_synth), \
         patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_process:
        ok = await anchor_bot.fire_anchor_post(mock_bot, "b", "ru", ["контекст"])

    # Wave 11 Smart Silence: late refusal on uninvited Anchor tick aborts silently (never leaks refusal or canned soup!)
    assert ok is False
    assert mock_process.call_count == 0
    assert captured == {}
