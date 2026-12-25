# -*- coding: utf-8 -*-
"""Wave 5 targeted tests: anime minor-safety, booru hardening, SSRF, caching, TLS, and residual string scrub."""

import json
import ssl
from unittest.mock import MagicMock, patch
from urllib.parse import quote_plus

import pytest

import anime_events_data
import contextual_flavor
import deanonymizer
import help_text
import invite_image_generator
import japanese_translator as jt
import new_modes
import reaction_mimicry_engine
import shared_state
import warhammer_mode
from common import debuff_phrases, locales, work_engine


class _FakeResponse:
    def __init__(self, status: int, payload=None, headers=None, url: str = "https://pic.re/image"):
        self.status = status
        self._payload = payload
        self.headers = headers or {}
        self.url = url

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self._payload

    async def read(self):
        if isinstance(self._payload, (bytes, bytearray)):
            return bytes(self._payload)
        return json.dumps(self._payload).encode("utf-8")


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, params=None, headers=None, **kwargs):
        self.calls.append((url, dict(params or {}), dict(headers or {}), kwargs))
        return self._handler(url, params or {}, headers or {}, kwargs)


def test_default_ssl_context_enforces_verification():
    assert not hasattr(jt, "_NO_VERIFY_SSL")
    assert isinstance(jt._DEFAULT_SSL_CONTEXT, ssl.SSLContext)
    assert jt._DEFAULT_SSL_CONTEXT.check_hostname is True
    assert jt._DEFAULT_SSL_CONTEXT.verify_mode == ssl.CERT_REQUIRED


def test_loli_events_sanitized_no_minor_characters_or_nsfw_tags():
    banned_substrings = {
        "klee", "nahida", "qiqi", "diona", "sayu", "yaoyao", "sigewinne",
        "illya", "kanna", "shiro", "hoshino", "aris", "mutsuki", "hina",
        "iroha", "ibuki", "midori", "momoi", "kokona", "clara", "bailu",
        "huohuo", "sparkle", "megumin", "renge", "beatrice", "filo", "kisaki",
        "soukaku", "lucy", "piper", "tanya", "chloe", "miyu", "nezuko",
        "ketsuikei", "anya", "loli", "shota", "child", "cub",
    }
    assert anime_events_data.LOLI_EVENTS
    for evt in anime_events_data.LOLI_EVENTS:
        assert evt.get("sfw_only") is True
        assert evt.get("nsfw_tags") == ""
        low = f"{evt.get('name', '')} {evt.get('sfw_tags', '')}".lower()
        for banned in banned_substrings:
            assert banned not in low, f"Unexpected minor/unsafe token '{banned}' in LOLI_EVENTS entry: {evt}"


@pytest.mark.asyncio
async def test_get_loli_image_strictly_refuses():
    with patch("japanese_translator._fetch_image_from_apis") as mock_fetch:
        result = await jt.get_loli_image()
    assert result is None
    mock_fetch.assert_not_called()


def test_post_has_blocked_tags_e621_dict_and_exact_matches():
    assert jt._post_has_blocked_tags({"tags": {"general": ["anthro", "loli"], "species": ["fox"]}}) is True
    assert jt._post_has_blocked_tags({"tags": {"general": ["anthro", "shota"]}}) is True
    assert jt._post_has_blocked_tags({"tags": {"general": ["cub"]}}) is True
    assert jt._post_has_blocked_tags({"tags": {"character": ["child"]}}) is True
    assert jt._post_has_blocked_tags({"tags": {"meta": ["toddler", "underage"]}}) is True
    assert jt._post_has_blocked_tags({"tags": {"general": ["lolicon"]}}) is True
    # Adult words must NOT false-match "loli"
    assert jt._post_has_blocked_tags({"tags": {"general": ["lollipop", "1girl", "adult_woman"]}}) is False
    assert jt._post_has_blocked_tags({"tags": "lollipop safe 1girl"}) is False


