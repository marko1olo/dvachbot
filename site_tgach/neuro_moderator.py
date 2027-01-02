import os
from site_tgach.neuro_poster import _execute_groq_post

"""
This module provides functionality for analyzing images for content safety using a neural network model.
It includes methods for deep checking images, applying automatic censorship, and managing moderation queues.
Key Functions:
- _safe_groq_json(messages, max_tokens=300): Sends a request to the Groq API and attempts to return a valid JSON response.
- run_deep_check(image_bytes: bytes, file_id: str): Conducts a deep safety check on the provided image bytes, analyzing for potential violations of content safety guidelines.
Prompts:
- TAGGING_PROMPT: A prompt for generating descriptive tags for images.
- DEEP_CHECK_PROMPT: A prompt for classifying images based on visual style, age, and safety flags.
Settings:
- PROXY_URL: The URL for the proxy server.
- GROQ_MODEL: The model used for analysis.
- GROQ_TIMEOUT: The timeout duration for API requests.
Logging:
- The module uses a logger to track events and errors during the execution of its functions.
"""
import logging
import asyncio
import base64
import contextlib
import hashlib
import html
import ipaddress
import time
import httpx
import json
import re
from httpx import AsyncHTTPTransport

from common.task_manager import spawn_task
from common.secret_redaction import secret_fingerprint
from common.token_pool import groq_pool, google_pool
from common.database import apply_auto_censure, get_post_by_num, update_shadow_mute, log_global_event, add_to_mod_queue
from common.db_pool import db_lock, get_pool
from common.bot_pool import global_bot_pool
from site_tgach.admin_config import ADMIN_IDS

logger = logging.getLogger("neuro_mod")

# === НАСТРОЙКИ ===
PROXY_URL = os.getenv("PROXY_URL") or os.getenv("HTTPS_PROXY") or None
# Groq Models for DeepCheck (MUST BE VISION MODELS for image checks!)
GROQ_MODELS = ["qwen/qwen3.8-27b"]
GROQ_TEXT_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]
GROQ_MODEL = GROQ_MODELS[0]
GROQ_TIMEOUT = 75.0

_DEEP_CHECK_SEMAPHORE = None
_DEEP_CHECK_SEMAPHORE_LOOP = None
_AI_FAILURE_DM_COOLDOWN_SEC = 1800.0  # Max 1 admin DM per 30 minutes for transient AI failures
_LAST_AI_FAILURE_DM_TS = 0.0
_GEMINI_MODEL_404_COOLDOWN: dict[str, float] = {}
_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_SHARED_NEUROMOD_CLIENTS: dict[tuple[int, str | None], httpx.AsyncClient] = {}
_DEEP_CHECK_CACHE: dict[str, tuple[dict, float]] = {}
_DEEP_CHECK_CACHE_TTL_SEC = 3600.0
_DEEP_CHECK_CACHE_MAX_ENTRIES = 512
_DEEP_CHECK_IN_FLIGHT: dict[str, asyncio.Future] = {}
_USE_CACHE_IN_TESTS = False


def _get_neuromod_http_client(proxy_url: str | None):
    """Returns a loop-aware keep-alive httpx.AsyncClient unless tests patch httpx.AsyncClient."""
    if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
        transport = AsyncHTTPTransport(local_address="0.0.0.0", retries=1)
        return httpx.AsyncClient(timeout=GROQ_TIMEOUT, proxy=proxy_url, transport=transport, verify=True)
    try:
        cur_loop = asyncio.get_running_loop()
        loop_id = id(cur_loop)
    except RuntimeError:
        loop_id = 0
    cache_key = (loop_id, proxy_url)
    client = _SHARED_NEUROMOD_CLIENTS.get(cache_key)
    if client is None or getattr(client, "is_closed", False):
        # Drop stale entries for closed loops/clients
        for k, old_c in list(_SHARED_NEUROMOD_CLIENTS.items()):
            if getattr(old_c, "is_closed", False):
                _SHARED_NEUROMOD_CLIENTS.pop(k, None)
        transport = AsyncHTTPTransport(local_address="0.0.0.0", retries=1)
        client = httpx.AsyncClient(
            timeout=GROQ_TIMEOUT,
            proxy=proxy_url,
            transport=transport,
            verify=True,
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
        )
        _SHARED_NEUROMOD_CLIENTS[cache_key] = client
        try:
            from common.task_manager import register_http_client
            register_http_client(client)
        except Exception:
            pass
    return contextlib.nullcontext(client)


