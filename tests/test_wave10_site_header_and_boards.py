import gzip
import pathlib
import re
import sys
from html.parser import HTMLParser
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request
from starlette.responses import Response

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

sys.modules.setdefault("bjoern", MagicMock())

import site_tgach.main as site_main

CSS_DIR = ROOT / "site_tgach" / "static" / "css"

EXPECTED_ACTIVE = (
    "b",
    "sex",
    "a",
    "po",
    "int",
    "vg",
    "v",
    "ai",
    "news",
    "meta",
    "thread",
)
EXPECTED_QUIET = (
    "au",
    "biz",
    "bunker",
    "fa",
    "fit",
    "h",
    "me",
    "mu",
    "sci",
    "soc",
    "tech",
    "tv",
    "vt",
    "wh40k",
    "x",
)


class _HeaderNavParser(HTMLParser):
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.stack: list[str] = []
        self.balance_errors: list[str] = []
        self._in_board_nav_top = False
        self._board_nav_top_depth = 0
        self._in_quiet_details = False
        self.upfront_nav_hrefs: list[str] = []
        self.quiet_nav_hrefs: list[tuple[str, str]] = []
        self.quiet_details_attrs: list[dict] = []
        self.overboard_quiet_attrs: list[dict] = []
        self.header_nav_classes: list[str] = []
        self.overboard_mode_switches = 0
        self.in_overboard_quiet = False
        self.overboard_quiet_checkboxes: list[str] = []
        self.overboard_active_checkboxes: list[str] = []
        self._in_board_checkboxes = False
        self._checkboxes_depth = 0

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        ad = dict(attrs)
        cls_tokens = (ad.get("class") or "").split()

        if t not in self.VOID_TAGS:
            self.stack.append(t)

        if t == "div" and "board-nav-top" in cls_tokens:
            self._in_board_nav_top = True
            self._board_nav_top_depth = len(self.stack)

        if t == "div" and "board-checkboxes" in cls_tokens and "overboard-quiet-list" not in cls_tokens:
            self._in_board_checkboxes = True
            self._checkboxes_depth = len(self.stack)

        if t == "details" and "board-nav-quiet" in cls_tokens:
            self._in_quiet_details = True
            self.quiet_details_attrs.append(ad)

        if t == "details" and "overboard-quiet-boards" in cls_tokens:
            self.in_overboard_quiet = True
            self.overboard_quiet_attrs.append(ad)

        if t == "nav" and "board-header-nav" in cls_tokens:
            self.header_nav_classes.append(ad.get("class") or "")
        if "overboard-mode-switcher" in cls_tokens:
            self.overboard_mode_switches += 1

        if t == "a" and self._in_board_nav_top:
            href = ad.get("href") or ""
            if self._in_quiet_details:
                self.quiet_nav_hrefs.append((href, ad.get("class") or ""))
            else:
                self.upfront_nav_hrefs.append(href)

        if t == "input" and ad.get("name") == "boards" and self._in_board_checkboxes:
            val = ad.get("value") or ""
            if self.in_overboard_quiet:
                self.overboard_quiet_checkboxes.append(val)
            else:
                self.overboard_active_checkboxes.append(val)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self.VOID_TAGS:
            return
        if not self.stack:
            self.balance_errors.append(f"stray </{t}>")
            return

        if t == "details" and self._in_quiet_details:
            self._in_quiet_details = False
        if t == "details" and self.in_overboard_quiet:
            self.in_overboard_quiet = False

        if t == "div" and self._in_board_nav_top and len(self.stack) == self._board_nav_top_depth:
            self._in_board_nav_top = False
        if t == "div" and self._in_board_checkboxes and len(self.stack) == self._checkboxes_depth:
            self._in_board_checkboxes = False

        if self.stack[-1] == t:
            self.stack.pop()
            return
        if t in self.stack:
            while self.stack and self.stack[-1] != t:
                self.balance_errors.append(f"unclosed <{self.stack.pop()}> before </{t}>")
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
    req.state.is_lockdown = False
    req.state.t = lambda key, default=None, **_kw: default if default is not None else key
    return req


