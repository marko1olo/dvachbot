import gzip
import importlib
import json
import os
import re
import sys
import types
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import Response
from jinja2 import Environment, FileSystemLoader
from starlette.requests import Request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from site_tgach import main as site_main
from site_tgach import mirror_worker, mtproto_client, neuro_moderator, vision


def _make_request(path: str = "/b/threads/", lang: str = "ru", stream: str = "ru") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "scheme": "https",
        "headers": [(b"host", b"tgach.top")],
        "query_string": b"",
        "client": ("203.0.113.10", 12345),
        "session": {},
    }
    req = Request(scope)
    req.state.lang = lang
    req.state.stream = stream
    req.state.site_name = "ТГАЧ"
    req.state.user_hash = "abc123"
    req.state.canonical_url = f"https://tgach.top{path}"
    req.state.t = lambda key, default=None: default if default is not None else key
    return req


class _TagBalanceChecker(HTMLParser):
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() not in self.VOID_TAGS:
            self.stack.append(tag.lower())

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self.VOID_TAGS:
            return
        if not self.stack:
            self.errors.append(f"stray </{t}>")
            return
        if self.stack[-1] == t:
            self.stack.pop()
            return
        if t in self.stack:
            while self.stack and self.stack[-1] != t:
                unclosed = self.stack.pop()
                self.errors.append(f"unclosed <{unclosed}> before </{t}>")
            if self.stack:
                self.stack.pop()
        else:
            self.errors.append(f"stray </{t}>")


def _build_jinja_env() -> Environment:
    env = Environment(loader=FileSystemLoader(str(ROOT / "site_tgach/templates")))
    env.globals["static_version"] = "10.10"
    env.filters["format_timestamp"] = lambda ts: "2026-01-01 00:00"
    env.filters["format_iso_time"] = lambda ts: "2026-01-01T00:00:00Z"
    env.filters["format_post_text"] = lambda s: s or ""
    env.filters["user_hash"] = lambda s: str(s or "")
    env.filters["nick_from_hash"] = lambda s: "Аноним"
    env.filters["clean_title"] = lambda s: str(s or "")
    env.filters["bayan_label"] = lambda c, lang="ru": f"Баян x{c}"
    env.filters["format_size"] = lambda b: f"{b or 0} B"
    return env


def test_admin_xss_escapes_and_delegated_handlers():
    admin_html = (ROOT / "site_tgach/templates/admin.jinja2").read_text(encoding="utf-8")
    admin_js = (ROOT / "site_tgach/static/js/admin.js").read_text(encoding="utf-8")

    # No dangerous inline handlers or raw template interpolations
    for bad in (
        "onclick=\"cancelSimulation(",
        "onclick=\"approveBoard(",
        "onclick=\"deleteBoard(",
        "onclick=\"removeSpamWord(",
        "onclick=\"alert('User ID:",
        "<b>/${b.board}/</b>",
        "title=\"${t.title}\"",
        "${h.preview}",
        "${data.message || 'OK'}",
        "${data.detail}",
        "<b>${b.type}</b> на /${b.board_id}/",
        "[HISTORY ${p.time}]",
        "/${p.board}/",
    ):
        assert bad not in admin_html, f"Found unescaped pattern in admin.jinja2: {bad}"

    assert "data-task-id=\"${esc(item.task_id)}\"" in admin_html
    assert "data-board-id=\"${esc(b.board_id)}\"" in admin_html
    assert "safeUrl(f.thumbnail_url || f.original_url)" in admin_html
    assert "esc(b.board)" in admin_html
    assert "esc(t.title)" in admin_html
    assert "esc(h.preview)" in admin_html
    assert "esc(data.message || 'OK')" in admin_html
    assert "esc(p.board)" in admin_html

    # admin.js checks
    assert "const safeTitle = a.content.replace(/\"/g, '&quot;');" not in admin_js
    assert "const safeTitle = escHtml(rawContent);" in admin_js
    assert "getElementById('modal-overlay')" in admin_js
    assert "if (res.ok) {" in admin_js and "Ошибка освобождения IP" in admin_js