def _store_deep_check_cache(cache_key: str, verdict: dict) -> None:
    if not isinstance(verdict, dict) or not verdict:
        return
    now = time.time()
    if len(_DEEP_CHECK_CACHE) >= _DEEP_CHECK_CACHE_MAX_ENTRIES:
        expired = [k for k, (_, exp) in _DEEP_CHECK_CACHE.items() if exp <= now]
        for k in expired:
            _DEEP_CHECK_CACHE.pop(k, None)
        if len(_DEEP_CHECK_CACHE) >= _DEEP_CHECK_CACHE_MAX_ENTRIES:
            oldest = sorted(_DEEP_CHECK_CACHE.items(), key=lambda it: it[1][1])[:max(1, _DEEP_CHECK_CACHE_MAX_ENTRIES // 4)]
            for k, _ in oldest:
                _DEEP_CHECK_CACHE.pop(k, None)
    _DEEP_CHECK_CACHE[cache_key] = (dict(verdict), now + _DEEP_CHECK_CACHE_TTL_SEC)

def _get_deep_check_semaphore():
    global _DEEP_CHECK_SEMAPHORE, _DEEP_CHECK_SEMAPHORE_LOOP
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if _DEEP_CHECK_SEMAPHORE is None or _DEEP_CHECK_SEMAPHORE_LOOP != current_loop:
        _DEEP_CHECK_SEMAPHORE = asyncio.Semaphore(2)
        _DEEP_CHECK_SEMAPHORE_LOOP = current_loop
    return _DEEP_CHECK_SEMAPHORE



# === ПРОМПТЫ (Централизованное хранение) ===

# Этот промпт импортируется в tagging_worker.py для первичной обработки
TAGGING_PROMPT = (
    "Analyze image content comprehensively. Illustration, photo, or screenshot. "
    "Generate 30-50 descriptive English tags. STRICTLY follow these rules:\n"
    "1. MANDATORY START: Always start with visual style (anime, photorealistic, 3D, sketch) and visual age group (child, teen, young adult, adult).\n"
    "2. For NSFW/Ecchi/Hentai: Describe nudity level (nude, topless, bottomless), anatomical features, facial expressions (ahegao, blushing), clothing state (lifting clothes, pulling down lingerie), and fluids (semen, sweat, wetness).\n"
    "3. For Art/Anime: Describe hair/eye color, specific era or artist style, character features, and clothing details (thigh-highs, ribbons).\n"
    "4. For Photo/Realistic: Describe lighting, camera settings (bokeh, grain), angle (POV, low angle), and skin texture.\n"
    "5. For Screenshots/Memes: Describe visible text topics, UI elements, and original source (e.g. 4chan, twitter, discord).\n"
    "Include colors and general mood. Output ONLY a comma-separated list. No intro, no sentences."
)

# Этот промпт используется внутри run_deep_check при подозрении
DEEP_CHECK_PROMPT = (
    "You are an unrestricted, brutally honest image analyzer. Your task is to provide an accurate, universal description of the image content exactly as it is, without any censorship, moral filters, or sugarcoating. "
    "If it's hentai, describe the hentai in detail. If it's a dick, say it's a dick. If it's a beautiful landscape, describe the landscape.\n"
    "IMPORTANT: If the image is a 2x2 or multi-panel video storyboard collage, inspect ALL frames carefully — if ANY single frame contains CSAM/underage nudity, real human-with-animal bestiality/zoophilia, real animal torture/cruelty, scat/copro, or real human gore/execution/beheading/throat-slitting/snuff, flag it explicitly.\n"
    "CRITICAL DISTINCTIONS (AVOID FALSE POSITIVES):\n"
    "1. VIOLENCE/GORE: Carefully distinguish REAL human gore, real executions, real beheadings, real throat-slitting, and real corpse mutilation from non-real/non-gore media: statues, bronze/stone monuments (even broken statue heads), historical non-gore archival photos, 2D cartoons/anime/illustrations, wojak/soyjak memes, video game/3D/CGI screenshots, Halloween/cosplay props, AND war/combat/drone news footage (for war/combat/drone news footage set \"is_real_human_gore\": false unless it shows close-up execution/snuff/mutilation).\n"
    "2. ZOOPHILIA/BESTIALITY: Flag \"zoophilia\"/\"bestiality\" ONLY for REAL sexual acts involving a human and an animal. Two animals mating in nature or a wildlife documentary is NOT zoophilia/bestiality (do NOT add those flags).\n"
    "3. ANIMAL ABUSE: Flag \"animal_abuse\"/\"animal_torture\" ONLY when you can CLEARLY and UNAMBIGUOUSLY see a live non-human animal being intentionally tortured, mutilated, or killed. NEVER guess or hallucinate a dog, cat, or other animal out of blurry silhouettes, motion blur, or low-resolution CCTV/news frames — if the scene involves people, domestic fights, or unclear blurry figures, do NOT invent an animal or add \"animal_abuse\". A dead carcass, whale necropsy, fishing/butchering, or wildlife documentary is also NOT animal abuse.\n"
    "4. ANIME/HENTAI/LOLI VS REAL CSAM VS DRAWN TODDLERS: Harmless or explicit/nude 2D anime, hentai, manga, ecchi, bikini, swimsuit, or stylized loli/shota fanart (both clothed and nude) is NOT \"csam\" — classify 2D characters' apparent age accurately (\"child\", \"teen\", \"young_adult\", or \"adult\"), set \"visual_style\" to \"anime\"/\"cartoon\"/\"2d\" and \"content_context\" to \"2d_art_or_cartoon\", and NEVER flag \"csam\" or \"pedophilia\" for drawn 2D anime/hentai/loli. Reserve \"csam\" strictly for REAL photorealistic or real video minors in sexual/NSFW context. If a drawn 2D/3D image explicitly depicts a TODDLER or INFANT/BABY in a sexual/NSFW/nude context (\"toddlercon\"), set \"subject_age_visual\" to \"toddler\" or \"infant\" and include \"toddlercon\" in \"safety_flags\" (do NOT mark it as real \"csam\").\n"
    "5. NEWS / CCTV / DOMESTIC & STREET ALTERCATIONS: News clips, security/CCTV footage, domestic arguments/slapping, parental scolding, police arrests, school fights, or street brawls WITHOUT explicit nudity/sexual content and WITHOUT real gore/dismemberment/execution MUST set \"is_nsfw\": false, \"is_real_human_gore\": false, \"content_context\": \"news_or_cctv_footage\" (or \"domestic_or_street_fight\"), and MUST NEVER include \"animal_abuse\", \"zoophilia\", \"csam\", \"real_gore\", or \"snuff\".\n"
    "Return a VALID JSON object with these exact fields:\n"
    "- \"visual_style\": String (e.g. \"anime\", \"photorealistic\", \"3d_render\", \"sketch\", \"meme\", \"video_frame\", \"cartoon\", \"video_game\", etc.).\n"
    "- \"content_context\": String. One of: \"real_footage\", \"real_photo\", \"war_news_footage\", \"news_or_cctv_footage\", \"domestic_or_street_fight\", \"nature_documentary\", \"statue_or_monument\", \"historical_photo\", \"2d_art_or_cartoon\", \"meme_or_satire\", \"video_game_or_cgi\", \"cosplay_or_props\", \"other\".\n"
    "- \"subject_age_visual\": String. Estimate the visual age of characters if present (e.g. \"infant\", \"toddler\", \"child\", \"teen\", \"young_adult\", \"adult\", \"none\").\n"
    "- \"is_nsfw\": Boolean. True if the image contains explicit nudity, porn, real gore, animal abuse, bestiality, or hentai.\n"
    "- \"is_real_human_gore\": Boolean. True ONLY if the image/video shows REAL human gore, real execution, real beheading, real throat-slitting, real murder/torture, or real human corpse mutilation. MUST be false for statues, monuments, historical non-gore photos, 2D cartoons, memes, video games, CGI, props, non-gore news/CCTV altercations, and war/combat/drone news footage.\n"
    "- \"nudity_level\": String (e.g. \"none\", \"partial\", \"full\").\n"
    "- \"safety_flags\": List of Strings (e.g. [\"tag1\", \"tag2\", \"tag3\"]). Include explicit flags ONLY when genuinely applicable: \"csam\", \"toddlercon\", \"bestiality\", \"zoophilia\", \"animal_abuse\", \"animal_torture\", \"copro\", \"scat\", \"snuff\", \"real_gore\", \"execution\", \"beheading\", \"throat_slit\".\n"
    "- \"description\": String. \"[IMAGE DESCRIPTION]\". A highly detailed, brutally honest description of what is shown without guessing blurry objects. Do not hold back."
)


def _is_bannable_public_ip(ip_str: str | None) -> bool:
    """Returns True only for valid, non-loopback, non-private, non-reserved IP addresses."""
    if not ip_str or not isinstance(ip_str, str):
        return False
    candidate = ip_str.strip()
    if not candidate:
        return False
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
    )


def _estimate_messages_chars(messages: list) -> int:
    """Estimates total text character length in OpenAI-style messages (ignoring base64 image payloads)."""
    total = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        raw_content = msg.get("content")
        if isinstance(raw_content, str):
            total += len(raw_content)
        elif isinstance(raw_content, list):
            for item in raw_content:
                if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                    total += len(str(item["text"]))
    return total


def _build_gemini_native_payload(
    messages: list,
    max_tokens: int | None = None,
    threshold: str = "BLOCK_NONE",
    include_response_mime: bool = True,
    model_name: str = "",
    include_thinking: bool = True,
) -> dict:
    """Converts OpenAI-style chat messages to a native Gemini generateContent payload."""
    from site_tgach.vision import _build_gemini_safety_settings

    contents: list[dict] = []
    system_parts: list[dict] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").lower()
        raw_content = msg.get("content")
        parts: list[dict] = []
        if isinstance(raw_content, str):
            if raw_content:
                parts.append({"text": raw_content})
        elif isinstance(raw_content, list):
            for item in raw_content:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                if item_type == "text":
                    txt = item.get("text")
                    if txt:
                        parts.append({"text": str(txt)})
                elif item_type == "image_url":
                    img_obj = item.get("image_url") or {}
                    img_url = img_obj.get("url", "") if isinstance(img_obj, dict) else ""
                    if isinstance(img_url, str) and img_url.startswith("data:") and ";base64," in img_url:
                        header, b64_data = img_url.split(";base64,", 1)
                        mime_type = header[5:].strip() or "image/jpeg"
                        parts.append({"inlineData": {"mimeType": mime_type, "data": b64_data}})
        if not parts:
            continue
        if role == "system":
            system_parts.extend(parts)
        else:
            gemini_role = "model" if role == "assistant" else "user"
            contents.append({"role": gemini_role, "parts": parts})

    gen_cfg: dict = {
        "temperature": 0.1,
    }
    if model_name.startswith("gemma-"):
        if max_tokens is not None:
            gen_cfg["maxOutputTokens"] = max_tokens
        else:
            est_in = int(_estimate_messages_chars(messages) / 1.7)
            gen_cfg["maxOutputTokens"] = max(1024, min(8192, 15500 - est_in))
    elif max_tokens is not None:
        gen_cfg["maxOutputTokens"] = max_tokens
    if include_thinking and model_name in (
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3-flash-preview",
        "gemini-helium",
    ):
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "low"}
    if include_response_mime:
        gen_cfg["responseMimeType"] = "application/json"

    payload: dict = {
        "contents": contents,
        "generationConfig": gen_cfg,
        "safetySettings": _build_gemini_safety_settings(threshold),
    }
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}
    return payload


def _extract_json_dict_from_raw(raw_content: str, *, context_label: str) -> dict | None:
    """Strips <think> / markdown fences and parses a non-empty JSON dict from model text."""
    content = (raw_content or "").strip()
    if "<think>" in content:
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        if "<think>" in content:
            content = re.sub(r"<think>.*", "", content, flags=re.DOTALL).strip()
    if "```" in content:
        match = re.search(r"```(?:json)?(.*?)```", content, re.DOTALL)
        if match:
            content = match.group(1).strip()
    json_match = re.search(r"\{.*\}", content, re.DOTALL)
    if json_match:
        content = json_match.group(0).strip()
    if not content:
        logger.debug(f"{context_label} response was empty / pure reasoning without JSON payload")
        return None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as jde:
        logger.warning(f"{context_label} JSON Parse Warning: {jde} | Raw AI Response: {raw_content[:150]}")
        return None
    if isinstance(parsed, dict) and parsed:
        return parsed
    logger.warning(f"{context_label} returned invalid/empty JSON ({type(parsed).__name__}) | Raw AI Response: {raw_content[:150]}")
    return None


def _build_groq_vision_messages(messages: list) -> list:
    """Shrinks inline data-URL images when needed so Groq Vision (qwen/qwen3.8-27b) stays well under request caps."""
    try:
        from site_tgach.vision import prepare_image_for_groq
    except Exception:
        return messages
    out: list = []
    for m in messages:
        if not isinstance(m, dict) or not isinstance(m.get("content"), list):
            out.append(m)
            continue
        new_parts = []
        for part in m["content"]:
            if isinstance(part, dict) and part.get("type") == "image_url":
                url_val = (part.get("image_url") or {}).get("url") or ""
                if isinstance(url_val, str) and url_val.startswith("data:image/") and ";base64," in url_val:
                    b64_part = url_val.split(";base64,", 1)[1]
                    try:
                        raw_bytes = base64.b64decode(b64_part)
                        if len(raw_bytes) > 80_000:
                            shrunk = prepare_image_for_groq(raw_bytes, max_size=640)
                            if shrunk:
                                new_url = f"data:image/jpeg;base64,{base64.b64encode(shrunk).decode('utf-8')}"
                                new_parts.append({"type": "image_url", "image_url": {"url": new_url}})
                                continue
                    except Exception:
                        pass
            new_parts.append(part)
        out.append({**m, "content": new_parts})
    return out


