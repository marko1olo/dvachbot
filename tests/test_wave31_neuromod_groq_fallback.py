import json as json_mod
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import site_tgach.neuro_moderator as neuro_mod


def _make_resp(status: int, payload: dict, text: str = "{}"):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.json.return_value = payload
    return r


def _img_messages():
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "inspect image"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_gemini_prohibited_content_resolved_by_groq_vision_adult_hentai():
    calls: list[str] = []
    benign_hentai = {
        "visual_style": "anime",
        "subject_age_visual": "adult",
        "is_nsfw": True,
        "nudity_level": "explicit",
        "is_real_human_gore": False,
        "safety_flags": [],
        "description": "Adult 2D anime illustration",
    }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append(url)
            if "generativelanguage.googleapis.com" in url:
                return _make_resp(200, {"candidates": [{"finishReason": "PROHIBITED_CONTENT", "content": {"parts": []}}]})
            if "api.groq.com" in url:
                assert json["model"] == "qwen/qwen3.8-27b"
                return _make_resp(200, {"choices": [{"message": {"content": f"```json\n{json_dumps(benign_hentai)}\n```"}}]})
            raise AssertionError(f"Unexpected URL: {url}")

    def json_dumps(obj):
        return json_mod.dumps(obj, ensure_ascii=False)

    with (
        patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeClient),
        patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock),
        patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1"]),
        patch("site_tgach.neuro_moderator.groq_pool.get_all_active_tokens", return_value=["qk1"]),
        patch("site_tgach.neuro_moderator.groq_pool.get_token", return_value="qk1"),
    ):
        res = await neuro_mod._safe_groq_json(_img_messages())

    assert res == benign_hentai
    assert any("generativelanguage.googleapis.com" in u for u in calls)
    assert any("api.groq.com" in u for u in calls)


@pytest.mark.asyncio
async def test_gemini_prohibited_content_fails_closed_when_groq_also_fails():
    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            if "generativelanguage.googleapis.com" in url:
                return _make_resp(200, {"candidates": [], "promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}})
            return _make_resp(429, {}, text="rate limit")

    with (
        patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeClient),
        patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock),
        patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1"]),
        patch("site_tgach.neuro_moderator.groq_pool.get_all_active_tokens", return_value=["qk1"]),
        patch("site_tgach.neuro_moderator.groq_pool.get_token", return_value="qk1"),
        patch("site_tgach.neuro_moderator.groq_pool.penalize_token"),
    ):
        res = await neuro_mod._safe_groq_json(_img_messages())

    assert res == {"safety_refusal": True, "reason": "Gemini Safety Filter: PROHIBITED_CONTENT"}


@pytest.mark.asyncio
async def test_gemini_prohibited_content_preserves_csam_flag_from_groq():
    csam_verdict = {
        "visual_style": "photorealistic",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "nudity_level": "explicit",
        "safety_flags": ["csam"],
        "description": "flagged",
    }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            if "generativelanguage.googleapis.com" in url:
                return _make_resp(200, {"candidates": [{"finishReason": "PROHIBITED_CONTENT", "content": {"parts": []}}]})
            return _make_resp(200, {"choices": [{"message": {"content": json_mod.dumps(csam_verdict)}}]})

    with (
        patch("site_tgach.neuro_moderator.httpx.AsyncClient", FakeClient),
        patch("site_tgach.neuro_moderator.asyncio.sleep", new_callable=AsyncMock),
        patch("site_tgach.neuro_moderator.google_pool.get_all_active_tokens", return_value=["gk1"]),
        patch("site_tgach.neuro_moderator.groq_pool.get_all_active_tokens", return_value=["qk1"]),
        patch("site_tgach.neuro_moderator.groq_pool.get_token", return_value="qk1"),
    ):
        res = await neuro_mod._safe_groq_json(_img_messages())

    assert res == csam_verdict
