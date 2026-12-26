import pytest
from unittest.mock import MagicMock, AsyncMock, patch
import httpx
from summarize import _call_gemini_native_rest, call_gemini_rest, dispatch_llm_completion

pytestmark = pytest.mark.asyncio


async def test_call_gemini_rest_alias_identity():
    """Verify call_gemini_rest is an alias of _call_gemini_native_rest."""
    assert call_gemini_rest is _call_gemini_native_rest


async def test_gemini_gen_config_never_sends_penalties():
    """
    Requirement 2a: Verify gen_config never sends presencePenalty / frequencyPenalty
    to Google Gemini REST endpoint, even when presence_penalty and frequency_penalty
    are explicitly passed to call_gemini_rest.
    """
    mock_http_client = AsyncMock(spec=httpx.AsyncClient)
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = '{"candidates": [{"content": {"parts": [{"text": "Gemini response text"}]}, "finishReason": "STOP"}]}'
    mock_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": "Gemini response text"}]
                },
                "finishReason": "STOP"
            }
        ]
    }
    mock_http_client.post.return_value = mock_resp

    text, finish = await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemini-3.5-flash",
        api_key="test-api-key",
        system_instruction="System prompt",
        user_text="User prompt",
        temperature=0.85,
        presence_penalty=0.35,
        frequency_penalty=0.45,
    )

    assert text == "Gemini response text"
    assert finish == "stop"
    assert mock_http_client.post.called

    call_kwargs = mock_http_client.post.call_args[1]
    payload = call_kwargs["json"]
    assert "generationConfig" in payload
    gen_config = payload["generationConfig"]

    # Invariants: presencePenalty and frequencyPenalty MUST NEVER be in gen_config;
    # non-Gemma Gemini MUST omit maxOutputTokens so models keep their native output ceiling.
    assert "presencePenalty" not in gen_config
    assert "frequencyPenalty" not in gen_config
    assert "maxOutputTokens" not in gen_config
    assert gen_config["temperature"] == 0.85


async def test_gemini_penalty_400_fallback_retries_and_succeeds():
    """
    Requirement 2b: If a 400 'Penalty is not enabled' is received from Gemini REST API,
    call_gemini_rest immediately removes penalties from gen_config, retries once,
    and returns the successful response without falling through to agentrouter/timeout.
    """
    mock_http_client = AsyncMock(spec=httpx.AsyncClient)

    # First call: 400 error because penalties are rejected
    mock_resp_400 = MagicMock()
    mock_resp_400.status_code = 400
    mock_resp_400.text = '{"error": {"code": 400, "message": "Penalty is not enabled for this model", "status": "INVALID_ARGUMENT"}}'

    # Second call (retry): 200 OK after penalties are stripped
    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.text = '{"candidates": [{"content": {"parts": [{"text": "Fast AI reply recovered!"}]}, "finishReason": "STOP"}]}'
    mock_resp_200.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": "Fast AI reply recovered!"}]
                },
                "finishReason": "STOP"
            }
        ]
    }

    mock_http_client.post.side_effect = [mock_resp_400, mock_resp_200]

    text, finish = await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemini-3.1-flash-lite",
        api_key="test-api-key",
        system_instruction="System prompt",
        user_text="User prompt",
        presence_penalty=0.35,
        frequency_penalty=0.45,
    )

    assert text == "Fast AI reply recovered!"
    assert finish == "stop"

    # Exactly 2 calls made: initial and immediate penalty retry
    assert mock_http_client.post.call_count == 2

    # Verify both calls never send penalties, and retry payload is clean
    retry_call = mock_http_client.post.call_args_list[1]
    retry_gen_config = retry_call[1]["json"]["generationConfig"]
    assert "presencePenalty" not in retry_gen_config
    assert "frequencyPenalty" not in retry_gen_config


