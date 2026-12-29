"""Tests for Telegram-style chronological chat feed ordering and login CTA polish."""

from __future__ import annotations

import gzip
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest

from site_tgach import main as site_main

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "site_tgach" / "static" / "js"
CSS_DIR = ROOT / "site_tgach" / "static" / "css"


def _sample_posts_desc() -> list[dict]:
    """Mimic DB ORDER BY timestamp DESC LIMIT 50 (newest first)."""
    return [
        {
            "id": 300,
            "board_id": "b",
            "thread_id": None,
            "timestamp": 1700000300,
            "author_id": "u3",
            "content": {"text": "Newest post 300", "files": []},
            "reply_to_post_num": None,
            "backlinks": [],
        },
        {
            "id": 200,
            "board_id": "b",
            "thread_id": None,
            "timestamp": 1700000200,
            "author_id": "u2",
            "content": {"text": "Middle post 200", "files": []},
            "reply_to_post_num": None,
            "backlinks": [],
        },
        {
            "id": 100,
            "board_id": "b",
            "thread_id": None,
            "timestamp": 1700000100,
            "author_id": "u1",
            "content": {"text": "Oldest of batch 100", "files": []},
            "reply_to_post_num": None,
            "backlinks": [],
        },
    ]


def _guest_user() -> dict:
    return {"id": "guest_test", "is_guest": True, "is_admin": False, "role": "guest"}


def _post_positions(html: str) -> tuple[int, int, int]:
    p100 = html.index('id="post-100"')
    p200 = html.index('id="post-200"')
    p300 = html.index('id="post-300"')
    return p100, p200, p300


def _pick_board_id() -> str:
    return "b" if "b" in site_main.BOARD_CONFIG else next(iter(site_main.BOARD_CONFIG))


@pytest.fixture()
def feed_client():
    app = site_main.app
    app.dependency_overrides[site_main.get_current_user_or_guest] = _guest_user
    app.dependency_overrides[site_main.get_optional_user] = _guest_user
    site_main.IP_BAN_LIST.pop("testclient", None)
    for k in [k for k in site_main.REQUEST_FLOOD_TRACKER if k.startswith("testclient|")]:
        site_main.REQUEST_FLOOD_TRACKER.pop(k, None)
    client = TestClient(
        app,
        raise_server_exceptions=True,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "ru-RU,ru;q=0.9",
        },
    )
    with (
        patch.object(
            site_main,
            "get_chat_posts_for_board",
            AsyncMock(return_value=_sample_posts_desc()),
        ),
        patch.object(
            site_main,
            "get_global_chat_posts",
            AsyncMock(return_value=_sample_posts_desc()),
        ),
        patch.object(site_main, "apply_incognito_masking", AsyncMock(return_value=None)),
        patch.object(site_main, "enrich_extra_data", AsyncMock(return_value=None)),
        patch.object(site_main, "is_request_from_ru", AsyncMock(return_value=False)),
        patch.object(site_main, "get_country_by_ip", AsyncMock(return_value="DE")),
        patch.object(site_main, "get_setting_cached", AsyncMock(return_value="")),
        patch.object(site_main, "log_global_event", AsyncMock(return_value=None)),
        patch.object(site_main, "is_bot_by_headers", return_value=False),
    ):
        try:
            yield client
        finally:
            app.dependency_overrides.pop(site_main.get_current_user_or_guest, None)
            app.dependency_overrides.pop(site_main.get_optional_user, None)
            site_main.IP_BAN_LIST.pop("testclient", None)
            for k in [k for k in site_main.REQUEST_FLOOD_TRACKER if k.startswith("testclient|")]:
                site_main.REQUEST_FLOOD_TRACKER.pop(k, None)


def test_board_chat_default_is_tg_chronological_order(feed_client: TestClient):
    board_id = _pick_board_id()
    resp = feed_client.get(f"/{board_id}/chat/")
    assert resp.status_code == 200
    html = resp.text

    assert 'data-feed-order="tg"' in html
    assert "↓ Как в ТГ" in html
    assert "↑ Новые сверху" in html
    p100, p200, p300 = _post_positions(html)
    assert p100 < p200 < p300
    assert "scrollChatToLatest" in html
    assert "window.addEventListener('load', scrollChatToLatest" in html
    assert "userScrolledUp" in html
    assert "cookie" in resp.headers.get("vary", "").lower()
    assert "private" in resp.headers.get("cache-control", "").lower()
    assert "tg_feed_order=" not in resp.headers.get("set-cookie", "")