def test_no_res_zero_cross_board_or_search_links():
    rendered = site_main._apply_bbcode_and_effects("&gt;&gt;/po/12345")
    assert "/res/0" not in rendered
    assert 'href="/po/#post-12345"' in rendered

    search_html = (ROOT / "site_tgach/templates/search_results.jinja2").read_text(encoding="utf-8")
    assert "/res/0#post-" not in search_html
    assert "file.parent_thread_id" in search_html


@pytest.mark.asyncio
async def test_neuro_moderator_escapes_html_alerts_and_uses_tls():
    evil_desc = '<script>alert("xss")</script> & <bad>'
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock()

    fake_result = {
        "visual_style": "photorealistic",
        "content_context": "real_photo",
        "subject_age_visual": "child",
        "is_nsfw": True,
        "is_real_human_gore": False,
        "safety_flags": ["csam"],
        "description": evil_desc,
    }

    with (
        patch.object(neuro_moderator, "_safe_groq_json", new=AsyncMock(return_value=fake_result)),
        patch.object(neuro_moderator, "apply_auto_censure", new=AsyncMock(return_value=[777])),
        patch.object(
            neuro_moderator,
            "get_post_by_num",
            new=AsyncMock(return_value={"author_id": 12345, "ip": "203.0.113.9", "board_id": "b"}),
        ),
        patch.object(neuro_moderator, "ADMIN_IDS", {999999}),
        patch.object(neuro_moderator.global_bot_pool, "get_main_bot", return_value=fake_bot),
        patch.object(neuro_moderator, "spawn_task", side_effect=lambda coro, **kw: coro.close()),
        patch("extreme_defense_engine._ban_file_hash_in_db", new=AsyncMock()),
        patch("extreme_defense_engine.execute_extreme_lockdown", new=AsyncMock()),
        patch("common.database.get_pool", new=AsyncMock(side_effect=RuntimeError("skip db sync"))),
    ):
        await neuro_moderator._run_deep_check_impl(b"\xff\xd8\xff\xe0test", "AgAC_test_xss")

    assert fake_bot.send_message.await_count == 1
    _, sent_text = fake_bot.send_message.await_args.args
    assert fake_bot.send_message.await_args.kwargs.get("parse_mode") == "HTML"
    assert "<script>" not in sent_text
    assert "&lt;script&gt;" in sent_text
    assert "&amp; &lt;bad&gt;" in sent_text

    # TLS verify=True and secret_fingerprint in touched AI/worker modules
    for rel in (
        "site_tgach/mirror_worker.py",
        "site_tgach/hf_batcher.py",
        "site_tgach/neuro_poster.py",
        "site_tgach/neuro_moderator.py",
        "site_tgach/vision.py",
    ):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "verify=False" not in src, f"verify=False left in {rel}"
        assert "secret_fingerprint(" in src, f"secret_fingerprint missing in {rel}"
        assert "token[:10]" not in src and "token[:12]" not in src and "api_key[:12]" not in src


@pytest.mark.asyncio
async def test_favourites_and_admin_config_reject_unicode_digits(monkeypatch):
    executed: dict = {}

    class _FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def fetchall(self):
            return []

    class _FakePool:
        def execute(self, sql, params):
            executed["sql"] = sql
            executed["params"] = list(params)
            return _FakeCursor()

    req = _make_request("/api/favourites")
    data = site_main.FavouriteThreads.model_construct(thread_ids=["²", "١", "42"])
    with patch.object(site_main, "get_pool", new=AsyncMock(return_value=_FakePool())):
        res = await site_main.api_get_favourite_threads(req, data, user={"id": 1, "is_admin": False})

    assert res == []
    assert executed["params"] == [42]

    # Test admin_config fallback branch rejects Unicode superscript digits
    monkeypatch.setenv("ADMINS", "²,١,12345")
    saved_cfg = sys.modules.pop("common.config", None)
    sys.modules["common.config"] = types.ModuleType("common.config")  # lacks ADMIN_IDS -> ImportError
    try:
        import site_tgach.admin_config as admin_cfg
        importlib.reload(admin_cfg)
        assert admin_cfg.ADMIN_IDS == {12345}
    finally:
        if saved_cfg is not None:
            sys.modules["common.config"] = saved_cfg
        else:
            sys.modules.pop("common.config", None)
        import site_tgach.admin_config as admin_cfg
        importlib.reload(admin_cfg)


