# -*- coding: utf-8 -*-
"""Focused regression tests for Wave 2 LLM, token pool, vision, and moderation fixes."""

import json
import logging
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio

import site_tgach.neuro_moderator as neuro_mod
import site_tgach.neuro_poster as neuro_poster
import site_tgach.persona_bot as persona_bot
import site_tgach.vision as vision
import summarize
from common.token_pool import TokenRotator


@pytest_asyncio.fixture(autouse=True)
async def reset_wave2_state():
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    await summarize.close_shared_http_client()

    vision._GLOBAL_GEMINI_LAST_CALL = 0.0
    vision._GLOBAL_GROQ_LAST_CALL = 0.0
    vision._LAST_VISION_CALL_TIME.clear()
    vision._LAST_VISION_MODEL_CALL.clear()
    vision._MODEL_503_COOLDOWN.clear()
    vision._MODEL_404_COOLDOWN.clear()
    await vision.close_shared_vision_http_client()

    yield

    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()
    await summarize.close_shared_http_client()

    vision._GLOBAL_GEMINI_LAST_CALL = 0.0
    vision._GLOBAL_GROQ_LAST_CALL = 0.0
    vision._LAST_VISION_CALL_TIME.clear()
    vision._LAST_VISION_MODEL_CALL.clear()
    vision._MODEL_503_COOLDOWN.clear()
    vision._MODEL_404_COOLDOWN.clear()
    await vision.close_shared_vision_http_client()


@pytest.mark.asyncio
async def test_summarize_groq_tpd_scoped_per_key_model_no_global_provider_blackout():
    """TPD on one Groq org key cools only (groq, model, key) and advances to the next Groq key."""
    calls: list[tuple[str, str]] = []
    mock_client = AsyncMock()

    async def fake_create(**kwargs):
        api_key = mock_openai_cls.call_args.kwargs["api_key"]
        model = kwargs["model"]
        calls.append((api_key, model))
        if api_key == "gsk-org1":
            raise RuntimeError("Error code: 429 - Rate limit reached: tokens per day (TPD) exceeded")
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "Recovered on second Groq org"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = fake_create
    now_before = time.time()

    with patch("summarize.AsyncOpenAI", return_value=mock_client) as mock_openai_cls, \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["gsk-org1", "gsk-org2"]), \
         patch("summarize.groq_pool.penalize_token") as mock_penalize, \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Prompt", "Text dump", model_preference="groq")

    assert res == "Recovered on second Groq org"
    assert calls == [("gsk-org1", "qwen/qwen3.8-27b"), ("gsk-org2", "qwen/qwen3.8-27b")]
    assert "groq" not in summarize._provider_cooldowns
    assert summarize._key_model_cooldowns[("groq", "qwen/qwen3.8-27b", "gsk-org1")] >= now_before + 7100.0
    assert ("groq", "qwen/qwen3.8-27b", "gsk-org2") not in summarize._key_model_cooldowns
    mock_penalize.assert_called_once_with("gsk-org1", 7200.0, model="qwen/qwen3.8-27b")


@pytest.mark.asyncio
async def test_summarize_429_does_not_shorten_existing_404_sentinel():
    """A 120s 429 cooldown must not overwrite a longer 12h 404 sentinel in _key_cooldowns."""
    now_ts = time.time()
    sentinel_until = now_ts + 43200.0
    summarize._key_cooldowns[("groq", "gsk-1")] = sentinel_until
    summarize._key_model_cooldowns[("groq", "llama-3.3-70b-versatile", "gsk-1")] = sentinel_until

    mock_client = AsyncMock()

    async def fake_create(**kwargs):
        api_key = mock_openai_cls.call_args.kwargs["api_key"]
        if api_key == "gsk-1":
            raise RuntimeError("Error code: 429 - Rate limit reached")
        choice = MagicMock(finish_reason="stop")
        choice.message.content = "OK from key 2"
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = fake_create

    with patch("summarize.AsyncOpenAI", return_value=mock_client) as mock_openai_cls, \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["gsk-1", "gsk-2"]), \
         patch("summarize.groq_pool.penalize_token"), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize.summarize_text_with_hf("Prompt", "Text dump", model_preference="groq")

    assert res == "OK from key 2"
    assert summarize._key_cooldowns[("groq", "gsk-1")] >= sentinel_until
    assert summarize._filter_keys_for_model("groq", "llama-3.3-70b-versatile", ["gsk-1"], now_ts + 300.0) == []


