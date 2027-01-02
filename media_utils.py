import os
import asyncio
import io
import logging
import ssl
import socket
import aiohttp
from PIL import Image
from japanese_translator import get_dynamic_proxy_url

try:
    import cv2
except (ImportError, ModuleNotFoundError):
    cv2 = None

logger = logging.getLogger(__name__)


# Pre-built SSL context to avoid blocking ssl.create_default_context()
# or repeated SSLContext() inside the async event loop.
_NO_VERIFY_SSL = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_NO_VERIFY_SSL.check_hostname = False
_NO_VERIFY_SSL.verify_mode = ssl.CERT_NONE


import hashlib
import time
import weakref
from urllib.parse import urlparse

_ORIG_AIOHTTP_CLIENT_SESSION = aiohttp.ClientSession
_DOWNLOAD_SESSIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_HOST_COOLDOWNS: dict[str, float] = {}
_DEAD_DOWNLOAD_URLS: dict[str, float] = {}


def _mark_download_host_unhealthy(host: str, cooldown_sec: float = 20.0) -> None:
    if not host:
        return
    _HOST_COOLDOWNS[host] = max(_HOST_COOLDOWNS.get(host, 0.0), time.monotonic() + cooldown_sec)


def _is_download_host_healthy(host: str) -> bool:
    if not host:
        return True
    until = _HOST_COOLDOWNS.get(host, 0.0)
    if until <= time.monotonic():
        _HOST_COOLDOWNS.pop(host, None)
        return True
    return False


def _mark_dead_download_url(url: str, ttl_sec: float = 600.0) -> None:
    if not url:
        return
    if len(_DEAD_DOWNLOAD_URLS) >= 2048:
        _DEAD_DOWNLOAD_URLS.clear()
    _DEAD_DOWNLOAD_URLS[url] = time.monotonic() + ttl_sec
    try:
        from japanese_translator import mark_media_url_dead
        mark_media_url_dead(url, ttl_sec=ttl_sec)
    except Exception:
        pass


def _is_dead_download_url(url: str) -> bool:
    if not url:
        return False
    until = _DEAD_DOWNLOAD_URLS.get(url, 0.0)
    if until <= time.monotonic():
        _DEAD_DOWNLOAD_URLS.pop(url, None)
        return False
    return True

_BOT_DOWNLOAD_HEADERS = {
    'User-Agent': 'DvachBot/2.0 (imageboard telegram bot; contact: admin@tgach.top)',
    'Accept': 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Accept-Encoding': 'gzip, deflate',
}

_BROWSER_DOWNLOAD_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept': 'image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Accept-Encoding': 'gzip, deflate',
    'Sec-Fetch-Dest': 'image',
    'Sec-Fetch-Mode': 'no-cors',
    'Sec-Fetch-Site': 'cross-site',
}


def _resolve_cdn_referer(domain: str, scheme: str) -> str:
    domain_l = (domain or '').lower()
    if 'gelbooru' in domain_l:
        return 'https://gelbooru.com/'
    if 'xbooru' in domain_l:
        return 'https://xbooru.com/'
    if 'tbib' in domain_l:
        return 'https://tbib.org/'
    if 'konachan.net' in domain_l:
        return 'https://konachan.net/'
    if 'konachan' in domain_l:
        return 'https://konachan.com/'
    if 'yande.re' in domain_l:
        return 'https://yande.re/'
    if 'danbooru' in domain_l or 'donmai.us' in domain_l:
        return 'https://danbooru.donmai.us/'
    if 'aibooru' in domain_l:
        return 'https://aibooru.online/'
    if 'safebooru' in domain_l:
        return 'https://safebooru.org/'
    if 'nekobot' in domain_l:
        return 'https://nekobot.xyz/'
    if 'nekos.best' in domain_l:
        return 'https://nekos.best/'
    if 'nekos.moe' in domain_l:
        return 'https://nekos.moe/'
    if 'purrbot' in domain_l:
        return 'https://purrbot.site/'
    if 'nekos.life' in domain_l:
        return 'https://nekos.life/'
    if 'pic.re' in domain_l:
        return 'https://pic.re/'
    if 'e621' in domain_l or 'e926' in domain_l:
        return 'https://e621.net/'
    if '4cdn' in domain_l or '4chan' in domain_l:
        return 'https://boards.4channel.org/'
    return f'{scheme}://{domain}/'


