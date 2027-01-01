import httpx
import json
import logging
import os
import random
import asyncio
import time
from pathlib import Path

CATBOX_HASH = os.getenv("CATBOX_USER_HASH", None)
CATBOX_HASH_DISABLE_SECONDS = 3600
CATBOX_PAUSE_COOLDOWN = int(os.getenv("CATBOX_PAUSE_COOLDOWN_SEC", "7200"))  # 2 hours cooldown on 412 / storage issues
_CATBOX_HASH_DISABLED_UNTIL = 0.0
_CATBOX_HASH_DISABLED = False
_CATBOX_STATE_PATH = Path(__file__).parent.parent / "data" / "catbox_state.json"


def _load_catbox_state() -> float:
    """Loads persisted Catbox global pause deadline; skips disk during pytest."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return 0.0
    try:
        if not _CATBOX_STATE_PATH.exists():
            return 0.0
        raw = json.loads(_CATBOX_STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return 0.0
        val = float(raw.get("global_disabled_until", 0.0))
        return val if val > time.time() else 0.0
    except Exception:
        return 0.0


def _save_catbox_state(disabled_until: float) -> None:
    """Atomically persists Catbox global pause deadline; skips disk during pytest."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        _CATBOX_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = _CATBOX_STATE_PATH.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps({"global_disabled_until": float(disabled_until)}, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(_CATBOX_STATE_PATH)
    except Exception as e:
        logger.debug(f"Failed to persist catbox state: {e}")


_CATBOX_GLOBAL_DISABLED_UNTIL = _load_catbox_state()
_CATBOX_LAST_PAUSE_LOG_UNTIL = 0.0


def _pause_catbox_globally(reason: str) -> None:
    """Sets global Catbox cooldown, persists it, and logs once per cooldown window."""
    global _CATBOX_GLOBAL_DISABLED_UNTIL, _CATBOX_LAST_PAUSE_LOG_UNTIL
    now_ts = time.time()
    if now_ts >= _CATBOX_GLOBAL_DISABLED_UNTIL:
        _CATBOX_GLOBAL_DISABLED_UNTIL = now_ts + CATBOX_PAUSE_COOLDOWN
        _save_catbox_state(_CATBOX_GLOBAL_DISABLED_UNTIL)
    if _CATBOX_LAST_PAUSE_LOG_UNTIL != _CATBOX_GLOBAL_DISABLED_UNTIL:
        _CATBOX_LAST_PAUSE_LOG_UNTIL = _CATBOX_GLOBAL_DISABLED_UNTIL
        logger.warning(
            f"❌ {reason}. Pausing Catbox uploads for {int(CATBOX_PAUSE_COOLDOWN // 60)}m."
        )


def is_catbox_available() -> bool:
    """Проверяет доступность Catbox с учетом паузы сервиса (412 / storage issues)."""
    return time.time() >= _CATBOX_GLOBAL_DISABLED_UNTIL


# Настройка прокси с сохранением схемы (socks5, http и т.д.)
raw_proxy = os.getenv("CATBOX_PROXY") or os.getenv("PROXY_URL")
PROXY_URL = None
if raw_proxy:
    if "://" not in raw_proxy:
        PROXY_URL = f"http://{raw_proxy}"
    else:
        PROXY_URL = raw_proxy

logger = logging.getLogger("catbox")

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36"
]

async def _send_request(client, url, data, files=None):
    if files:
        return await client.post(url, data=data, files=files)
    return await client.post(url, data=data)


def _catbox_hash_is_enabled() -> bool:
    return bool(CATBOX_HASH) and not _CATBOX_HASH_DISABLED and time.time() >= _CATBOX_HASH_DISABLED_UNTIL


def _build_data(req_type: str, file_source):
    data = {'reqtype': req_type}
    if req_type == 'urlupload':
        data['url'] = file_source
    if _catbox_hash_is_enabled():
        data['userhash'] = CATBOX_HASH
    return data


def _is_invalid_uploader(resp: httpx.Response) -> bool:
    text = resp.text.lower()
    return "invalid uploader" in text or "banned" in text


def _disable_bad_catbox_hash():
    global CATBOX_HASH, _CATBOX_HASH_DISABLED_UNTIL, _CATBOX_HASH_DISABLED
    had_hash = bool(CATBOX_HASH) and not _CATBOX_HASH_DISABLED
    CATBOX_HASH = None
    _CATBOX_HASH_DISABLED = True
    _CATBOX_HASH_DISABLED_UNTIL = float("inf")
    if had_hash:
        logger.warning("Catbox userhash rejected (invalid uploader); zeroed CATBOX_USER_HASH and switched to anonymous upload.")


def _open_upload_file(file_source: str):
    path = Path(file_source)
    return path.name, open(path, "rb")