def test_token_rotator_locked_cooldown_helpers_never_shorten():
    """TokenRotator keeps longer cooldowns and vision uses its locked public getter."""
    rot = TokenRotator("k1,k2", min_interval=0.0, name="TestRot")
    now_ts = time.time()

    rot.penalize_token("k1", 7200.0, model="m1")
    rot.penalize_token("k1", 30.0, model="m1")
    assert rot.get_token_cooldown_until("k1", model="m1") >= now_ts + 7100.0
    assert rot.is_token_on_cooldown("k1", model="m1") is True
    assert rot.is_token_on_cooldown("k1", model="m2") is False

    rot.penalize_token("k1", 900.0)
    rot.penalize_token("k1", 5.0)
    assert rot.get_token_cooldown_until("k1") >= now_ts + 850.0

    # Real TokenRotator path in vision must go through get_token_cooldown_until
    with patch.object(rot, "get_token_cooldown_until", wraps=rot.get_token_cooldown_until) as spy:
        cd = vision._get_pool_cooldown_until(rot, "k1", "m1")
        assert cd >= now_ts + 7100.0
        spy.assert_called_once_with("k1", model="m1")


@pytest.mark.asyncio
async def test_neuro_moderator_gemini_model_outermost_and_response_format_retry(caplog):
    """Gemini fallback uses native generateContent model-outermost/key-innermost, passes model= to penalize, and retries without responseMimeType on 400."""
    recorded: list[tuple[str, str, bool]] = []

    def make_resp(status: int, text: str, payload: dict | None = None):
        resp = MagicMock()
        resp.status_code = status
        resp.text = text
        resp.json.return_value = payload if payload is not None else {}
        return resp

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            auth = headers["x-goog-api-key"]
            model = url.split("/models/")[1].split(":")[0]
            gen_cfg = (json or {}).get("generationConfig", {})
            has_rf = "responseMimeType" in gen_cfg
            recorded.append((model, auth, has_rf))
            if model == "gemini-3.1-flash-lite":
                return make_resp(429, "Rate limit exceeded")
            if model == "gemini-3.5-flash-lite" and has_rf:
                return make_resp(400, "Unknown field responseMimeType is not supported")
            return make_resp(
                200,
                "{}",
                {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "parts": [
                                    {
                                        "text": '{"visual_style": "anime", "subject_age_visual": "adult", "is_nsfw": false}'
                                    }
                                ]
                            },
                        }
                    ]
                },
            )

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "check"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}},
            ],
        }
    ]

    with patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeClient), \
         patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock), \
         patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1", "gk2"]), \
         patch("site_tgach.neuro_moderator.google_pool.penalize_token") as mock_penalize, \
         caplog.at_level(logging.INFO, logger="neuro_mod"):
        res = await neuro_mod._safe_groq_json(messages)

    assert res == {"visual_style": "anime", "subject_age_visual": "adult", "is_nsfw": False}
    assert recorded == [
        ("gemini-3.1-flash-lite", "gk1", True),
        ("gemini-3.1-flash-lite", "gk2", True),
        ("gemini-3.5-flash-lite", "gk1", True),
        ("gemini-3.5-flash-lite", "gk1", False),
    ]
    assert mock_penalize.call_count == 2
    mock_penalize.assert_any_call("gk1", 120.0, model="gemini-3.1-flash-lite")
    mock_penalize.assert_any_call("gk2", 120.0, model="gemini-3.1-flash-lite")
    assert any("Succeeded via Gemini Vision fallback (gemini-3.5-flash-lite)" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_neuro_moderator_gemini_invalid_json_logs_warning_not_success(caplog):
    """Invalid, empty, or non-dict JSON from Gemini logs WARNING and never logs success."""
    bad_payloads = ["not json at all", "{}", "[1, 2, 3]"]
    idx = {"i": 0}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            content = bad_payloads[min(idx["i"], len(bad_payloads) - 1)]
            idx["i"] += 1
            resp = MagicMock()
            resp.status_code = 200
            resp.text = content
            resp.json.return_value = {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": content}]}}]
            }
            return resp

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "check"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}},
            ],
        }
    ]

    with patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeClient), \
         patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock), \
         patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1"]), \
         caplog.at_level(logging.INFO, logger="neuro_mod"):
        res = await neuro_mod._safe_groq_json(messages)

    assert res is None
    assert not any("Succeeded via Gemini Vision fallback" in r.message for r in caplog.records)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Gemini Vision fallback" in r.message]
    assert len(warnings) >= 3


