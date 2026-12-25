import gzip
import pathlib
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jinja2 import Environment, FileSystemLoader
from starlette.requests import Request
from starlette.responses import Response

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

sys.modules.setdefault("bjoern", MagicMock())

import site_tgach.main as site_main

TEMPLATES_DIR = ROOT / "site_tgach" / "templates"
CSS_DIR = ROOT / "site_tgach" / "static" / "css"
JS_DIR = ROOT / "site_tgach" / "static" / "js"

BOTTOM_NAV_TEMPLATES = (
    "board.jinja2",
    "thread.jinja2",
    "my_posts.jinja2",
    "overboard.jinja2",
    "catalog.jinja2",
    "chat.jinja2",
    "search_results.jinja2",
    "gallery.jinja2",
)


class _NavA11yParser(HTMLParser):
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.stack: list[str] = []
        self.balance_errors: list[str] = []
        self.navs: list[dict] = []
        self._in_bottom_nav = False
        self._current_nav_items: list[tuple[str, dict]] = []
        self.header_icon_controls: list[tuple[str, dict]] = []
        self._in_header = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        ad = dict(attrs)
        if t not in self.VOID_TAGS:
            self.stack.append(t)
        if t == "header":
            self._in_header = True
        if t == "nav" and "mobile-bottom-nav" in (ad.get("class") or "").split():
            self._in_bottom_nav = True
            self._current_nav_items = []
            self.navs.append({"attrs": ad, "items": self._current_nav_items})
        elif self._in_bottom_nav and t in ("a", "button"):
            self._current_nav_items.append((t, ad))
        if self._in_header and t in ("a", "button"):
            cls = ad.get("class") or ""
            if "header-btn" in cls or "theme-toggle-btn" in cls or ad.get("type") == "submit":
                self.header_icon_controls.append((t, ad))

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self.VOID_TAGS:
            return
        if t == "header":
            self._in_header = False
        if t == "nav" and self._in_bottom_nav:
            self._in_bottom_nav = False
        if not self.stack:
            self.balance_errors.append(f"stray </{t}>")
            return
        if self.stack[-1] == t:
            self.stack.pop()
            return
        if t in self.stack:
            while self.stack and self.stack[-1] != t:
                unclosed = self.stack.pop()
                self.balance_errors.append(f"unclosed <{unclosed}> before </{t}>")
            if self.stack:
                self.stack.pop()
        else:
            self.balance_errors.append(f"stray </{t}>")


def _make_request(path: str = "/b/threads/") -> Request:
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
    req.state.lang = "ru"
    req.state.stream = "ru"
    req.state.site_name = "ТГАЧ"
    req.state.user_hash = "abc123"
    req.state.canonical_url = f"https://tgach.top{path}"
    req.state.t = lambda key, default=None, **_kw: default if default is not None else key
    return req


def _build_env() -> Environment:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)))
    env.globals["static_version"] = "10.10"
    env.filters["format_timestamp"] = lambda ts: "2026-01-01 00:00"
    env.filters["format_iso_time"] = lambda ts: "2026-01-01T00:00:00Z"
    env.filters["format_post_text"] = lambda s: s or ""
    env.filters["format_poll"] = lambda s: ""
    env.filters["user_hash"] = lambda s: str(s or "")
    env.filters["nick_from_hash"] = lambda s: "Аноним"
    env.filters["clean_title"] = lambda s: str(s or "")
    env.filters["bayan_label"] = lambda c, lang="ru": f"Баян x{c}"
    env.filters["format_size"] = lambda b: f"{b or 0} B"
    return env


@pytest.mark.parametrize("tpl_name", BOTTOM_NAV_TEMPLATES)
def test_mobile_bottom_nav_and_header_aria_labels(tpl_name: str):
    env = _build_env()
    req = _make_request("/b/threads/")
    boards = {"b": {"name": "Бред", "category": "popular", "description": "Gen", "username": "tgach_b"}}
    post = {
        "id": 101,
        "thread_id": 101,
        "board_id": "b",
        "author_id": "anon1",
        "timestamp": 1700000000,
        "report_count": 0,
        "reply_count": 0,
        "content": {"text": "hello", "files": []},
        "latest_replies": [],
    }
    ctx = {
        "request": req,
        "session": {"user": None},
        "board_id": "b",
        "boards": boards,
        "all_boards": boards,
        "board_info": boards["b"],
        "threads": [post],
        "posts": [post],
        "op_post": post,
        "op_post_num": 101,
        "replies": [],
        "media_posts": [],
        "current_sort": "bump",
        "current_view": "threads",
        "current_mode": "live",
        "selected_boards": [],
        "page": 1,
        "total_pages": 1,
        "has_next": False,
        "site_mode": "PUBLIC",
        "BOT_USERNAME": "bot",
        "meta_image": "/static/logo.png",
        "meta_description": "desc",
        "is_skeleton": False,
        "is_archived": False,
        "thread_type": "default",
        "is_unlocked": True,
        "query": "test",
        "search_images": [],
        "is_tag_search": False,
        "current_tag": "",
        "is_archive": False,
        "total_results": 1,
    }
    html = env.get_template(tpl_name).render(**ctx)
    parser = _NavA11yParser()
    parser.feed(html)

    assert not parser.balance_errors, f"Tag errors in {tpl_name}: {parser.balance_errors}"
    assert len(parser.navs) == 1, f"{tpl_name} must render exactly 1 .mobile-bottom-nav"

    nav = parser.navs[0]
    assert (nav["attrs"].get("aria-label") or "").strip(), f"{tpl_name} nav missing aria-label"
    assert 3 <= len(nav["items"]) <= 4, f"{tpl_name} nav items count out of range: {len(nav['items'])}"
    for tag, ad in nav["items"]:
        assert (ad.get("aria-label") or "").strip(), f"{tpl_name} <{tag}> in bottom nav missing aria-label"
        if tag == "button":
            assert ad.get("type") == "button", f"{tpl_name} bottom nav <button> missing type='button'"

    assert parser.header_icon_controls, f"{tpl_name} expected header icon controls"
    for tag, ad in parser.header_icon_controls:
        assert (ad.get("aria-label") or "").strip(), f"{tpl_name} header <{tag} id={ad.get('id')}> missing aria-label"