async def test_gemini_penalty_400_case_insensitive_and_variants():
    """Verify defensive fallback works with lowercase 'penalty is not enabled' error strings."""
    mock_http_client = AsyncMock(spec=httpx.AsyncClient)

    mock_resp_400 = MagicMock()
    mock_resp_400.status_code = 400
    mock_resp_400.text = '{"error": {"message": "frequency_penalty or penalty is not enabled for this model"}}'

    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.text = '{"candidates": [{"content": {"parts": [{"text": "Recovered variant"}]}, "finishReason": "STOP"}]}'
    mock_resp_200.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": "Recovered variant"}]
                },
                "finishReason": "STOP"
            }
        ]
    }

    mock_http_client.post.side_effect = [mock_resp_400, mock_resp_200]

    text, finish = await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemini-3.5-flash-lite",
        api_key="test-key",
        system_instruction="",
        user_text="Test prompt",
    )

    assert text == "Recovered variant"
    assert finish == "stop"
    assert mock_http_client.post.call_count == 2


async def test_gemini_non_penalty_400_still_retries_block_only_high():
    """
    Verify that standard 400 (e.g. BLOCK_NONE safety restriction) still falls back
    to GEMINI_SAFETY_SETTINGS_BLOCK_ONLY_HIGH.
    """
    mock_http_client = AsyncMock(spec=httpx.AsyncClient)

    # 400 with BLOCK_NONE error (not penalty)
    mock_resp_block_none_400 = MagicMock()
    mock_resp_block_none_400.status_code = 400
    mock_resp_block_none_400.text = '{"error": {"code": 400, "message": "Safety threshold BLOCK_NONE not supported for account"}}'

    # Second try with BLOCK_ONLY_HIGH succeeds
    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.text = '{"candidates": [{"content": {"parts": [{"text": "Success with BLOCK_ONLY_HIGH"}]}, "finishReason": "STOP"}]}'
    mock_resp_200.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": "Success with BLOCK_ONLY_HIGH"}]
                },
                "finishReason": "STOP"
            }
        ]
    }

    mock_http_client.post.side_effect = [mock_resp_block_none_400, mock_resp_200]

    text, finish = await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemini-3.5-flash",
        api_key="test-key",
        system_instruction="",
        user_text="User input",
    )

    assert text == "Success with BLOCK_ONLY_HIGH"
    assert finish == "stop"
    assert mock_http_client.post.call_count == 2
    # Verify second call used BLOCK_ONLY_HIGH
    second_payload = mock_http_client.post.call_args_list[1][1]["json"]
    for setting in second_payload["safetySettings"]:
        assert setting["threshold"] == "BLOCK_ONLY_HIGH"


async def test_gemma4_dynamic_max_output_tokens_and_tpm_skip():
    """
    Gemma 4 models (16K TPM) must compute maxOutputTokens = max(1024, min(8192, 15500 - est_in))
    where est_in = int((len(sys) + len(user)) / 1.7), and skip cleanly when est_in > 13000.
    """
    mock_http_client = AsyncMock(spec=httpx.AsyncClient)
    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"text": "Gemma ok"}]}, "finishReason": "STOP"}
        ]
    }
    mock_http_client.post.return_value = mock_resp_200

    # 1. Small input -> clamped up to 8192
    text, finish = await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemma-4-31b-it",
        api_key="test-key",
        system_instruction="sys",
        user_text="hi",
    )
    assert (text, finish) == ("Gemma ok", "stop")
    assert mock_http_client.post.call_args[1]["json"]["generationConfig"]["maxOutputTokens"] == 8192

    # 2. Mid-range input: len = 17000 -> est_in = 10000 -> maxOutputTokens = 5500
    mid_text = "x" * 17000
    await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemma-4-31b-it",
        api_key="test-key",
        system_instruction="",
        user_text=mid_text,
    )
    assert mock_http_client.post.call_args[1]["json"]["generationConfig"]["maxOutputTokens"] == 5500

    # 3. Near-limit input: est_in = 13000 -> maxOutputTokens = 2500
    near_text = "y" * int(13000 * 1.7)
    await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemma-4-26b-a4b-it",
        api_key="test-key",
        system_instruction="",
        user_text=near_text,
    )
    est_near = int(len(near_text) / 1.7)
    assert mock_http_client.post.call_args[1]["json"]["generationConfig"]["maxOutputTokens"] == max(
        1024, min(8192, 15500 - est_near)
    )

    # 4. Oversized input: est_in > 13000 -> skipped before any HTTP POST
    mock_http_client.post.reset_mock()
    huge_text = "z" * 23000  # int(23000 / 1.7) = 13529 > 13000
    text_skip, finish_skip = await call_gemini_rest(
        http_client=mock_http_client,
        model_name="gemma-4-31b-it",
        api_key="test-key",
        system_instruction="",
        user_text=huge_text,
    )
    assert (text_skip, finish_skip) == (None, "context_too_large")
    assert mock_http_client.post.call_count == 0


