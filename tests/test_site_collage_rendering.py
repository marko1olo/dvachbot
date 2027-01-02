import json
import re
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader
from starlette.requests import Request

import site_tgach.main as site_main
from site_tgach.main import (
    ConnectionManager,
    _VIDEO_THUMB_FAIL_CACHE,
    _convert_and_enrich_posts,
    _infer_media_type,
    _proxy_protected_telegram_file,
    _sniff_media_mime_from_bytes,
    app,
    enrich_extra_data,
    get_telegram_file,
    to_makaba_post,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "site_tgach" / "templates"


def _make_request(path: str, method: str = "GET", headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    return Request(scope)


def _make_stream_resp(
    status: int,
    chunks: list[bytes],
    headers: dict[str, str] | None = None,
):
    class _DualResp:
        def __init__(self):
            self.status = status
            self.headers = headers or {"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes"}
            self.release = MagicMock()

            async def _iter(_sz):
                for ch in chunks:
                    yield ch

            self.content = MagicMock()
            self.content.iter_chunked = _iter
            self.read = AsyncMock(return_value=b"".join(chunks))

        def __await__(self):
            async def _ret():
                return self
            return _ret().__await__()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    return _DualResp()


def _build_jinja_env() -> Environment:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)))
    env.filters["pluralize"] = lambda count, one, few, many: many
    env.filters["format_post_text"] = lambda text: text
    env.filters["format_timestamp"] = lambda ts: "12:00:00"
    env.filters["format_poll"] = lambda poll: ""
    env.filters["format_iso_time"] = lambda ts: "2027-01-02T00:00:00Z"
    env.filters["bayan_label"] = lambda count, lang="ru": f"Баян x{count}"
    env.filters["clean_title"] = lambda text: text
    env.filters["nick_from_hash"] = lambda h: "Аноним"
    env.filters["user_hash"] = lambda uid: f"h_{uid}"
    env.filters["get_user_hash"] = lambda uid: f"h_{uid}"
    env.globals["static_version"] = "10.10"
    return env


class _MockState:
    lang = "ru"

    def t(self, *args, **kwargs):
        if len(args) > 1:
            return args[1]
        return args[0] if args else ""


def _make_template_req(path: str = "/b/"):
    req = MagicMock()
    req.url = type("URL", (), {"path": path, "_url": f"https://tgach.top{path}"})()
    req.base_url = "https://tgach.top/"
    req.query_params = {}
    req.state = _MockState()
    return req


@pytest.fixture(autouse=True)
def _clear_thumb_fail_cache():
    _VIDEO_THUMB_FAIL_CACHE.clear()
    yield
    _VIDEO_THUMB_FAIL_CACHE.clear()


# ==============================================================================
# 1. CONVERSION & ENRICHMENT FOR IMAGE-DOCUMENT COLLAGES (PNG / JPG / PDF)
# ==============================================================================
@pytest.mark.asyncio
async def test_collage_document_enrichment_png_jpg_and_plain_pdf(isolated_test_db):
    raw_posts = [
        {
            "post_num": 1001,
            "board_id": "b",
            "author_id": 42,
            "timestamp": 1700000000.0,
            "content": {
                "type": "document",
                "text": "HD PNG Collage",
                "file_id": "BQAC_collage_png_1",
                "filename": "tgach_b_4arts.png",
                "mime_type": "image/png",
                "is_collage": True,
                "is_censored": True,
            },
        },
        {
            "post_num": 1002,
            "board_id": "b",
            "author_id": 43,
            "timestamp": 1700000005.0,
            "content": {
                "type": "document",
                "text": "HD JPG Collage",
                "file_id": "BQAC_collage_jpg_2",
                "thumbnail_file_id": "AgAC_preview_2",
                "filename": "tgach_b_4arts.jpg",
                "mime_type": "image/jpeg",
                "is_collage": True,
            },
        },
        {
            "post_num": 1003,
            "board_id": "b",
            "author_id": 44,
            "timestamp": 1700000010.0,
            "content": {
                "type": "document",
                "text": "Plain PDF archive",
                "file_id": "BQAC_plain_pdf_3",
                "filename": "manual.pdf",
                "mime_type": "application/pdf",
            },
        },
    ]

    enriched = _convert_and_enrich_posts(raw_posts)
    with (
        patch("site_tgach.main.get_duplicate_counts", AsyncMock(return_value={})),
        patch("site_tgach.main.get_blurhashes_batch", AsyncMock(return_value={"BQAC_collage_png_1": "LEHV6nWB2yk8"})),
        patch("common.database.get_mirrors_batch", AsyncMock(return_value={})),
        patch("common.database.get_failed_files_batch", AsyncMock(return_value=set())),
    ):
        await enrich_extra_data(enriched, is_ru=True)

    f_png = enriched[0]["content"]["files"][0]
    assert f_png["type"] == "image"
    assert f_png["original_type"] == "document"
    assert f_png["is_collage"] is True
    assert f_png["original_url"] == "/files/BQAC_collage_png_1/tgach_b_4arts.png"
    assert f_png["thumbnail_url"] == "/files/BQAC_collage_png_1/tgach_b_4arts.png"
    assert f_png["blurhash"] == "LEHV6nWB2yk8"

    f_jpg = enriched[1]["content"]["files"][0]
    assert f_jpg["type"] == "image"
    assert f_jpg["original_type"] == "document"
    assert f_jpg["original_url"] == "/files/BQAC_collage_jpg_2/tgach_b_4arts.jpg"
    assert f_jpg["thumbnail_url"] == "/files/AgAC_preview_2/tgach_b_4arts.jpg"

    f_pdf = enriched[2]["content"]["files"][0]
    assert f_pdf["type"] == "document"
    assert f_pdf["original_url"] == "/files/BQAC_plain_pdf_3/manual.pdf"

    makaba = to_makaba_post(enriched[0], "b")
    assert makaba["is_censored"] is True
    assert makaba["files"][0]["type"] == 1
    assert makaba["files"][0]["fullname"] == "tgach_b_4arts.png"
    assert makaba["files"][0]["nsfw"] == 1