@pytest.mark.asyncio
async def test_vision_site_cascade_demotes_37_flash_and_reuses_http_client():
    """SITE cascade tries Groq qwen before degraded gemini-3.7-flash, and shared HTTP client is reused per loop."""
    c1 = vision.get_shared_vision_http_client()
    c2 = vision.get_shared_vision_http_client()
    assert c1 is c2
    await vision.close_shared_vision_http_client()
    c3 = vision.get_shared_vision_http_client()
    assert c3 is not c1

    order: list[str] = []

    async def fake_gemini(http_client, model_name, **kwargs):
        order.append(model_name)
        raise RuntimeError("503 service unavailable")

    mock_client = AsyncMock()

    async def fake_groq_create(**kwargs):
        order.append(kwargs["model"])
        choice = MagicMock(finish_reason="stop")
        choice.message.content = json.dumps({"tags": "cat, photo", "description": "Кот."})
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = fake_groq_create

    with patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpg", None)), \
         patch("site_tgach.vision._call_gemini_native", side_effect=fake_gemini), \
         patch("site_tgach.vision.AsyncOpenAI", return_value=mock_client), \
         patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["gk1"]), \
         patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=["gsk1"]):
        res = await vision.describe_image("/dummy/cat.jpg", source="SITE")

    assert json.loads(res)["tags"] == "cat, photo"
    assert order == [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "qwen/qwen3.8-27b",
    ]
    assert "gemini-3.7-flash" not in order


@pytest.mark.asyncio
async def test_vision_tpd_regex_is_anchored_and_passes_model_to_penalize():
    """Substring 'tpd' inside another word does not trigger TPD; real TPD penalizes with model=."""
    mock_client = AsyncMock()
    mock_client.chat.completions.create.side_effect = Exception("network error from httpd proxy")

    with patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpg", None)), \
         patch("site_tgach.vision.AsyncOpenAI", return_value=mock_client), \
         patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=[]), \
         patch("site_tgach.vision.groq_pool") as mock_groq_pool:
        mock_groq_pool.get_all_active_tokens.return_value = ["gsk1"]
        mock_groq_pool._cooldown_until = {}
        await vision.describe_image("/dummy/img.jpg", source="TAGGER")
        mock_groq_pool.penalize_token.assert_not_called()

    mock_client2 = AsyncMock()
    mock_client2.chat.completions.create.side_effect = Exception("429 rate limit: tpd exceeded, try again in 1m")

    with patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpg", None)), \
         patch("site_tgach.vision.AsyncOpenAI", return_value=mock_client2), \
         patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=[]), \
         patch("site_tgach.vision.groq_pool") as mock_groq_pool2:
        mock_groq_pool2.get_all_active_tokens.return_value = ["gsk1"]
        mock_groq_pool2._cooldown_until = {}
        await vision.describe_image("/dummy/img.jpg", source="TAGGER")
        mock_groq_pool2.penalize_token.assert_called_once()
        assert mock_groq_pool2.penalize_token.call_args.kwargs["model"] == "qwen/qwen3.8-27b"


@pytest.mark.asyncio
async def test_neuro_poster_gemini_429_passes_model_to_penalize():
    """NeuroManager passes model=g_model when penalizing Gemini keys on 429."""
    mgr = neuro_poster.NeuroManager(bot=None)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "ocr"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}},
            ],
        }
    ]

    mock_429 = MagicMock()
    mock_429.status_code = 429
    mock_429.text = "quota exceeded"
    penalized: set[tuple[str, str | None]] = set()

    def fake_get_tokens(model=None):
        if ("gk1", model) in penalized or ("gk1", None) in penalized:
            return []
        return ["gk1"]

    def fake_penalize(key, duration, model=None):
        penalized.add((key, model))

    with patch("site_tgach.neuro_poster.google_pool.get_all_active_tokens", side_effect=fake_get_tokens), \
         patch("site_tgach.neuro_poster.google_pool.penalize_token", side_effect=fake_penalize) as mock_penalize, \
         patch("site_tgach.neuro_poster.httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_429):
        res = await mgr._safe_api_call(messages, max_tokens=50, temperature=0.1)

    assert res is None
    assert mock_penalize.call_count >= 1
    assert mock_penalize.call_args_list[0].args == ("gk1", 120.0)
    assert mock_penalize.call_args_list[0].kwargs == {"model": "gemini-3.1-flash-lite"}
    assert all(c.kwargs.get("model") for c in mock_penalize.call_args_list)


@pytest.mark.asyncio
async def test_persona_bot_generate_anon_reply_enforces_domain_isolation():
    """Orphaned site_tgach/persona_bot.py must fail loudly instead of importing ai_manager."""
    had_ai_manager = "ai_manager" in sys.modules
    with pytest.raises(RuntimeError, match="domain isolation"):
        await persona_bot.generate_anon_reply("ctx", "target")
    if not had_ai_manager:
        assert "ai_manager" not in sys.modules