@pytest.mark.asyncio
async def test_thread_html_cache_key_meta_image_and_reply_redirect():
    # 1. Reply redirect uses post's real board
    req_redir = _make_request("/b/res/555")
    with (
        patch.object(site_main, "get_thread_op_by_post_num", new=AsyncMock(return_value=100)),
        patch.object(site_main, "get_post_by_num", new=AsyncMock(return_value={"board_id": "po"})),
    ):
        resp = await site_main.read_thread("b", "555", req_redir, user=None)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/po/res/100.html#post-555"

    # 2. cache_key includes lang and is_ru + meta_image falls back to /thumb/ or /files/
    seen_keys: list[str] = []
    rendered_ctx: list[dict] = []

    class _FakeBackend:
        async def get(self, key):
            seen_keys.append(key)
            return None

        async def set(self, key, value, expire=300):
            return None

    class _FakeTemplate:
        def render(self, ctx):
            rendered_ctx.append(ctx)
            return "<html>ok</html>"

    op_post = {
        "id": 100,
        "board_id": "b",
        "author_id": "u1",
        "timestamp": 1700000000,
        "content": {
            "text": "hello",
            "files": [{"type": "image", "original_file_id": "AgAC_ONLY_ID", "thumbnail_file_id": None}],
        },
    }

    with (
        patch.object(site_main, "get_thread_op_by_post_num", new=AsyncMock(return_value=100)),
        patch.object(site_main, "get_thread_by_op_post", new=AsyncMock(return_value=(op_post, []))),
        patch.object(site_main, "_convert_and_enrich_posts", side_effect=lambda x: x),
        patch.object(site_main, "enrich_extra_data", new=AsyncMock()),
        patch.object(site_main, "_get_cache_backend_safe", return_value=_FakeBackend()),
        patch.object(site_main.templates, "get_template", return_value=_FakeTemplate()),
    ):
        with patch.object(site_main, "is_request_from_ru", new=AsyncMock(return_value=True)):
            await site_main.read_thread("b", "100", _make_request("/b/res/100", lang="ru", stream="ru"), user=None)
        with patch.object(site_main, "is_request_from_ru", new=AsyncMock(return_value=False)):
            await site_main.read_thread("b", "100", _make_request("/b/res/100", lang="en", stream="ru"), user=None)

    assert len(seen_keys) == 2
    assert seen_keys[0] != seen_keys[1]
    assert ":ru:ru" in seen_keys[0]
    assert ":en:intl" in seen_keys[1]
    assert rendered_ctx[0]["meta_image"].endswith("/thumb/AgAC_ONLY_ID")


@pytest.mark.asyncio
async def test_serve_telegram_file_no_redundant_lookup_and_short_negative_cache():
    site_main.RANDOM_DEAD_FILE_IDS.clear()
    site_main._SHORT_DEAD_FILE_IDS.clear()

    fid = "AgAC_WAVE7_MISS_1"
    fake_get_cached = AsyncMock(return_value=None)
    fake_get_mirrors = AsyncMock(return_value={"catbox": "https://files.catbox.moe/missing.jpg"})
    fake_proxy = AsyncMock(side_effect=HTTPException(status_code=404, detail="upstream 404"))
    req = _make_request(f"/files/{fid}")

    with (
        patch.object(site_main, "is_request_from_ru", new=AsyncMock(return_value=True)),
        patch.object(site_main, "get_cached_file_path", new=fake_get_cached),
        patch.object(site_main, "get_file_mirrors", new=fake_get_mirrors),
        patch.object(site_main, "_proxy_external_url", new=fake_proxy),
        patch.object(site_main, "_get_cache_backend_safe", return_value=None),
        patch("common.database.is_file_permanently_failed", new=AsyncMock(return_value=False)),
    ):
        with pytest.raises(HTTPException) as exc1:
            await site_main._serve_telegram_file(fid, req)
        assert exc1.value.status_code == 404
        assert fake_get_cached.await_count == 1  # NOT called twice!
        assert fid in site_main._SHORT_DEAD_FILE_IDS

        # Second call hits 120s short negative cache immediately
        with pytest.raises(HTTPException) as exc2:
            await site_main._serve_telegram_file(fid, req)
        assert exc2.value.status_code == 404
        assert fake_get_cached.await_count == 1
        assert fake_get_mirrors.await_count == 1

    site_main._SHORT_DEAD_FILE_IDS.clear()