# ==============================================================================
# 2. TEMPLATES RENDERING (BOARD, THREAD, OVERBOARD, CHAT, CATALOG)
# ==============================================================================
@pytest.mark.parametrize("tpl_name,path", [
    ("board.jinja2", "/b/"),
    ("thread.jinja2", "/b/res/1001.html"),
    ("overboard.jinja2", "/overboard/"),
    ("chat.jinja2", "/b/chat/"),
])
def test_templates_render_collage_document_as_image_with_blur(tpl_name, path):
    env = _build_jinja_env()
    posts = _convert_and_enrich_posts([
        {
            "post_num": 1001,
            "thread_id": 1001 if tpl_name == "thread.jinja2" else None,
            "board_id": "b",
            "author_id": 101,
            "reply_count": 0,
            "latest_replies": [],
            "timestamp": 1700000000.0,
            "content": {
                "type": "document",
                "text": "Коллаж документа",
                "file_id": "BQAC_tpl_png",
                "filename": "tgach_b_4arts.png",
                "mime_type": "image/png",
                "is_collage": True,
                "is_censored": True,
            },
        }
    ])
    post_obj = posts[0]
    ctx = {
        "request": _make_template_req(path),
        "session": {"user": {"id": 101, "username": "Anon", "is_guest": False, "role": "user"}},
        "board_id": "b",
        "boards": {"b": {"name": "Бред", "username": "tgach_b"}},
        "all_boards": {"b": {"name": "Бред", "username": "tgach_b"}},
        "board_info": {"id": "b", "name": "Бред", "username": "tgach_b"},
        "posts": [post_obj],
        "op_post": post_obj,
        "thread_id": 1001,
        "replies": [],
        "total_pages": 1,
        "current_page": 1,
        "threads": [post_obj],
        "recent_threads": [],
        "stats": {},
        "feed_order": "tg",
        "BOT_USERNAME": "tgach_bot",
        "site_mode": "PUBLIC",
    }
    html = env.get_template(tpl_name).render(ctx)
    assert 'href="/files/BQAC_tpl_png/tgach_b_4arts.png"' in html
    assert 'data-filename="tgach_b_4arts.png"' in html
    assert "blurred-media" in html
    assert "file-document-link" not in html