def _get_shared_download_session(timeout_config: aiohttp.ClientTimeout) -> tuple[aiohttp.ClientSession, bool]:
    """Return a loop-aware keep-alive session unless ClientSession is monkeypatched (tests)."""
    if aiohttp.ClientSession is not _ORIG_AIOHTTP_CLIENT_SESSION:
        connector = aiohttp.TCPConnector(family=socket.AF_INET, ssl=_NO_VERIFY_SSL, force_close=True, enable_cleanup_closed=True)
        return aiohttp.ClientSession(timeout=timeout_config, connector=connector, trust_env=False), True

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        connector = aiohttp.TCPConnector(family=socket.AF_INET, ssl=_NO_VERIFY_SSL, force_close=True, enable_cleanup_closed=True)
        return aiohttp.ClientSession(timeout=timeout_config, connector=connector, trust_env=False), True

    existing = _DOWNLOAD_SESSIONS.get(loop)
    if existing is not None and not existing.closed:
        return existing, False

    connector = aiohttp.TCPConnector(
        family=socket.AF_INET,
        ssl=_NO_VERIFY_SSL,
        limit=64,
        limit_per_host=12,
        ttl_dns_cache=300,
        enable_cleanup_closed=True,
    )
    sess = aiohttp.ClientSession(connector=connector, connector_owner=True, trust_env=False)
    _DOWNLOAD_SESSIONS[loop] = sess
    try:
        from common.task_manager import register_http_client
        register_http_client(sess)
    except Exception:
        pass
    if not getattr(loop, "_mu_dl_session_hooked", False):
        setattr(loop, "_mu_dl_session_hooked", True)
        orig_shutdown = loop.shutdown_asyncgens

        async def _shutdown_with_dl_session():
            cached = _DOWNLOAD_SESSIONS.pop(loop, None)
            if cached is not None and not cached.closed:
                try:
                    await cached.close()
                except Exception:
                    pass
                await asyncio.sleep(0.05)
            await orig_shutdown()

        loop.shutdown_asyncgens = _shutdown_with_dl_session
    return sess, False