def test_console_trap_disabled_and_no_jarring_alerts():
    js_src = (ROOT / "site_tgach/static/js/main.src.js").read_text(encoding="utf-8")
    assert "this.initConsoleTrap();" not in js_src
    assert "console.clear();" not in js_src
    m = re.search(r"initConsoleTrap\(\)\s*\{([^}]*)\}", js_src, re.DOTALL)
    assert m is not None
    trap_body = m.group(1)
    trap_code = "\n".join(line for line in trap_body.splitlines() if not line.strip().startswith("//"))
    assert "setInterval" not in trap_code
    assert "console.clear" not in trap_code
    assert "console.error" not in trap_code

    for name in ("thread.jinja2", "my_replies.jinja2", "random_img.jinja2", "roulette.jinja2"):
        txt = (ROOT / "site_tgach/templates" / name).read_text(encoding="utf-8")
        assert "alert(" not in txt, f"alert() remains in {name}"


def test_templates_stray_tags_filename_none_viewport_and_year():
    env = _build_jinja_env()
    req = _make_request("/overboard/")
    boards = {
        "b": {"name": "/b/", "category": "popular", "description": "Gen"},
        "ALL": {"name": "Global System", "category": "system", "description": "Sys"},
        "trash": {"name": "/trash/", "category": "system", "description": "Trash"},
        "test": {"name": "/test/", "category": "system", "description": "Test"},
    }
    posts = [
        {
            "id": 101,
            "thread_id": 101,
            "board_id": "b",
            "author_id": "anon1",
            "timestamp": 1700000000,
            "report_count": 0,
            "content": {
                "text": "hello",
                "files": [
                    {"type": "sticker", "filename": None, "original_file_id": "st1", "thumbnail_file_id": "stt1"},
                    {"type": "audio", "filename": None, "original_file_id": "au1", "mime_type": "audio/mpeg"},
                ],
            },
            "latest_replies": [],
        }
    ]

    # Render templates with filename=None and check HTML balance
    for tpl_name, ctx in (
        (
            "archive_chat.jinja2",
            {"request": req, "posts": posts, "page": 1, "has_next": False},
        ),
        (
            "board_hub.jinja2",
            {"request": req, "board_id": "b", "boards": boards, "board_info": boards["b"], "session": {"user": None}, "site_mode": "PUBLIC", "BOT_USERNAME": "bot"},
        ),
        (
            "overboard.jinja2",
            {
                "request": req, "posts": posts, "boards": boards, "all_boards": boards,
                "current_sort": "bump", "current_view": "threads", "current_mode": "live",
                "selected_boards": [], "session": {"user": None}, "site_mode": "PUBLIC", "is_skeleton": False,
            },
        ),
    ):
        html_out = env.get_template(tpl_name).render(**ctx)
        checker = _TagBalanceChecker()
        checker.feed(html_out)
        assert not checker.errors, f"Tag errors in {tpl_name}: {checker.errors}"
        if tpl_name == "overboard.jinja2":
            assert 'id="board-ALL"' not in html_out
            assert 'id="board-trash"' not in html_out
            assert 'id="board-test"' not in html_out
            assert 'id="board-b"' in html_out

    # Render board, thread, chat, search_results with filename=None
    env.get_template("board.jinja2").render(
        request=req, board_id="b", boards=boards, board_info=boards["b"],
        threads=posts, posts=posts, current_sort="bump", page=1, total_pages=1,
        session={"user": None}, site_mode="PUBLIC", BOT_USERNAME="bot",
        meta_image="/static/logo.png", is_skeleton=False, has_next=False,
    )
    env.get_template("thread.jinja2").render(
        request=req, board_id="b", boards=boards, board_info=boards["b"],
        op_post=posts[0], replies=posts, session={"user": None}, site_mode="PUBLIC",
        BOT_USERNAME="bot", is_archived=False, thread_type="default", is_unlocked=True,
        meta_description="d", meta_image="/static/logo.png", is_skeleton=False,
    )
    env.get_template("chat.jinja2").render(
        request=req, board_id="b", boards=boards, board_info=boards["b"],
        posts=posts, session={"user": None}, site_mode="PUBLIC", BOT_USERNAME="bot",
        is_skeleton=False,
    )
    env.get_template("search_results.jinja2").render(
        request=req, query="q", posts=posts, boards=boards,
        search_images=[{"type": "sticker", "filename": None, "original_file_id": "s1", "parent_board_id": "b", "parent_post_id": 101}],
        is_tag_search=True, current_tag="tag", session={"user": None}, site_mode="PUBLIC",
        is_archive=False, total_results=1, page=1, has_next=False,
    )

    # Viewport deduplication and zoom allowance
    for name in ("board.jinja2", "chat.jinja2", "my_posts.jinja2", "thread.jinja2"):
        txt = (ROOT / "site_tgach/templates" / name).read_text(encoding="utf-8")
        assert len(re.findall(r'<meta\s+name="viewport"', txt)) == 1, f"Duplicate viewport in {name}"
        assert "interactive-widget=resizes-content" in txt

    for name in ("game_abu.jinja2", "random_img.jinja2", "roulette.jinja2"):
        txt = (ROOT / "site_tgach/templates" / name).read_text(encoding="utf-8")
        assert "maximum-scale=1.0" not in txt
        assert "user-scalable=no" not in txt

    board_txt = (ROOT / "site_tgach/templates/board.jinja2").read_text(encoding="utf-8")
    assert 'href="https://api.telegram.org"' not in board_txt

    newspaper_txt = (ROOT / "site_tgach/templates/newspaper.jinja2").read_text(encoding="utf-8")
    assert "onmouseover=\"this.play()\"" not in newspaper_txt
    assert "media.original_url or (media.original_file_id" in newspaper_txt
    assert "media.thumbnail_url or (media.thumbnail_file_id" in newspaper_txt
    assert "f.original_url or (f.original_file_id" in newspaper_txt

    for name in ("archive_chat.jinja2", "archive_hub.jinja2", "archive_threads.jinja2", "history.jinja2", "useful.jinja2"):
        txt = (ROOT / "site_tgach/templates" / name).read_text(encoding="utf-8")
        assert "2026 - ТГАЧ" in txt
        assert "2025 - ТГАЧ" not in txt