# ==============================================================================
# 3. WEBSOCKET & /api/updates REAL-TIME ENRICHMENT FOR SINGLE-MEDIA DOCS
# ==============================================================================
@pytest.mark.asyncio
async def test_broadcast_post_and_api_updates_preserve_collage_files_and_urls(isolated_test_db):
    mgr = ConnectionManager()
    sent_payloads: list[str] = []

    class _FakeWS:
        async def send_text(self, text: str):
            sent_payloads.append(text)

    mgr.active_connections["b/chat/ru"] = {_FakeWS()}

    raw_doc_post = {
        "post_num": 2001,
        "thread_id": None,
        "board_id": "b",
        "author_id": 55,
        "stream": "ru",
        "timestamp": 1700000100.0,
        "content": {
            "type": "document",
            "text": "WS PNG Collage",
            "file_id": "BQAC_ws_collage",
            "filename": "tgach_b_4arts.png",
            "mime_type": "image/png",
            "is_collage": True,
        },
    }

    with (
        patch("site_tgach.main.get_duplicate_counts", AsyncMock(return_value={})),
        patch("site_tgach.main.get_blurhashes_batch", AsyncMock(return_value={"BQAC_ws_collage": "LKO2?U%2Tw=w"})),
        patch("common.database.get_mirrors_batch", AsyncMock(return_value={})),
        patch("common.database.get_failed_files_batch", AsyncMock(return_value=set())),
    ):
        await mgr.broadcast_post(dict(raw_doc_post), "b")

    assert len(sent_payloads) == 1
    ws_data = json.loads(sent_payloads[0])
    assert ws_data["content"]["type"] == "files"
    assert len(ws_data["content"]["files"]) == 1
    ws_file = ws_data["content"]["files"][0]
    assert ws_file["type"] == "image"
    assert ws_file["original_url"] == "/files/BQAC_ws_collage/tgach_b_4arts.png"
    assert ws_file["thumbnail_url"] == "/files/BQAC_ws_collage/tgach_b_4arts.png"
    assert ws_file["blurhash"] == "LKO2?U%2Tw=w"

    # Also verify queue_listener itself calls _convert_and_enrich_posts + enrich_extra_data without zeroing files=[]
    ql_sent: list[str] = []

    class _FakeWS2:
        async def send_text(self, text: str):
            ql_sent.append(text)

    ql_mgr = ConnectionManager()
    ql_mgr.active_connections["b/chat/ru"] = {_FakeWS2()}

    import copy
    import asyncio
    fetch_calls = 0

    async def _fake_fetch(_last_num):
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            return [copy.deepcopy(raw_doc_post)], 2001
        raise asyncio.CancelledError()

    with (
        patch("site_tgach.main.get_pool", AsyncMock(return_value=isolated_test_db)),
        patch("site_tgach.main.get_posts_from_broadcast_queue_by_post_num", side_effect=_fake_fetch),
        patch("site_tgach.main.get_duplicate_counts", AsyncMock(return_value={})),
        patch("site_tgach.main.get_blurhashes_batch", AsyncMock(return_value={"BQAC_ws_collage": "LQL_BLURHASH"})),
        patch("common.database.get_mirrors_batch", AsyncMock(return_value={})),
        patch("common.database.get_failed_files_batch", AsyncMock(return_value=set())),
    ):
        await site_main.queue_listener(ql_mgr)

    assert len(ql_sent) == 1
    ql_payload = json.loads(ql_sent[0])
    assert len(ql_payload["content"]["files"]) == 1
    assert ql_payload["content"]["files"][0]["type"] == "image"
    assert ql_payload["content"]["files"][0]["original_url"] == "/files/BQAC_ws_collage/tgach_b_4arts.png"
    assert ql_payload["content"]["files"][0]["blurhash"] == "LQL_BLURHASH"

    # Verify /api/updates/{board_id} returns enriched files as well
    upd_raw = [{
        "id": 2002,
        "thread_id": None,
        "board_id": "b",
        "author_id": 56,
        "stream": "ru",
        "timestamp": 1700000200.0,
        "content": {
            "type": "document",
            "text": "Updates JPG Collage",
            "file_id": "BQAC_upd_jpg",
            "filename": "tgach_b_4arts.jpg",
            "mime_type": "image/jpeg",
            "is_collage": True,
        },
    }]
    with (
        patch("site_tgach.main.get_updates_since", AsyncMock(return_value=upd_raw)),
        patch("site_tgach.main.is_request_from_ru", AsyncMock(return_value=True)),
        patch("common.database.get_duplicate_counts", AsyncMock(return_value={})),
        patch("common.database.get_blurhashes_batch", AsyncMock(return_value={})),
        patch("common.database.get_mirrors_batch", AsyncMock(return_value={})),
        patch("common.database.get_failed_files_batch", AsyncMock(return_value=set())),
    ):
        resp = await site_main.api_get_updates("b", 1699999999.0, _make_request("/api/updates/b"))
    upd_json = json.loads(resp.body.decode("utf-8"))
    assert upd_json[0]["content"]["files"][0]["type"] == "image"
    assert upd_json[0]["content"]["files"][0]["original_url"] == "/files/BQAC_upd_jpg/tgach_b_4arts.jpg"
    assert upd_json[0]["content"]["files"][0]["thumbnail_url"] == "/files/BQAC_upd_jpg/tgach_b_4arts.jpg"


# ==============================================================================
# 4. /thumb/{file_id} FOR BQAC STATIC IMAGE COLLAGES (NO FFMPEG) vs VIDEO DOCS
# ==============================================================================
@pytest.mark.asyncio
async def test_thumb_bqac_static_collage_skips_ffmpeg_via_db_and_magic_bytes(isolated_test_db):
    db = isolated_test_db
    fid_db = "BQAC_collage_db_png_1"
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('b', 'Бред', 'b')")
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', 1, ?, ?)",
        (
            88001,
            json.dumps({
                "type": "document",
                "file_id": fid_db,
                "filename": "tgach_b_4arts.png",
                "mime_type": "image/png",
                "is_collage": True,
            }),
            time.time(),
        ),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, created_at) VALUES (?, ?, NULL, 'document', ?)",
        ("sha_collage_88001", fid_db, time.time()),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url) VALUES (?, 'document', ?, NULL, ?, '')",
        (88001, fid_db, f"/files/{fid_db}/tgach_b_4arts.png"),
    )
    await db.commit()

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 64
    mock_session = MagicMock()
    mock_session.get = AsyncMock(return_value=_make_stream_resp(200, [png_bytes]))

    # Case A: Extensionless /thumb/BQAC... with DB metadata -> skips ffmpeg, serves image/png
    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="RU")),
        patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
        patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
        patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("documents/file_88001", "123:tok"))),
        patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
        patch("site_tgach.tagging_worker.extract_video_frame_cpu") as mock_ffmpeg,
    ):
        resp_a = await get_telegram_file(fid_db, _make_request(f"/thumb/{fid_db}"))
    mock_ffmpeg.assert_not_called()
    assert resp_a.status_code == 200
    assert resp_a.media_type == "image/png"
    assert fid_db not in _VIDEO_THUMB_FAIL_CACHE

    # Case B: /thumb/BQAC.../tgach_b_4arts.jpg without DB row -> filename stops ffmpeg
    fid_url = "BQAC_collage_url_jpg_2"
    jpg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
    mock_session_b = MagicMock()
    mock_session_b.get = AsyncMock(return_value=_make_stream_resp(200, [jpg_bytes]))
    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="RU")),
        patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
        patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
        patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("documents/file_88002", "123:tok"))),
        patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session_b),
        patch("site_tgach.tagging_worker.extract_video_frame_cpu") as mock_ffmpeg_b,
    ):
        resp_b = await get_telegram_file(f"{fid_url}/tgach_b_4arts.jpg", _make_request(f"/thumb/{fid_url}/tgach_b_4arts.jpg"))
    mock_ffmpeg_b.assert_not_called()
    assert resp_b.status_code == 200
    assert resp_b.media_type == "image/jpeg"

    # Case C: Extensionless /thumb/BQAC... with NO DB row, extensionless Telegram path, PNG magic bytes -> skips ffmpeg & cache poison
    fid_magic = "BQAC_collage_magic_png_3"
    mock_session_c = MagicMock()
    mock_session_c.get = MagicMock(side_effect=[
        _make_stream_resp(200, [png_bytes]),
        _make_stream_resp(200, [png_bytes]),
    ])
    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="RU")),
        patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
        patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
        patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("documents/file_88003", "123:tok"))),
        patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session_c),
        patch("site_tgach.tagging_worker.extract_video_frame_cpu") as mock_ffmpeg_c,
    ):
        resp_c = await get_telegram_file(fid_magic, _make_request(f"/thumb/{fid_magic}"))
    mock_ffmpeg_c.assert_not_called()
    assert resp_c.status_code == 200
    assert resp_c.media_type == "image/png"
    assert fid_magic not in _VIDEO_THUMB_FAIL_CACHE

    # Case D: Real BQAC video document MUST still extract thumbnail frame with ffmpeg
    fid_vid = "BQAC_real_video_doc_4"
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128
    fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 120
    mock_session_d = MagicMock()
    mock_session_d.get = MagicMock(return_value=_make_stream_resp(206, [mp4_bytes]))
    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="RU")),
        patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
        patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
        patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("documents/clip.mp4", "123:tok"))),
        patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session_d),
        patch("site_tgach.tagging_worker.extract_video_frame_cpu", return_value=fake_jpeg) as mock_ffmpeg_d,
        patch("site_tgach.main.os.path.join", return_value=""),
    ):
        resp_d = await get_telegram_file(fid_vid, _make_request(f"/thumb/{fid_vid}"))
    mock_ffmpeg_d.assert_called_once()
    assert resp_d.status_code == 200
    assert resp_d.media_type == "image/jpeg"