def _sample_post(board_id: str = "b") -> dict:
    return {
        "id": 101,
        "thread_id": 101,
        "board_id": board_id,
        "author_id": "anon1",
        "timestamp": 1700000000,
        "report_count": 0,
        "reply_count": 0,
        "content": {"text": "hello", "files": []},
        "latest_replies": [],
    }


def _render_with_site_env(tpl_name: str, board_id: str, selected_boards=None) -> str:
    boards = site_main.BOARD_CONFIG
    post = _sample_post(board_id if board_id != "overboard" else "b")
    ctx = {
        "request": _make_request("/overboard/" if board_id == "overboard" else f"/{board_id}/threads/"),
        "session": {"user": None},
        "board_id": board_id,
        "boards": boards,
        "all_boards": {k: v for k, v in boards.items() if k not in ("all", "trash", "test")},
        "board_info": boards.get(board_id, boards["b"]),
        "threads": [post],
        "posts": [post],
        "op_post": post,
        "replies": [],
        "current_sort": "bump",
        "current_view": "threads",
        "current_mode": "live",
        "selected_boards": selected_boards or [],
        "site_mode": "PUBLIC",
        "BOT_USERNAME": "bot",
        "meta_image": "/static/logo.png",
        "meta_description": "desc",
        "is_skeleton": False,
        "is_archived": False,
        "thread_type": "default",
        "is_unlocked": True,
    }
    return site_main.templates.get_template(tpl_name).render(**ctx)


def test_board_config_and_active_quiet_partition():
    assert site_main.ACTIVE_BOARD_ORDER == EXPECTED_ACTIVE
    assert set(site_main.QUIET_BOARD_KEYS) == set(EXPECTED_QUIET)
    assert set(site_main.ACTIVE_BOARD_ORDER).isdisjoint(site_main.QUIET_BOARD_KEYS)
    assert site_main.templates.env.globals["active_board_order"] == EXPECTED_ACTIVE
    assert tuple(site_main.templates.env.globals["quiet_board_keys"]) == EXPECTED_QUIET

    real_keys = {k for k in site_main.BOARD_CONFIG if k.lower() not in ("all", "trash", "test")}
    assert real_keys == set(EXPECTED_ACTIVE) | set(EXPECTED_QUIET)


@pytest.mark.parametrize("tpl_name", ["board.jinja2", "thread.jinja2", "catalog.jinja2"])
def test_board_nav_active_order_and_quiet_folding_closed_on_active_board(tpl_name: str):
    html = _render_with_site_env(tpl_name, "b")
    parser = _HeaderNavParser()
    parser.feed(html)

    assert not parser.balance_errors, f"Tag errors in {tpl_name}: {parser.balance_errors}"
    expected_upfront = ["/overboard/"] + [f"/{b}/threads/" for b in EXPECTED_ACTIVE]
    assert parser.upfront_nav_hrefs == expected_upfront
    assert "/test/threads/" not in parser.upfront_nav_hrefs

    assert len(parser.quiet_details_attrs) == 1
    assert "open" not in parser.quiet_details_attrs[0]
    assert [href for href, _ in parser.quiet_nav_hrefs] == [f"/{b}/threads/" for b in EXPECTED_QUIET]
    assert len(parser.header_nav_classes) == 1


def test_quiet_board_auto_opens_details_and_marks_active():
    html = _render_with_site_env("board.jinja2", "tv")
    parser = _HeaderNavParser()
    parser.feed(html)

    assert not parser.balance_errors
    assert len(parser.quiet_details_attrs) == 1
    assert "open" in parser.quiet_details_attrs[0]
    tv_matches = [cls for href, cls in parser.quiet_nav_hrefs if href == "/tv/threads/"]
    assert tv_matches == ["active"]
    assert "tv" in site_main.BOARD_CONFIG


