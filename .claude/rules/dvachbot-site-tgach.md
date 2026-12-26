---
paths:
  - "site_tgach/**"
---

# site_tgach/ — isolated FastAPI web domain (`tgach.top`)

Canonical law is `AGENTS.md` §5, §8, §9 and `GEMINI.md` §1, §2, §5, §6, §11.

- `site_tgach/` (`FastAPI == 0.111.0`, `uvicorn` on `127.0.0.1:8000`) and Telegram bot core (`main.py`, `handlers/`, `ai_manager.py`, `delivery_manager.py`) are **strictly separate domains**. Never import bot handlers/Dispatcher directly into `site_tgach/` or web routes into bot — shared DB/pools/config belong strictly in `common/`.
- `site_tgach/neuro_moderator.py`: `GROQ_MODELS = ["qwen/qwen3.8-27b"]` (text-only; `has_images=True` intentionally bypasses Groq to Gemini Vision fallback), `GROQ_TIMEOUT = 45.0`, `_get_deep_check_semaphore()` (`2`), canonical `DEEP_CHECK_PROMPT` & `TAGGING_PROMPT`.
- `site_tgach/vision.py`: `VISION_CONCURRENCY = 3`, `GROQ_HTTP_TIMEOUT_SECONDS = 30`, `VISION_MODEL_FALLBACKS`, `TAGGER` Groq-first vs site Gemini-first cascade, `prepare_image_for_groq(max_size=640)` with `Image.MAX_IMAGE_PIXELS = 16_000_000`. `site_tgach/tagging_worker.py` calls `vision.describe_image` and `neuro_moderator.run_deep_check` (`BATCH_SIZE = 1`). Never remove models on HTTP 429.
- `user_country` cookie in `country_cookie_middleware` MUST stay `httponly=False` (JS `VpnManager` reads it for `vpn_disclaimer_ts`, alongside `welcome_v5` and `/api/is-ru` -> `ru_vpn_alert_shown`). Do not overwrite `GeoLite2-Country.mmdb`.
- Enforce SSRF validation (`site_tgach/security.py:is_safe_url()` blocks `localhost`, `169.254.169.254`, private/link-local/IPv4-mapped IPv6), `WHITELISTED_WELL_KNOWN` in `should_trap_bot()`, and PoW/IP-ban. Isolate `hf_batcher.py` from blocking the event loop and keep `proxy_env`.
- UI uses Jinja2 SSR (`site_tgach/templates/*.jinja2`) + Vanilla JS (`main.src.js`) + Vanilla CSS (`style.src.css`): sync `.js`/`.min.js`/`.css`/`.min.css`/`.gz` on static edits and verify `http://127.0.0.1:8000/` with Desktop Light/Dark (`1440x900`) + Mobile (`390x844`) PNGs (`read_file`).