async def _download_image_with_proxy(url: str, timeout: int=15, depth: int=0) -> tuple[bytes, int] | None:
    if depth > 3 or not url or _is_dead_download_url(url):
        return None
    current_proxy = get_dynamic_proxy_url()
    timeout_config = aiohttp.ClientTimeout(total=timeout, connect=5, sock_connect=5, sock_read=min(10, timeout))
    parsed_url = urlparse(url)
    domain = parsed_url.netloc
    scheme = parsed_url.scheme
    _, url_ext = os.path.splitext(parsed_url.path)
    url_log = f"host={domain or 'unknown'} ext={url_ext.lower()[:12] or 'none'} sha12={hashlib.sha256(url.encode('utf-8', 'ignore')).hexdigest()[:12]}"
    if aiohttp.ClientSession is _ORIG_AIOHTTP_CLIENT_SESSION and not _is_download_host_healthy(domain):
        logger.debug(f'⏭️ [DEBUG_DL] Пропуск хоста в кулдауне: {url_log}')
        return None
    referer = _resolve_cdn_referer(domain, scheme)
    use_browser_profile = False

    def _is_html_payload(content_type: str, data: bytes) -> bool:
        if any(bad in content_type for bad in ('text/html', 'application/json', 'text/plain', 'application/xml', 'text/xml', 'image/svg+xml')):
            return True
        head = data.lstrip()[:250].lower()
        if head.startswith(b'<') and any(tag in head for tag in (b'<html', b'<!doctype', b'<?xml', b'<svg', b'<head')):
            return True
        return False

    for attempt in range(2):
        req_headers = dict(_BROWSER_DOWNLOAD_HEADERS if use_browser_profile else _BOT_DOWNLOAD_HEADERS)
        req_headers['Referer'] = referer
        if attempt > 0:
            req_headers['Connection'] = 'close'
        session, owns_session = _get_shared_download_session(timeout_config)
        try:
            async def _fetch_with(sess: aiohttp.ClientSession):
                try:
                    async with sess.get(url, headers=req_headers, timeout=timeout_config, allow_redirects=True, proxy=current_proxy) as response:
                        if response.status == 200:
                            content_type = response.headers.get('Content-Type', '').lower()
                            try:
                                content_len = int(response.headers.get('Content-Length') or 0)
                            except (TypeError, ValueError):
                                content_len = 0
                            if content_len > 49.5 * 1024 * 1024:
                                logger.debug(f'⚠️ [DEBUG_DL] Content-Length слишком велик ({content_len} байт) для {url_log}. Пропуск.')
                                return 'too_big', None
                            data = await response.read()
                            if _is_html_payload(content_type, data):
                                error_text = data[:300].decode('utf-8', errors='ignore').replace('\n', ' ')
                                print(f'⚠️ [DEBUG_DL] Ссылка вернула HTML заглушку. Содержимое: {error_text}')
                                return 'html_stub', None
                            if len(data) > 49.5 * 1024 * 1024:
                                logger.debug(f'⚠️ [DEBUG_DL] Файл слишком велик ({len(data)} байт). Пропуск.')
                                return 'too_big', None
                            if len(data) > 0:
                                logger.debug(f'✅ [DEBUG_DL] Скачано {len(data)} байт.')
                                return 'ok', (data, len(data))
                        elif response.status in (403, 406):
                            logger.debug(f'⚠️ [DEBUG_DL] Статус {response.status} для {url_log}.')
                            return 'forbidden', None
                        elif response.status in (400, 404, 410, 451):
                            logger.debug(f'⚠️ [DEBUG_DL] Перманентный статус ответа: {response.status} для {url_log}. Пропуск.')
                            return 'perm_error', None
                        elif response.status == 429 or response.status >= 500:
                            logger.debug(f'⚠️ [DEBUG_DL] Лимит/сервер {response.status} для {url_log}.')
                            return 'host_throttled', None
                        else:
                            logger.debug(f'⚠️ [DEBUG_DL] Статус ответа: {response.status} для {url_log}')
                except (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError, aiohttp.ClientPayloadError, asyncio.TimeoutError, OSError) as e:
                    if current_proxy:
                        logger.debug(f'⚠️ [DEBUG_DL] Сбой прокси ({e}). Пробую DIRECT...')
                        try:
                            async with sess.get(url, headers=req_headers, timeout=timeout_config, allow_redirects=True, proxy=None) as response:
                                if response.status == 200:
                                    content_type = response.headers.get('Content-Type', '').lower()
                                    data = await response.read()
                                    if _is_html_payload(content_type, data) or len(data) > 49.5 * 1024 * 1024:
                                        return 'perm_error', None
                                    if len(data) > 0:
                                        logger.debug('✅ [DEBUG_DL] Успех через DIRECT.')
                                        return 'ok', (data, len(data))
                                elif response.status in (400, 404, 410, 451):
                                    return 'perm_error', None
                                elif response.status in (403, 406):
                                    return 'forbidden', None
                        except Exception as direct_err:
                            logger.debug(f'⚠️ [DEBUG_DL] DIRECT fallback failed: {direct_err}')
                    raise e
                return 'retry', None

            if owns_session:
                async with session:
                    outcome, payload = await _fetch_with(session)
            else:
                outcome, payload = await _fetch_with(session)

            if outcome == 'ok':
                return payload
            if outcome in ('html_stub', 'too_big', 'perm_error'):
                _mark_dead_download_url(url)
                return None
            if outcome == 'host_throttled':
                _mark_download_host_unhealthy(domain, 15.0)
                return None
            if outcome == 'forbidden':
                if not use_browser_profile and attempt == 0:
                    use_browser_profile = True
                    continue
                _mark_dead_download_url(url)
                return None
        except asyncio.TimeoutError:
            if attempt == 0:
                await asyncio.sleep(0.2)
                continue
            logger.debug('⛔ [DEBUG_DL] Таймаут соединения.')
        except Exception as e:
            if attempt == 0 and isinstance(e, (aiohttp.ServerDisconnectedError, aiohttp.ClientPayloadError, aiohttp.ClientConnectionError)):
                continue
            logger.debug(f'⛔ [DEBUG_DL] Исключение: {type(e).__name__}: {e}')
            break
    return None

def extract_msg_media_file_id(msg):
    if not msg: return None
    if getattr(msg, 'photo', None): return msg.photo[-1].file_id
    if getattr(msg, 'video', None):
        thumb = getattr(msg.video, 'thumbnail', None) or getattr(msg.video, 'thumb', None)
        return thumb.file_id if thumb else msg.video.file_id
    if getattr(msg, 'animation', None):
        thumb = getattr(msg.animation, 'thumbnail', None) or getattr(msg.animation, 'thumb', None)
        return thumb.file_id if thumb else msg.animation.file_id
    if getattr(msg, 'video_note', None):
        thumb = getattr(msg.video_note, 'thumbnail', None) or getattr(msg.video_note, 'thumb', None)
        return thumb.file_id if thumb else msg.video_note.file_id
    if getattr(msg, 'sticker', None): return msg.sticker.file_id
    if getattr(msg, 'document', None):
        thumb = getattr(msg.document, 'thumbnail', None) or getattr(msg.document, 'thumb', None)
        return thumb.file_id if thumb else msg.document.file_id
    return None

