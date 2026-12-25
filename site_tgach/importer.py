import asyncio

"""
importer.py
This module contains the ThreadImporter class, which is responsible for importing threads and posts from various imageboard platforms.
It handles the downloading of media files, normalizes HTML content, and interacts with a database to store posts and threads.
Classes:
    - MemoryUploadFile: A wrapper class for BytesIO that simulates the behavior of UploadFile from FastAPI.
    - ThreadImporter: A class that manages the import of threads and posts, including media handling and database interactions.
Methods:
    - _cleanup: Rolls back transactions by deleting created posts in case of an error during insertion.
    - _normalize_html_sync: Synchronously normalizes raw HTML content by removing unwanted tags and replacing specific terms.
    - normalize_html: Asynchronously normalizes HTML content using a thread pool executor.
    - _safe_request: Safely makes an HTTP request with retries for handling transient errors.
    - fetch_json: Fetches JSON data from a given URL, handling various imageboard-specific URL formats.
    - extract_posts_data: Extracts post data from the fetched JSON response.
    - _process_single_post_media: Downloads and processes media files associated with a single post, handling various URL formats and ensuring proper uploads.
Constants:
    - PROXY_URL: The URL for the proxy server used for HTTP requests.
    - RE_LINK_REF: A regular expression pattern for matching link references in posts.
    """
import httpx
import re
import random
import os
import json
import time
import logging
from io import BytesIO
from typing import List, Dict, Any, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

# Импорты проекта
from warhammer_mode import warhammer_transform
from site_tgach.security import is_safe_url, ALLOWED_IMPORT_DOMAINS
from site_tgach.image_processing import (
    apply_grimdark_filter_async,
    process_and_upload_image,
    is_valid_media_magic,
)
from common.bot_pool import global_bot_pool
from common.async_file_io import read_json_file_async
from common.secret_redaction import install_logging_redaction

# Добавлены функции очередей из старой версии
import uuid
from common.database import (
    get_db_connection,
    register_file_owner,
    add_to_mirror_queue,
    add_to_hf_queue,
    get_file_mirrors,
    create_post,
    create_thread_entry,
    get_post_for_broadcast,
    update_thread_last_updated,
    process_backlinks,
)
from common.db_pool import db_lock
from common.config import BIND_IPV4

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
install_logging_redaction()
logger = logging.getLogger("importer")

PROXY_URL = None
RE_LINK_REF = re.compile(r"(?:>>|&gt;&gt;)(\d+)")


def _should_verify_tls() -> bool:
    """Enable TLS verification by default unless explicitly opted out via env."""
    return os.getenv("IMPORTER_INSECURE_SKIP_VERIFY", "").strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    )


class MemoryUploadFile:
    """
    Класс-обертка для BytesIO, имитирующий поведение UploadFile из FastAPI.
    """

    __slots__ = ("file", "filename", "content_type", "headers", "size")

    def __init__(self, file: BytesIO, filename: str, content_type: str):
        self.file = file
        self.filename = filename
        self.content_type = content_type
        self.headers = {"content-type": content_type}
        self.size = file.getbuffer().nbytes

    async def read(self, size: int = -1) -> bytes:
        return self.file.read(size)

    async def seek(self, offset: int) -> int:
        return self.file.seek(offset)

    async def close(self) -> None:
        pass