def test_style_min_css_real_minification_and_mobile_hig_guard():
    src_bytes = (CSS_DIR / "style.src.css").read_bytes()
    css_bytes = (CSS_DIR / "style.css").read_bytes()
    min_bytes = (CSS_DIR / "style.min.css").read_bytes()

    assert not src_bytes.startswith(b"\xef\xbb\xbf")
    assert css_bytes == src_bytes
    assert gzip.decompress((CSS_DIR / "style.css.gz").read_bytes()) == css_bytes

    assert len(min_bytes) < len(src_bytes) * 0.9, "style.min.css should be meaningfully smaller than style.src.css"
    assert gzip.decompress((CSS_DIR / "style.min.css.gz").read_bytes()) == min_bytes

    min_text = min_bytes.decode("utf-8")
    src_text = src_bytes.decode("utf-8")

    # Preserve calc() spacing around +/- operators
    assert "calc(64px + env(safe-area-inset-bottom))" in min_text
    assert "calc(6px + env(safe-area-inset-bottom))" in min_text
    for expr in re.findall(r"calc\([^)]+\)", min_text):
        cleaned = expr.replace("safe-area-inset-bottom", "SAFE").replace("safe-area-inset-top", "SAFE")
        assert not re.search(r"[0-9%a-z)][+-][0-9a-z(]", cleaned), f"Broken calc spacing: {expr}"

    # Preserve all CSS custom properties
    src_vars = set(re.findall(r"--[a-zA-Z0-9_-]+", src_text))
    min_vars = set(re.findall(r"--[a-zA-Z0-9_-]+", min_text))
    assert src_vars == min_vars

    # Mobile HIG guard: 44px hitbox scoped inside @media (max-width: 768px), never global pointer: coarse
    for coarse_match in re.finditer(r"@media\s*\([^)]*pointer:\s*coarse[^)]*\)\s*\{(.*?)\n\}", src_text, re.DOTALL):
        assert "44px" not in coarse_match.group(1)
    assert re.search(
        r"\.mobile-nav-item\s*\{[^}]*min-height:\s*44px;\s*min-width:\s*44px;",
        src_text,
        re.DOTALL,
    )


def test_main_js_minified_synced_and_valid_syntax():
    src_bytes = (JS_DIR / "main.src.js").read_bytes()
    js_bytes = (JS_DIR / "main.js").read_bytes()
    min_bytes = (JS_DIR / "main.min.js").read_bytes()

    assert not src_bytes.startswith(b"\xef\xbb\xbf")
    assert js_bytes == src_bytes
    assert gzip.decompress((JS_DIR / "main.js.gz").read_bytes()) == js_bytes

    assert len(min_bytes) < len(src_bytes) * 0.75, "main.min.js should be meaningfully minified by terser"
    assert gzip.decompress((JS_DIR / "main.min.js.gz").read_bytes()) == min_bytes

    min_text = min_bytes.decode("utf-8")
    for global_name in (
        "closeModal",
        "openModal",
        "showThreadSummary",
        "openFiltersModal",
        "saveFiltersAndBack",
        "handleImageError",
        "manualRefresh",
        "FormManager",
        "SettingsManager",
        "ThreadPlayer",
        "MyPostsPage",
    ):
        assert global_name in min_text, f"Missing global symbol in main.min.js: {global_name}"

    node_cmd = shutil.which("node")
    if node_cmd:
        for fname in ("main.src.js", "main.js", "main.min.js"):
            proc = subprocess.run([node_cmd, "--check", str(JS_DIR / fname)], capture_output=True, text=True)
            assert proc.returncode == 0, f"Syntax error in {fname}: {proc.stderr}"


@pytest.mark.asyncio
async def test_static_version_10_9_and_user_country_cookie_not_httponly():
    assert site_main.templates.env.globals["static_version"] == "10.10"

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/overboard/",
        "scheme": "https",
        "headers": [(b"host", b"tgach.top")],
        "query_string": b"",
        "client": ("203.0.113.10", 12345),
    }
    req = Request(scope)

    async def call_next(_req):
        return Response("ok")

    with (
        patch.object(site_main, "get_real_ip", return_value="8.8.8.8"),
        patch.object(site_main, "get_country_by_ip", AsyncMock(return_value="RU")),
    ):
        resp = await site_main.country_cookie_middleware(req, call_next)

    cookie = resp.headers.get("set-cookie", "")
    assert "user_country=RU" in cookie
    assert "HttpOnly" not in cookie
    assert "SameSite=lax" in cookie