async def test_summarize_inner_skips_gemma4_when_input_over_13k_est():
    """_summarize_inner skips gemma-4-31b-it cleanly when est_in > 13000 without cooling keys."""
    import summarize

    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._model_cooldowns.clear()

    huge_dump = "a" * 24000  # int(24000 / 1.7) = 14117 > 13000
    called_models: list[str] = []

    async def fake_gemini_rest(http_client, model_name, api_key, system_instruction, user_text, *args, **kwargs):
        called_models.append(model_name)
        return "Summary ok", "stop"

    with patch("summarize._build_models_cascade", return_value=[("gemma-4-31b-it", "gemini"), ("gemini-3.5-flash-lite", "gemini")]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize._call_gemini_native_rest", side_effect=fake_gemini_rest), \
         patch("summarize._throttle_provider", new_callable=AsyncMock):
        res = await summarize._summarize_inner("sys", huge_dump, model_preference="gemini")

    assert res == "Summary ok"
    assert called_models == ["gemini-3.5-flash-lite"]
    assert ("gemini", "gemma-4-31b-it", "gk-1") not in summarize._key_model_cooldowns


async def test_groq_and_agentrouter_max_tokens_400_retry_without_penalty():
    """Groq (8192 -> 4096) and AgentRouter (16384 -> 8192) retry on 400 max_tokens without penalizing keys."""
    import summarize

    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._model_cooldowns.clear()

    # Groq summary starts at 8192 and retries at 4096 on 400 max_tokens
    groq_seen_max: list[int] = []
    mock_ok = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.content = "Groq summary recovered"
    mock_ok.choices = [mock_choice]

    async def fake_groq_create(**kwargs):
        groq_seen_max.append(kwargs["max_tokens"])
        if kwargs["max_tokens"] > 4096:
            raise Exception("Error code: 400 - max_tokens must be less than or equal to 4096")
        return mock_ok

    mock_client = AsyncMock()
    mock_client.chat.completions.create.side_effect = fake_groq_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq-k1"]), \
         patch("summarize.groq_pool.penalize_token") as mock_penalize, \
         patch("summarize._build_models_cascade", return_value=[("qwen/qwen3.8-27b", "groq")]), \
         patch("summarize._throttle_provider", new_callable=AsyncMock):
        res_groq = await summarize._summarize_inner("sys", "short dump", model_preference="groq")

    assert res_groq == "Groq summary recovered"
    assert groq_seen_max == [8192, 4096]
    mock_penalize.assert_not_called()

    # AgentRouter /responses starts at 16384 and retries at 8192 on 400 max_output_tokens
    ar_seen_max: list[int] = []
    ar_400 = MagicMock()
    ar_400.status_code = 400
    ar_400.text = '{"error": "max_output_tokens exceeds limit"}'
    ar_200 = MagicMock()
    ar_200.status_code = 200
    ar_200.json.return_value = {
        "output": [{"type": "message", "content": [{"type": "text", "text": "AR recovered"}]}]
    }

    async def fake_ar_post(url, headers=None, json=None, timeout=None):
        ar_seen_max.append(json["max_output_tokens"])
        return ar_400 if len(ar_seen_max) == 1 else ar_200

    mock_http = AsyncMock()
    mock_http.post.side_effect = fake_ar_post

    with patch("summarize.get_shared_http_client", return_value=mock_http), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=["ar-k1"]), \
         patch("summarize.agentrouter_pool.penalize_token") as mock_ar_penalize, \
         patch("summarize._build_models_cascade", return_value=[(summarize.DEFAULT_AGENTROUTER_MODEL, "agentrouter")]), \
         patch("summarize._throttle_provider", new_callable=AsyncMock):
        res_ar = await summarize._summarize_inner("sys", "short dump", model_preference="agentrouter")

    assert res_ar == "AR recovered"
    assert ar_seen_max == [16384, 8192]
    mock_ar_penalize.assert_not_called()


