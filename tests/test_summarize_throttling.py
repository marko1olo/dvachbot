import pytest
import pytest_asyncio
import time
from unittest.mock import patch, MagicMock, AsyncMock
from summarize import summarize_text_with_hf, _throttle_provider, MIN_PROVIDER_INTERVAL

@pytest_asyncio.fixture(autouse=True)
async def reset_summarize_module_state():
    import summarize
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    await summarize.close_shared_http_client()
    yield
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    await summarize.close_shared_http_client()


@pytest.mark.asyncio
async def test_throttle_provider_enforces_cooldown():
    """Verify _throttle_provider delays requests when called under MIN_PROVIDER_INTERVAL."""
    with patch.dict("os.environ", {}, clear=True):
        await _throttle_provider("gemini")
        t1 = time.time()
        await _throttle_provider("gemini")
        t2 = time.time()

        elapsed = t2 - t1
        expected = MIN_PROVIDER_INTERVAL["gemini"]
        assert elapsed >= expected * 0.85, f"Elapsed {elapsed:.2f}s is less than expected {expected:.2f}s"


@pytest.mark.asyncio
@patch("summarize.AsyncOpenAI")
@patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[])
@patch("summarize.google_pool.get_all_active_tokens", return_value=["gkey1", "gkey2", "gkey3", "gkey4"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq1", "groq2"])
async def test_safety_filter_skips_model_and_tries_next_gemini_model(
    mock_groq_tokens, mock_google_tokens, mock_ar_tokens, mock_async_openai
):
    """When Gemini returns finish_reason='safety', remaining keys for that model are skipped and the next Gemini model is tried (commit b00848f9).

    agentrouter_pool is mocked empty so live .envagentrouter keys do not preempt position #2
    in the cross-provider persona cascade (summarize.py:1291-1300).
    """
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client

    safety_choice = MagicMock()
    safety_choice.message.content = None
    safety_choice.finish_reason = "safety"
    safety_completion = MagicMock()
    safety_completion.choices = [safety_choice]

    next_gemini_choice = MagicMock()
    next_gemini_choice.message.content = '{"reply": true, "text": "Разъёб без соплей"}'
    next_gemini_choice.finish_reason = "stop"
    next_gemini_completion = MagicMock()
    next_gemini_completion.choices = [next_gemini_choice]

    mock_client.chat.completions.create.side_effect = [
        safety_completion,
        next_gemini_completion,
    ]

    res = await summarize_text_with_hf("Prompt", "Text", model_preference="persona")

    assert "Разъёб без соплей" in res
    calls = mock_client.chat.completions.create.call_args_list
    assert len(calls) == 2
    assert "gemini" in calls[0].kwargs["model"]
    assert "gemini" in calls[1].kwargs["model"]
    assert calls[0].kwargs["model"] != calls[1].kwargs["model"]


@pytest.mark.asyncio
@patch("summarize.AsyncOpenAI")
@patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[])
@patch("summarize.google_pool.get_all_active_tokens", return_value=["gkey1", "gkey2", "gkey3", "gkey4"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq1"])
async def test_empty_content_skips_after_two_attempts(
    mock_groq_tokens, mock_google_tokens, mock_ar_tokens, mock_async_openai
):
    """When a model returns empty content twice, it skips to the next model without querying all keys."""
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client

    empty_choice = MagicMock()
    empty_choice.message.content = ""
    empty_choice.finish_reason = "stop"
    empty_completion = MagicMock()
    empty_completion.choices = [empty_choice]

    ok_choice = MagicMock()
    ok_choice.message.content = "Summary result"
    ok_choice.finish_reason = "stop"
    ok_completion = MagicMock()
    ok_completion.choices = [ok_choice]

    mock_client.chat.completions.create.side_effect = [
        empty_completion,
        empty_completion,
        ok_completion,
    ]

    res = await summarize_text_with_hf("Prompt", "Text", model_preference="gemini")
    assert res == "Summary result"
    calls = mock_client.chat.completions.create.call_args_list
    assert len(calls) == 3
    assert calls[0].kwargs["model"] == calls[1].kwargs["model"]
    assert calls[1].kwargs["model"] != calls[2].kwargs["model"]


@pytest.mark.asyncio
@patch("summarize.AsyncOpenAI")
@patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[])
@patch("summarize.google_pool.get_all_active_tokens", return_value=["gkey1", "gkey2", "gkey3"])
@patch("summarize.groq_pool.get_all_active_tokens", return_value=["groq1"])
async def test_consecutive_429_halts_provider_and_sets_cooldown(
    mock_groq_tokens, mock_google_tokens, mock_ar_tokens, mock_async_openai
):
    """Verify per-model cooldown + Groq failover when gemini-* hit 429, and provider halt once gemma-4-* are also exhausted.

    In _build_models_cascade("gemini") (summarize.py:1337-1352, commit bd7ddbb5), gemma-4-31b-it and
    gemma-4-26b-a4b-it run under provider="gemini" at the tail AFTER AgentRouter and Groq (separate 14.4K RPD bucket).
    """
    mock_client = AsyncMock()
    mock_async_openai.return_value = mock_client

    ok_choice = MagicMock()
    ok_choice.message.content = "Groq fallback result"
    ok_choice.finish_reason = "stop"
    ok_completion = MagicMock()
    ok_completion.choices = [ok_choice]

    async def mock_create(**kwargs):
        if kwargs.get("model", "").startswith(("gemini-", "gemma-")):
            raise Exception("429 Too Many Requests")
        return ok_completion

    mock_client.chat.completions.create.side_effect = mock_create

    import summarize
    # Phase 1: Groq succeeds before gemma-4-* are reached -> all gemini-* models cooled, Groq answers,
    # and provider="gemini" is NOT prematurely halted so gemma-4-* stay available for separate quota.
    res = await summarize_text_with_hf("Prompt", "Text", model_preference="gemini")
    assert res == "Groq fallback result"
    assert summarize._model_cooldowns.get("gemini-3.5-flash-lite", 0) > time.time()
    assert summarize._model_cooldowns.get("gemini-helium", 0) > time.time()
    assert "gemini" not in summarize._provider_cooldowns

    # Phase 2: With Groq absent, cascade reaches gemma-4-31b-it / gemma-4-26b-a4b-it;
    # exhausting all 9 provider="gemini" models triggers the provider-wide cooldown.
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    with patch("summarize.groq_pool.get_all_active_tokens", return_value=[]):
        await summarize_text_with_hf("Prompt", "Text", model_preference="gemini")
    assert "gemini" in summarize._provider_cooldowns
    assert summarize._provider_cooldowns["gemini"] > time.time()


@pytest.mark.asyncio
async def test_call_gemini_native_rest_sends_block_none():
    """Verify _call_gemini_native_rest sends BLOCK_NONE safetySettings to Gemini API."""
    from summarize import _call_gemini_native_rest
    mock_http_client = AsyncMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": "Разъёб от Чеда без цензуры"}]
                },
                "finishReason": "STOP"
            }
        ]
    }
    mock_http_client.post.return_value = mock_resp

    text, finish = await _call_gemini_native_rest(
        http_client=mock_http_client,
        model_name="gemini-3.1-flash-lite",
        api_key="test-key",
        system_instruction="System instruction",
        user_text="User abusive text",
    )

    assert text == "Разъёб от Чеда без цензуры"
    assert finish == "stop"
    assert mock_http_client.post.called
    call_kwargs = mock_http_client.post.call_args[1]
    payload = call_kwargs["json"]
    assert "safetySettings" in payload
    # All safety thresholds must be BLOCK_NONE
    for setting in payload["safetySettings"]:
        assert setting["threshold"] == "BLOCK_NONE"