def test_board_chat_order_toggle_and_cookie_persistence(feed_client: TestClient):
    board_id = _pick_board_id()

    resp_new = feed_client.get(f"/{board_id}/chat/?order=new")
    assert resp_new.status_code == 200
    assert 'data-feed-order="new"' in resp_new.text
    p100, p200, p300 = _post_positions(resp_new.text)
    assert p300 < p200 < p100
    assert "scrollChatToLatest" not in resp_new.text

    set_cookies_new = [
        v for k, v in resp_new.headers.multi_items() if k.lower() == "set-cookie" and "tg_feed_order=" in v
    ]
    assert set_cookies_new
    assert "tg_feed_order=new" in set_cookies_new[0]
    assert "httponly" not in set_cookies_new[0].lower()
    assert "samesite=lax" in set_cookies_new[0].lower()

    # Subsequent request without ?order= respects cookie tg_feed_order=new
    resp_cookie_new = feed_client.get(f"/{board_id}/chat/")
    assert resp_cookie_new.status_code == 200
    assert 'data-feed-order="new"' in resp_cookie_new.text
    p100, p200, p300 = _post_positions(resp_cookie_new.text)
    assert p300 < p200 < p100

    # Switching back to ?order=tg updates cookie and reverses order again
    resp_tg = feed_client.get(f"/{board_id}/chat/?order=tg")
    assert resp_tg.status_code == 200
    assert 'data-feed-order="tg"' in resp_tg.text
    p100, p200, p300 = _post_positions(resp_tg.text)
    assert p100 < p200 < p300
    set_cookies_tg = [
        v for k, v in resp_tg.headers.multi_items() if k.lower() == "set-cookie" and "tg_feed_order=" in v
    ]
    assert set_cookies_tg
    assert "tg_feed_order=tg" in set_cookies_tg[0]

    # Subsequent request without ?order= stays in tg mode
    resp_cookie_tg = feed_client.get(f"/{board_id}/chat/")
    assert resp_cookie_tg.status_code == 200
    assert 'data-feed-order="tg"' in resp_cookie_tg.text
    p100, p200, p300 = _post_positions(resp_cookie_tg.text)
    assert p100 < p200 < p300


def test_archive_chat_default_tg_order_and_pagination_links(feed_client: TestClient):
    resp_default = feed_client.get("/archive/chat/")
    assert resp_default.status_code == 200
    assert 'data-feed-order="tg"' in resp_default.text
    p100, p200, p300 = _post_positions(resp_default.text)
    assert p100 < p200 < p300
    assert "← Более старые посты" in resp_default.text
    assert "Более новые →" in resp_default.text

    # Page 2 with has_next=True preserves order=tg in both directions
    more_posts = _sample_posts_desc() + [
        {
            "id": i,
            "board_id": "b",
            "thread_id": None,
            "timestamp": 1700000000 - i,
            "author_id": "u",
            "content": {"text": f"Post {i}", "files": []},
            "reply_to_post_num": None,
            "backlinks": [],
        }
        for i in range(50)
    ]
    with patch.object(
        site_main, "get_global_chat_posts", AsyncMock(return_value=more_posts)
    ):
        resp_p2 = feed_client.get("/archive/chat/?page=2&order=tg")
        assert resp_p2.status_code == 200
        assert 'href="?page=3&amp;order=tg"' in resp_p2.text
        assert 'href="?page=1&amp;order=tg"' in resp_p2.text

        resp_p2_new = feed_client.get("/archive/chat/?page=2&order=new")
        assert resp_p2_new.status_code == 200
        assert 'data-feed-order="new"' in resp_p2_new.text
        assert 'href="?page=1&amp;order=new"' in resp_p2_new.text
        assert 'href="?page=3&amp;order=new"' in resp_p2_new.text
        assert "← Назад" in resp_p2_new.text
        assert "Вперед →" in resp_p2_new.text

    # Invalid order param falls back safely without overwriting cookie
    feed_client.cookies.clear()
    resp_invalid = feed_client.get("/archive/chat/?order=invalid")
    assert resp_invalid.status_code == 200
    assert 'data-feed-order="tg"' in resp_invalid.text
    assert "tg_feed_order=" not in resp_invalid.headers.get("set-cookie", "")
    assert "cookie" in resp_invalid.headers.get("vary", "").lower()
    assert "private" in resp_invalid.headers.get("cache-control", "").lower()


def test_board_chat_invalid_order_preserves_existing_cookie(feed_client: TestClient):
    board_id = _pick_board_id()
    feed_client.cookies.set("tg_feed_order", "new")
    resp = feed_client.get(f"/{board_id}/chat/?order=hacker")
    assert resp.status_code == 200
    assert 'data-feed-order="new"' in resp.text
    assert "tg_feed_order=" not in resp.headers.get("set-cookie", "")
    p100, p200, p300 = _post_positions(resp.text)
    assert p300 < p200 < p100


