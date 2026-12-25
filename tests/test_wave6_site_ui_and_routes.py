import gzip
import pathlib
import re
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import Response

sys.modules.setdefault("bjoern", MagicMock())

import site_tgach.main as site_main
import site_tgach.security as sec

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _extract_media_768_blocks(css: str) -> str:
    blocks = []
    marker = "@media (max-width: 768px)"
    idx = 0
    while True:
        pos = css.find(marker, idx)
        if pos == -1:
            break
        brace_start = css.find("{", pos)
        if brace_start == -1:
            break
        depth = 0
        for end in range(brace_start, len(css)):
            if css[end] == "{":
                depth += 1
            elif css[end] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(css[brace_start + 1 : end])
                    idx = end + 1
                    break
        else:
            break
    return "\n".join(blocks)


@pytest.fixture
def site_client():
    with (
        patch.object(site_main, "get_setting_cached", AsyncMock(return_value="")),
        patch.object(site_main, "get_country_by_ip", AsyncMock(return_value="US")),
        patch.object(site_main, "is_site_in_lockdown", AsyncMock(return_value=False), create=True),
        patch.object(site_main, "check_ip_banned", AsyncMock(return_value=False), create=True),
    ):
        yield TestClient(site_main.app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("path", "expected_prefix"),
    [
        ("/useful", "/useful/"),
        ("/overboard", "/overboard/"),
        ("/archive", "/archive/"),
        ("/archive/threads", "/archive/threads/"),
        ("/about", "/about/"),
        ("/favourites", "/favourites/"),
        ("/history", "/history/"),
        ("/faq", "/faq/"),
        ("/my", "/my/"),
    ],
)
def test_trailing_slash_redirects_307_preserve_query(site_client: TestClient, path: str, expected_prefix: str):
    resp = site_client.get(path, follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == expected_prefix

    resp_q = site_client.get(f"{path}?sort=new&boards=b", follow_redirects=False)
    assert resp_q.status_code == 307
    assert resp_q.headers["location"] == f"{expected_prefix}?sort=new&boards=b"

    resp_head = site_client.head(f"{path}?ref=qa", follow_redirects=False)
    assert resp_head.status_code == 307
    assert resp_head.headers["location"] == f"{expected_prefix}?ref=qa"


def test_dynamic_board_and_existing_routes_not_shadowed(site_client: TestClient):
    resp_b = site_client.get("/b", follow_redirects=False)
    assert resp_b.status_code == 307
    assert resp_b.headers["location"] == "/b/threads/"

    resp_rules = site_client.get("/rules", follow_redirects=False)
    assert resp_rules.status_code == 200

    resp_news = site_client.get("/newspaper", follow_redirects=False)
    assert resp_news.status_code == 307
    assert re.fullmatch(r"/newspaper/\d{4}-\d{2}-\d{2}", resp_news.headers["location"])

    resp_unknown = site_client.get("/definitely_no_such_board_xyz", follow_redirects=False)
    assert resp_unknown.status_code == 404


def test_style_css_mobile_header_broken_media_and_desktop_board_labels():
    css_text = (ROOT / "site_tgach/static/css/style.src.css").read_text(encoding="utf-8")
    mobile_css = _extract_media_768_blocks(css_text)

    # 1. Mobile post-header wrap + .post-actions in normal flex flow (no absolute overlap)
    assert re.search(
        r"\.post-header\s*\{[^}]*flex-wrap:\s*wrap\s*!important[^}]*padding-right:\s*0\s*!important",
        mobile_css,
        re.DOTALL,
    )
    assert re.search(
        r"\.post-actions\s*\{[^}]*position:\s*relative\s*!important[^}]*top:\s*auto\s*!important[^}]*right:\s*auto\s*!important[^}]*margin:\s*0\s+0\s+0\s+auto\s*!important",
        mobile_css,
        re.DOTALL,
    )
    for match in re.finditer(r"\.post-actions\s*\{([^}]*)\}", mobile_css):
        assert "position: absolute" not in match.group(1)

    # 2. Mobile .post-files-container wraps and keeps .broken-media inside viewport
    assert re.search(
        r"\.post-files-container\s*\{[^}]*flex-wrap:\s*wrap\s*!important[^}]*overflow-x:\s*clip\s*!important[^}]*max-width:\s*100%\s*!important",
        mobile_css,
        re.DOTALL,
    )
    assert re.search(
        r"\.broken-media[^{]*\{[^}]*max-width:\s*100%\s*!important[^}]*min-width:\s*0\s*!important[^}]*box-sizing:\s*border-box\s*!important",
        mobile_css,
        re.DOTALL,
    )
    assert re.search(
        r"\.post-files-container:has\(\.file-thumb:nth-child\(2\)\)\s+\.file-thumb:not\(\.is-expanded\),\s*\.post-files-container:has\(>\s*:nth-child\(2\)\)\s*>\s*\.broken-media\s*\{[^}]*max-width:\s*min\(122px,\s*calc\(50%\s*-\s*3px\)\)\s*!important",
        mobile_css,
        re.DOTALL,
    )

    # 3. Desktop home board names never wrap mid-word (Газета, /webm/)
    list_name_match = re.search(
        r"\.board-card-grid\.style-list\s+\.board-card-name\s*\{([^}]*)\}",
        css_text,
    )
    assert list_name_match is not None
    list_name_body = list_name_match.group(1)
    assert "white-space: nowrap" in list_name_body
    assert "overflow-wrap: normal" in list_name_body
    assert "word-break: normal" in list_name_body
    assert "width: auto" in list_name_body
    assert "width: 100px" not in list_name_body
    min_w = re.search(r"min-width:\s*(\d+)px", list_name_body)
    assert min_w is not None and int(min_w.group(1)) >= 150

    # Mobile HIG guard: no global 44px touch rules under @media (pointer: coarse)
    for coarse_match in re.finditer(r"@media\s*\(pointer:\s*coarse\)\s*\{(.*?)\n\}", css_text, re.DOTALL):
        assert "44px" not in coarse_match.group(1)


def test_css_bundles_synced_and_static_version_10_9():
    css_dir = ROOT / "site_tgach/static/css"
    css_src = (css_dir / "style.src.css").read_bytes()
    assert (css_dir / "style.css").read_bytes() == css_src
    assert gzip.decompress((css_dir / "style.css.gz").read_bytes()) == css_src
    css_min = (css_dir / "style.min.css").read_bytes()
    assert len(css_min) < len(css_src)
    assert gzip.decompress((css_dir / "style.min.css.gz").read_bytes()) == css_min

    assert site_main.templates.env.globals["static_version"] == "10.10"


@pytest.mark.asyncio
async def test_user_country_cookie_remains_httponly_false():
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

    set_cookie = resp.headers.get("set-cookie", "")
    assert "user_country=RU" in set_cookie
    assert "HttpOnly" not in set_cookie
    assert "SameSite=lax" in set_cookie


def test_security_is_safe_url_isdecimal_blocks_loopback_and_superscript():
    assert sec.is_safe_url("http://2130706433/") is False
    assert sec.is_safe_url("http://0x7f000001/") is False
    assert sec.is_safe_url("http://²/") is False

    sec_src = (ROOT / "site_tgach/security.py").read_text(encoding="utf-8")
    assert "hostname.isascii() and hostname.isdecimal()" in sec_src
    assert "hostname.isdigit()" not in sec_src