class ThreadImporter:
    MEDIA_CONCURRENCY_LIMIT = 2
    MAX_MEDIA_DOWNLOAD_SIZE = 50 * 1024 * 1024  # 50 MB (Telegram limit & 1GB VPS RAM safety)
    BLOCKED_MIME_TYPES = {
        "text/html", "application/json", "text/plain", "text/xml",
        "image/svg+xml", "application/xml", "application/javascript",
        "text/javascript", "application/x-sh", "application/x-msdownload",
    }

    def __init__(self, bot, file_storage_channel_id: int):
        self.bot = bot
        self.channel_id = file_storage_channel_id
        self.client: Optional[httpx.AsyncClient] = None
        self._cpu_executor: Optional[ThreadPoolExecutor] = None
        self.created_post_ids: List[int] = []

    def _ensure_cpu_executor(self):
        if self._cpu_executor is None or getattr(self._cpu_executor, "_shutdown", False):
            self._cpu_executor = ThreadPoolExecutor(max_workers=4)

    def close(self):
        if self._cpu_executor and not getattr(self._cpu_executor, "_shutdown", False):
            self._cpu_executor.shutdown(wait=False, cancel_futures=True)
        self._cpu_executor = None

    async def _cleanup(self) -> None:
        """
        Механизм отката транзакции. Если во время вставки произошла ошибка,
        удаляет все уже созданные посты.
        """
        if not self.created_post_ids:
            return
        logger.warning(
            f"⚠️ ROLLBACK: Удаление {len(self.created_post_ids)} созданных постов..."
        )
        try:
            async with db_lock, get_db_connection() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                chunk_size = 900
                for i in range(0, len(self.created_post_ids), chunk_size):
                    chunk = self.created_post_ids[i : i + chunk_size]
                    if not chunk:
                        continue
                    placeholders = ",".join(["?"] * len(chunk))
                    await conn.execute(
                        f"DELETE FROM Posts WHERE post_num IN ({placeholders})", chunk
                    )
                    str_chunk = [str(x) for x in chunk]
                    await conn.execute(
                        f"DELETE FROM Threads WHERE thread_id IN ({placeholders})",
                        str_chunk,
                    )
                await conn.commit()
            logger.info("✅ Rollback выполнен успешно.")
        except Exception as e:
            logger.error(f"❌ CRITICAL ROLLBACK FAIL: {e}", exc_info=True)

    def _normalize_html_sync(self, raw_html: str) -> str:
        if not raw_html:
            return ""

        replacements = {
            r"двачер": "тгачер",
            r"двач": "тгач",
            r"харкач": "тгач",
            r"сосач": "тгач",
            r"двощ": "тгач",
            r"абу": "админ",
            r"mailru": "tganon",
            r"2ch\.su": "tgach.site",
            r"2ch\.org": "tgach.site",
            r"4chan\.org": "tgach.site",
            r"2chan": "tgach",
            r"4chan": "tgach",
            r"2ch": "tgach",
        }
        for pattern, replacement in replacements.items():
            raw_html = re.sub(pattern, replacement, raw_html, flags=re.IGNORECASE)

        import warnings

        warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

        try:
            soup = BeautifulSoup(raw_html, "lxml")
        except Exception:
            soup = BeautifulSoup(raw_html, "html.parser")

        for tag in soup.find_all(
            [
                "script",
                "style",
                "iframe",
                "object",
                "embed",
                "applet",
                "form",
                "button",
                "meta",
                "link",
                "wbr",
                "img",
            ]
        ):
            tag.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for block in soup.find_all(["p", "div"]):
            block.insert_after("\n")
            block.unwrap()
        for span in soup.find_all("span", class_="spoiler"):
            content = span.get_text()
            span.replace_with(f"||{content}||")
        for a in soup.find_all("a"):
            href = a.get_text()
            a.replace_with(href)

        clean_text = soup.get_text()
        clean_text = re.sub(r"\s*\(OP\)", "", clean_text)
        clean_text = re.sub(r" +", " ", clean_text)
        clean_text = re.sub(r"\n\s*\n", "\n\n", clean_text)
        return clean_text.strip()

    async def normalize_html(self, raw_html: str) -> str:
        self._ensure_cpu_executor()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._cpu_executor, self._normalize_html_sync, raw_html
        )

    async def _safe_request(
        self, url: str, retries: int = 3
    ) -> Optional[httpx.Response]:
        url = url.strip()
        if not is_safe_url(url, allowed_domains=ALLOWED_IMPORT_DOMAINS):
            logger.warning(f"🛡️ SSRF BLOCKED request to unsafe URL: {url}")
            return None

        parsed_url = urlparse(url)
        hostname = (parsed_url.hostname or "").lower()
        is_2ch = hostname == "2ch.hk" or hostname.endswith(".2ch.hk") or hostname == "2ch.life" or hostname.endswith(".2ch.life")

        for i in range(retries):
            try:
                # Используем временный клиент для каждого файла, чтобы избежать проблем с пулом соединений (RemoteProtocolError)
                # Это чуть медленнее, но гораздо надежнее для 2ch/4chan
                req_headers = {"User-Agent": self.client.headers.get("user-agent", "Mozilla/5.0")} if self.client else {"User-Agent": "Mozilla/5.0"}

                # Передаем куки только если это 2ch (для доступа к скрытым разделам, если есть пасскод)
                req_cookies = self.client.cookies if (self.client and is_2ch) else None
                verify_tls = _should_verify_tls()

                async with httpx.AsyncClient(
                    verify=verify_tls,
                    http2=False,
                    follow_redirects=False,
                    timeout=httpx.Timeout(timeout=30.0, connect=10.0, read=25.0, write=10.0),
                    cookies=req_cookies,
                    transport=httpx.AsyncHTTPTransport(
                        local_address=BIND_IPV4, retries=2, proxy=PROXY_URL, verify=verify_tls
                    ),
                ) as media_client:
                    async with media_client.stream("GET", url, headers=req_headers) as resp:
                        if resp.status_code == 200:
                            # 1. Content-Length header validation
                            cl_header = resp.headers.get("content-length")
                            if cl_header:
                                try:
                                    if int(cl_header) > self.MAX_MEDIA_DOWNLOAD_SIZE:
                                        logger.warning(f"⚠️ Media file too large ({cl_header} bytes > {self.MAX_MEDIA_DOWNLOAD_SIZE}): {url}")
                                        return None
                                except ValueError:
                                    pass

                            # 2. Content-Type header validation
                            ct = (resp.headers.get("content-type") or "").lower().split(";")[0].strip()
                            if ct in self.BLOCKED_MIME_TYPES or any(b in ct for b in ("html", "javascript", "svg", "xml")):
                                logger.warning(f"⚠️ Blocked MIME type ({ct}) from {url}")
                                return None

                            # 3. Stream chunks with size cap and early magic byte validation
                            accumulated = bytearray()
                            magic_verified = False
                            async for chunk in resp.aiter_bytes():
                                accumulated.extend(chunk)
                                if not magic_verified and len(accumulated) >= 32:
                                    if not is_valid_media_magic(bytes(accumulated[:32])):
                                        logger.warning(f"⚠️ Disallowed or corrupted media content magic from {url}")
                                        return None
                                    magic_verified = True
                                if len(accumulated) > self.MAX_MEDIA_DOWNLOAD_SIZE:
                                    logger.warning(f"⚠️ Stream exceeded {self.MAX_MEDIA_DOWNLOAD_SIZE} bytes: {url}")
                                    return None

                            if not magic_verified and accumulated:
                                if not is_valid_media_magic(bytes(accumulated)):
                                    logger.warning(f"⚠️ Disallowed or corrupted media content magic from {url}")
                                    return None

                            return httpx.Response(
                                status_code=200,
                                content=bytes(accumulated),
                                headers=resp.headers,
                                request=resp.request,
                            )
                        if resp.status_code == 404:
                            logger.warning(f"⚠️ 404 Not Found: {url}")
                            return None
                        if 300 <= resp.status_code < 400:
                            logger.warning(f"🛡️ Blocked redirect ({resp.status_code}) for media URL: {url}")
                            return None
                        if resp.status_code in [403, 503, 429]:
                            logger.warning(
                                f"⚠️ Server returned {resp.status_code}. Retrying..."
                            )
                            await asyncio.sleep(2 * (i + 1))
                            continue
                        resp.raise_for_status()
                        return None
            except (
                httpx.TimeoutException,
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.ConnectError,
            ) as e:
                # Логируем как warning, так как будет ретрай
                logger.warning(
                    f"⚠️ Network error downloading {url} (Attempt {i+1}): {e}"
                )
                await asyncio.sleep(1)
            except Exception as e:
                err_name = type(e).__name__
                logger.error(f"❌ ERROR ({err_name}) downloading {url}: {e}")
                if i == retries - 1:
                    logger.error(f"❌ Failed final request to {url}")
                await asyncio.sleep(1.0)
        return None

    async def fetch_json(self, url: str) -> Any:
        target_url = url.strip().split("#")[0]
        # Логика преобразования URL (4chan, dobrochan, 2chan)
        if "4chan.org" in target_url or "4channel.org" in target_url:
            parts = target_url.split("/")
            try:
                if "thread" in parts:
                    idx = parts.index("thread")
                    if 0 < idx < len(parts) - 1:
                        board = parts[idx - 1]
                        thread_id = parts[idx + 1].split(".")[0]
                        target_url = f"https://a.4cdn.org/{board}/thread/{thread_id}.json"
            except (ValueError, IndexError):
                import traceback; traceback.print_exc()
        if "dobrochan" in target_url:
            if target_url.endswith(".xhtml") or target_url.endswith(".html"):
                target_url = target_url.replace(".xhtml", ".json").replace(
                    ".html", ".json"
                )
        elif "2chan.net" in target_url:
            if target_url.endswith(".htm"):
                target_url = target_url[:-4] + ".json"
            elif not target_url.endswith(".json"):
                target_url += ".json"
        elif target_url.endswith(".html"):
            target_url = target_url[:-5] + ".json"

        logger.info(f"🌐 Fetching JSON: {target_url}")
        if not is_safe_url(target_url, allowed_domains=ALLOWED_IMPORT_DOMAINS):
            logger.warning(f"🛡️ SSRF BLOCKED fetch from unsafe/disallowed URL: {target_url}")
            raise ValueError(f"SSRF Protection: URL {target_url} is not allowed or unsafe")
        if self.client is None:
            raise RuntimeError("HTTP client is not initialized")

        try:
            MAX_JSON_SIZE = 10 * 1024 * 1024
            async with self.client.stream(
                "GET", target_url, follow_redirects=False
            ) as response:
                if response.status_code != 200:
                    raise Exception(f"HTTP {response.status_code}")
                data_accumulated = bytearray()
                async for chunk in response.aiter_bytes():
                    data_accumulated.extend(chunk)
                    if len(data_accumulated) > MAX_JSON_SIZE:
                        raise Exception("JSON too large (Limit 10MB)")
                raw_bytes = bytes(data_accumulated)
                try:
                    return json.loads(raw_bytes)
                except UnicodeDecodeError:
                    enc = response.encoding or "cp1251"
                    return json.loads(raw_bytes.decode(enc, errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError) as jde:
            logger.warning(f"Server returned non-JSON response from {target_url}: {jde}")
            raise ValueError(f"Server returned non-JSON response from {target_url}") from jde
        except Exception as e:
            logger.error(f"Fetch error: {e}", exc_info=True)
            raise e

    def extract_posts_data(self, json_data: Any) -> List[Dict]:
        if isinstance(json_data, dict):
            if "posts" in json_data and isinstance(json_data["posts"], list):
                return json_data["posts"]
            if (
                "threads" in json_data
                and isinstance(json_data["threads"], list)
                and json_data["threads"]
                and isinstance(json_data["threads"][0], dict)
            ):
                return json_data["threads"][0].get("posts", [])
            for v in json_data.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    if any(k in v[0] for k in ("comment", "no", "num", "com")):
                        return v
        elif isinstance(json_data, list):
            return json_data
        raise ValueError("Unknown JSON structure: could not find posts list")

    async def _process_single_post_media(
        self,
        post: Dict,
        base_url: str,
        domain_root: str,
        semaphore: asyncio.Semaphore,
        stream: str = "ru",
        board_id: str = "b",
    ) -> List[Dict]:
        """
        Универсальный загрузчик файлов.
        """
        uploaded_files = []
        files_to_download = []

        # Сбор ссылок на файлы из JSON
        if post.get("files"):
            for f in post["files"]:
                if not isinstance(f, dict):
                    continue
                path = f.get("path") or f.get("src") or f.get("url")
                name = (
                    f.get("name")
                    or f.get("filename")
                    or f.get("displayname")
                    or f.get("fullname")
                )
                if not path and f.get("thumbnail"):
                    path = f["thumbnail"]
                if path:
                    if not name:
                        name = str(path).split("/")[-1]
                    files_to_download.append({"path": str(path), "name": str(name)})

        tim = post.get("tim") or post.get("renamed_filename")
        ext = post.get("ext")
        if tim and ext:
            filename = str(tim) + str(ext)
            display_name = (post.get("filename") or str(tim)) + str(ext)
            if not any(f["name"] == display_name for f in files_to_download):
                files_to_download.append({"path": filename, "name": display_name})

        if post.get("extra_files"):
            for ef in post["extra_files"]:
                if not isinstance(ef, dict):
                    continue
                if ef.get("tim") and ef.get("ext"):
                    filename = str(ef["tim"]) + str(ef["ext"])
                    display_name = (ef.get("filename") or str(ef["tim"])) + str(
                        ef["ext"]
                    )
                    files_to_download.append({"path": filename, "name": display_name})

        target_files = files_to_download[:4]
        if not target_files:
            return []

        downloaded_versions: List[Dict[str, Any]] = []

        async with semaphore:
            for f in target_files:
                raw_path = f["path"].strip()
                if not raw_path:
                    continue
                urls_to_try = []
                if raw_path.startswith("http"):
                    urls_to_try.append(raw_path)
                elif raw_path.startswith("//"):
                    urls_to_try.append(f"https:{raw_path}")
                elif raw_path.startswith("/"):
                    urls_to_try.append(f"{domain_root}{raw_path}")
                else:
                    if "ejchan" in domain_root or "ejchan" in base_url:
                        if "/res/" in base_url:
                            src_base = base_url.replace("/res/", "/src/")
                            urls_to_try.append(f"{src_base}{raw_path}")
                        elif "/src/" not in base_url:
                            urls_to_try.append(f"{base_url}src/{raw_path}")
                        urls_to_try.append(f"{base_url}{raw_path}")
                    elif "4cdn" in base_url:
                        urls_to_try.append(f"{base_url}{raw_path}")
                    elif "2chan.net" in domain_root:
                        urls_to_try.append(f"{base_url}{raw_path}")
                        if "/res/" in base_url:
                            root_board = base_url.replace("/res/", "/")
                            urls_to_try.append(f"{root_board}src/{raw_path}")
                    else:
                        urls_to_try.append(f"{base_url}{raw_path}")
                        if "/" not in raw_path:
                            urls_to_try.append(f"{base_url}src/{raw_path}")

                downloaded_buffer = None
                content_type = None

                for media_url in urls_to_try:
                    try:
                        resp = await self._safe_request(media_url, retries=2)
                        if resp and resp.status_code == 200:
                            if not is_valid_media_magic(resp.content):
                                logger.warning(
                                    f"⚠️ Disallowed or corrupted media content from {media_url}"
                                )
                                continue
                            ct = resp.headers.get("content-type", "")
                            downloaded_buffer = BytesIO(resp.content)
                            content_type = ct or "application/octet-stream"

                            # Warhammer Grimdark Filter (если нужно)
                            if (
                                board_id == "wh40k"
                                and content_type
                                and content_type.startswith("image/")
                            ):
                                raw_bytes = downloaded_buffer.getvalue()
                                processed_bytes = await apply_grimdark_filter_async(
                                    raw_bytes
                                )
                                downloaded_buffer = BytesIO(processed_bytes)
                            break
                    except Exception:
                        continue

                if not downloaded_buffer:
                    continue
                downloaded_versions.append(
                    {
                        "buffer": downloaded_buffer,
                        "name": f["name"],
                        "content_type": content_type,
                        "size": downloaded_buffer.getbuffer().nbytes,
                    }
                )
        if not downloaded_versions:
            return []
        for file_data in downloaded_versions:
            try:
                res = None
                max_upload_retries = 2 if global_bot_pool else 1
                for upload_attempt in range(max_upload_retries):
                    try:
                        if global_bot_pool:
                            uploader_bot_id, uploader_bot = global_bot_pool.get_next_bot(stream)
                        else:
                            uploader_bot = self.bot
                            uploader_bot_id = getattr(self.bot, "id", 0)
                        file_data["buffer"].seek(0)
                        fake_file = MemoryUploadFile(
                            file_data["buffer"], file_data["name"], file_data["content_type"]
                        )
                        res = await process_and_upload_image(
                            fake_file, 50 * 1024 * 1024, uploader_bot, self.channel_id  # type: ignore[arg-type]
                        )
                        if res:
                            break
                    except Exception as upload_err:
                        err_str = str(upload_err).lower()
                        if "flood" in err_str or "retry after" in err_str or "429" in err_str:
                            if global_bot_pool and uploader_bot_id:
                                global_bot_pool.mark_bot_cooldown(uploader_bot_id, 30.0)
                        if upload_attempt == max_upload_retries - 1:
                            raise

                if res:
                    fname = res.get("filename") or file_data["name"]
                    res["filename"] = fname

                    oid = res.get("original_file_id")
                    if oid:
                        if str(oid).startswith(("http://", "https://")):
                            res["original_url"] = oid
                        else:
                            res["original_url"] = f"/files/{str(oid).strip('/')}"
                    else:
                        res["original_url"] = f"/files/{fname}"

                    tid = res.get("thumbnail_file_id")
                    if tid:
                        if not str(tid).startswith(("http://", "https://")):
                            res["thumbnail_url"] = f"/files/{str(tid).strip('/')}"
                        else:
                            res["thumbnail_url"] = tid

                    res["_bot_id"] = uploader_bot_id
                    uploaded_files.append(res)

                    if uploader_bot_id:
                        if oid and not str(oid).startswith("http"):
                            await register_file_owner(oid, uploader_bot_id)
                        if tid and not str(tid).startswith("http"):
                            await register_file_owner(tid, uploader_bot_id)
            except Exception as e:
                logger.error(f"⚠️ Upload error for file {file_data['name']}: {e}", exc_info=True)
                continue

        return uploaded_files

    class _RefReplacer:
        def __init__(self, id_map: Dict[str, int]):
            self.id_map = id_map
            self.reply_to_id: Optional[int] = None

        def __call__(self, match) -> str:
            old_ref = match.group(1)
            if old_ref in self.id_map:
                new_id = self.id_map[old_ref]
                if self.reply_to_id is None:
                    self.reply_to_id = new_id
                return f">>{new_id}"
            # Если ссылки нет в карте переназначения, возвращаем её как есть, а не пустую строку
            return match.group(0)

    async def _fix_content_links_and_find_reply(
        self, text: str, id_map: Dict[str, int]
    ) -> Tuple[str, Optional[int]]:
        if not text:
            return text, None

        replacer = self._RefReplacer(id_map)
        new_text = RE_LINK_REF.sub(replacer, text)
        return new_text, replacer.reply_to_id

    async def process_thread(
        self,
        source_url: str,
        target_board: str,
        stream: str = "ru",
        sim_settings: Optional[dict] = None,
    ):
        use_sim = bool(sim_settings and sim_settings.get("enabled", False))
        task_id = str(uuid.uuid4()) if use_sim else None
        logger.info(
            f"🚀 START IMPORT: {source_url} -> /{target_board}/ [{stream}] Sim: {use_sim}"
        )

        parsed_url = urlparse(source_url)
        current_referer = f"{parsed_url.scheme}://{parsed_url.netloc}/"
        current_origin = f"{parsed_url.scheme}://{parsed_url.netloc}"

        # Cookie logic
        cookie_filename = "cookies.json"
        if (
            "4chan.org" in source_url
            or "4channel.org" in source_url
            or "4cdn.org" in source_url
        ):
            cookie_filename = "cookies_4chan.json"
            logger.info("🍪 Detected 4chan. Using cookies_4chan.json")
        cookies = {}
        try:
            base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            cookie_path = os.path.join(base_path, cookie_filename)
            if not os.path.exists(cookie_path):
                cookie_path = cookie_filename
            if os.path.exists(cookie_path):
                cookies = await read_json_file_async(cookie_path)
                logger.info(
                    f"🍪 Loaded cookies from {cookie_filename}: {list(cookies.keys())}"
                )
            else:
                logger.warning(f"⚠️ Cookie file {cookie_filename} not found.")
        except Exception as e:
            logger.warning(f"⚠️ Cookie load error: {e}")

        custom_ua = cookies.pop("user_agent", None)
        headers = {
            "User-Agent": custom_ua
            or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": current_referer,
            "Origin": current_origin,
            "Connection": "keep-alive",
        }

        # Configured Transport from New Version
        verify_tls = _should_verify_tls()
        transport = httpx.AsyncHTTPTransport(
            local_address=BIND_IPV4,  # Принудительный IPv4 для OpenVPN
            retries=3,
            verify=verify_tls,
            http2=False,  # Строго HTTP/1.1
            proxy=PROXY_URL,
        )

        async with httpx.AsyncClient(
            transport=transport,
            follow_redirects=True,
            headers=headers,
            cookies=cookies,
            trust_env=True,
            timeout=httpx.Timeout(timeout=45.0, connect=10.0, read=35.0, write=10.0),
        ) as client:
            self.client = client
            self.created_post_ids.clear()

            try:
                # === Phase 1: Fetching JSON ===
                logger.info("⏳ Phase 1: Fetching & Parsing JSON...")
                try:
                    data = await self.fetch_json(source_url)
                    posts = self.extract_posts_data(data)
                    logger.info(f"✅ Phase 1 SUCCESS: Found {len(posts)} posts.")
                except Exception as e:
                    logger.error(
                        f"❌ Phase 1 FAIL: Failed to fetch/parse thread JSON: {e}",
                        exc_info=True,
                    )
                    return

                total_posts = len(posts)
                if total_posts == 0:
                    logger.warning("⚠️ Empty thread, skipping.")
                    return

                # Persona Setup
                unique_personas_count = max(3, int(total_posts / 4.5))
                personas = [
                    int(random.randint(-9999999, -1000000))
                    for _ in range(unique_personas_count)
                ]
                op_persona_id = personas[0]

                # URL Logic
                base_url = source_url
                is_4chan = (
                    "4chan" in source_url
                    or "4channel" in source_url
                    or "4cdn" in source_url
                )
                parsed_source = urlparse(source_url)
                domain_root = f"{parsed_source.scheme}://{parsed_source.netloc}"
                if is_4chan:
                    parts = source_url.split("/")
                    board_name = "b"
                    for i, part in enumerate(parts):
                        if "boards.4chan" in part or "boards.4channel" in part:
                            if i + 1 < len(parts):
                                board_name = parts[i + 1]
                            break
                    base_url = f"https://i.4cdn.org/{board_name}/"
                else:
                    base_url = "/".join(source_url.split("/")[:-1]) + "/"

                logger.info(f"📷 Media Base URL: {base_url}")

                # === Phase 2: Processing Posts ===
                prepared_posts = []
                semaphore = asyncio.Semaphore(self.MEDIA_CONCURRENCY_LIMIT)
                logger.info("⏳ Phase 2: Downloading media & normalizing HTML...")

                next_log_threshold = 0
                for i, post_item in enumerate(posts):
                    # Logging Progress
                    current_pct = (i + 1) / total_posts * 100
                    if current_pct >= next_log_threshold or i == total_posts - 1:
                        logger.info(
                            f"   ...Processed {i+1}/{total_posts} posts ({int(current_pct)}%)"
                        )
                        next_log_threshold += 10

                    is_op = i == 0
                    try:
                        if not isinstance(post_item, dict):
                            raise ValueError("Malformed post item")
                        old_id = str(post_item.get("num") or post_item.get("no") or post_item.get("id") or i)
                        raw_text = (
                            post_item.get("comment") or post_item.get("com") or post_item.get("body") or ""
                        )
                        if not isinstance(raw_text, str):
                            raw_text = str(raw_text)
                        raw_text = raw_text.replace("<wbr>", "")
                        clean_text = await self.normalize_html(raw_text)

                        raw_subject = post_item.get("subject") or post_item.get("sub") or ""
                        clean_subject = await self.normalize_html(str(raw_subject)) if raw_subject else ""

                        if target_board == "wh40k":
                            _, w_content = warhammer_transform(
                                clean_text, allow_image=False
                            )
                            clean_text = w_content

                        author_id = op_persona_id if is_op else random.choice(personas)
                        if not use_sim:
                            offset_seconds = (total_posts - i) * 60
                            post_timestamp = time.time() - offset_seconds
                        else:
                            post_timestamp = 0

                        files_data = await self._process_single_post_media(
                            post_item,
                            base_url,
                            domain_root,
                            semaphore,
                            stream,
                            board_id=target_board,
                        )

                        prepared_posts.append(
                            {
                                "old_id": old_id,
                                "text": clean_text,
                                "subject": clean_subject,
                                "files": files_data,
                                "timestamp": post_timestamp,
                                "author_id": author_id,
                                "is_op": is_op,
                                "raw_text": post_item.get("comment") or post_item.get("com") or "",
                            }
                        )
                    except Exception as post_error:
                        if is_op:
                            logger.error(
                                f"❌ Failed to process OP post (post 0). Aborting thread import: {post_error}"
                            )
                            return
                        logger.error(
                            f"⚠️ Error processing post {i} (skipped): {post_error}"
                        )
                        continue

                if not prepared_posts:
                    return

                if use_sim and task_id and sim_settings:
                    await self._queue_posts_for_simulation(
                        prepared_posts, target_board, stream, task_id, sim_settings
                    )
                else:
                    await self._instant_import(prepared_posts, target_board, stream)

            except Exception as e:
                logger.error(f"❌ Global Import Error: {e}", exc_info=True)
            finally:
                self.client = None
                self.created_post_ids.clear()
                if self._cpu_executor:
                    try:
                        self._cpu_executor.shutdown(wait=False, cancel_futures=True)
                    except Exception:
                        pass
                    self._cpu_executor = None

    import_thread = process_thread

    async def _queue_posts_for_simulation(
        self,
        posts: List[Dict],
        board_id: str,
        stream: str,
        task_id: str,
        settings: dict,
    ):
        start_delay = settings.get("start_delay_mins", 0) * 60
        min_int = settings.get("interval_min", 20)
        max_int = settings.get("interval_max", 120)

        current_publish_time = time.time() + start_delay
        queue_items = []
        op_title = ""

        for i, p in enumerate(posts):
            if i > 0:
                current_publish_time += random.randint(min_int, max_int)

            reply_to_old_id = None
            refs = re.findall(r"(?:>>|&gt;&gt;)(\d+)", p["raw_text"])
            if refs:
                reply_to_old_id = refs[0]

            content_json = json.dumps(
                {
                    "text": p["text"],
                    "files": p["files"],
                    "type": "files" if p["files"] else "text",
                }
            )

            if p["is_op"]:
                op_title = p["text"][:100] if p["text"] else "Imported Thread"

            queue_items.append(
                (
                    task_id,
                    board_id,
                    p["old_id"],
                    reply_to_old_id,
                    current_publish_time,
                    content_json,
                    p["author_id"],
                    stream,
                    1 if p["is_op"] else 0,
                    op_title if p["is_op"] else None,
                    time.time(),
                )
            )

        async with db_lock, get_db_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.executemany(
                """
                INSERT INTO ImportQueue 
                (task_id, board_id, original_post_num, reply_to_original, publish_at, content, author_id, stream, is_op, thread_title, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                queue_items,
            )
            await conn.commit()

    async def _instant_import(
        self, prepared_posts: List[Dict], target_board: str, stream: str
    ):
        id_map: Dict[str, int] = {}
        new_thread_id = None
        all_files_for_queue = []
        for p_data in prepared_posts:
            for f in p_data["files"]:
                if f.get("original_file_id"):
                    all_files_for_queue.append(f["original_file_id"])
                if f.get("thumbnail_file_id"):
                    all_files_for_queue.append(f["thumbnail_file_id"])

        async with db_lock, get_db_connection() as conn:
            try:
                await conn.execute("BEGIN IMMEDIATE")
                op_data = prepared_posts[0]
                op_content = json.dumps(
                    {
                        "text": op_data["text"],
                        "files": op_data["files"],
                        "type": "files" if op_data["files"] else "text",
                    }
                )
                async with conn.execute(
                    """INSERT INTO posts 
                       (board_id, thread_id, content, timestamp, author_id, reply_to_post_num, stream) 
                       VALUES (?, NULL, ?, ?, ?, NULL, ?) RETURNING post_num""",
                    (
                        target_board,
                        op_content,
                        op_data["timestamp"],
                        op_data["author_id"],
                        stream,
                    ),
                ) as cur:
                    new_op_id = (await cur.fetchone())[0]
                self.created_post_ids.append(new_op_id)
                new_thread_id = new_op_id
                id_map[op_data["old_id"]] = new_op_id

                await conn.execute(
                    "UPDATE posts SET thread_id = ? WHERE post_num = ?",
                    (new_thread_id, new_op_id),
                )
                raw_subject = op_data.get("subject") or op_data.get("sub") or ""
                title = (
                    raw_subject
                    if raw_subject
                    else (op_data["text"][:100] if op_data["text"] else "Thread")
                )
                await conn.execute(
                    """INSERT INTO Threads 
                       (thread_id, thread_num, board_id, op_id, title, created_at, last_updated_at, is_archived, stream) 
                       VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                    (
                        new_thread_id,
                        new_thread_id,
                        target_board,
                        op_data["author_id"],
                        title,
                        op_data["timestamp"],
                        time.time(),
                        stream,
                    ),
                )

                chunk_size = 20
                replies_data = prepared_posts[1:]
                for i in range(0, len(replies_data), chunk_size):
                    chunk = replies_data[i : i + chunk_size]
                    if chunk:
                        values_placeholders = []
                        params: List[Any] = []
                        for p_data in chunk:
                            content = json.dumps(
                                {
                                    "text": p_data["text"],
                                    "files": p_data["files"],
                                    "type": "files" if p_data["files"] else "text",
                                }
                            )
                            values_placeholders.append("(?, ?, ?, ?, ?, NULL, ?)")
                            params.extend(
                                (
                                    target_board,
                                    new_thread_id,
                                    content,
                                    p_data["timestamp"],
                                    p_data["author_id"],
                                    stream,
                                )
                            )

                        async with conn.execute(
                            f"""INSERT INTO posts
                               (board_id, thread_id, content, timestamp, author_id, reply_to_post_num, stream) 
                               VALUES {','.join(values_placeholders)} RETURNING post_num""",
                            params,
                        ) as cur:
                            rows = await cur.fetchall()
                        for idx, (new_id,) in enumerate(rows):
                            self.created_post_ids.append(new_id)
                            id_map[chunk[idx]["old_id"]] = new_id

                unique_authors = set(p["author_id"] for p in prepared_posts if p.get("author_id", 0) > 0)
                user_params = [(uid, target_board, stream) for uid in unique_authors]
                if user_params:
                    await conn.executemany("INSERT OR IGNORE INTO Users (user_id, board_id, stream) VALUES (?, ?, ?)", user_params)

                from common.config import STORAGE_CHANNELS

                current_channel = STORAGE_CHANNELS.get(stream, STORAGE_CHANNELS["ru"])
                channel_copies_params = []
                post_files_params = []
                for p_data in prepared_posts:
                    p_num = id_map.get(p_data["old_id"])
                    if not p_num:
                        continue
                    for f in p_data["files"]:
                        if f.get("channel_message_id"):
                            channel_copies_params.append(
                                (p_num, current_channel, f["channel_message_id"])
                            )
                        orig_fid = f.get("original_file_id") or f.get("file_id")
                        thumb_fid = f.get("thumbnail_file_id")
                        orig_url = f.get("original_url") or f.get("url") or ""
                        thumb_url = f.get("thumbnail_url") or ""
                        ftype = f.get("type") or "image"
                        if orig_fid or thumb_fid:
                            post_files_params.append(
                                (p_num, ftype, orig_fid, thumb_fid, orig_url, thumb_url)
                            )
                if channel_copies_params:
                    await conn.executemany(
                        "INSERT OR IGNORE INTO ChannelCopies (post_num, channel_id, message_id) VALUES (?, ?, ?)",
                        channel_copies_params,
                    )
                if post_files_params:
                    await conn.executemany(
                        """
                        INSERT OR IGNORE INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        post_files_params,
                    )

                for i in range(0, len(prepared_posts), chunk_size):
                    chunk = prepared_posts[i : i + chunk_size]
                    update_posts_params = []
                    all_backlink_pairs = []
                    for p_data in chunk:
                        new_id = id_map[p_data["old_id"]]
                        original_text = p_data["text"]
                        if not original_text:
                            continue
                        fixed_text, reply_to_id = (
                            await self._fix_content_links_and_find_reply(
                                original_text, id_map
                            )
                        )
                        if fixed_text != original_text or reply_to_id is not None:
                            new_content_obj = {
                                "text": fixed_text,
                                "files": p_data["files"],
                                "type": "files" if p_data["files"] else "text",
                            }
                            update_posts_params.append((json.dumps(new_content_obj), reply_to_id, new_id))

                            if reply_to_id:
                                all_backlink_pairs.append((reply_to_id, new_id))

                            refs = set(re.findall(r">>(\d+)", fixed_text))
                            for ref in refs:
                                try:
                                    target_id = int(ref)
                                    if target_id != new_id:
                                        all_backlink_pairs.append((target_id, new_id))
                                except Exception:
                                    pass

                    if update_posts_params:
                        await conn.executemany(
                            "UPDATE posts SET content = ?, reply_to_post_num = ? WHERE post_num = ?",
                            update_posts_params,
                        )

                    if all_backlink_pairs:
                        await conn.executemany(
                            "INSERT OR IGNORE INTO Backlinks (target_post_num, source_post_num) VALUES (?, ?)",
                            all_backlink_pairs,
                        )

                if self.created_post_ids:
                    now_ts = time.time()
                    bq_items = [(pid, now_ts) for pid in self.created_post_ids]
                    try:
                        await conn.executemany(
                            "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 0)",
                            bq_items,
                        )
                    except Exception:
                        await conn.executemany(
                            "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at) VALUES (?, ?)",
                            bq_items,
                        )

                await conn.commit()

                if all_files_for_queue:
                    for fid in all_files_for_queue:
                        try:
                            existing = await get_file_mirrors(fid)
                        except Exception:
                            existing = {}
                        if not existing or "catbox" not in existing:
                            await add_to_mirror_queue(fid, "catbox")
                        # HF Batcher daemon is disabled; avoid unbounded PendingHF growth.

            except Exception as e:
                if conn.in_transaction:
                    await conn.rollback()
                await self._cleanup()
                raise e


async def _delete_import_queue_ids(queue_ids: List[int], max_retries: int = 3) -> bool:
    """Delete processed/failed ImportQueue rows with bounded retries and logging."""
    if not queue_ids:
        return True
    chunk_size = 500
    for attempt in range(max_retries):
        try:
            async with db_lock, get_db_connection() as conn:
                for i in range(0, len(queue_ids), chunk_size):
                    chunk = queue_ids[i : i + chunk_size]
                    placeholders = ",".join(["?"] * len(chunk))
                    await conn.execute(
                        f"DELETE FROM ImportQueue WHERE id IN ({placeholders})",
                        chunk,
                    )
                await conn.commit()
            return True
        except Exception as e:
            if attempt < max_retries - 1:
                logger.warning(
                    "⚠️ [Sim] Failed to delete %d ImportQueue items (attempt %d/%d): %s",
                    len(queue_ids),
                    attempt + 1,
                    max_retries,
                    e,
                )
                await asyncio.sleep(0.5 * (attempt + 1))
            else:
                logger.error(
                    "❌ [Sim] Exhausted retries deleting %d ImportQueue items %s: %s",
                    len(queue_ids),
                    queue_ids,
                    e,
                    exc_info=True,
                )
    return False


async def process_import_queue_batch(app_state_broadcast_queue) -> int:
    """Process one batch of ready ImportQueue items without holding DB locks across sleeps."""
    now = time.time()
    op_threads_map: Dict[str, str] = {}
    task_refs: Dict[str, set] = {}
    parsed_batch: List[Dict[str, Any]] = []
    all_replacements: Dict[Tuple[str, str], int] = {}

    # Phase 1: short read-only snapshot; close connection before creating posts or sleeping.
    async with get_db_connection() as conn:
        async with conn.execute(
            """
            SELECT id, task_id, board_id, original_post_num, reply_to_original, 
                   content, author_id, stream, is_op, thread_title 
            FROM ImportQueue 
            WHERE publish_at <= ? 
            ORDER BY publish_at ASC, original_post_num ASC 
            LIMIT 10
        """,
            (now,),
        ) as cursor:
            rows = await cursor.fetchall()

        if not rows:
            return 0

        non_op_task_ids = list({row[1] for row in rows if not row[8]})
        if non_op_task_ids:
            q_op = """
                SELECT task_id, real_post_num
                FROM ImportRefMap
                WHERE rowid IN (
                    SELECT MIN(rowid)
                    FROM ImportRefMap
                    WHERE task_id IN (SELECT value FROM json_each(?))
                    GROUP BY task_id
                )
            """
            async with conn.execute(q_op, (json.dumps(non_op_task_ids),)) as cur_op:
                async for t_row in cur_op:
                    op_threads_map[t_row[0]] = str(t_row[1])

        for row in rows:
            (
                q_id,
                task_id,
                board_id,
                orig_num,
                reply_to_orig,
                content_str,
                author_id,
                stream,
                is_op,
                title,
            ) = row

            try:
                content = json.loads(content_str)
                text = content.get("text", "")
            except Exception as e:
                parsed_batch.append({
                    "row": row,
                    "content": None,
                    "text": "",
                    "refs": [],
                    "error": e,
                })
                continue

            refs = re.findall(r"(?:>>|&gt;&gt;)(\d+)", text)
            if refs or reply_to_orig not in (None, "", 0, "0"):
                task_refs.setdefault(task_id, set()).update(refs)
                if reply_to_orig not in (None, "", 0, "0"):
                    task_refs[task_id].add(str(reply_to_orig))

            parsed_batch.append({
                "row": row,
                "content": content,
                "text": text,
                "refs": refs,
                "error": None,
            })

        if task_refs:
            for t_id, t_refs in task_refs.items():
                refs_json = json.dumps(list(t_refs))
                q_map = (
                    "SELECT original_post_num, real_post_num "
                    "FROM ImportRefMap, json_each(?) "
                    "WHERE task_id = ? AND original_post_num = CAST(json_each.value AS TEXT)"
                )
                async with conn.execute(q_map, [refs_json, t_id]) as map_cur:
                    async for m_row in map_cur:
                        all_replacements[(t_id, str(m_row[0]))] = m_row[1]

    # Phase 2: publish items without holding an open DB connection or write lock across sleeps.
    processed_ids: List[int] = []
    failed_ids: List[int] = []

    for item in parsed_batch:
        row = item["row"]
        (
            q_id,
            task_id,
            board_id,
            orig_num,
            reply_to_orig,
            content_str,
            author_id,
            stream,
            is_op,
            title,
        ) = row

        try:
            if item["error"]:
                raise item["error"]

            content = item["content"]
            text = item["text"]

            # Map all known original IDs for this task, not just IDs matched in post text.
            replacements: Dict[str, int] = {
                orig_id: real_id
                for (t_id, orig_id), real_id in all_replacements.items()
                if t_id == task_id
            }
            real_reply_to: Optional[int] = None

            if replacements:

                def _sim_id_replacer(match):
                    oid = match.group(1)
                    if oid in replacements:
                        return f">>{replacements[oid]}"
                    return match.group(0)

                text = RE_LINK_REF.sub(_sim_id_replacer, text)

            content["text"] = text

            if reply_to_orig not in (None, "", 0, "0"):
                reply_key = str(reply_to_orig)
                if reply_key in replacements:
                    real_reply_to = replacements[reply_key]

            final_thread_id_db = None
            if not is_op:
                final_thread_id_db = op_threads_map.get(task_id)

            post_mode = "new_thread" if is_op else "reply"
            new_post_num = await create_post(
                author_id=author_id,
                board_id=board_id,
                content=content,
                timestamp=time.time(),
                reply_to=real_reply_to,
                is_from_site=True,
                post_mode=post_mode,
                stream=stream,
                thread_id_from_bot=final_thread_id_db,
            )

            if new_post_num:
                if is_op:
                    await create_thread_entry(
                        new_post_num,
                        board_id,
                        author_id,
                        title or "Imported",
                        time.time(),
                        stream=stream,
                    )
                elif final_thread_id_db:
                    await update_thread_last_updated(
                        int(final_thread_id_db), time.time()
                    )
                await process_backlinks(
                    new_post_num, content["text"], real_reply_to
                )

                async with db_lock, get_db_connection() as ref_conn:
                    await ref_conn.execute(
                        "INSERT OR IGNORE INTO ImportRefMap (task_id, original_post_num, real_post_num) VALUES (?, ?, ?)",
                        (task_id, str(orig_num), new_post_num),
                    )
                    await ref_conn.commit()
                all_replacements[(task_id, str(orig_num))] = new_post_num
                if is_op:
                    op_threads_map.setdefault(task_id, str(new_post_num))
                processed_ids.append(q_id)

                if app_state_broadcast_queue:
                    bp = await get_post_for_broadcast(new_post_num)
                    if bp:
                        await app_state_broadcast_queue.put(bp)

                logger.info(
                    f"🎭 [Sim] Published #{new_post_num} (was {orig_num}) on /{board_id}/"
                )

                await asyncio.sleep(random.uniform(0.5, 2.5))

            else:
                logger.error(
                    f"❌ [Sim] Failed to create post for queue item {q_id}"
                )
                logger.critical(
                    f"CRITICAL [DLQ]: Failed to create post for ImportQueue item {q_id} (task_id={task_id}, orig_num={orig_num})"
                )
                failed_ids.append(q_id)

        except Exception as e:
            logger.error(
                f"❌ [Sim] Exception while processing ImportQueue item {q_id}: {e}",
                exc_info=True,
            )
            logger.critical(
                f"CRITICAL [DLQ]: ImportQueue item {q_id} failed with exception: {e}"
            )
            failed_ids.append(q_id)

    all_done_ids = processed_ids + failed_ids
    if all_done_ids:
        await _delete_import_queue_ids(all_done_ids)
    return len(all_done_ids)


async def process_import_queue(app_state_broadcast_queue):
    while True:
        try:
            handled = await process_import_queue_batch(app_state_broadcast_queue)
            if handled == 0:
                await asyncio.sleep(5)
        except Exception as e:
            logger.error(
                f"❌ [Sim] Import queue loop error: {e}",
                exc_info=True,
            )
            await asyncio.sleep(10)