async def test_persona_lowers_thinking_level_only_for_hydrogen_and_helium():
    """Persona mode sends thinkingLevel='minimal' for gemini-4-hydrogen & gemini-helium; others stay 'low'."""
    import summarize

    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._model_cooldowns.clear()

    # 1. Direct _call_gemini_native_rest: override vs default
    seen_levels: list[tuple[str, str | None]] = []

    async def fake_post(url, json=None, timeout=None):
        model = url.split("/models/")[1].split(":")[0]
        level = (json.get("generationConfig") or {}).get("thinkingConfig", {}).get("thinkingLevel")
        seen_levels.append((model, level))
        r = MagicMock()
        r.status_code = 200
        r.text = ""
        r.json.return_value = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}]}
        return r

    mock_http = AsyncMock()
    mock_http.post.side_effect = fake_post
    for m, ov in (
        ("gemini-4-hydrogen", "minimal"),
        ("gemini-helium", "minimal"),
        ("gemini-4-hydrogen", None),
        ("gemini-helium", None),
        ("gemini-3-flash-preview", None),
    ):
        await _call_gemini_native_rest(
            mock_http, m, "gk-test", "sys", "user", thinking_level_override=ov
        )

    assert seen_levels == [
        ("gemini-4-hydrogen", "minimal"),
        ("gemini-helium", "minimal"),
        ("gemini-4-hydrogen", "low"),
        ("gemini-helium", "low"),
        ("gemini-3-flash-preview", "high"),
    ]

    # 2. _summarize_inner wires override ONLY for persona/persona_gemini
    captured_overrides: list[tuple[str, str | None]] = []

    async def spy_rest(http_client, model_name, api_key, system_instruction, user_text, *args, **kwargs):
        captured_overrides.append((model_name, kwargs.get("thinking_level_override")))
        return "ok", "stop"

    with patch("summarize.google_pool.get_all_active_tokens", return_value=["gk-1"]), \
         patch("summarize._call_gemini_native_rest", side_effect=spy_rest), \
         patch("summarize._throttle_provider", new_callable=AsyncMock):
        for pref, model in (
            ("persona", "gemini-4-hydrogen"),
            ("persona_gemini", "gemini-helium"),
            ("persona", "gemini-3-flash-preview"),
            ("gemini", "gemini-4-hydrogen"),
            ("default", "gemini-helium"),
        ):
            with patch("summarize._build_models_cascade", return_value=[(model, "gemini")]):
                await summarize._summarize_inner("sys", "dump", model_preference=pref)

    assert captured_overrides == [
        ("gemini-4-hydrogen", "minimal"),
        ("gemini-helium", "minimal"),
        ("gemini-3-flash-preview", None),
        ("gemini-4-hydrogen", None),
        ("gemini-helium", None),
    ]