# ==============================================================================
# 5. EXTENSIONLESS /files/BQAC... MAGIC BYTES & MIME SNIFFING
# ==============================================================================
@pytest.mark.asyncio
@pytest.mark.parametrize("magic_head,expected_mime,expected_disp_part,expected_ext", [
    (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png", "inline", ".png"),
    (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp", "inline", ".webp"),
    (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg", "inline", ".jpg"),
    (b"%PDF-1.7\n%\xe2\xe3\xcf\xd3", "application/pdf", "attachment", ".pdf"),
])
async def test_extensionless_bqac_proxy_sniffs_magic_bytes_and_preserves_body(
    isolated_test_db, magic_head, expected_mime, expected_disp_part, expected_ext
):
    tail = b"_SECOND_CHUNK_BYTES_"
    fid = "BQAC_extensionless_test"
    resp_obj = _make_stream_resp(
        200,
        [magic_head, tail],
        headers={"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes"},
    )
    mock_session = MagicMock()
    mock_session.get = AsyncMock(return_value=resp_obj)

    with (
        patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
        patch("site_tgach.main.is_catbox_available", return_value=False),
    ):
        streaming = await _proxy_protected_telegram_file(
            fid,
            "documents/file_42",
            "123:tok",
            filename=None,
            request=_make_request(f"/files/{fid}"),
        )

    assert streaming.media_type == expected_mime
    disp = streaming.headers.get("Content-Disposition", "")
    assert expected_disp_part in disp
    assert expected_ext in disp
    assert streaming.headers.get("X-Content-Type-Options") == "nosniff"

    collected = b"".join([chunk async for chunk in streaming.body_iterator])
    assert collected == magic_head + tail


def test_sniff_media_mime_and_infer_media_type_helpers():
    assert _sniff_media_mime_from_bytes(b"\x89PNG\r\n\x1a\n1234") == "image/png"
    assert _sniff_media_mime_from_bytes(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert _infer_media_type(
        "BQAC_doc",
        "documents/file_10",
        None,
        "application/octet-stream",
        default_type="application/octet-stream",
        magic_bytes=b"\x89PNG\r\n\x1a\n",
    ) == "image/png"
    assert _infer_media_type(
        "BQAC_doc",
        "documents/file_10",
        None,
        "application/octet-stream",
        default_type="application/octet-stream",
        magic_bytes=b"\x01\x02\x03\x04",
        mime_hint="image/png",
    ) == "image/png"


@pytest.mark.asyncio
async def test_extensionless_bqac_range_request_uses_db_hint_not_midfile_bytes(isolated_test_db):
    db = isolated_test_db
    fid = "BQAC_range_png_1"
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('b', 'Бред', 'b')")
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', 1, ?, ?)",
        (88009, json.dumps({"type": "document", "file_id": fid, "filename": "tgach_b_4arts.png", "mime_type": "image/png", "is_collage": True}), time.time()),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id, original_url, thumbnail_url) VALUES (?, 'document', ?, NULL, ?, '')",
        (88009, fid, f"/files/{fid}/tgach_b_4arts.png"),
    )
    await db.commit()

    resp_obj = _make_stream_resp(
        206,
        [b"MID_RANGE_NON_MAGIC"],
        headers={"Content-Type": "application/octet-stream", "Content-Range": "bytes 100-118/500"},
    )
    mock_session = MagicMock()
    mock_session.get = AsyncMock(return_value=resp_obj)
    req = _make_request(f"/files/{fid}", headers=[(b"range", b"bytes=100-118")])

    with (
        patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
        patch("site_tgach.main.is_catbox_available", return_value=False),
    ):
        streaming = await _proxy_protected_telegram_file(fid, "documents/file_99", "123:tok", filename=None, request=req)

    assert streaming.status_code == 206
    assert streaming.media_type == "image/png"
    assert "tgach_b_4arts.png" in streaming.headers.get("Content-Disposition", "")


def test_boards_render_without_fastapi_cache_init(isolated_test_db):
    from fastapi_cache import FastAPICache

    prev_backend = getattr(FastAPICache, "_backend", None)
    try:
        FastAPICache._backend = None
        client = TestClient(app, raise_server_exceptions=False)
        with (
            patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="RU")),
            patch("site_tgach.main.get_op_posts_for_board", AsyncMock(return_value=[])),
        ):
            res = client.get("/b/threads/", headers={"User-Agent": "Googlebot/2.1"})
        assert res.status_code == 200
    finally:
        FastAPICache._backend = prev_backend