@pytest.mark.asyncio
async def test_fetch_from_e621_filters_blocked_dict_tags_and_old_posts():
    posts = [
        {
            "created_at": "2024-01-01T00:00:00.000+00:00",
            "tags": {"general": ["anthro", "female", "cub"]},
            "file": {"ext": "png", "url": "https://static1.e621.net/blocked.png", "md5": "e621blocked1"},
        },
        {
            "created_at": "2010-05-05T00:00:00.000+00:00",
            "tags": {"general": ["anthro", "female"]},
            "file": {"ext": "png", "url": "https://static1.e621.net/old.png", "md5": "e621old1"},
        },
        {
            "created_at": "2024-06-01T00:00:00.000+00:00",
            "tags": {"general": ["anthro", "female", "lollipop"]},
            "file": {"ext": "png", "url": "https://static1.e621.net/valid_wave5.png", "md5": "e621validwave5"},
        },
    ]
    session = _FakeSession(lambda url, params, headers, kwargs: _FakeResponse(200, {"posts": posts}))
    with patch("japanese_translator.record_served_image"):
        res = await jt._fetch_from_e621(session, {}, tags="rating:s anthro female")
    assert res == "https://static1.e621.net/valid_wave5.png"


@pytest.mark.asyncio
async def test_get_event_anime_images_blocks_nsfw_loli():
    with patch("aiohttp.ClientSession") as mock_cs:
        urls = await jt.get_event_anime_images(is_nsfw=True, is_loli=True, count=5)
    assert urls == []
    mock_cs.assert_not_called()


@pytest.mark.asyncio
async def test_get_event_anime_images_forces_sfw_general_for_loli_and_hardens_fallbacks():
    safe_event = [{"name": "TestMotif", "sfw_tags": "cat_ears:(cute+test)", "nsfw_tags": "", "sfw_only": True}]

    def handler(url, params, headers, kwargs):
        if "gelbooru.com" in url:
            return _FakeResponse(200, {"post": [
                {"file_url": "https://img.example/blocked.jpg", "tags": "loli cat_ears", "created_at": "2024-01-01"},
                {"file_url": "https://img.example/old.jpg", "tags": "cat_ears", "created_at": "2009-01-01"},
                {"file_url": "https://img.example/g1.jpg", "tags": "cat_ears", "created_at": "2024-01-01", "md5": "ev_g1"},
            ]})
        if "danbooru.donmai.us" in url:
            return _FakeResponse(200, [
                {"file_url": "https://img.example/g1.jpg", "tag_string": "cat_ears", "created_at": "2024-01-01", "md5": "ev_g1"},
                {"file_url": "https://img.example/d1.jpg", "tag_string": "cat_ears", "created_at": "2024-01-01", "md5": "ev_d1"},
            ])
        if "safebooru.org" in url:
            return _FakeResponse(200, [
                {"id": 900000, "change": 1700000000, "directory": "1", "image": "s1.jpg", "tags": "cat_ears"},
                {"id": 100, "change": 1200000000, "directory": "1", "image": "old_s.jpg", "tags": "cat_ears"},
            ])
        if "yande.re" in url:
            return _FakeResponse(200, [
                {"sample_url": "https://img.example/y1.jpg", "tags": "cat_ears", "created_at": 1700000000, "md5": "ev_y1"},
                {"sample_url": "https://img.example/y_bad.jpg", "tags": "cat_ears shota", "created_at": 1700000000, "md5": "ev_ybad"},
            ])
        return _FakeResponse(404, {})

    fake_session = _FakeSession(handler)
    gelbooru_cfg = {"gelbooru": {"url": "https://gelbooru.com/index.php", "key": None, "user": ""}}
    with patch.object(jt, "LOLI_EVENTS", safe_event), \
         patch.dict(jt.BOORU_API_CONFIGS, gelbooru_cfg, clear=False), \
         patch("aiohttp.ClientSession", return_value=fake_session), \
         patch("japanese_translator.is_image_recent", return_value=False), \
         patch("japanese_translator.record_served_image"):
        urls = await jt.get_event_anime_images(is_nsfw=False, is_loli=True, count=4)

    assert urls == [
        "https://img.example/g1.jpg",
        "https://img.example/d1.jpg",
        "https://safebooru.org/images/1/s1.jpg",
        "https://img.example/y1.jpg",
    ]
    gel_url, gel_params, gel_headers, _ = fake_session.calls[0]
    assert "gelbooru.com" in gel_url
    assert "api_key" not in gel_params
    assert "user_id" not in gel_params
    assert "rating:general" in gel_params["tags"]
    assert "rating:explicit" not in gel_params["tags"]
    assert "rating:questionable" not in gel_params["tags"]

    db_url, db_params, _, _ = fake_session.calls[1]
    assert "danbooru.donmai.us" in db_url
    assert len(db_params["tags"].split()) <= 2
    assert "rating:g" in db_params["tags"]

    sb_url, _, sb_headers, _ = fake_session.calls[2]
    assert quote_plus("cat_ears:(cute+test)") in sb_url
    assert "User-Agent" in sb_headers

    y_url, y_params, y_headers, _ = fake_session.calls[3]
    assert "yande.re" in y_url
    assert "cat_ears:(cute+test)" in y_params["tags"]
    assert "rating:s" in y_params["tags"]
    assert "User-Agent" in y_headers


