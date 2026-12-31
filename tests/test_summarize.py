import asyncio
import pytest
import pytest_asyncio
from unittest.mock import patch, MagicMock, AsyncMock
from summarize import summarize_text_with_hf

@pytest_asyncio.fixture(autouse=True)
async def reset_summarize_module_state():
    import summarize
    summarize._key_cooldowns.clear()
    await summarize.close_shared_http_client()
    if hasattr(summarize, "_provider_cooldowns"):
        summarize._provider_cooldowns.clear()
    yield
    summarize._key_cooldowns.clear()
    await summarize.close_shared_http_client()
    if hasattr(summarize, "_provider_cooldowns"):
        summarize._provider_cooldowns.clear()


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=["google-key"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"])
async def test_summarize_success_removes_think_tags(
    mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client

    mock_completion = MagicMock()
    mock_completion.choices = [MagicMock()]
    mock_completion.choices[0].message.content = "<think>Thinking...</think>\nActual Summary."
    mock_client.chat.completions.create.return_value = mock_completion

    result = await summarize_text_with_hf("Prompt", "Text", model_preference="llama")

    assert result == "Actual Summary."
    mock_client.chat.completions.create.assert_called_once()
    assert mock_client.chat.completions.create.call_args[1]["model"] == "qwen/qwen3.8-27b"


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=["google-key"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"])
async def test_summarize_fails_all_retries(
    mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client
    mock_client.chat.completions.create.side_effect = Exception("API Error")

    result = await summarize_text_with_hf("Prompt", "Text", model_preference="llama")

    assert result == "Нейронка сдохла. Не удалось сгенерировать саммари."


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=["google-key"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"])
@patch("summarize.groq_pool.penalize_token")
async def test_summarize_401_penalizes_token(
    mock_penalize_token, mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client
    mock_client.chat.completions.create.side_effect = Exception("401 Unauthorized")

    result = await summarize_text_with_hf("Prompt", "Text", model_preference="llama")

    assert result == "Нейронка сдохла. Не удалось сгенерировать саммари."
    mock_penalize_token.assert_any_call("groq-key", 900.0)


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=["google-key"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"])
@patch("summarize.groq_pool.penalize_token")
async def test_summarize_413_with_6401_tokens_does_not_trigger_401(
    mock_penalize_token, mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client
    mock_completion = MagicMock()
    mock_completion.choices = [MagicMock()]
    mock_completion.choices[0].message.content = "Summary after retry."

    # First call fails with 413 containing 6401 tokens, second call succeeds
    mock_client.chat.completions.create.side_effect = [
        Exception("Error code: 413 - {'error': {'message': 'Limit 6000, Requested 6401 tokens.'}}"),
        mock_completion
    ]

    result = await summarize_text_with_hf("Prompt", "Text", model_preference="llama")

    assert result == "Summary after retry."
    # Token must NOT be penalized as 401
    mock_penalize_token.assert_not_called()


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=["google-key"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"])
async def test_summarize_413_skips_model(
    mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client

    mock_completion = MagicMock()
    mock_completion.choices = [MagicMock()]
    mock_completion.choices[0].message.content = "Summary from second model."

    mock_client.chat.completions.create.side_effect = [
        Exception("413 Request Entity Too Large"),
        mock_completion
    ]

    result = await summarize_text_with_hf("Prompt", "Text")

    assert result == "Summary from second model."
    assert mock_client.chat.completions.create.call_count == 2
    calls = mock_client.chat.completions.create.call_args_list
    assert calls[0].kwargs["model"] != calls[1].kwargs["model"]


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=["google-key1", "google-key2"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=[])
async def test_summarize_429_switches_key(
    mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client

    mock_completion = MagicMock()
    mock_completion.choices = [MagicMock()]
    mock_completion.choices[0].message.content = "Summary after switching key."

    mock_client.chat.completions.create.side_effect = [
        Exception("429 Too Many Requests"),
        mock_completion
    ]

    result = await summarize_text_with_hf("Prompt", "Text", model_preference="gemini")

    assert result == "Summary after switching key."
    assert mock_client.chat.completions.create.call_count == 2
    used_keys = [c.kwargs["api_key"] for c in mock_async_openai.call_args_list]
    assert used_keys == ["google-key1", "google-key2"]
    import summarize
    assert ("gemini", "google-key1") in summarize._key_cooldowns
    assert ("gemini", "google-key2") not in summarize._key_cooldowns


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=[])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=[])
async def test_summarize_no_keys_skips_model(
    mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    result = await summarize_text_with_hf("Prompt", "Text", model_preference="llama")

    assert result == "Нейронка сдохла. Не удалось сгенерировать саммари."
    mock_async_openai.assert_not_called()


@pytest.mark.asyncio
@patch("summarize.httpx.AsyncHTTPTransport")
@patch("summarize.httpx.AsyncClient")
@patch("summarize.AsyncOpenAI")
@patch("summarize.google_pool.get_all_active_tokens", return_value=["google-key"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"])
async def test_summarize_empty_result(
    mock_groq_tokens, mock_google_tokens, mock_async_openai, mock_httpx_client, mock_httpx_transport
):
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client

    mock_completion = MagicMock()
    mock_completion.choices = [MagicMock()]
    mock_completion.choices[0].message.content = ""
    mock_client.chat.completions.create.return_value = mock_completion

    result = await summarize_text_with_hf("Prompt", "Text", model_preference="llama")

    assert result == "Нейронка сдохла. Не удалось сгенерировать саммари."


def test_load_google_keys():
    from summarize import _load_google_keys
    with patch("os.path.exists", return_value=True), \
         patch("builtins.open", unittest_mock_open(read_data="GOOGLE_API_KEYS=key1,key2, key3 \n")):
        keys = _load_google_keys()
        assert keys == ["key1", "key2", "key3"]


def unittest_mock_open(read_data=""):
    from unittest.mock import mock_open
    return mock_open(read_data=read_data)


def test_get_telegraph_token_cached():
    from summarize import get_telegraph_token
    import summarize
    summarize._telegraph_token_cache = "cached_token"
    assert get_telegraph_token() == "cached_token"
    summarize._telegraph_token_cache = None


def test_get_telegraph_token_env_var():
    from summarize import get_telegraph_token
    import summarize
    summarize._telegraph_token_cache = None
    with patch.dict("os.environ", {"TELEGRAPH_TOKEN": "env_token"}):
        assert get_telegraph_token() == "env_token"
    summarize._telegraph_token_cache = None


def test_get_telegraph_token_file():
    from summarize import get_telegraph_token
    import summarize
    summarize._telegraph_token_cache = None
    with patch.dict("os.environ", {}, clear=True), \
         patch("os.path.exists", return_value=True), \
         patch("builtins.open", unittest_mock_open(read_data="file_token")):
        assert get_telegraph_token() == "file_token"
    summarize._telegraph_token_cache = None


def test_get_telegraph_token_generation_success():
    from summarize import get_telegraph_token
    import summarize
    summarize._telegraph_token_cache = None
    with patch.dict("os.environ", {}, clear=True), \
         patch("os.path.exists", return_value=False), \
         patch("summarize._telegraph_create_account_sync", return_value="new_token"), \
         patch("builtins.open", unittest_mock_open()):
        assert get_telegraph_token() == "new_token"
    summarize._telegraph_token_cache = None


def test_get_telegraph_token_generation_failure():
    from summarize import get_telegraph_token
    import summarize
    summarize._telegraph_token_cache = None
    with patch.dict("os.environ", {}, clear=True), \
         patch("os.path.exists", return_value=False), \
         patch("summarize._telegraph_create_account_sync", side_effect=Exception("Failed")):
        assert get_telegraph_token() == ""
    summarize._telegraph_token_cache = None


@pytest.mark.asyncio
async def test_concurrent_single_flight_coalescing():
    """20 concurrent requests with identical prompt coalesce into 1 single LLM call."""
    import summarize
    call_count = 0

    async def mock_inner(prompt, text_dump, hf_token=None, model_preference=None):
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.05)
        return "Coalesced Result"

    with patch.dict("os.environ", {"PYTEST_CURRENT_TEST": ""}):
        with patch.object(summarize, "_summarize_inner", side_effect=mock_inner):
            summarize._SUMMARY_CACHE.clear()
            summarize._IN_FLIGHT_REQUESTS.clear()

            tasks = [
                summarize.dispatch_llm_completion("test prompt", "identical thread dump text")
                for _ in range(20)
            ]
            results = await asyncio.gather(*tasks)

            assert len(results) == 20
            for r in results:
                assert r == "Coalesced Result"
            # Exactly 1 call made despite 20 concurrent tasks!
            assert call_count == 1
            summarize._SUMMARY_CACHE.clear()
            summarize._IN_FLIGHT_REQUESTS.clear()


@pytest.mark.asyncio
async def test_extractive_summary_fallback_on_total_llm_failure():
    """When all LLMs fail, extractive summary fallback kicks in seamlessly."""
    import summarize
    text_dump = "Анон: Первый пост треда.\nАнон: Второй пост с обсуждением.\nАнон: Третий пост с подробностями."
    with patch.object(summarize, "_summarize_inner", return_value="Нейронка сдохла. Не удалось сгенерировать саммари."):
        result = await summarize.dispatch_llm_completion("Сделай саммари", text_dump, model_preference=None)
        assert result is not None
        assert not result.startswith("Нейронка сдохла")
        assert "Сводка" in result or "палаты" in result or "Первый" in result


@pytest.mark.asyncio
async def test_giant_dump_pre_truncation_prevents_413():
    """Text dumps > 80,000 characters are safely pre-truncated to prevent HTTP 413."""
    import summarize
    giant_text = "Анон: пост в треде длинный текст. " * 3000  # ~100k chars
    captured_dumps = []

    async def mock_gemini_call(http_client, model_name, api_key, system_instruction, user_text, temperature, timeout, *args, **kwargs):
        captured_dumps.append(user_text)
        return "Summary of giant thread", "stop"

    with patch("summarize._call_gemini_native_rest", side_effect=mock_gemini_call):
        with patch("summarize.google_pool.get_all_active_tokens", return_value=["test-key"]):
            res = await summarize.dispatch_llm_completion("Саммари", giant_text, model_preference="gemini")
            assert res == "Summary of giant thread"
            assert len(captured_dumps) == 1
            # Dump sent to API must be comfortably capped well below 80k
            assert len(captured_dumps[0]) <= 35000


def test_persona_cascade_weights_favor_agentrouter():
    """top_persona_pool weights must be [35, 65] favoring DEFAULT_AGENTROUTER_MODEL over gemini-3-flash-preview."""
    import summarize

    for pref in ("persona", "persona_gemini"):
        with patch("summarize.random.choices", wraps=summarize.random.choices) as mock_choices:
            cascade = summarize._build_models_cascade(pref)
        assert mock_choices.call_count == 1
        pool_arg = mock_choices.call_args[0][0]
        weights_arg = mock_choices.call_args[1]["weights"]
        assert pool_arg == [
            ("gemini-3-flash-preview", "gemini"),
            (summarize.DEFAULT_AGENTROUTER_MODEL, "agentrouter"),
        ]
        assert weights_arg == [35, 65]
        assert cascade[0] in pool_arg
        assert cascade[1] in pool_arg
        assert cascade[0][1] != cascade[1][1]


@pytest.mark.asyncio
async def test_gemini_persona_flash_preview_timeout_tightened():
    """Persona gemini-3-flash-preview uses connect=8s, read=24s; other modes stay generous."""
    import summarize

    summarize._key_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    seen_timeouts: dict[tuple[str, str], tuple[float, float]] = {}

    async def spy_rest(http_client, model_name, api_key, system_instruction, user_text, temperature, timeout, *args, **kwargs):
        seen_timeouts[(current_pref, model_name)] = (timeout.connect, timeout.read)
        return "ok", "stop"

    with patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize._call_gemini_native_rest", side_effect=spy_rest), \
         patch("summarize._throttle_provider", new_callable=AsyncMock):
        for current_pref, model in (
            ("persona", "gemini-3-flash-preview"),
            ("persona_gemini", "gemini-3-flash-preview"),
            ("persona", "gemini-3.8-flash"),
            ("persona", "gemini-3.5-flash-lite"),
            ("gemini", "gemini-3-flash-preview"),
        ):
            with patch("summarize._build_models_cascade", return_value=[(model, "gemini")]):
                await summarize._summarize_inner("sys", "dump", model_preference=current_pref)

    assert seen_timeouts[("persona", "gemini-3-flash-preview")] == (8.0, 24.0)
    assert seen_timeouts[("persona_gemini", "gemini-3-flash-preview")] == (8.0, 24.0)
    assert seen_timeouts[("persona", "gemini-3.8-flash")] == (15.0, 60.0)
    assert seen_timeouts[("persona", "gemini-3.5-flash-lite")] == (15.0, 45.0)
    assert seen_timeouts[("gemini", "gemini-3-flash-preview")] == (15.0, 90.0)


@pytest.mark.asyncio
async def test_timeout_streak_cooldown_60_120_and_gradual_decay():
    """1st ReadTimeout cools 60s, 2nd+ cools 120s, and success decays streak by -1 (not straight to 0)."""
    import httpx
    import summarize

    model = "gemini-3-flash-preview"
    summarize._key_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_timeout_counts.clear()

    outcomes: list[object] = [
        httpx.ReadTimeout("timeout 1"),
        httpx.ReadTimeout("timeout 2"),
        ("ok", "stop"),
        httpx.ReadTimeout("timeout 3"),
        ("ok", "stop"),
        ("ok", "stop"),
        httpx.ReadTimeout("timeout 4"),
    ]
    idx = {"i": 0}
    recorded_cds: list[float] = []
    fixed_now = 1_000_000.0

    async def fake_rest(*args, **kwargs):
        out = outcomes[idx["i"]]
        idx["i"] += 1
        if isinstance(out, Exception):
            raise out
        return out

    with patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize._build_models_cascade", return_value=[(model, "gemini")]), \
         patch("summarize._call_gemini_native_rest", side_effect=fake_rest), \
         patch("summarize._throttle_provider", new_callable=AsyncMock), \
         patch("time.time", return_value=fixed_now):
        # 1st timeout -> 60s cooldown, streak=1
        await summarize._summarize_inner("sys", "dump", model_preference="persona")
        recorded_cds.append(summarize._model_cooldowns[model] - fixed_now)
        assert summarize._model_timeout_counts[model] == 1

        # 2nd timeout -> 120s cooldown, streak=2
        summarize._model_cooldowns.clear()
        await summarize._summarize_inner("sys", "dump", model_preference="persona")
        recorded_cds.append(summarize._model_cooldowns[model] - fixed_now)
        assert summarize._model_timeout_counts[model] == 2

        # 1 success decays streak 2 -> 1 (does NOT wipe to 0)
        summarize._model_cooldowns.clear()
        res_ok = await summarize._summarize_inner("sys", "dump", model_preference="persona")
        assert res_ok == "ok"
        assert summarize._model_timeout_counts[model] == 1

        # 3rd timeout after single success -> streak=2 -> 120s cooldown
        await summarize._summarize_inner("sys", "dump", model_preference="persona")
        recorded_cds.append(summarize._model_cooldowns[model] - fixed_now)
        assert summarize._model_timeout_counts[model] == 2

        # 2 consecutive successes decay streak 2 -> 1 -> 0 (removed)
        summarize._model_cooldowns.clear()
        assert await summarize._summarize_inner("sys", "dump", model_preference="persona") == "ok"
        assert summarize._model_timeout_counts[model] == 1
        assert await summarize._summarize_inner("sys", "dump", model_preference="persona") == "ok"
        assert model not in summarize._model_timeout_counts

        # 4th timeout after full decay -> streak=1 -> 60s cooldown again
        await summarize._summarize_inner("sys", "dump", model_preference="persona")
        recorded_cds.append(summarize._model_cooldowns[model] - fixed_now)
        assert summarize._model_timeout_counts[model] == 1

    assert recorded_cds == [60.0, 120.0, 120.0, 60.0]
    summarize._model_timeout_counts.clear()
    summarize._model_cooldowns.clear()


def test_tts_sticky_gemini_voice_mapping_and_piper_ram_cap():
    """Sticky persona->Gemini voice mapping, explicit voice_name override, female block, default prob=1.0, and single-model Piper cache."""
    import common.tts_engine as tts_engine

    # Sticky persona mapping
    assert tts_engine.resolve_gemini_tts_voice(persona_id="cyberchad") == "Charon"
    assert tts_engine.resolve_gemini_tts_voice(persona_id="interrogator") == "Orus"
    assert tts_engine.resolve_gemini_tts_voice(persona_id="bunker_schizo") == "Fenrir"
    assert tts_engine.resolve_gemini_tts_voice(persona_id="night_doomer") == "Alnilam"
    assert tts_engine.resolve_gemini_tts_voice(persona_id="oldfag_2007") == "Algenib"

    # Preset inference fallback when persona_id omitted
    assert tts_engine.resolve_gemini_tts_voice(preset="drill_sergeant") == "Orus"
    assert tts_engine.resolve_gemini_tts_voice(preset="intercom") == "Fenrir"
    assert tts_engine.resolve_gemini_tts_voice(preset="bunker") == "Fenrir"
    assert tts_engine.resolve_gemini_tts_voice(preset="studio_radio") == "Algenib"
    assert tts_engine.resolve_gemini_tts_voice(preset="classic") == "Charon"
    assert tts_engine.resolve_gemini_tts_voice(preset="heavy_bass") == "Charon"

    # Explicit voice_name overrides persona map, except blocked female names
    assert tts_engine.resolve_gemini_tts_voice(persona_id="cyberchad", voice_name="Orus") == "Orus"
    assert tts_engine.resolve_gemini_tts_voice(persona_id="interrogator", voice_name="ru-RU-SvetlanaNeural") == "Orus"

    # Default probability is 1.0 (sticky Gemini primary, Piper fallback on miss)
    assert tts_engine.DEFAULT_GEMINI_TTS_PROBABILITY == 1.0
    assert tts_engine._MAX_LOADED_PIPER_MODELS == 1
    with patch.dict("os.environ", {}, clear=False):
        import os
        os.environ.pop("GEMINI_TTS_PROBABILITY", None)
        assert tts_engine._get_gemini_tts_probability() == 1.0
        tts_engine._gemini_tts_cooldown_until = 0.0
        assert tts_engine._should_try_gemini_tts(in_test_env=False, preferred_model="ru_RU-ruslan-medium.onnx") is True

    # _load_piper_voice evicts older model when cap=1 is reached
    orig_cache = dict(tts_engine._PIPER_VOICES)
    try:
        tts_engine._PIPER_VOICES.clear()
        fake_mod = MagicMock()
        fake_mod.PiperVoice.load.side_effect = lambda p: f"MODEL:{p}"
        with patch.dict("sys.modules", {"piper_tts": fake_mod}), \
             patch.object(tts_engine.gc, "collect") as mock_gc:
            v1 = tts_engine._load_piper_voice("m1.onnx")
            assert v1 == "MODEL:m1.onnx"
            assert list(tts_engine._PIPER_VOICES.keys()) == ["m1.onnx"]
            mock_gc.assert_not_called()

            v2 = tts_engine._load_piper_voice("m2.onnx")
            assert v2 == "MODEL:m2.onnx"
            assert list(tts_engine._PIPER_VOICES.keys()) == ["m2.onnx"]
            mock_gc.assert_called_once()
    finally:
        tts_engine._PIPER_VOICES.clear()
        tts_engine._PIPER_VOICES.update(orig_cache)


def test_tts_memory_cache_byte_cap_evicts_lru():
    """_trim_memory_cache_unlocked enforces _MAX_MEMORY_CACHE_BYTES without exceeding entry cap."""
    import common.tts_engine as tts_engine

    tts_engine.clear_tts_cache()
    orig_cap = tts_engine._MAX_MEMORY_CACHE_BYTES
    try:
        tts_engine._MAX_MEMORY_CACHE_BYTES = 10
        tts_engine._AUDIO_MEMORY_CACHE["k1"] = b"12345"
        tts_engine._AUDIO_MEMORY_CACHE["k2"] = b"67890"
        tts_engine._AUDIO_MEMORY_CACHE["k3"] = b"abc"
        tts_engine._trim_memory_cache_unlocked()
        assert list(tts_engine._AUDIO_MEMORY_CACHE.keys()) == ["k2", "k3"]
    finally:
        tts_engine._MAX_MEMORY_CACHE_BYTES = orig_cap
        tts_engine.clear_tts_cache()


def test_summary_lenses_sharp_tone_no_dry_phrases_and_grounding():
    """SUMMARY_LENSES and _LENS_STRUCTURE_CONTRACT avoid dry phrasing and preserve >>post_num grounding."""
    import summarize

    banned_dry_phrases = (
        "сухой вердикт",
        "сухим вердиктом",
        "штабная сводка",
        "тихая ирония",
        "тихой иронией",
        "без пафоса",
        "спокойный, брезгливый, точный",
    )
    contract_lower = summarize._LENS_STRUCTURE_CONTRACT.lower()
    for phrase in banned_dry_phrases:
        assert phrase not in contract_lower, f"Dry phrase leaked in contract: {phrase}"
    assert ">>post_num" in summarize._LENS_STRUCTURE_CONTRACT
    assert "⚡ <b>Заголовок</b>" in summarize._LENS_STRUCTURE_CONTRACT
    assert "<blockquote expandable>" in summarize._LENS_STRUCTURE_CONTRACT
    assert "пустые угловые скобки" in contract_lower

    assert len(summarize.SUMMARY_LENSES) == 8
    assert abs(sum(float(lens["weight"]) for lens in summarize.SUMMARY_LENSES) - 1.0) < 1e-9
    for lens in summarize.SUMMARY_LENSES:
        name_lower = str(lens["name"]).lower()
        prompt = str(lens["prompt"])
        prompt_lower = prompt.lower()
        assert len(prompt) <= 900, f"Lens {lens['key']} too long: {len(prompt)}"
        for phrase in banned_dry_phrases:
            assert phrase not in name_lower, f"Dry phrase in lens name {lens['key']}: {phrase}"
            assert phrase not in prompt_lower, f"Dry phrase in lens prompt {lens['key']}: {phrase}"
        assert ">>post_num" in prompt
        assert "мат" in prompt_lower


def test_sanitize_summary_html_strips_empty_angle_brackets_safely():
    """sanitize_summary_html strips stray <> and &lt;&gt; without breaking Telegram tags or code blocks."""
    from summarize import sanitize_summary_html

    assert (
        sanitize_summary_html("Финальный раунд: <> с объявлением изоляции")
        == "Финальный раунд: с объявлением изоляции"
    )
    assert (
        sanitize_summary_html("Финальный раунд: &lt;&gt; с объявлением изоляции")
        == "Финальный раунд: с объявлением изоляции"
    )
    assert sanitize_summary_html("Спор &lt;&gt;, кто прав &lt;&gt;.") == "Спор, кто прав."
    assert sanitize_summary_html("&lt;&gt;") == ""
    assert (
        sanitize_summary_html("<b>&lt;&gt; Начало</b> и <i>конец &lt;&gt;</i>")
        == "<b>Начало</b> и <i>конец</i>"
    )
    assert (
        sanitize_summary_html("<b>Слово</b> &lt;&gt; <i>дальше</i>")
        == "<b>Слово</b> <i>дальше</i>"
    )
    assert (
        sanitize_summary_html("<b>Слово</b> &lt;&gt;<b>еще</b>")
        == "<b>Слово</b> <b>еще</b>"
    )

    rich = (
        "<b>Заголовок</b> <> <i>разбор</i>\n"
        "<blockquote expandable>Цитата &lt;&gt;, >>123456</blockquote>\n"
        "<tg-spoiler>спойлер &lt;&gt;</tg-spoiler>\n"
        "<code>a &lt; b</code> <code>x &lt;&gt; y</code> <pre>List&lt;&gt;</pre>"
    )
    out = sanitize_summary_html(rich)
    assert out == (
        "<b>Заголовок</b> <i>разбор</i>\n"
        "<blockquote expandable>Цитата, &gt;&gt;123456</blockquote>\n"
        "<tg-spoiler>спойлер</tg-spoiler>\n"
        "<code>a &lt; b</code> <code>x &lt;&gt; y</code> <pre>List&lt;&gt;</pre>"
    )


@pytest.mark.asyncio
async def test_summary_extra_rules_forbids_empty_brackets_and_demands_sharp_tone():
    """Summary prompt extra_rules keeps anti-filler & >>post_num grounding, bans <>, and asks for sharp /b/ tone."""
    import summarize

    captured_sys: list[str] = []
    mock_client = AsyncMock()

    async def mock_create(**kwargs):
        captured_sys.append(kwargs["messages"][0]["content"])
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "⚡ <b>Разнос</b> >>123456"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = mock_create
    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-key"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize._summarize_inner(
            "Сделай саммари треда",
            "Анон #123456: Спор в треде.",
            model_preference="groq",
        )

    assert ">>123456" in res
    assert len(captured_sys) == 1
    sys_msg = captured_sys[0]
    assert "В этом треде участники обсудили" in sys_msg
    assert ">>123456" in sys_msg
    assert "empty angle brackets (<>)" in sys_msg
    assert "profanity" in sys_msg.lower()
    assert "/b/" in sys_msg


def test_dead_groq_llama_models_removed_from_cascades():
    """llama-3.3-70b-versatile and llama-3.1-8b-instant (HTTP 404 across all keys) must be absent."""
    import summarize
    import site_tgach.neuro_moderator as neuro_mod
    import site_tgach.neuro_poster as neuro_poster

    dead = {"llama-3.3-70b-versatile", "llama-3.1-8b-instant"}
    for pref in (None, "persona", "persona_gemini", "fast", "gemini", "groq", "llama", "deepseek", "agentrouter"):
        names = {m for m, _ in summarize._build_models_cascade(pref)}
        assert dead.isdisjoint(names), f"Dead Groq model leaked in pref={pref}: {dead & names}"
    assert dead.isdisjoint(set(neuro_mod.GROQ_TEXT_MODELS))
    assert dead.isdisjoint(set(neuro_poster.GROQ_TEXT_MODELS))


@pytest.mark.asyncio
async def test_summarize_groq_413_precap_and_proportional_shrink_stops_retry_waste():
    """Groq summaries pre-cap large payloads and skip remaining Groq models cleanly once repeated 413 shrinks <= 1500 chars."""
    import summarize

    seen_calls: list[tuple[str, int]] = []
    mock_client = AsyncMock()

    async def fake_create(**kwargs):
        dump_len = len(kwargs["messages"][1]["content"])
        model = kwargs["model"]
        seen_calls.append((model, dump_len))
        if model == "qwen/qwen3.8-27b":
            raise RuntimeError("Error code: 413 - {'error': {'message': 'Limit 6000, Requested 40000 tokens.'}}")
        if model == "openai/gpt-oss-120b":
            raise RuntimeError("Error code: 413 - {'error': {'message': 'Request too large'}}")
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "OK from gemini"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = fake_create
    big_dump = ("Анон #123456: Длинный текст обсуждения треда с кучей деталей и аргументов.\n") * 400

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["gsk-1"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize._summarize_inner("Сделай саммари", big_dump, model_preference="groq")

    assert res == "OK from gemini"
    assert seen_calls[0][0] == "qwen/qwen3.8-27b"
    assert seen_calls[0][1] <= 9500
    assert seen_calls[1][0] == "openai/gpt-oss-120b"
    assert seen_calls[1][1] < seen_calls[0][1]
    # openai/gpt-oss-20b must be skipped after 2x 413 shrank dump <= 1500 chars
    assert not any(m == "openai/gpt-oss-20b" for m, _ in seen_calls)