# ==============================================================================
# 6. NESTED content['collage'] ON PARENT ANIME POST (post_num=None COLLAGE FLOW)
# ==============================================================================
@pytest.mark.asyncio
async def test_nested_attached_collage_in_parent_post_enrichment_and_idempotency(isolated_test_db):
    from site_tgach.main import _extract_post_file_ids, _extract_post_file_metadata

    # 1. media_group parent post + attached document collage + preview_file_id thumb
    parent_media_group = {
        "post_num": 99001,
        "board_id": "b",
        "author_id": 77,
        "timestamp": 1700001000.0,
        "content": {
            "type": "media_group",
            "text": "Anime pack x4",
            "is_censored": True,
            "media": [
                {"type": "photo", "file_id": "AgAC_art_1"},
                {"type": "photo", "file_id": "AgAC_art_2"},
                {"type": "photo", "file_id": "AgAC_art_3"},
            ],
            "collage": {
                "type": "document",
                "file_id": "BQAC_nested_collage_hd",
                "preview_file_id": "AgAC_nested_collage_prev",
                "filename": "tgach_b_3arts.jpg",
                "mime_type": "image/jpeg",
                "is_nsfw": True,
                "is_collage": True,
            },
        },
    }
    # 2. preview_file_id-only collage (all TG recipients had /nsfw on, HD doc not uploaded yet)
    # Even if original HD collage metadata had .png / image/png, JPEG preview must expose .jpg / image/jpeg.
    parent_preview_only = {
        "post_num": 99002,
        "board_id": "b",
        "author_id": 78,
        "timestamp": 1700001005.0,
        "content": {
            "type": "media_group",
            "text": "NSFW preview-only collage",
            "media": [{"type": "photo", "file_id": "AgAC_art_only_1"}],
            "collage": {
                "preview_file_id": "AgAC_only_prev_99002",
                "filename": "tgach_b_4arts.png",
                "mime_type": "image/png",
                "is_nsfw": True,
                "is_collage": True,
            },
        },
    }
    # 3. PNG HD collage with separate JPEG preview_file_id -> original stays .png, thumb gets .jpg
    parent_png_with_jpg_thumb = {
        "post_num": 99005,
        "board_id": "b",
        "author_id": 81,
        "timestamp": 1700001007.0,
        "content": {
            "type": "media_group",
            "text": "PNG HD collage + JPG preview thumb",
            "media": [{"type": "photo", "file_id": "AgAC_png_pack_1"}],
            "collage": {
                "type": "document",
                "file_id": "BQAC_hd_png_99005",
                "preview_file_id": "AgAC_prev_jpg_99005",
                "filename": "tgach_b_6arts.png",
                "mime_type": "image/png",
                "is_nsfw": True,
                "is_collage": True,
            },
        },
    }
    # 3. External URL collage + broken/placeholder collage (must ignore invalid cleanly)
    parent_url_collage = {
        "post_num": 99003,
        "board_id": "b",
        "author_id": 79,
        "timestamp": 1700001010.0,
        "content": {
            "type": "photo",
            "text": "Single photo + URL collage",
            "file_id": "AgAC_single_99003",
            "collage": {
                "original_url": "https://cdn.example.com/hd_collage.png",
                "mime_type": "image/png",
                "is_collage": True,
            },
        },
    }
    parent_empty_collage = {
        "post_num": 99004,
        "board_id": "b",
        "author_id": 80,
        "timestamp": 1700001015.0,
        "content": {
            "type": "media_group",
            "text": "Placeholder collage ignored",
            "media": [{"type": "photo", "file_id": "AgAC_clean_1"}],
            "collage": {"is_collage": True, "file_id": "<Pending>"},
        },
    }

    assert _extract_post_file_metadata(parent_media_group["content"], "BQAC_nested_collage_hd") == (
        "tgach_b_3arts.jpg",
        "image/jpeg",
        True,
        "document",
    )
    assert "BQAC_nested_collage_hd" in _extract_post_file_ids({"content": parent_media_group["content"]})

    enriched = _convert_and_enrich_posts([
        parent_media_group,
        parent_preview_only,
        parent_url_collage,
        parent_empty_collage,
        parent_png_with_jpg_thumb,
    ])
    with (
        patch("site_tgach.main.get_duplicate_counts", AsyncMock(return_value={})),
        patch("site_tgach.main.get_blurhashes_batch", AsyncMock(return_value={})),
        patch("common.database.get_mirrors_batch", AsyncMock(return_value={})),
        patch("common.database.get_failed_files_batch", AsyncMock(return_value=set())),
    ):
        await enrich_extra_data(enriched, is_ru=True)

    # Re-running _convert_and_enrich_posts on already converted post must stay idempotent
    _convert_and_enrich_posts([enriched[0]])

    files_1 = enriched[0]["content"]["files"]
    assert len(files_1) == 4
    col_1 = files_1[-1]
    assert col_1["type"] == "image"
    assert col_1["original_type"] == "document"
    assert col_1["is_collage"] is True
    assert col_1["original_url"] == "/files/BQAC_nested_collage_hd/tgach_b_3arts.jpg"
    assert col_1["thumbnail_url"] == "/files/AgAC_nested_collage_prev/tgach_b_3arts.jpg"

    files_2 = enriched[1]["content"]["files"]
    assert len(files_2) == 2
    assert files_2[-1]["type"] == "image"
    assert files_2[-1]["mime_type"] == "image/jpeg"
    assert files_2[-1]["filename"] == "tgach_b_4arts.jpg"
    assert files_2[-1]["original_url"] == "/files/AgAC_only_prev_99002/tgach_b_4arts.jpg"

    files_3 = enriched[2]["content"]["files"]
    assert len(files_3) == 2
    assert files_3[-1]["type"] == "image"
    assert files_3[-1]["original_url"] == "https://cdn.example.com/hd_collage.png"
    assert files_3[-1]["filename"] == "hd_collage.png"

    files_4 = enriched[3]["content"]["files"]
    assert len(files_4) == 1
    assert files_4[0]["original_file_id"] == "AgAC_clean_1"

    files_5 = enriched[4]["content"]["files"]
    assert len(files_5) == 2
    assert files_5[-1]["type"] == "image"
    assert files_5[-1]["original_type"] == "document"
    assert files_5[-1]["original_url"] == "/files/BQAC_hd_png_99005/tgach_b_6arts.png"
    assert files_5[-1]["thumbnail_url"] == "/files/AgAC_prev_jpg_99005/tgach_b_6arts.jpg"