@pytest.mark.asyncio
async def test_get_event_anime_images_adult_nsfw_omits_contradictory_gelbooru_negatives():
    adult_event = [{"name": "AdultTest", "sfw_tags": "1girl", "nsfw_tags": "1girl"}]
    fake_session = _FakeSession(lambda url, params, headers, kwargs: _FakeResponse(200, {"post": [
        {"file_url": "https://img.example/a1.jpg", "tags": "1girl sex", "created_at": "2024-01-01", "md5": "ev_a1"},
    ]}))
    with patch.object(jt, "ANIME_EVENTS", adult_event), \
         patch("aiohttp.ClientSession", return_value=fake_session), \
         patch("japanese_translator.is_image_recent", return_value=False), \
         patch("japanese_translator.record_served_image"):
        urls = await jt.get_event_anime_images(is_nsfw=True, is_loli=False, count=1)

    assert urls == ["https://img.example/a1.jpg"]
    _, gel_params, _, _ = fake_session.calls[0]
    tags_tokens = set(gel_params["tags"].split())
    assert "rating:explicit" in tags_tokens
    assert "-sex" not in tags_tokens
    assert "-penetration" not in tags_tokens
    assert "-shota" in tags_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_location", [
    "javascript:alert(1)",
    "http://127.0.0.1/secret",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::ffff:127.0.0.1]/admin",
    "http://localhost/healthz",
    "http://10.0.0.5/internal.jpg",
    "http://192.168.1.1/router.jpg",
    "http://172.16.0.1/priv.jpg",
    "http://127.1/short.jpg",
    "file:///etc/passwd",
])
async def test_fetch_pic_re_rejects_unsafe_redirects(bad_location):
    session = _FakeSession(lambda url, params, headers, kwargs: _FakeResponse(302, headers={"Location": bad_location}))
    assert await jt.fetch_pic_re(session, {}) is None


@pytest.mark.asyncio
async def test_fetch_pic_re_accepts_public_https_redirect():
    session = _FakeSession(lambda url, params, headers, kwargs: _FakeResponse(302, headers={"Location": "https://cdn.pic.re/img/12345.jpg"}))
    assert await jt.fetch_pic_re(session, {}) == "https://cdn.pic.re/img/12345.jpg"


def test_get_dynamic_proxy_url_caches_within_ttl():
    jt._PROXY_PROBE_CACHE.update({"ts": 0.0, "url": None, "initialized": False})
    fake_sock = MagicMock()
    fake_sock.__enter__.return_value = fake_sock
    fake_sock.__exit__.return_value = False

    with patch("japanese_translator.socket.create_connection", side_effect=OSError("closed")) as mock_conn, \
         patch("japanese_translator.time.monotonic", side_effect=[100.0, 120.0, 161.0]):
        assert jt.get_dynamic_proxy_url() is None
        first_calls = mock_conn.call_count
        assert first_calls == 5
        # Within 60s TTL -> zero additional socket probes
        assert jt.get_dynamic_proxy_url() is None
        assert mock_conn.call_count == first_calls
        # After 60s TTL -> re-probes
        assert jt.get_dynamic_proxy_url() is None
        assert mock_conn.call_count == first_calls * 2

    # Clean cache for other tests
    jt._PROXY_PROBE_CACHE.update({"ts": 0.0, "url": None, "initialized": False})