async def prepare_gif_for_media_group(gif_bytes: bytes) -> tuple[bytes, str, str]:
    """Convert animated GIF bytes to Telegram-album-compatible H.264 MP4 via ffmpeg,
    or extract crisp JPEG first frame if ffmpeg is unavailable/fails.
    Returns (bytes, media_type, ext).
    """
    import shutil
    import tempfile

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin and gif_bytes:
        src_path = ""
        dst_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".gif", delete=False) as tf_in:
                tf_in.write(gif_bytes)
                src_path = tf_in.name
            dst_path = src_path[:-4] + ".mp4"
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                "-y",
                "-i",
                src_path,
                "-movflags",
                "+faststart",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "24",
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-an",
                dst_path,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.communicate(), timeout=6.0)
            if proc.returncode == 0 and os.path.exists(dst_path):
                with open(dst_path, "rb") as f_out:
                    mp4_bytes = f_out.read()
                if len(mp4_bytes) > 512 and len(mp4_bytes) <= 49.5 * 1024 * 1024:
                    return mp4_bytes, "video", "mp4"
        except Exception:
            pass
        finally:
            for tmp_p in (src_path, dst_path):
                if tmp_p and os.path.exists(tmp_p):
                    try:
                        os.unlink(tmp_p)
                    except OSError:
                        pass

    def _extract_frame_jpg(raw: bytes) -> bytes | None:
        try:
            with Image.open(io.BytesIO(raw)) as im:
                im.seek(0)
                rgb = im.convert("RGB")
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=92)
                return buf.getvalue()
        except Exception:
            return None

    loop = asyncio.get_running_loop()
    jpg_bytes = await loop.run_in_executor(None, _extract_frame_jpg, gif_bytes)
    if jpg_bytes:
        return jpg_bytes, "photo", "jpg"
    return gif_bytes, "animation", "gif"


def _resize_image_if_needed(image_bytes: bytes) -> bytes:
    """
    (СИНХРОННАЯ) Оптимизированная проверка и ресайз.
    ВАЖНО: Пропускает видео (MP4, WebM) и анимированные GIF без изменений, чтобы не ломать кодировку.
    Корректно обрабатывает прозрачность RGBA/LA на белый фон без черных артефактов.
    """
    MAX_DIMENSION_SUM = 4096
    MAX_SINGLE_SIDE = 2560
    MAX_ASPECT_RATIO = 20.0
    MAX_FILE_SIZE_BYTES = 3.5 * 1024 * 1024
    if not image_bytes:
        return image_bytes
    header = image_bytes[:12]
    is_media_format = b'ftyp' in header or header.startswith(b'\x1aE\xdf\xa3') or header.startswith(b'GIF8')
    if is_media_format:
        return image_bytes
    try:
        input_size = len(image_bytes)
        with Image.open(io.BytesIO(image_bytes)) as img:
            width, height = img.size
            format_original = img.format
            if getattr(img, 'is_animated', False):
                return image_bytes
            needs_resize_dims = (
                width + height > MAX_DIMENSION_SUM
                or max(width, height) > MAX_SINGLE_SIDE
                or width / height > MAX_ASPECT_RATIO
                or height / width > MAX_ASPECT_RATIO
            )
            if not needs_resize_dims and input_size <= MAX_FILE_SIZE_BYTES:
                if (format_original == 'PNG' and input_size > 2.5 * 1024 * 1024) or format_original == 'WEBP':
                    pass
                else:
                    return image_bytes

            # Корректная обработка прозрачности (белый фон вместо черного)
            if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
                alpha_img = img.convert('RGBA')
                bg = Image.new('RGB', alpha_img.size, (255, 255, 255))
                bg.paste(alpha_img, mask=alpha_img.split()[3])
                img = bg
            else:
                img = img.convert('RGB')

            new_width, new_height = (width, height)
            if max(new_width, new_height) > MAX_SINGLE_SIDE:
                scale_factor = MAX_SINGLE_SIDE / max(new_width, new_height)
                new_width = int(new_width * scale_factor)
                new_height = int(new_height * scale_factor)
            if new_width + new_height > MAX_DIMENSION_SUM:
                scale_factor = MAX_DIMENSION_SUM / (new_width + new_height)
                new_width = int(new_width * scale_factor)
                new_height = int(new_height * scale_factor)
            if new_width / new_height > MAX_ASPECT_RATIO:
                new_width = int(new_height * MAX_ASPECT_RATIO)
            elif new_height / new_width > MAX_ASPECT_RATIO:
                new_height = int(new_width * MAX_ASPECT_RATIO)
            if new_width != width or new_height != height:
                img = img.resize((max(1, new_width), max(1, new_height)), Image.LANCZOS)
            quality = 90
            output_buffer = io.BytesIO()
            img.save(output_buffer, format='JPEG', quality=quality)
            current_size = output_buffer.tell()
            while current_size > MAX_FILE_SIZE_BYTES and quality > 10:
                output_buffer.seek(0)
                output_buffer.truncate(0)
                if quality < 60:
                    img = img.resize((int(img.width * 0.85), int(img.height * 0.85)), Image.LANCZOS)
                quality -= 10
                img.save(output_buffer, format='JPEG', quality=quality)
                current_size = output_buffer.tell()
            return output_buffer.getvalue()
    except Exception:
        return image_bytes