async def _upload_logic(req_type, file_source, is_file=False):
    """
    Универсальная логика с защитой от спама (Backoff).
    """
    global _CATBOX_GLOBAL_DISABLED_UNTIL
    if not is_catbox_available():
        return None

    url = "https://catbox.moe/user/api.php"
    headers = {"User-Agent": random.choice(USER_AGENTS)}

    strategies = [{"proxy": None, "name": "Direct/System"}]
    if PROXY_URL:
        strategies.append({"proxy": PROXY_URL, "name": "Proxy"})

    request_timeout = 120.0 if is_file else 60.0

    # Stop hammering Catbox across all strategies if network fails repeatedly
    consecutive_net_errors = 0

    for strategy in strategies:
        if not is_catbox_available():
            return None
        try:
            proxy_cfg = strategy["proxy"]
            mode_name = strategy["name"]

            bind_addr = "0.0.0.0" if not proxy_cfg else None
            transport = httpx.AsyncHTTPTransport(local_address=bind_addr, retries=1)

            async with httpx.AsyncClient(
                timeout=httpx.Timeout(request_timeout, connect=10.0),
                verify=False,
                proxy=proxy_cfg,
                transport=transport,
                headers=headers
            ) as client:
                upload_handle = None
                try:
                    if is_file:
                        # Поддержка загрузки из памяти: (filename, bytes)
                        if isinstance(file_source, tuple):
                            fname, fbytes = file_source
                            files = {'fileToUpload': (fname, fbytes)}
                            data = _build_data(req_type, file_source)
                            if mode_name == "Proxy":
                                logger.info(f"⬆️ Uploading BYTES to Catbox ({mode_name})...")
                            resp = await _send_request(client, url, data, files)
                        else:
                            try:
                                fname, upload_handle = await asyncio.to_thread(_open_upload_file, file_source)
                            except FileNotFoundError:
                                logger.error(f"Catbox: File not found {file_source}")
                                return None

                            files = {'fileToUpload': (fname, upload_handle)}
                            data = _build_data(req_type, file_source)
                            if mode_name == "Proxy":
                                logger.info(f"⬆️ Uploading FILE to Catbox ({mode_name})...")
                            resp = await _send_request(client, url, data, files)
                    else:
                        files = None
                        data = _build_data(req_type, file_source)
                        resp = await _send_request(client, url, data)

                    if _is_invalid_uploader(resp):
                        used_hash = bool(data.get('userhash'))
                        _disable_bad_catbox_hash()
                        if used_hash:
                            anonymous_data = dict(data)
                            anonymous_data.pop('userhash', None)
                            if upload_handle is not None:
                                await asyncio.to_thread(upload_handle.seek, 0)
                            resp = await _send_request(client, url, anonymous_data, files)
                        if _is_invalid_uploader(resp):
                            _pause_catbox_globally(
                                f"Catbox anonymous upload rejected (invalid uploader/banned): {resp.text[:120]}"
                            )
                            return None
                finally:
                    if upload_handle is not None:
                        await asyncio.to_thread(upload_handle.close)

                if resp.status_code == 200:
                    link = resp.text.strip()
                    if link.startswith("http"):
                        logger.info(f"✅ Catbox Upload Success ({mode_name}): {link}")
                        return link
                    else:
                        logger.warning(f"⚠️ Catbox returned weird response: {link[:100]}")

                elif resp.status_code == 412 or "uploads paused" in resp.text.lower() or "storage issues" in resp.text.lower():
                    _pause_catbox_globally(f"Catbox Service Paused/Blocked: {resp.text[:120]}")
                    return None
                elif resp.status_code in [429, 500, 502, 503]:
                    logger.warning(f"⚠️ Catbox {mode_name} Overload ({resp.status_code}). Sleeping 5s...")
                    await asyncio.sleep(5)
                else:
                    logger.warning(f"❌ Catbox ({mode_name}) Failed: {resp.status_code} | Resp: {resp.text[:200]}")

        except (httpx.ConnectError, httpx.ProxyError, httpx.ReadTimeout, httpx.ConnectTimeout) as e:
            consecutive_net_errors += 1
            logger.warning(f"⚠️ Catbox {strategy['name']} Network Error: {repr(e)}")
            if consecutive_net_errors >= len(strategies):
                _pause_catbox_globally(
                    f"Catbox unreachable on all strategies ({type(e).__name__})"
                )
                return None
            await asyncio.sleep(1)
            continue
        except Exception as e:
            logger.error(f"⛔ Catbox Unexpected Error ({strategy['name']}): {repr(e)}")
            break

    return None

async def upload_url_to_catbox(file_url: str) -> str | None:
    """Для мелких файлов: отдает ссылку Кетбоксу."""
    return await _upload_logic('urlupload', file_url, is_file=False)

async def upload_file_to_catbox(file_path: str) -> str | None:
    """Для тяжелых файлов с диска."""
    return await _upload_logic('fileupload', file_path, is_file=True)

async def upload_bytes_to_catbox(file_bytes: bytes, filename: str) -> str | None:
    """Для тяжелых файлов из памяти."""
    return await _upload_logic('fileupload', (filename, file_bytes), is_file=True)