@pytest.mark.asyncio
async def test_init_anime_dedup_cache_holds_db_lock(isolated_test_db):
    from common import db_pool

    lock_held_during_select = []
    conn = await db_pool.get_pool()
    orig_execute = conn.execute

    def spy_execute(sql, *args, **kwargs):
        if "SELECT media_hash, url FROM ServedAnimeMedia" in sql:
            lock_held_during_select.append(db_pool.db_lock.is_owned_by_current_task())
        return orig_execute(sql, *args, **kwargs)

    with patch.object(conn, "execute", side_effect=spy_execute):
        await jt.init_anime_dedup_cache()

    assert lock_held_during_select == [True]


def test_unicode_digits_do_not_crash_isascii_isdigit():
    assert jt._post_is_too_old({"created_at": "٢٠٢٠"}) is False
    assert jt.to_kana("٢٠٢٠", jt.HIRAGANA_MAP) == "٢٠٢٠"


def test_residual_flavor_strings_scrubbed():
    work_text = json.dumps(work_engine.WORK_VACANCIES, ensure_ascii=False).lower()
    assert "цпшник" not in work_text
    assert "вместо цп" not in work_text
    assert "чистка цп" not in work_text
    assert "цп-рейда" not in work_text
    assert "чистки цп" not in work_text
    assert "цп-спамеры" not in work_text
    assert "фбр арестовало" not in work_text

    deanon_text = "\n".join(
        deanonymizer.DEANON_PROFESSIONS
        + deanonymizer.DEANON_FETISHES
        + deanonymizer.DEANON_DETAILS
        + deanonymizer.DEANON_PROFESSIONS_EN
        + deanonymizer.DEANON_FETISHES_EN
        + deanonymizer.DEANON_DETAILS_EN
    ).lower()
    for bad in ("оператор цп", "ножки школьниц", "украинское цп", "детское порно", "дрочить на цп", "лоликон", "шотакон", "cp operator", "schoolgirl", "child porn", "lolicon", "shotacon"):
        assert bad not in deanon_text, f"Residual '{bad}' found in deanonymizer"

    passport_text = json.dumps(shared_state._PASSPORT_DATA, ensure_ascii=False).lower()
    for bad in ("диск с цп", "флешка с цп", "любитель лоликона", "смотрит цп", "cp flash drive", "snitch for fbi", "watches loli", "ロリ画像usb", "ロリコン"):
        assert bad not in passport_text, f"Residual '{bad}' found in _PASSPORT_DATA"

    debuff_text = "\n".join(debuff_phrases.DEBUFF_CURSE_PHRASES).lower()
    assert "дрочер на лоли" not in debuff_text

    slogans_text = json.dumps(invite_image_generator.IMAGE_SLOGANS, ensure_ascii=False).lower()
    assert "лоли" not in slogans_text
    assert locales.TRANSLATIONS["ru"]["fx_loli"] == "🎀 Пискля"
    assert locales.TRANSLATIONS["en"]["fx_loli"] == "🎀 Squeaker"
    assert locales.TRANSLATIONS["jp"]["fx_loli"] == "🎀 ピッチ高"
    assert all("fbi" not in line.lower() for line in locales.TRANSLATIONS["en"]["fake_deanon_logs"])

    flavor_patterns = [
        pat.pattern.lower()
        for pat, _ in (
            contextual_flavor.CONTEXTUAL_REPLY_EXTENSIONS_RU
            + contextual_flavor._CONTEXTUAL_REPLY_EXTRA_20260515_RU
        )
    ]
    assert all("лоли" not in p for p in flavor_patterns)
    assert "лоли" not in reaction_mimicry_engine.PERSONAS["horny_weeb"]["keywords"]
    assert "лоли" not in warhammer_mode.WH40K_REPLACEMENTS
    assert "лолька" not in warhammer_mode.WH40K_REPLACEMENTS
    assert "лоликон" not in warhammer_mode.WH40K_REPLACEMENTS
    assert "fbi" not in "\n".join(new_modes.AMERICA_PHRASES_START).lower()

    assert "цп" not in help_text.HELP_HUB_PAGES_RU["chat"].lower()
    assert "cp" not in help_text.HELP_HUB_PAGES_EN["chat"].lower().split("spam,")[1][:20]
    assert "отключена" in help_text.HELP_HUB_PAGES_RU["media"].lower()
    assert "disabled" in help_text.HELP_HUB_PAGES_EN["media"].lower()