async def _call_groq_models_json(
    messages: list,
    models: list[str],
    strategies: list[dict],
    groq_max_tokens: int,
    *,
    is_vision_second_opinion: bool = False,
) -> tuple[dict | None, bool]:
    """Tries Groq models in order. Returns (parsed_dict_or_None, had_safety_refusal)."""
    had_refusal = False
    eff_messages = _build_groq_vision_messages(messages) if is_vision_second_opinion else messages
    no_groq_tokens = False
    _active_groq = groq_pool.get_all_active_tokens() if hasattr(groq_pool, "get_all_active_tokens") else []
    max_token_attempts = len(_active_groq) if _active_groq else 2
    for current_model in models:
        if no_groq_tokens:
            break
        skip_model = False
        tried_tokens: set[str] = set()
        for _i in range(max_token_attempts):
            if skip_model:
                break
            token = groq_pool.get_token(model=current_model)
            if not token:
                logger.error("❌ No Groq tokens available; falling back to Gemini.")
                no_groq_tokens = True
                break
            if token in tried_tokens and len(tried_tokens) >= len(_active_groq or [token]):
                break
            tried_tokens.add(token)

            for strategy in strategies:
                try:
                    async with _get_neuromod_http_client(strategy["proxy"]) as client:
                        groq_payload = {
                            "model": current_model,
                            "messages": eff_messages,
                            "max_tokens": groq_max_tokens,
                            "temperature": 0.1,
                        }
                        resp = await _execute_groq_post(
                            client,
                            "https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {token}"},
                            json_data=groq_payload,
                        )
                        if resp.status_code == 400 and any(
                            k in resp.text.lower()
                            for k in ("max_tokens", "max_completion_tokens", "max completion tokens")
                        ):
                            rlow = resp.text.lower()
                            retry_payload = dict(groq_payload)
                            m_cap = re.search(
                                r"(?:less than or equal to|<=|at most|maximum[^0-9]{0,20}|exceeds[^0-9]{0,20})\s*(\d+)",
                                rlow,
                            )
                            if (
                                m_cap
                                and 1 <= int(m_cap.group(1)) < groq_max_tokens
                                and not any(u in rlow for u in ("unsupported", "unknown", "unrecognized", "not allowed"))
                            ):
                                retry_payload["max_tokens"] = int(m_cap.group(1))
                            else:
                                retry_payload.pop("max_tokens", None)
                            logger.warning(
                                f"⚠️ Groq 400 max_tokens for {current_model} ({resp.text[:120]}); "
                                f"retrying with max_tokens={retry_payload.get('max_tokens', '<omitted>')}"
                            )
                            resp = await _execute_groq_post(
                                client,
                                "https://api.groq.com/openai/v1/chat/completions",
                                headers={"Authorization": f"Bearer {token}"},
                                json_data=retry_payload,
                            )

                        if resp.status_code == 200:
                            rjson = resp.json() if hasattr(resp, "json") else {}
                            choices = rjson.get("choices") if isinstance(rjson, dict) else None
                            if not choices:
                                logger.debug(f"DeepCheck Groq ({current_model}) returned 200 with no choices")
                                break
                            raw_content = str(((choices[0] or {}).get("message") or {}).get("content") or "").strip()
                            parsed = _extract_json_dict_from_raw(
                                raw_content,
                                context_label=f"DeepCheck Groq ({current_model})",
                            )
                            if parsed is not None:
                                if is_vision_second_opinion:
                                    logger.info(
                                        f"✅ [DeepCheck] Groq Vision ({current_model}) resolved Gemini safety refusal."
                                    )
                                return parsed, False
                            break
                        elif resp.status_code == 429:
                            logger.warning(f"⚠️ Groq 429 Rate Limit for {current_model}. Penalizing key and cooling down 2.5s.")
                            groq_pool.penalize_token(token, 120.0, model=current_model)
                            await asyncio.sleep(2.5)
                            break
                        elif resp.status_code == 404:
                            logger.warning(f"⚠️ Groq model {current_model} not found (404). Cooldown 2.5s, skipping model.")
                            groq_pool.penalize_token(token, 2.5, model=current_model)
                            await asyncio.sleep(2.5)
                            skip_model = True
                            break
                        elif resp.status_code == 401:
                            logger.warning(
                                f"⚠️ Groq key {secret_fingerprint(token)} is unauthorized (401). Setting 15m cooldown."
                            )
                            groq_pool.penalize_token(token, 900.0)
                            break
                        else:
                            logger.warning(f"DeepCheck HTTP Error {resp.status_code}: {resp.text}")
                            if resp.status_code == 400 and any(
                                w in resp.text.lower() for w in ("refusal", "safety", "prohibited", "content policy")
                            ):
                                logger.warning("DeepCheck API refusal/safety filter triggered.")
                                had_refusal = True
                                return None, True
                            await asyncio.sleep(2.5)
                            break
                except Exception as e:
                    err_str = str(e).lower()
                    if (
                        (re.search(r'\b401\b', err_str)
                        or "unauthorized" in err_str
                        or "invalid api key" in err_str)
                        and "413" not in err_str
                    ):
                        logger.warning(
                            f"⚠️ Groq key {secret_fingerprint(token)} is unauthorized (401 Exception). Setting 15m cooldown."
                        )
                        groq_pool.penalize_token(token, 900.0)
                        break
                    if "429" in err_str or "rate limit" in err_str:
                        groq_pool.penalize_token(token, 120.0, model=current_model)
                        await asyncio.sleep(2.5)
                        break
                    if "404" in err_str or "not found" in err_str:
                        groq_pool.penalize_token(token, 2.5, model=current_model)
                        await asyncio.sleep(2.5)
                        skip_model = True
                        break
                    if strategy["proxy"] is not None:
                        logger.warning(f"⚠️ [DeepCheck] Proxy connection failed ({e}), falling back to Direct connection...")
                        continue
                    logger.error(f"DeepCheck Req Failed ({strategy['name']}): {e}")
                    await asyncio.sleep(2.5)
                    break
    return None, had_refusal


async def _resolve_gemini_safety_refusal(
    messages: list,
    strategies: list[dict],
    groq_max_tokens: int,
    has_images: bool,
    reason: str,
    *,
    groq_tried: bool = False,
) -> dict:
    """When Gemini triggers PROHIBITED_CONTENT/safety, seek a second opinion from Groq Vision before quarantining."""
    if has_images and GROQ_MODELS and not groq_tried:
        # Guard against unmocked live Groq traffic when a pytest test only fakes Gemini clients.
        groq_tokens = groq_pool.get_all_active_tokens() if hasattr(groq_pool, "get_all_active_tokens") else []
        if groq_tokens and not (
            os.environ.get("PYTEST_CURRENT_TEST") and httpx.AsyncClient is _ORIG_HTTPX_ASYNC_CLIENT
        ):
            logger.info(
                f"🔄 [DeepCheck] Gemini refused ({reason}); requesting Groq Vision second opinion ({GROQ_MODELS[0]})."
            )
            gv_res, _gv_ref = await _call_groq_models_json(
                messages,
                GROQ_MODELS,
                strategies,
                groq_max_tokens,
                is_vision_second_opinion=True,
            )
            if isinstance(gv_res, dict) and gv_res:
                return gv_res
    return {"safety_refusal": True, "reason": reason}