def test_overboard_single_nav_strip_and_folded_quiet_filters():
    html_closed = _render_with_site_env("overboard.jinja2", "overboard", selected_boards=["b"])
    p_closed = _HeaderNavParser()
    p_closed.feed(html_closed)

    assert not p_closed.balance_errors
    assert len(p_closed.header_nav_classes) == 1
    assert "overboard-mode-switcher" in p_closed.header_nav_classes[0]
    assert p_closed.overboard_mode_switches == 1
    assert p_closed.upfront_nav_hrefs == ["/overboard/"] + [f"/{b}/threads/" for b in EXPECTED_ACTIVE]
    assert len(p_closed.quiet_details_attrs) == 1
    assert "open" not in p_closed.quiet_details_attrs[0]
    assert p_closed.overboard_active_checkboxes == list(EXPECTED_ACTIVE)
    assert p_closed.overboard_quiet_checkboxes == list(EXPECTED_QUIET)
    assert len(p_closed.overboard_quiet_attrs) == 1
    assert "open" not in p_closed.overboard_quiet_attrs[0]

    html_open = _render_with_site_env("overboard.jinja2", "overboard", selected_boards=["tv"])
    p_open = _HeaderNavParser()
    p_open.feed(html_open)

    assert not p_open.balance_errors
    assert len(p_open.overboard_quiet_attrs) == 1
    assert "open" in p_open.overboard_quiet_attrs[0]


def test_css_wave10_compact_mobile_header_and_bundle_parity():
    src_bytes = (CSS_DIR / "style.src.css").read_bytes()
    css_bytes = (CSS_DIR / "style.css").read_bytes()
    min_bytes = (CSS_DIR / "style.min.css").read_bytes()

    assert not src_bytes.startswith(b"\xef\xbb\xbf")
    assert css_bytes == src_bytes
    assert gzip.decompress((CSS_DIR / "style.css.gz").read_bytes()) == css_bytes
    assert len(min_bytes) < len(src_bytes) * 0.9
    assert gzip.decompress((CSS_DIR / "style.min.css.gz").read_bytes()) == min_bytes

    src_text = src_bytes.decode("utf-8")
    min_text = min_bytes.decode("utf-8")

    # Wave 10 quiet toggle hiding rules survive minification
    assert ".board-nav-quiet:not([open]) .quiet-boards-list" in src_text
    assert ".board-nav-quiet:not([open]) .quiet-boards-list" in min_text
    assert ".overboard-quiet-boards:not([open]) .overboard-quiet-list" in src_text
    assert ".overboard-quiet-boards:not([open]) .overboard-quiet-list" in min_text

    # Mobile compact single-line nav rules scoped to @media (max-width: 768px)
    marker = "/* Wave 10: Active-vs-quiet board nav folding & compact mobile header (<= 768px ONLY) */"
    assert marker in src_text
    wave10_block = src_text.split(marker, 1)[1]
    assert "@media (max-width: 768px)" in wave10_block
    mobile_part = wave10_block.split("@media (max-width: 768px)", 1)[1]
    assert "flex-wrap: nowrap !important;" in mobile_part
    assert "overflow-x: auto !important;" in mobile_part
    assert "white-space: nowrap !important;" in mobile_part
    assert ".board-header-nav .mobile-break" in mobile_part
    assert "display: none !important;" in mobile_part
    assert "height: 42px !important;" in mobile_part
    assert "min-height: 36px !important;" in mobile_part
    assert "pointer: coarse" not in wave10_block

    # Desktop block before @media (max-width: 768px) must not force nowrap on .board-header-nav
    desktop_part = wave10_block.split("@media (max-width: 768px)", 1)[0]
    assert "nowrap" not in desktop_part.replace("white-space: nowrap;", "")

    # No global pointer: coarse 44px bleed
    for coarse_match in re.finditer(r"@media\s*\([^)]*pointer:\s*coarse[^)]*\)\s*\{(.*?)\n\}", src_text, re.DOTALL):
        assert "44px" not in coarse_match.group(1)

    # Preserve calc() spacing
    assert "calc(64px + env(safe-area-inset-bottom))" in min_text
    assert "calc(6px + env(safe-area-inset-bottom))" in min_text


@pytest.mark.asyncio
async def test_static_version_10_10_and_user_country_cookie():
    assert site_main.templates.env.globals["static_version"] == "10.10"

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/b/threads/",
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

    cookie = resp.headers.get("set-cookie", "").lower()
    assert "user_country=" in cookie
    assert "httponly" not in cookie