@pytest.mark.asyncio
async def test_ssr_and_api_routes_render_nested_collage_cleanly(isolated_test_db):
    import copy

    raw_parent = {
        "id": 99101,
        "post_num": 99101,
        "thread_id": 99101,
        "board_id": "b",
        "author_id": 77,
        "stream": "ru",
        "is_op_post": True,
        "reply_count": 0,
        "latest_replies": [],
        "timestamp": 1700001200.0,
        "content": {
            "type": "media_group",
            "text": "SSR Anime Pack",
            "is_censored": True,
            "media": [
                {"type": "photo", "file_id": "AgAC_ssr_1"},
                {"type": "photo", "file_id": "AgAC_ssr_2"},
                {"type": "photo", "file_id": "AgAC_ssr_3"},
            ],
            "collage": {
                "type": "document",
                "file_id": "BQAC_ssr_collage",
                "preview_file_id": "AgAC_ssr_prev",
                "filename": "tgach_b_3arts.png",
                "mime_type": "image/png",
                "is_nsfw": True,
                "is_collage": True,
            },
        },
    }

    client = TestClient(app, raise_server_exceptions=False)
    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="RU")),
        patch("site_tgach.main.get_op_posts_for_board", AsyncMock(side_effect=lambda *a, **kw: [copy.deepcopy(raw_parent)])),
        patch("site_tgach.main.get_thread_op_by_post_num", AsyncMock(return_value=99101)),
        patch("site_tgach.main.get_thread_by_op_post", AsyncMock(side_effect=lambda *a, **kw: (copy.deepcopy(raw_parent), []))),
        patch("site_tgach.main.get_post_by_num", AsyncMock(side_effect=lambda *a, **kw: copy.deepcopy(raw_parent))),
        patch("site_tgach.main.get_duplicate_counts", AsyncMock(return_value={})),
        patch("site_tgach.main.get_blurhashes_batch", AsyncMock(return_value={})),
        patch("common.database.get_mirrors_batch", AsyncMock(return_value={})),
        patch("common.database.get_failed_files_batch", AsyncMock(return_value=set())),
    ):
        res_root = client.get("/", cookies={"stream": "ru"})
        res_board = client.get("/b/threads/")
        res_thread = client.get("/b/res/99101.html")
        res_threads_api = client.get("/api/threads/b")
        res_post_api = client.get("/api/post/99101")

    assert res_root.status_code == 200
    assert res_board.status_code == 200
    assert "/files/BQAC_ssr_collage/tgach_b_3arts.png" in res_board.text
    assert "/files/AgAC_ssr_prev/tgach_b_3arts.jpg" in res_board.text
    assert "blurred-media" in res_board.text

    assert res_thread.status_code == 200
    assert "/files/BQAC_ssr_collage/tgach_b_3arts.png" in res_thread.text
    assert "/files/AgAC_ssr_prev/tgach_b_3arts.jpg" in res_thread.text

    assert res_threads_api.status_code == 200
    threads_json = res_threads_api.json()
    assert len(threads_json[0]["content"]["files"]) == 4
    assert threads_json[0]["content"]["files"][-1]["original_url"] == "/files/BQAC_ssr_collage/tgach_b_3arts.png"
    assert threads_json[0]["content"]["files"][-1]["thumbnail_url"] == "/files/AgAC_ssr_prev/tgach_b_3arts.jpg"

    assert res_post_api.status_code == 200
    post_json = res_post_api.json()
    assert len(post_json["content"]["files"]) == 4
    assert post_json["content"]["files"][-1]["original_url"] == "/files/BQAC_ssr_collage/tgach_b_3arts.png"