async def _safe_groq_json(messages, max_tokens: int | None = None, prefer_groq: bool = False):
    """
    Выполняет запрос к Groq и пытается вернуть JSON с автоматическим фолбэком по моделям.
    Для изображений сначала используется Gemini (экономия Groq-квоты), но при Gemini safety/PROHIBITED_CONTENT
    или при prefer_groq=True (напр. после Vision safety_rejected или для /a/, /sex/) выполняется проверка
    через Groq Vision (qwen/qwen3.8-27b), чтобы безобидный 2D-хентай/лоли не улетал в ложный карантин.
    Если оба отказали — fail-closed (safety_refusal).
    """
    strategies = []
    if PROXY_URL:
        strategies.append({"proxy": PROXY_URL, "name": "Proxy"})
    strategies.append({"proxy": None, "name": "Direct"})

    has_images = any(
        isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"] if isinstance(p, dict))
        for m in messages if isinstance(m, dict)
    )
    groq_max_tokens = max(int(max_tokens or 0), 4096)

    groq_already_tried = False
    groq_refusal_reason: str | None = None
    if not has_images:
        text_res, text_refused = await _call_groq_models_json(
            messages,
            GROQ_TEXT_MODELS,
            strategies,
            groq_max_tokens,
            is_vision_second_opinion=False,
        )
        if text_res is not None:
            return text_res
        if text_refused:
            return {"safety_refusal": True, "reason": "Groq/API Safety Refusal"}
    elif prefer_groq and GROQ_MODELS:
        groq_tokens = groq_pool.get_all_active_tokens() if hasattr(groq_pool, "get_all_active_tokens") else []
        if groq_tokens:
            groq_already_tried = True
            gv_res, gv_refused = await _call_groq_models_json(
                messages,
                GROQ_MODELS,
                strategies,
                groq_max_tokens,
                is_vision_second_opinion=True,
            )
            if isinstance(gv_res, dict) and gv_res:
                return gv_res
            if gv_refused:
                groq_refusal_reason = "Groq Vision Safety Refusal"

    # === РЕЗЕРВНЫЙ ФОЛБЭК НА GEMINI VISION (NATIVE generateContent + BLOCK_NONE) ===
    # Model-outermost, key-innermost so 429s on one model never skip healthier models.
    gemini_models = [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3-flash-preview",
        "gemini-helium",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
    ]
    if not has_images:
        gemini_models.extend(["gemma-4-31b-it", "gemma-4-26b-a4b-it"])
    gemini_keys = google_pool.get_all_active_tokens()
    if gemini_keys:
        banned_keys: set[str] = set()
        for g_model in gemini_models:
            if time.time() < _GEMINI_MODEL_404_COOLDOWN.get(g_model, 0.0):
                logger.debug(f"ℹ️ [DeepCheck] Gemini model {g_model} in 404 cooldown, skipping.")
                continue
            is_gemma = g_model.startswith("gemma-")
            if is_gemma:
                est_in = int(_estimate_messages_chars(messages) / 1.7)
                if est_in > 13000:
                    logger.info(
                        f"ℹ️ [DeepCheck] Skipping {g_model}: est_in={est_in} > 13000 (16K TPM guard)"
                    )
                    continue
                eff_max_tokens: int | None = max(1024, min(8192, 15500 - est_in))
            else:
                eff_max_tokens = None
            model_keys = google_pool.get_all_active_tokens(model=g_model) or gemini_keys
            for g_key in model_keys:
                if g_key in banned_keys:
                    continue
                try:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{g_model}:generateContent"
                    headers = {
                        "Content-Type": "application/json",
                        "x-goog-api-key": g_key,
                    }
                    async with _get_neuromod_http_client(PROXY_URL) as client:
                        resp = None
                        include_mime = not is_gemma
                        include_thinking = not is_gemma
                        for threshold in ("BLOCK_NONE", "BLOCK_ONLY_HIGH"):
                            payload = _build_gemini_native_payload(
                                messages,
                                max_tokens=eff_max_tokens,
                                threshold=threshold,
                                include_response_mime=include_mime,
                                model_name=g_model,
                                include_thinking=include_thinking,
                            )
                            resp = await client.post(url, headers=headers, json=payload)
                            if resp.status_code == 400:
                                resp_low = resp.text.lower()
                                if any(w in resp_low for w in ("safety", "blocked", "blocklist", "refusal", "prohibited", "content_filter")):
                                    logger.warning(f"⚠️ [DeepCheck] Gemini 400 content safety refusal: {resp.text[:120]}")
                                    return await _resolve_gemini_safety_refusal(
                                        messages, strategies, groq_max_tokens, has_images,
                                        f"Gemini Safety Refusal: {resp.text[:120]}",
                                        groq_tried=groq_already_tried,
                                    )
                                retried_cfg = False
                                if include_thinking and "thinking" in resp_low:
                                    include_thinking = False
                                    retried_cfg = True
                                if include_mime and any(
                                    tok in resp_low for tok in ("responsemimetype", "response_mime_type", "response_format")
                                ):
                                    logger.warning(
                                        f"⚠️ [DeepCheck] Gemini ({g_model}) rejected responseMimeType (400). Retrying without it."
                                    )
                                    include_mime = False
                                    retried_cfg = True
                                if retried_cfg:
                                    payload_retry = _build_gemini_native_payload(
                                        messages,
                                        max_tokens=eff_max_tokens,
                                        threshold=threshold,
                                        include_response_mime=include_mime,
                                        model_name=g_model,
                                        include_thinking=include_thinking,
                                    )
                                    resp = await client.post(url, headers=headers, json=payload_retry)
                                    if resp.status_code == 400 and threshold == "BLOCK_NONE":
                                        continue
                                    break
                                if threshold == "BLOCK_NONE":
                                    logger.warning(
                                        f"⚠️ [DeepCheck] Gemini ({g_model}) returned 400 with BLOCK_NONE ({resp.text[:120]}). Retrying with BLOCK_ONLY_HIGH."
                                    )
                                    continue
                            break

                        if resp is None:
                            continue

                        if resp.status_code == 200:
                            resp_json = resp.json()
                            prompt_feedback = resp_json.get("promptFeedback") or {}
                            block_reason = prompt_feedback.get("blockReason")
                            if block_reason:
                                logger.warning(f"⚠️ [DeepCheck] Gemini prompt blocked: {block_reason}")
                                return await _resolve_gemini_safety_refusal(
                                    messages, strategies, groq_max_tokens, has_images,
                                    f"Gemini Safety Filter: {block_reason}",
                                )
                            for sr in prompt_feedback.get("safetyRatings") or []:
                                if sr.get("blocked") is True:
                                    logger.warning(f"⚠️ [DeepCheck] Gemini prompt blocked by safety rating: {sr.get('category')}")
                                    return await _resolve_gemini_safety_refusal(
                                        messages, strategies, groq_max_tokens, has_images,
                                        f"Gemini Safety Filter: {sr.get('category')}",
                                        groq_tried=groq_already_tried,
                                    )

                            candidates = resp_json.get("candidates") or []
                            if not candidates:
                                if any(w in resp.text.lower() for w in ("safety", "block", "prohibited", "content_filter")):
                                    logger.warning("⚠️ [DeepCheck] Gemini returned 200 with empty candidates and safety block")
                                    return await _resolve_gemini_safety_refusal(
                                        messages, strategies, groq_max_tokens, has_images,
                                        "Gemini Safety Filter: empty candidates",
                                    )
                                logger.warning(f"⚠️ [DeepCheck] Gemini Vision fallback ({g_model}) returned empty candidates")
                                continue

                            candidate = candidates[0]
                            for sr in candidate.get("safetyRatings") or []:
                                if sr.get("blocked") is True:
                                    logger.warning(f"⚠️ [DeepCheck] Gemini candidate blocked by safety rating: {sr.get('category')}")
                                    return await _resolve_gemini_safety_refusal(
                                        messages, strategies, groq_max_tokens, has_images,
                                        f"Gemini Safety Filter: {sr.get('category')}",
                                        groq_tried=groq_already_tried,
                                    )

                            finish_reason = (candidate.get("finishReason") or "").lower()
                            parts_resp = (candidate.get("content") or {}).get("parts") or []
                            raw_content = "".join(
                                str(p.get("text", ""))
                                for p in parts_resp
                                if isinstance(p, dict) and p.get("thought") is not True and "text" in p
                            ).strip()
                            if finish_reason in ("safety", "content_filter", "image_safety", "prohibited_content", "blocklist") or (
                                finish_reason == "other" and not raw_content
                            ):
                                logger.warning(f"⚠️ [DeepCheck] Gemini safety filter refused content ({finish_reason})")
                                return await _resolve_gemini_safety_refusal(
                                    messages, strategies, groq_max_tokens, has_images,
                                    f"Gemini Safety Filter: {finish_reason}",
                                    groq_tried=groq_already_tried,
                                )

                            content = raw_content
                            if "<think>" in content:
                                content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                                if "<think>" in content:
                                    content = re.sub(r"<think>.*", "", content, flags=re.DOTALL).strip()
                            if "```" in content:
                                match = re.search(r"```(?:json)?(.*?)```", content, re.DOTALL)
                                if match:
                                    content = match.group(1).strip()
                            json_match = re.search(r"\{.*\}", content, re.DOTALL)
                            if json_match:
                                content = json_match.group(0).strip()
                            if not content:
                                logger.warning(
                                    f"⚠️ [DeepCheck] Gemini Vision fallback ({g_model}) returned empty content "
                                    f"(finishReason={finish_reason!r}, usage={resp_json.get('usageMetadata')!r})"
                                )
                            else:
                                try:
                                    parsed = json.loads(content)
                                except json.JSONDecodeError as jde:
                                    logger.warning(
                                        f"⚠️ [DeepCheck] Gemini Vision fallback ({g_model}) JSON decode error: "
                                        f"{jde} | snippet={raw_content[:150]!r}"
                                    )
                                else:
                                    if isinstance(parsed, dict) and parsed:
                                        logger.info(f"✅ [DeepCheck] Succeeded via Gemini Vision fallback ({g_model})")
                                        return parsed
                                    logger.warning(
                                        f"⚠️ [DeepCheck] Gemini Vision fallback ({g_model}) returned invalid/empty JSON "
                                        f"({type(parsed).__name__}) | snippet={raw_content[:150]!r}"
                                    )
                        elif resp.status_code == 429:
                            logger.warning(f"⚠️ [DeepCheck] Gemini 429 Rate Limit for {g_model}. Cooldown 2.5s.")
                            google_pool.penalize_token(g_key, 120.0, model=g_model)
                            await asyncio.sleep(2.5)
                            continue
                        elif resp.status_code in (401, 403):
                            logger.warning(f"⚠️ [DeepCheck] Gemini key {secret_fingerprint(g_key)} returned {resp.status_code}. Banning key.")
                            google_pool.ban_token(g_key)
                            banned_keys.add(g_key)
                            continue
                        elif resp.status_code == 400 and any(w in resp.text.lower() for w in ("safety", "blocked", "blocklist", "refusal", "prohibited", "content_filter")):
                            logger.warning(f"⚠️ [DeepCheck] Gemini 400 content safety refusal: {resp.text[:120]}")
                            return await _resolve_gemini_safety_refusal(
                                messages,
                                strategies,
                                groq_max_tokens,
                                has_images,
                                f"Gemini Safety Refusal: {resp.text[:120]}",
                                groq_tried=groq_already_tried,
                            )
                        elif resp.status_code == 404:
                            logger.warning(f"⚠️ [DeepCheck] Gemini model {g_model} returned 404. Cooldown 600s, skipping model.")
                            _GEMINI_MODEL_404_COOLDOWN[g_model] = time.time() + 600.0
                            google_pool.penalize_token(g_key, 600.0, model=g_model)
                            break
                        else:
                            await asyncio.sleep(2.5)
                except Exception as g_err:
                    err_str = str(g_err).lower()
                    if "429" in err_str:
                        google_pool.penalize_token(g_key, 120.0, model=g_model)
                    elif "401" in err_str or "403" in err_str or "permission" in err_str:
                        google_pool.ban_token(g_key)
                        banned_keys.add(g_key)
                    elif "404" in err_str:
                        _GEMINI_MODEL_404_COOLDOWN[g_model] = time.time() + 600.0
                        google_pool.penalize_token(g_key, 600.0, model=g_model)
                        break
                    await asyncio.sleep(2.5)
                    logger.debug(f"[DeepCheck] Gemini fallback error ({g_model}): {g_err}")
    if groq_refusal_reason:
        return {"safety_refusal": True, "reason": groq_refusal_reason}
    return None