def test_archive_chat_exact_page_size_avoids_dropped_row(feed_client: TestClient):
    calls: list[tuple[int, int]] = []

    async def fake_global_chat(page: int = 1, page_size: int = 50):
        calls.append((page, page_size))
        all_rows = [
            {
                "id": 1000 - idx,
                "board_id": "b",
                "thread_id": None,
                "timestamp": 1700001000 - idx,
                "author_id": "u",
                "content": {"text": f"Row {idx}", "files": []},
                "reply_to_post_num": None,
                "backlinks": [],
            }
            for idx in range(51)
        ]
        start = (page - 1) * page_size
        return all_rows[start : start + page_size]

    with patch.object(site_main, "get_global_chat_posts", side_effect=fake_global_chat):
        resp_p1 = feed_client.get("/archive/chat/?page=1&order=tg")
        assert resp_p1.status_code == 200
        assert calls == [(1, 50), (2, 50)]
        assert 'id="post-1000"' in resp_p1.text
        assert 'id="post-951"' in resp_p1.text
        assert 'id="post-950"' not in resp_p1.text
        assert 'href="?page=2&amp;order=tg"' in resp_p1.text
        # Chronological inside page 1 slice (oldest row 951 before newest row 1000)
        assert resp_p1.text.index('id="post-951"') < resp_p1.text.index('id="post-1000"')

        calls.clear()
        resp_p2 = feed_client.get("/archive/chat/?page=2&order=tg")
        assert resp_p2.status_code == 200
        assert calls == [(2, 50)]
        # Row index 50 (id=950) must NOT be skipped!
        assert 'id="post-950"' in resp_p2.text
        assert 'href="?page=1&amp;order=tg"' in resp_p2.text
        assert "← Более старые посты" in resp_p2.text
        assert "window.addEventListener('load', scrollChatToLatest" in resp_p2.text


def test_login_page_uses_start_token_and_responsive_input(feed_client: TestClient):
    resp = feed_client.get("/login")
    assert resp.status_code == 200
    html = resp.text
    assert "?start=token\"" in html or "?start=token'" in html
    assert "start=token_request" not in html
    assert "width: 100%;" in html
    assert "box-sizing: border-box;" in html
    assert "@media (max-width: 768px)" in html
    assert "response.status === 403" in html
    assert "localStorage.removeItem('api_token')" in html
    assert "HTTP ${response.status}" in html


def test_proxy_aware_session_middleware_respects_forwarded_proto():
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def set_sess(request):
        request.session["user"] = {"id": 42}
        return JSONResponse({"ok": True})

    def _build_app(https_only: bool) -> Starlette:
        sub = Starlette(routes=[Route("/set", set_sess)])
        sub.add_middleware(
            site_main.ProxyAwareSessionMiddleware,
            secret_key="test-secret-key",
            same_site="lax",
            https_only=https_only,
        )
        return sub

    # SITE_URL unset (https_only=False) behind HTTPS proxy still marks session cookie Secure
    c_dev = TestClient(_build_app(False))
    r_https = c_dev.get("/set", headers={"X-Forwarded-Proto": "https"})
    sc_https = r_https.headers.get("set-cookie", "").lower()
    assert "session=" in sc_https and "; secure" in sc_https

    # SITE_URL unset on plain HTTP omits Secure
    r_http = c_dev.get("/set")
    sc_http = r_http.headers.get("set-cookie", "").lower()
    assert "session=" in sc_http and "; secure" not in sc_http

    # SITE_URL=https (https_only=True) behind HTTPS proxy keeps Secure
    c_prod = TestClient(_build_app(True))
    r_prod_https = c_prod.get("/set", headers={"X-Forwarded-Proto": "https"})
    sc_prod_https = r_prod_https.headers.get("set-cookie", "").lower()
    assert "session=" in sc_prod_https and "; secure" in sc_prod_https

    # SITE_URL=https on direct local HTTP (testclient, no X-Forwarded-Proto) omits Secure
    r_prod_local = c_prod.get("/set")
    sc_prod_local = r_prod_local.headers.get("set-cookie", "").lower()
    assert "session=" in sc_prod_local and "; secure" not in sc_prod_local

    # SITE_URL=https with spoofed X-Forwarded-Proto: http keeps Secure (anti-downgrade)
    r_prod_spoof = c_prod.get("/set", headers={"X-Forwarded-Proto": "http"})
    sc_prod_spoof = r_prod_spoof.headers.get("set-cookie", "").lower()
    assert "session=" in sc_prod_spoof and "; secure" in sc_prod_spoof


def test_static_assets_synced_and_contain_feed_order_logic():
    src_js = (JS_DIR / "main.src.js").read_bytes()
    js_bytes = (JS_DIR / "main.js").read_bytes()
    min_js = (JS_DIR / "main.min.js").read_bytes()
    assert js_bytes == src_js
    assert gzip.decompress((JS_DIR / "main.js.gz").read_bytes()) == js_bytes
    assert gzip.decompress((JS_DIR / "main.min.js.gz").read_bytes()) == min_js

    src_text = src_js.decode("utf-8")
    min_text = min_js.decode("utf-8")
    assert "feedOrder" in src_text
    assert "feedOrder" in min_text
    assert "isTgChat" in src_text
    assert "scroll-sentinel" in src_text and "chat-loading-indicator" in src_text
    assert "scroll-sentinel" in min_text and "chat-loading-indicator" in min_text
    assert "document.getElementById(`post-${item.id}`)" in src_text

    src_css = (CSS_DIR / "style.src.css").read_bytes()
    css_bytes = (CSS_DIR / "style.css").read_bytes()
    min_css = (CSS_DIR / "style.min.css").read_bytes()
    assert css_bytes == src_css
    assert gzip.decompress((CSS_DIR / "style.css.gz").read_bytes()) == css_bytes
    assert gzip.decompress((CSS_DIR / "style.min.css.gz").read_bytes()) == min_css
    assert b".feed-order-bar" in min_css
    assert b".feed-order-pill" in min_css