@pytest.mark.asyncio
async def test_css_js_and_templates_for_mediagroup_collage_mobile_blur_and_badge():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    css_src = (root / "site_tgach/static/css/style.src.css").read_text(encoding="utf-8")
    css_min = (root / "site_tgach/static/css/style.min.css").read_text(encoding="utf-8")
    js_src = (root / "site_tgach/static/js/main.src.js").read_text(encoding="utf-8")

    # 1. .loaded must NOT wipe out .blurred-media filter on NSFW thumbnails/collages
    assert ".post-image.loaded:not(.blurred-media)" in css_src
    assert ".blurred-media.loaded:not(:hover):not(.revealed)" in css_src
    assert ".post-image.loaded:not(.blurred-media)" in css_min
    assert ".blurred-media.loaded:not(:hover):not(.revealed)" in css_min

    # 2. Mobile 390x844 inline-expand & overboard reply container do not clip/overflow horizontally
    assert "margin: 5px 0 !important;" in css_src
    assert "margin: 5px -5px !important;" not in css_src
    assert ".overboard-reply .post-files-container" in css_src
    assert ".post-files-container:has(.file-thumb:nth-child(7))::-webkit-scrollbar" in css_src
    assert re.search(r"\.gallery-thumb\s*\{[^}]*position:\s*relative;", css_src, re.DOTALL)

    # 3. JS PostRenderer + GalleryManager + WS update handler support collage badge & censored gallery items
    assert 'data-is-collage="true"' in js_src
    assert "collage-badge" in js_src
    assert "GalleryManager.addFromPost(existingPost)" in js_src
    assert "el.classList.contains('blurred-media') || !!el.querySelector('.blurred-media')" in js_src

    # 4. Templates render COLLAGE badge & censored blur on search_results and gallery too
    env = _build_jinja_env()

    files_10_plus_1 = [
        {
            "type": "image",
            "original_file_id": f"AgAC_pack_{i}",
            "thumbnail_file_id": f"AgAC_pack_{i}",
            "original_url": f"/files/AgAC_pack_{i}/img_{i}.jpg",
            "thumbnail_url": f"/files/AgAC_pack_{i}/img_{i}.jpg",
            "filename": f"img_{i}.jpg",
            "dupe_count": 0,
        }
        for i in range(1, 11)
    ] + [
        {
            "type": "image",
            "original_type": "document",
            "is_collage": True,
            "original_file_id": "BQAC_collage_11",
            "thumbnail_file_id": "AgAC_collage_prev_11",
            "original_url": "/files/BQAC_collage_11/tgach_b_10arts.png",
            "thumbnail_url": "/files/AgAC_collage_prev_11/tgach_b_10arts.jpg",
            "filename": "tgach_b_10arts.png",
            "dupe_count": 0,
        }
    ]
    nsfw_post = {
        "id": 99201,
        "thread_id": 99201,
        "board_id": "b",
        "author_id": "hash_1",
        "timestamp": 1700002000.0,
        "report_count": 0,
        "reply_count": 1,
        "anon_count": 2,
        "latest_replies": [],
        "content": {
            "text": "10+1 NSFW pack",
            "is_censored": True,
            "files": files_10_plus_1,
        },
    }
    nsfw_post["latest_replies"] = [dict(nsfw_post, id=99202)]

    req = _make_template_req("/search")
    search_html = env.get_template("search_results.jinja2").render(
        request=req,
        query="pack",
        posts=[nsfw_post],
        search_images=[],
        is_tag_search=False,
        boards={"b": {"name": "Бред", "description": "b"}},
        BOT_USERNAME="test_bot",
        site_mode="PUBLIC",
        session={"user": None},
    )
    assert 'data-is-collage="true"' in search_html
    assert "collage-badge" in search_html
    assert "blurred-media" in search_html

    gallery_html = env.get_template("gallery.jinja2").render(
        request=req,
        board_id="b",
        boards={"b": {"name": "Бред", "description": "b"}},
        op_post_num=99201,
        media_posts=[nsfw_post],
        site_mode="PUBLIC",
        session={"user": None},
    )
    assert "collage-badge" in gallery_html
    assert "blurred-media" in gallery_html

    overboard_html = env.get_template("overboard.jinja2").render(
        request=req,
        posts=[nsfw_post],
        site_mode="PUBLIC",
        session={"user": None},
        boards={"b": {"name": "Бред", "description": "b"}},
        all_boards={"b": {"name": "Бред", "description": "b"}},
        current_sort="bump",
        current_view="threads",
        current_mode="live",
        selected_boards=[],
        is_skeleton=False,
    )
    assert overboard_html.count("collage-badge") == 2
    assert 'data-is-collage="true"' in overboard_html