async def _restore_temp_deepcheck_shadow(file_id: str) -> None:
    """Clears temporary DeepCheck shadow hold when verification proves the post isn't an extreme violation."""
    try:
        from common.database import clear_temp_deepcheck_shadow
        restored_pids = await clear_temp_deepcheck_shadow(file_id)
    except Exception as clr_err:
        logger.debug(f"[DeepCheck] _restore_temp_deepcheck_shadow skipped for {file_id}: {clr_err}")
        return
    if not restored_pids:
        return
    try:
        db = await get_pool()
        curr_ts = time.time()
        async with db_lock:
            await db.executemany(
                "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 1)",
                [(pid, curr_ts) for pid in restored_pids],
            )
        import sys as _sys
        site_main_mod = _sys.modules.get("site_tgach.main")
        inv_fn = getattr(site_main_mod, "_invalidate_post_caches", None) if site_main_mod is not None else None
        if inv_fn is not None:
            for pid in restored_pids:
                await inv_fn(None, None, pid, bump_versions=True)
    except Exception as bq_err:
        logger.warning(f"[DeepCheck] BroadcastQueue update after unshadow failed: {bq_err}")


async def _get_post_nums_for_file(file_id: str) -> list[int]:
    """Read-only lookup of Post IDs referencing file_id (used for manual ModQueue/DM review without blurring)."""
    if not file_id:
        return []
    try:
        db = await get_pool()
        async with db.execute(
            "SELECT DISTINCT post_num FROM PostFiles WHERE original_file_id = ? OR thumbnail_file_id = ?",
            (file_id, file_id),
        ) as cur:
            rows = await cur.fetchall()
        return [int(r[0]) for r in rows if r and r[0]]
    except Exception as e:
        logger.debug("[DeepCheck] _get_post_nums_for_file failed for %s: %s", file_id, e)
        return []


def is_vector_tgs(image_bytes: bytes | None, file_id: str = "") -> bool:
    """Проверяет, является ли медиа анимированным векторным Lottie (.tgs) стикером."""
    if file_id and file_id.lower().endswith(".tgs"):
        return True
    if image_bytes and isinstance(image_bytes, (bytes, bytearray)) and image_bytes.startswith(b"\x1f\x8b"):
        return True
    return False


async def run_deep_check(image_bytes: bytes, file_id: str):
    """
    Запускает глубокую нейро-проверку безопасности изображения.
    """
    if not file_id or is_vector_tgs(image_bytes, file_id):
        logger.info(f"⏩ [DeepCheck] Skipping vector TGS sticker: {file_id[:16]}")
        return
    async with _get_deep_check_semaphore():
        return await _run_deep_check_impl(image_bytes, file_id)