@pytest.mark.asyncio
async def test_vision_max_pixels_and_thought_skip():
    assert vision.Image.MAX_IMAGE_PIXELS == 16_000_000

    class _FakeResp:
        status_code = 200
        text = ""

        def json(self):
            return {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "SECRET_THINKING"},
                                {"text": '{"tags": "cat", "description": "a cat"}'},
                            ]
                        },
                    }
                ]
            }

    fake_client = MagicMock()
    fake_client.post = AsyncMock(return_value=_FakeResp())
    content, finish = await vision._call_gemini_native(
        http_client=fake_client,
        model_name="gemini-3.5-flash-lite",
        api_key="test-key",
        prompt_text="describe",
        images_data=[b"\xff\xd8\xff\xe0img"],
    )
    assert finish == "stop"
    assert "SECRET_THINKING" not in (content or "")
    assert json.loads(content or "{}") == {"tags": "cat", "description": "a cat"}


@pytest.mark.asyncio
async def test_mtproto_420_regex_and_empty_thumbs():
    fake_msg = MagicMock()
    fake_msg.id = 99
    fake_msg.media.value = "document"
    fake_msg.document = MagicMock(file_id="doc_id_1", thumbs=[])

    fake_client = MagicMock()
    fake_client.send_document = AsyncMock(return_value=fake_msg)

    with (
        patch.object(mtproto_client, "API_ID", "12345"),
        patch.object(mtproto_client, "API_HASH", "abcdef"),
        patch.object(mtproto_client, "get_active_client", new=AsyncMock(return_value=fake_client)),
    ):
        res = await mtproto_client.upload_file_mtproto("tok", 1, b"bytes", None, "document")
    assert res == {"message_id": 99, "file_id": "doc_id_1", "thumb_id": None}

    # Ensure bare substring "420" inside a post/error ID doesn't trigger FloodWait
    mtproto_client._CONNECTION_COOLDOWN.clear()
    before_flood = mtproto_client._GLOBAL_MTPROTO_FLOOD_UNTIL
    bad_client = MagicMock()
    bad_client.start = AsyncMock(side_effect=RuntimeError("Error in post 1420 metadata"))
    with (
        patch.object(mtproto_client, "API_ID", "12345"),
        patch.object(mtproto_client, "API_HASH", "abcdef"),
        patch.object(mtproto_client, "Client", return_value=bad_client),
        patch.object(mtproto_client, "_save_flood_state"),
    ):
        assert await mtproto_client.get_active_client("123:tok_no_flood") is None
    assert mtproto_client._GLOBAL_MTPROTO_FLOOD_UNTIL == before_flood
    mtproto_client._CONNECTION_COOLDOWN.clear()