@pytest.mark.asyncio
async def test_async_collage_update_watcher_invalidates_caches_and_broadcasts_enriched_ws(isolated_test_db):
    from collections import OrderedDict
    from site_tgach.main import (
        BOARD_VERSIONS,
        THREAD_VERSIONS,
        ConnectionManager,
        _extract_collage_signature,
        _get_recent_collage_updated_posts,
        _invalidate_post_caches,
        _seed_recent_collage_signatures,
    )

    now = time.time()
    await isolated_test_db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('b', 'B', 'Desc')"
    )
    old_content = {
        "type": "media_group",
        "text": "Async collage test",
        "media": [
            {"type": "photo", "file_id": "AgAC_async_1"},
            {"type": "photo", "file_id": "AgAC_async_2"},
            {"type": "photo", "file_id": "AgAC_async_3"},
        ],
    }
    already_collaged = {
        "type": "media_group",
        "text": "Already had collage at startup",
        "media": [{"type": "photo", "file_id": "AgAC_old_1"}],
        "collage": {"type": "document", "file_id": "BQAC_old_done", "filename": "old.jpg"},
    }
    await isolated_test_db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, ?, ?, ?, ?, 0)",
        (99500, "b", "99500", 1, json.dumps(already_collaged), now - 60),
    )
    await isolated_test_db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, ?, ?, ?, ?, 0)",
        (99501, "b", "99501", 2, json.dumps(old_content), now - 5),
    )
    await isolated_test_db.commit()

    seen_sigs: OrderedDict[int, tuple[str, str, str, str]] = OrderedDict()
    await _seed_recent_collage_signatures(99000, 99501, seen_sigs)
    assert 99500 in seen_sigs
    assert 99501 not in seen_sigs

    # Placeholder collage must NOT trigger update
    pending_content = dict(old_content)
    pending_content["collage"] = {"type": "document", "file_id": "<Pending>", "is_collage": True}
    await isolated_test_db.execute(
        "UPDATE Posts SET content = ? WHERE post_num = 99501",
        (json.dumps(pending_content),),
    )
    await isolated_test_db.commit()
    assert await _get_recent_collage_updated_posts(99000, 99501, seen_sigs) == []

    # Bot attaches real preview + HD collage to existing post #99501
    updated_content = dict(old_content)
    updated_content["collage"] = {
        "type": "document",
        "file_id": "BQAC_async_collage_99501",
        "preview_file_id": "AgAC_async_prev_99501",
        "filename": "tgach_b_3arts.png",
        "mime_type": "image/png",
        "is_nsfw": False,
        "is_collage": True,
    }
    await isolated_test_db.execute(
        "UPDATE Posts SET content = ? WHERE post_num = 99501",
        (json.dumps(updated_content),),
    )
    await isolated_test_db.commit()

    updates = await _get_recent_collage_updated_posts(99000, 99501, seen_sigs)
    assert [u["id"] for u in updates] == [99501]
    assert _extract_collage_signature(updates[0]["content"]) == (
        "BQAC_async_collage_99501",
        "AgAC_async_prev_99501",
        "",
        "",
    )
    # Second poll with unchanged signature yields nothing
    assert await _get_recent_collage_updated_posts(99000, 99501, seen_sigs) == []

    # Fake InMemoryBackend store verifies cache purging + version bumping
    class _FakeCacheStore:
        def __init__(self):
            self._store = {
                "thread_html:b:99501:ru:ru:ru:0": "stale",
                "fastapi-cache:main:thread_html:b:99501:ru": "stale2",
                "bot_board_html:b:bump:ru:0": "stale_board",
                "bot_overboard_html:bump:threads:live:all:ru:0": "stale_over",
                "api_get_post:99501": "stale_post",
                "thread_html:a:123:ru:ru:ru:0": "keep_other",
            }
            self._lock = None

    fake_backend = _FakeCacheStore()
    BOARD_VERSIONS["b"] = 1.0
    BOARD_VERSIONS["overboard"] = 1.0
    THREAD_VERSIONS["99501"] = 1.0

    with patch("site_tgach.main._get_cache_backend_safe", return_value=fake_backend):
        await _invalidate_post_caches("b", 99501, 99501)

    assert "thread_html:a:123:ru:ru:ru:0" in fake_backend._store
    assert len(fake_backend._store) == 1
    assert BOARD_VERSIONS["b"] > 1.0
    assert BOARD_VERSIONS["overboard"] > 1.0
    assert THREAD_VERSIONS["99501"] > 1.0

    # broadcast_post_update enriches original_url and thumbnail_url for the live update frame
    mgr = ConnectionManager()
    fake_ws = AsyncMock()
    mgr.active_connections["b/threads/ru"] = {fake_ws}
    with (
        patch("site_tgach.main.get_duplicate_counts", AsyncMock(return_value={})),
        patch("site_tgach.main.get_blurhashes_batch", AsyncMock(return_value={})),
        patch("common.database.get_mirrors_batch", AsyncMock(return_value={})),
        patch("common.database.get_failed_files_batch", AsyncMock(return_value=set())),
    ):
        await mgr.broadcast_post_update(updates[0])

    fake_ws.send_text.assert_awaited_once()
    ws_payload = json.loads(fake_ws.send_text.call_args.args[0])
    assert ws_payload["event_type"] == "update"
    assert len(ws_payload["post"]["content"]["files"]) == 4
    col_file = ws_payload["post"]["content"]["files"][-1]
    assert col_file["original_url"] == "/files/BQAC_async_collage_99501/tgach_b_3arts.png"
    assert col_file["thumbnail_url"] == "/files/AgAC_async_prev_99501/tgach_b_3arts.jpg"
    assert col_file["is_collage"] is True