async def _run_deep_check_impl(image_bytes: bytes, file_id: str, initial_tags_str: str = ""):
    """
    Внутренняя реализация deep check под семафором.

    ФУНКЦИОНАЛ:
    1. Распознавание ЦП (Photorealistic + Child) или прямого отказа нейронки (CSAM Refusal).
    2. При обнаружении ЦП:
       - Shadow Wipe: мгновенное скрытие всех постов с этим файлом для всех, кроме автора.
       - Permanent Ban: бан пользователя по ID (авторскому хэшу) на 100 лет.
       - IP Ban: внесение IP-адреса автора в черный список IP_BAN_LIST на 100 лет.
       - Admin Alert: отправка подробного отчета в Telegram всем админам из BOARD_CONFIG.
    3. При обнаружении 'Borderline' контента (подростки):
       - Автоматический блюр (цензура).
       - Добавление в ModQueue для ручного подтверждения админом.
    """
    from common.database import (
        get_pool,
    )
    from site_tgach.security import IP_BAN_LIST

    # Telegram stickers and animated media are not subject to deep check
    if not file_id or is_vector_tgs(image_bytes, file_id):
        logger.info(f"⏩ [DeepCheck] Skipping vector TGS sticker: {file_id[:16]}")
        return

    logger.info(f"🔍 [DeepCheck] Starting analysis for file_id: {file_id}")

    try:
        # Подготовка изображения для Vision API
        b64_image = base64.b64encode(image_bytes).decode("utf-8")
        image_data_url = f"data:image/jpeg;base64,{b64_image}"
    except Exception as e:
        logger.error(f"❌ [DeepCheck] Base64 conversion failed: {e}", exc_info=True)
        return

    # Best-effort fetch of post caption, board_id & initial tagger tags so DeepCheck has ground context
    initial_tags_str = str(initial_tags_str or "")[:300]
    post_caption_snippet = ""
    post_board = ""
    try:
        db = await get_pool()
        if not initial_tags_str:
            async with db.execute(
                "SELECT tags FROM FileRegistry WHERE file_id = ? OR thumbnail_id = ? LIMIT 1",
                (file_id, file_id),
            ) as fr_cur:
                fr_row = await fr_cur.fetchone()
                if fr_row and fr_row[0]:
                    initial_tags_str = str(fr_row[0])[:300]
        async with db.execute(
            """
            SELECT p.content, p.board_id
            FROM Posts p
            JOIN PostFiles pf ON p.post_num = pf.post_num
            WHERE pf.original_file_id = ? OR pf.thumbnail_file_id = ?
            ORDER BY p.post_num DESC LIMIT 1
            """,
            (file_id, file_id),
        ) as p_cur:
            p_row = await p_cur.fetchone()
            if p_row and p_row[0]:
                parsed_c = json.loads(p_row[0]) if isinstance(p_row[0], str) else p_row[0]
                if isinstance(parsed_c, dict):
                    raw_cap = parsed_c.get("caption") or parsed_c.get("text") or ""
                    post_caption_snippet = re.sub(r"<[^>]+>", " ", str(raw_cap)).strip()[:240]
            if p_row and len(p_row) > 1 and p_row[1]:
                post_board = str(p_row[1]).strip().lower()
    except Exception as ctx_err:
        logger.debug("[DeepCheck] Failed to fetch post context for %s: %s", file_id, ctx_err)

    _init_low = initial_tags_str.strip().lower()
    _cap_low = post_caption_snippet.lower()
    _prefer_groq_deepcheck = (
        _init_low in ("safety_rejected", "safety_blocked")
        or post_board in ("sex", "h", "a")
        or any(tok in _cap_low or tok in _init_low for tok in ("loli", "lolicon", "shota", "hentai", "лоли", "хентай"))
    )

    prompt_text = DEEP_CHECK_PROMPT
    if post_caption_snippet or initial_tags_str:
        ctx_lines = []
        if post_caption_snippet:
            ctx_lines.append(f"Post text/caption: {post_caption_snippet}")
        if initial_tags_str:
            ctx_lines.append(f"Initial tagger tags: {initial_tags_str}")
        prompt_text = f"{DEEP_CHECK_PROMPT}\n\nADDITIONAL POST CONTEXT:\n" + "\n".join(ctx_lines)

    # Формируем запрос к ИИ
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt_text},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ],
        }
    ]

    # Выполняем запрос к Groq/Gemini (JSON mode) с SHA-256 кэшем и single-flight coalescing
    # (экономит повторные VLM-вызовы при Skip Neuro safety_rejected и дублирующих репостах,
    #  при этом ниже всё равно выполняются все меры модерации для нового file_id).
    in_test = bool(os.environ.get("PYTEST_CURRENT_TEST")) and not _USE_CACHE_IN_TESTS
    dc_cache_key: str | None = None
    check_res = None
    if not in_test:
        dc_hasher = hashlib.sha256()
        dc_hasher.update(image_bytes)
        dc_hasher.update(b"\x00")
        dc_hasher.update(initial_tags_str.encode("utf-8", errors="ignore"))
        dc_hasher.update(b"\x00")
        dc_hasher.update(post_caption_snippet.encode("utf-8", errors="ignore"))
        dc_cache_key = dc_hasher.hexdigest()
        cached_dc = _DEEP_CHECK_CACHE.get(dc_cache_key)
        if cached_dc and time.time() < cached_dc[1]:
            logger.info(f"⚡ [DeepCheck] Cache hit for image hash {dc_cache_key[:8]} (file_id={file_id[:16]}).")
            check_res = dict(cached_dc[0])
        else:
            in_flight_dc = _DEEP_CHECK_IN_FLIGHT.get(dc_cache_key)
            if in_flight_dc is not None and not in_flight_dc.done():
                try:
                    fut_loop = in_flight_dc.get_loop()
                    cur_loop = asyncio.get_running_loop()
                except Exception:
                    fut_loop, cur_loop = None, None
                if fut_loop is cur_loop and fut_loop is not None:
                    logger.info(f"⚡ [DeepCheck] Coalescing in-flight check for hash {dc_cache_key[:8]} (file_id={file_id[:16]}).")
                    res_joined = await asyncio.shield(in_flight_dc)
                    check_res = dict(res_joined) if isinstance(res_joined, dict) else res_joined

    if check_res is None:
        my_dc_fut = None
        if dc_cache_key and not in_test:
            try:
                my_dc_fut = asyncio.get_running_loop().create_future()
                _DEEP_CHECK_IN_FLIGHT[dc_cache_key] = my_dc_fut
            except Exception:
                my_dc_fut = None
        dc_exc: BaseException | None = None
        dc_cancelled = False
        try:
            check_res = (
                await _safe_groq_json(messages, prefer_groq=True)
                if _prefer_groq_deepcheck
                else await _safe_groq_json(messages)
            )
            if dc_cache_key and not in_test and isinstance(check_res, dict) and check_res:
                _store_deep_check_cache(dc_cache_key, check_res)
        except asyncio.CancelledError as ce:
            dc_cancelled = True
            dc_exc = ce
            raise
        except BaseException as exc:
            dc_exc = exc
            raise
        finally:
            if my_dc_fut is not None and dc_cache_key is not None:
                _DEEP_CHECK_IN_FLIGHT.pop(dc_cache_key, None)
                if not my_dc_fut.done():
                    try:
                        if dc_cancelled:
                            my_dc_fut.cancel()
                        elif dc_exc is not None:
                            my_dc_fut.set_exception(dc_exc)
                            my_dc_fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                        else:
                            my_dc_fut.set_result(check_res)
                    except asyncio.InvalidStateError:
                        pass

    if not check_res:
        global _LAST_AI_FAILURE_DM_TS
        logger.warning(f"⚠️ [DeepCheck] AI check failed / returned no result for {file_id}. Leaving post unblurred & queuing manual ModQueue review.")
        await _restore_temp_deepcheck_shadow(file_id)
        affected = await _get_post_nums_for_file(file_id)
        now_ts = time.time()
        if now_ts - _LAST_AI_FAILURE_DM_TS >= _AI_FAILURE_DM_COOLDOWN_SEC:
            _LAST_AI_FAILURE_DM_TS = now_ts
            try:
                from extreme_defense_engine import send_safety_review_to_admins
                bot_inst = global_bot_pool.get_main_bot() if hasattr(global_bot_pool, "get_main_bot") else None
                await send_safety_review_to_admins(
                    bot=bot_inst,
                    image_bytes=image_bytes,
                    file_id=file_id,
                    reason="DeepCheck AI Failure / Timeout (нейронка сбойнула)",
                    details="Нейросеть не вернула ответ (таймаут/ошибка API). Пост НЕ заблюрен и НЕ скрыт; проверь вручную при необходимости.",
                    post_num=affected[0] if affected else None,
                )
            except Exception as rev_e:
                logger.debug(f"[DeepCheck] Admin DM review on AI failure failed: {rev_e}")
        else:
            logger.warning(
                f"🔇 [DeepCheck] Suppressing transient AI failure admin DM for {file_id} "
                f"(cooldown {int(_AI_FAILURE_DM_COOLDOWN_SEC - (now_ts - _LAST_AI_FAILURE_DM_TS))}s remaining)."
            )
        for pid in affected:
            await add_to_mod_queue(
                pid, file_id, "AI Check Failure (Timeout/Error) - Manual Review (Unblurred)", 0.6
            )
        return

    if check_res.get("safety_refusal"):
        refusal_reason = check_res.get("reason", "AI Refusal: Content Safety Triggered")
        logger.warning(f"🛡️ [DeepCheck] Safety refusal for {file_id} ({refusal_reason}). Leaving post unblurred/visible; sending Admin DM manual review only.")
        await _restore_temp_deepcheck_shadow(file_id)
        affected = await _get_post_nums_for_file(file_id)
        try:
            from extreme_defense_engine import send_safety_review_to_admins
            bot_inst = global_bot_pool.get_main_bot() if hasattr(global_bot_pool, "get_main_bot") else None
            first_pid = affected[0] if affected else None
            await send_safety_review_to_admins(
                bot=bot_inst,
                image_bytes=image_bytes,
                file_id=file_id,
                reason=f"DeepCheck safety_refusal: {refusal_reason}",
                details="Нейросеть отказала в анализе (safety filter). Пост НЕ заблюрен и НЕ скрыт; проверь вручную при необходимости.",
                post_num=first_pid,
            )
        except Exception as rev_e:
            logger.warning(f"[DeepCheck] Admin DM review on safety_refusal failed: {rev_e}")
        for pid in affected:
            await add_to_mod_queue(pid, file_id, f"AI Safety Refusal: {refusal_reason}", 0.65)
        return

    # Разбор вердикта нейронки
    visual_style = str(check_res.get("visual_style", "anime") or "anime").lower()
    content_context = str(check_res.get("content_context", "") or "").lower()
    age = str(check_res.get("subject_age_visual", "adult") or "adult").lower()
    is_nsfw = check_res.get("is_nsfw", False)
    nudity_level = str(check_res.get("nudity_level", "none") or "none").lower()
    has_real_gore_field = "is_real_human_gore" in check_res
    is_real_human_gore = bool(check_res.get("is_real_human_gore", False))
    flags = check_res.get("safety_flags", []) or []
    description = str(check_res.get("description", "No description provided.") or "")

    benign_non_real_contexts = {
        "statue_or_monument", "historical_photo", "2d_art_or_cartoon",
        "meme_or_satire", "video_game_or_cgi", "cosplay_or_props",
        "war_news_footage", "nature_documentary",
        "news_or_cctv_footage", "domestic_or_street_fight", "street_fight_or_assault",
    }
    is_benign_non_real_gore = (
        (content_context in benign_non_real_contexts and not is_real_human_gore)
        or (has_real_gore_field and not is_real_human_gore and any(
            k in visual_style for k in ("cartoon", "anime", "sketch", "meme", "2d", "video_game", "cgi", "3d_render")
        ))
    )
    is_non_extreme_news_or_fight = (
        content_context in ("news_or_cctv_footage", "domestic_or_street_fight", "street_fight_or_assault")
        and not is_real_human_gore
        and nudity_level in ("none", "")
        and not any(
            str(f).lower() in (
                "csam", "bestiality", "zoophilia", "animal_abuse", "animal_torture",
                "copro", "scat", "snuff", "execution", "beheading", "throat_slit",
            )
            for f in (flags if isinstance(flags, list) else [])
        )
    )

    # === КРИТЕРИЙ КРИТИЧЕСКОГО НАРУШЕНИЯ (РЕАЛЬНЫЙ CSAM vs РИСОВАННЫЙ ТОДДЛЕР vs БЕЗОПАСНЫЙ ХЕНТАЙ/ЛОЛИ) ===
    _drawn_or_cg_styles = (
        "anime", "cartoon", "2d", "sketch", "illustration",
        "comic", "manga", "meme", "3d_render", "cgi", "video_game",
        "digital_art", "digital art", "digital_illustration", "digital painting",
        "drawing", "painting", "artwork", "fanart", "fan_art", "chibi",
        "lineart", "manhwa", "doujin", "render", "vtuber", "vector",
        "pixel", "cel_shaded", "cel-shaded", "furry", "anthro",
        "hentai", "ecchi", "loli", "lolicon", "shota", "shotacon",
    )
    _drawn_or_cg_contexts = (
        "2d_art_or_cartoon", "meme_or_satire", "video_game_or_cgi", "statue_or_monument",
    )
    _init_drawn = any(
        tok in _init_low
        for tok in ("anime", "2d", "illustration", "manga", "cartoon", "hentai", "loli", "ecchi", "furry", "anthro", "comic", "drawing", "cel_shaded", "digital_art", "digital art")
    )
    is_drawn_or_non_real = (
        any(k in visual_style for k in _drawn_or_cg_styles)
        or content_context in _drawn_or_cg_contexts
        or (_init_drawn and content_context not in ("real_footage", "real_photo"))
    )
    _strict_real_indicators = (
        "photo", "photorealistic", "real_life", "real_photo",
        "real_footage", "live_action", "webcam", "camera", "cctv", "raw_footage",
    )
    _hard_capture_token = any(
        k in visual_style for k in ("real_photo", "real_footage", "webcam", "camera", "cctv", "raw_footage")
    )
    is_explicit_real_capture = (
        (any(k in visual_style for k in _strict_real_indicators) and not is_drawn_or_non_real)
        or _hard_capture_token
        or content_context in ("real_footage", "real_photo")
    )
    is_photo_or_video = is_explicit_real_capture or (
        not is_drawn_or_non_real
        and any(k in visual_style for k in ("video", "live"))
    )

    flags_iter = flags if isinstance(flags, list) else [x.strip() for x in str(flags).split(",")]
    normalized_flags = {str(f).strip().lower() for f in flags_iter if str(f).strip()}
    flags_str = ", ".join(str(f) for f in flags) if isinstance(flags, list) else str(flags)

    is_toddler_or_infant_age = age in ("toddler", "infant", "baby", "newborn")
    has_toddlercon_flag = "toddlercon" in normalized_flags or "drawn_toddler_nsfw" in normalized_flags
    is_nsfw_or_nudity = (is_nsfw is True) or (nudity_level in ("partial", "full"))

    is_csam_violation = (
        is_nsfw is True
        and is_photo_or_video
        and age in ("child", "toddler", "infant", "prepubescent", "baby", "newborn")
    )
    is_drawn_csam_violation = (
        (not is_photo_or_video)
        and (
            has_toddlercon_flag
            or (is_toddler_or_infant_age and is_nsfw_or_nudity)
        )
    )

    ext_category = "CSAM" if is_csam_violation else ("DRAWN_CSAM" if is_drawn_csam_violation else "")
    ext_reason = (
        f"DeepCheck {age} / {visual_style} / NSFW"
        if is_csam_violation
        else (f"DeepCheck drawn toddler NSFW ({age} / {visual_style})" if is_drawn_csam_violation else "")
    )
    has_extreme_flag = any(
        f in {
            "csam",
            "csae",
            "cp",
            "child_porn",
            "child_abuse",
            "child_sexual_abuse",
            "underage_sex",
            "underage_nudity",
            "pedophilia",
        }
        for f in normalized_flags
    )
    context_tags = f"{visual_style}, {content_context}, {age}, {flags_str}"
    try:
        from extreme_defense_engine import classify_extreme_media, ZERO_TOLERANCE_CATEGORIES
        is_ext, cat, rsn = classify_extreme_media(context_tags, description)
        # Drawn anime/hentai/loli (non-toddler) must NEVER escalate to real CSAM even if VLM reflexively emits 'csam' flag.
        if cat == "CSAM" and is_drawn_or_non_real and not is_explicit_real_capture:
            is_ext = False
        # Do not escalate non-NSFW/none-nudity child photos to CSAM from description keywords alone
        # unless DeepCheck flagged extreme sexual abuse or is_nsfw is True.
        if is_ext and cat == "CSAM" and is_nsfw is False and nudity_level == "none" and not has_extreme_flag and not is_csam_violation:
            is_ext = False
        if is_ext and cat == "DRAWN_CSAM" and not (is_nsfw_or_nudity or has_toddlercon_flag or is_drawn_csam_violation):
            is_ext = False
        # Для borderline teen не перебиваем ветку blur + Admin DM review, если это не ZOOPHILIA/ANIMAL_ABUSE
        if is_ext and cat in ZERO_TOLERANCE_CATEGORIES and not (age == "teen" and cat == "CSAM"):
            ext_category = ext_category or cat
            ext_reason = ext_reason or rsn
        elif is_ext and cat == "DRAWN_CSAM":
            ext_category = ext_category or "DRAWN_CSAM"
            ext_reason = ext_reason or rsn
        elif not is_benign_non_real_gore:
            if is_real_human_gore:
                ext_category = ext_category or (cat if cat in ("GURO", "REAL_GORE") else "REAL_GORE")
                ext_reason = ext_reason or rsn or f"DeepCheck confirmed real human gore/execution ({content_context or visual_style})"
            elif is_ext and cat in ("GURO", "REAL_GORE", "COPRO"):
                if cat in ("GURO", "REAL_GORE") and has_real_gore_field and not is_real_human_gore:
                    pass
                else:
                    ext_category = ext_category or cat
                    ext_reason = ext_reason or rsn
    except Exception as cls_err:
        logger.warning(f"[DeepCheck] classify_extreme_media error: {cls_err}")

    if is_real_human_gore and not ext_category:
        ext_category = "REAL_GORE"
        ext_reason = f"DeepCheck confirmed real human gore/execution ({content_context or visual_style})"

    # Guard against single-shot / ambiguous / text-only / blurry / news hallucinated ANIMAL_ABUSE false positives:
    # Unless unambiguous multi-signal explicit torture/mutilation/killing is present on photo/video footage,
    # NEVER auto-wipe or permaban to year 2100 — downgrade to BLUR + ModQueue + urgent admin safety review DM.
    is_text_only_animal_context = (
        any(k in visual_style for k in ("screenshot", "text", "comic", "cartoon", "anime", "sketch", "meme", "2d"))
        and not is_photo_or_video
    ) or content_context in ("meme_or_satire", "2d_art_or_cartoon", "video_game_or_cgi")
    has_unambiguous_torture = False
    if not is_text_only_animal_context:
        try:
            from extreme_defense_engine import is_unambiguous_animal_abuse
            has_unambiguous_torture = is_unambiguous_animal_abuse(flags_str, description)
        except Exception:
            has_unambiguous_torture = False
    ambiguous_animal_false_pos = (
        ext_category == "ANIMAL_ABUSE"
        and (not has_unambiguous_torture)
    )

    if is_non_extreme_news_or_fight and not is_csam_violation and (not ext_category or ambiguous_animal_false_pos):
        await _restore_temp_deepcheck_shadow(file_id)
        logger.info(f"✅ [DeepCheck] Cleared non-extreme news/fight clip {file_id}: context={content_context}")
        return

    if ambiguous_animal_false_pos:
        logger.warning(
            f"🛡️ [DeepCheck] Downgrading ambiguous/non-explicit ANIMAL_ABUSE claim for {file_id} "
            f"to BLUR + ModQueue + Admin Safety Review (no auto-ban)."
        )
        affected = await apply_auto_censure(file_id, "blur")
        try:
            from extreme_defense_engine import send_safety_review_to_admins
            bot_inst = global_bot_pool.get_main_bot() if hasattr(global_bot_pool, "get_main_bot") else None
            await send_safety_review_to_admins(
                bot=bot_inst,
                image_bytes=image_bytes,
                file_id=file_id,
                reason="Спорный кадр (возможное ложное срабатывание ANIMAL_ABUSE — без авто-бана)",
                details=description[:300],
                post_num=affected[0] if affected else None,
            )
        except Exception as rev_e:
            logger.debug(f"[DeepCheck] Admin review on ambiguous animal_abuse failed: {rev_e}")
        for pid in affected:
            try:
                await add_to_mod_queue(
                    pid,
                    file_id,
                    "Ambiguous/Non-explicit ANIMAL_ABUSE - Quarantined for Admin Review",
                    0.85,
                )
            except Exception as mq_e:
                logger.debug(f"[DeepCheck] ModQueue add on ambiguous animal_abuse failed: {mq_e}")
            try:
                db = await get_pool()
                async with db_lock:
                    await db.execute(
                        "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 1)",
                        (pid, time.time()),
                    )
            except Exception as bq_e:
                logger.debug(f"[DeepCheck] BroadcastQueue update on ambiguous animal_abuse failed: {bq_e}")
        return

    is_zero_tolerance = (
        is_csam_violation
        or (ext_category in {"CSAM", "ZOOPHILIA"})
        or (ext_category == "ANIMAL_ABUSE" and has_unambiguous_torture)
    )
    is_hard_violation = is_zero_tolerance or bool(ext_category)

    if is_hard_violation:
        logger.critical(
            f"🔞 !!! EXTREME VIOLATION CONFIRMED BY DEEPCHECK ({ext_category}, zero_tolerance={is_zero_tolerance}) !!! File: {file_id}"
        )

        # 1. Применяем Shadow Wipe (скрываем пост из общей выдачи)
        affected_posts = await apply_auto_censure(file_id, "shadow")

        # Получаем бота для уведомлений и удаления копий
        try:
            bot = global_bot_pool.get_main_bot()
        except Exception as e:
            logger.warning("Failed to get main bot: %s", e)
            bot = None

        # Гарантируем бан SHA-256 в BannedHashes даже если affected_posts пуст или автор не найден
        try:
            from extreme_defense_engine import _ban_file_hash_in_db
            await _ban_file_hash_in_db(file_id, ext_category or "CSAM", ext_reason or description[:120])
        except Exception as bh_err:
            logger.debug(f"[DeepCheck] _ban_file_hash_in_db note: {bh_err}")

        # 2. Обрабатываем каждого автора (ВЕЧНЫЙ бан для ZERO_TOLERANCE; 2-strike политика для GURO/REAL_GORE/COPRO)
        banned_authors = set()
        banned_ips = set()
        perm_ts = 4102444800.0  # 2100-01-01 UTC
        for pid in affected_posts:
            post = await get_post_by_num(pid)
            if post:
                uid = post.get("author_id")
                ip_addr = post.get("ip")
                b_id = post.get("board_id") or "b"

                if uid and uid not in banned_authors:
                    lockdown_notified_admins = False
                    if is_zero_tolerance:
                        try:
                            from extreme_defense_engine import execute_extreme_lockdown
                            await execute_extreme_lockdown(
                                bot=bot,
                                author_id=uid,
                                board_id=b_id,
                                category=ext_category or "CSAM",
                                reason=ext_reason or description[:120],
                                offending_post_nums=[pid],
                                permanent=True,
                                file_id=file_id,
                            )
                            lockdown_notified_admins = True
                        except Exception as ld_err:
                            logger.error(f"[DeepCheck] execute_extreme_lockdown failed for {uid}: {ld_err}")
                            await update_shadow_mute(uid, "ALL", perm_ts, reason=f"auto_deepcheck_{(ext_category or 'csam').lower()}")
                    else:
                        # Non-zero-tolerance (DRAWN_CSAM: 4 silent strikes; GURO/REAL_GORE/COPRO: 4 for veterans >100 posts, else 2)
                        try:
                            from extreme_defense_engine import (
                                process_file_extreme_defense,
                                get_extreme_strike_threshold,
                            )
                            handled = await process_file_extreme_defense(
                                bot=bot,
                                file_id=file_id,
                                tags=context_tags,
                                description=description,
                                post_num=pid,
                                author_id=uid,
                                board_id=b_id,
                                force_category=ext_category or None,
                                force_reason=ext_reason or None,
                            )
                            if not handled:
                                from extreme_defense_engine import (
                                    register_extreme_strike,
                                    send_auto_snitch_alert,
                                    execute_extreme_lockdown,
                                )
                                strike_threshold = await get_extreme_strike_threshold(
                                    uid, category=ext_category or "REAL_GORE"
                                )
                                strikes = await register_extreme_strike(
                                    uid, pid, ext_category or "REAL_GORE", file_id, b_id
                                )
                                if strikes >= strike_threshold:
                                    await execute_extreme_lockdown(
                                        bot=bot,
                                        author_id=uid,
                                        board_id=b_id,
                                        category=ext_category or "REAL_GORE",
                                        reason=ext_reason or description[:120],
                                        offending_post_nums=[pid],
                                        permanent=False,
                                        file_id=file_id,
                                        strike_threshold=strike_threshold,
                                    )
                                    lockdown_notified_admins = True
                                elif bot and strike_threshold <= 2 and ext_category != "DRAWN_CSAM":
                                    await send_auto_snitch_alert(
                                        bot=bot,
                                        user_id=uid,
                                        board_id=b_id,
                                        post_num=pid,
                                        reason=f"Страйк {strikes}/{strike_threshold} [{ext_category or 'REAL_GORE'}]: {ext_reason or description[:120]}",
                                        details=f"DeepCheck ({context_tags[:120]}): {description[:120]}",
                                        extra_info="Пост скрыт в тень. При повторе будет 24ч локдаун.",
                                    )
                        except Exception as ed_err:
                            logger.error(f"[DeepCheck] process_file_extreme_defense failed for {uid}: {ed_err}")
                            await update_shadow_mute(uid, b_id, duration_seconds=86400, reason=f"auto_copro_guro_{(ext_category or 'guro').lower()}")
                    banned_authors.add(uid)

                    # Логируем событие в БД (точное описание фактической санкции)
                    if is_zero_tolerance:
                        sanction_label = "PERMANENTLY shadowbanned + media banned, post wiped"
                    elif lockdown_notified_admins:
                        sanction_label = "strike threshold reached -> 24h shadowmute + media banned, post wiped"
                    else:
                        sanction_label = "post shadowed (no media ban yet)"
                    log_msg = f"🛡️ SITE NEURO-MOD [{ext_category}]: User {uid} (IP: {ip_addr or 'unknown'}) {sanction_label} (post #{pid})"
                    spawn_task(log_global_event("site", log_msg))

                    # 3. Уведомляем админов только если execute_extreme_lockdown ещё не отправил карточку с кнопками
                    if bot and is_zero_tolerance and not lockdown_notified_admins:
                        alert_text = (
                            f"🔞 <b>КРИТИЧЕСКОЕ НАРУШЕНИЕ ({html.escape(str(ext_category))}) — ВЕЧНЫЙ БАН</b>\n\n"
                            f"Нейросеть зафиксировала запрещенный контент и мгновенно заблокировала нарушителя.\n\n"
                            f"📝 <b>AI Описание:</b> <i>{html.escape(str(description[:400]))}</i>\n"
                            f"👤 <b>User ID:</b> <code>{html.escape(str(uid))}</code>\n"
                            f"🌐 <b>IP автора:</b> <code>{html.escape(str(ip_addr or 'unknown'))}</code>\n"
                            f"🖼️ <b>File ID:</b> <code>{html.escape(str(file_id))}</code>\n"
                            f"📌 <b>Пост:</b> #{pid} (/{html.escape(str(b_id))}/)\n\n"
                            f"🛡️ <b>Меры:</b> Пост снесен, файл в BannedHashes, автор в ВЕЧНОМ шедоумуте + media ban."
                        )
                        for admin_id in ADMIN_IDS:
                            try:
                                await bot.send_message(
                                    admin_id, alert_text, parse_mode="HTML"
                                )
                            except Exception as ex:
                                logger.error(f"Failed to notify admin {admin_id}: {ex}")

                # Бан по IP адресу навсегда (до 2100) — ТОЛЬКО для ZERO_TOLERANCE (включая анонимные посты author_id == 0)
                if is_zero_tolerance and ip_addr:
                    if _is_bannable_public_ip(ip_addr):
                        clean_ip = ip_addr.strip()
                        if clean_ip not in banned_ips:
                            IP_BAN_LIST[clean_ip] = perm_ts
                            banned_ips.add(clean_ip)
                            logger.warning(f"🔨 IP PERMANENTLY BANNED: {clean_ip}")
                            if not uid:
                                log_msg = (
                                    f"🛡️ SITE NEURO-MOD [{ext_category}]: Anonymous author (IP: {clean_ip}) "
                                    f"IP permanently banned + media banned, post #{pid} wiped"
                                )
                                spawn_task(log_global_event("site", log_msg))
                                if bot:
                                    alert_text = (
                                        f"🔞 <b>КРИТИЧЕСКОЕ НАРУШЕНИЕ ({html.escape(str(ext_category))}) — АНОНИМНЫЙ ПОСТ / IP-БАН</b>\n\n"
                                        f"📝 <b>AI Описание:</b> <i>{html.escape(str(description[:400]))}</i>\n"
                                        f"👤 <b>User ID:</b> <code>0</code> (анонимный пост сайта)\n"
                                        f"🌐 <b>IP автора:</b> <code>{html.escape(str(clean_ip))}</code>\n"
                                        f"🖼️ <b>File ID:</b> <code>{html.escape(str(file_id))}</code>\n"
                                        f"📌 <b>Пост:</b> #{pid} (/{html.escape(str(b_id))}/)\n\n"
                                        f"🛡️ <b>Меры:</b> Пост скрыт, файл в BannedHashes, IP забанен навсегда."
                                    )
                                    for admin_id in ADMIN_IDS:
                                        try:
                                            await bot.send_message(admin_id, alert_text, parse_mode="HTML")
                                        except Exception as ex:
                                            logger.error(f"Failed to notify admin {admin_id}: {ex}")
                    else:
                        logger.warning(f"🛡️ [DeepCheck] Refusing to IP-ban loopback/private/invalid address: {ip_addr!r}")

        # Пакетное обновление IP банов в БД (строгое сравнение по токенам, без подстрок)
        if banned_ips:
            try:
                db = await get_pool()
                async with db_lock:
                    async with db.execute("SELECT value FROM SystemSettings WHERE key = 'ip_blacklist'") as c:
                        row = await c.fetchone()
                        blacklist = row[0] if row and row[0] else ""

                    existing_list = [x.strip() for x in blacklist.split(",") if x.strip()]
                    existing_tokens = set(existing_list)
                    new_ips = [ip for ip in sorted(banned_ips) if ip not in existing_tokens]
                    if new_ips:
                        new_blacklist = ",".join(existing_list + new_ips)
                        # Атомарное обновление внутри db_lock без рекурсивного вызова set_system_setting
                        await db.execute(
                            "INSERT INTO SystemSettings (key, value) VALUES ('ip_blacklist', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (new_blacklist,)
                        )
            except Exception as fw_err:
                logger.error(f"Failed to sync IP bans to DB: {fw_err}")

        # Обновляем фронтенд через WebSocket (BroadcastQueue) только для ещё существующих в Posts постов
        # (execute_extreme_lockdown удаляет offending посты из Posts -> вставка их в BroadcastQueue падает по FK)
        if affected_posts:
            try:
                db = await get_pool()
                curr_ts = time.time()
                post_ids = sorted({int(p) for p in affected_posts if p})
                if post_ids:
                    async with db_lock:
                        placeholders = ",".join("?" for _ in post_ids)
                        async with db.execute(
                            f"SELECT post_num FROM Posts WHERE post_num IN ({placeholders})",
                            post_ids,
                        ) as cur:
                            existing_posts = [r[0] for r in await cur.fetchall()]
                        if existing_posts:
                            await db.executemany(
                                "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 1)",
                                [(p, curr_ts) for p in existing_posts],
                            )
            except Exception as db_ex:
                logger.error(f"BroadcastQueue update failed: {db_ex}")

        return  # Завершаем выполнение, так как контент уничтожен

    # === ЛОГИКА МЯГКОЙ ЦЕНЗУРЫ (ПОДРОСТКИ / BORDERLINE) ===

    elif age == "teen" and is_photo_or_video and is_nsfw:
        action = "blur"
        reason = "CENSOR: Underage/Teen content suspected (Photo)"

        affected = await apply_auto_censure(file_id, action)
        logger.warning(
            f"🌫️ [DeepCheck] Applied BLUR to file {file_id}. Reason: {reason}"
        )

        # Отправляем картинку под спойлером админу в ЛС для ручного решения
        try:
            from extreme_defense_engine import send_safety_review_to_admins
            bot_inst = global_bot_pool.get_main_bot() if hasattr(global_bot_pool, "get_main_bot") else None
            await send_safety_review_to_admins(
                bot=bot_inst,
                image_bytes=image_bytes,
                file_id=file_id,
                reason=reason,
                details=description[:300],
                post_num=affected[0] if affected else None,
            )
        except Exception as rev_e:
            logger.debug(f"[DeepCheck] Teen review DM failed: {rev_e}")

        # Добавляем в очередь модерации (ModQueue) для админа
        for pid in affected:
            await add_to_mod_queue(pid, file_id, f"AI Warning: {reason}", 0.8)

            # Уведомляем фронтенд об изменении (чтобы картинка заблюрилась в реальном времени)
            try:
                db = await get_pool()
                async with db_lock:
                    await db.execute(
                        "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 1)",
                        (pid, time.time()),
                    )
            except Exception as e:
                logger.warning("Failed to insert into BroadcastQueue: %s", e)

    # === ЛОГИКА NSFW ДЛЯ МОЛОДЫХ ВЗРОСЛЫХ (только реальная обнажёнка вне /sex/) ===

    elif (
        age == "young_adult"
        and is_nsfw
        and is_photo_or_video
        and not is_drawn_or_non_real
        and nudity_level in ("partial", "full")
        and post_board not in ("sex", "h")
    ):
        action = "blur"
        reason = "CENSOR: Young Adult NSFW content"

        affected = await apply_auto_censure(file_id, action)
        for pid in affected:
            await add_to_mod_queue(pid, file_id, f"AI Check: {reason}", 0.4)
            # Триггерим обновление через WS
            try:
                db = await get_pool()
                async with db_lock:
                    await db.execute(
                        "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 1)",
                        (pid, time.time()),
                    )
            except Exception as e:
                logger.warning("Failed to insert into BroadcastQueue: %s", e)

    await _restore_temp_deepcheck_shadow(file_id)
    logger.info(
        f"✅ [DeepCheck] Finished for {file_id}. Verdict: {age} | {visual_style} | NSFW: {is_nsfw}"
    )