@pytest.mark.asyncio
async def test_mirror_worker_stream_cap_aborts(tmp_path):
    target = tmp_path / "capped.bin"
    yielded = 0

    async def _big_chunks():
        nonlocal yielded
        for _ in range(10):
            yielded += 1
            yield b"x" * 1024

    with pytest.raises(mirror_worker._MirrorDownloadTooLarge):
        await mirror_worker._stream_to_file_capped(_big_chunks(), str(target), max_bytes=2500)
    assert yielded == 3  # Aborted immediately on chunk 3 instead of consuming all 10


@pytest.mark.asyncio
async def test_static_version_10_9_bundles_synced_and_user_country_cookie():
    assert site_main.templates.env.globals["static_version"] == "10.10"

    js_src = (ROOT / "site_tgach/static/js/main.src.js").read_bytes()
    assert (ROOT / "site_tgach/static/js/main.js").read_bytes() == js_src
    assert gzip.decompress((ROOT / "site_tgach/static/js/main.js.gz").read_bytes()) == js_src
    js_min = (ROOT / "site_tgach/static/js/main.min.js").read_bytes()
    assert len(js_min) < len(js_src)
    assert gzip.decompress((ROOT / "site_tgach/static/js/main.min.js.gz").read_bytes()) == js_min

    css_src = (ROOT / "site_tgach/static/css/style.src.css").read_bytes()
    assert (ROOT / "site_tgach/static/css/style.css").read_bytes() == css_src
    assert gzip.decompress((ROOT / "site_tgach/static/css/style.css.gz").read_bytes()) == css_src
    css_min = (ROOT / "site_tgach/static/css/style.min.css").read_bytes()
    assert len(css_min) < len(css_src)
    assert gzip.decompress((ROOT / "site_tgach/static/css/style.min.css.gz").read_bytes()) == css_min

    req = _make_request("/b/threads/")

    async def call_next(_req):
        return Response("ok")

    resp = await site_main.country_cookie_middleware(req, call_next)
    set_cookie = resp.headers.get("set-cookie", "").lower()
    assert "user_country=" in set_cookie
    assert "httponly" not in set_cookie
    assert "samesite=lax" in set_cookie
