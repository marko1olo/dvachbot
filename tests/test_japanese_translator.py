import pytest
from japanese_translator import _tag_token_is_blocked, _normalize_tag_token
import japanese_translator

def test_normalize_tag_token():
    assert _normalize_tag_token(" SHOTA ") == "shota"
    assert _normalize_tag_token("little boy") == "little_boy"
    assert _normalize_tag_token("-SHOTA") == "-shota"

def test_tag_token_is_blocked():
    # Exact matches from ANIME_HARD_BLOCKED_TAGS (toddlers + shota/cub only; drawn loli allowed)
    assert _tag_token_is_blocked("shota") is True
    assert _tag_token_is_blocked("cub") is True
    assert _tag_token_is_blocked("toddler") is True
    assert _tag_token_is_blocked("infant") is True
    assert _tag_token_is_blocked("baby") is True

    # Drawn loli tags are intentionally allowed
    assert _tag_token_is_blocked("loli") is False
    assert _tag_token_is_blocked("little_girl") is False
    assert _tag_token_is_blocked("underage") is False

    # Prefix matches from ANIME_HARD_BLOCKED_PREFIXES
    assert _tag_token_is_blocked("shotacon") is True
    assert _tag_token_is_blocked("shotacontent") is True
    assert _tag_token_is_blocked("toddlercon") is True

    # Case insensitive and space handling (handled by normalize)
    assert _tag_token_is_blocked(" SHOTA ") is True
    assert _tag_token_is_blocked("Toddler Girl") is True

    # Negative tags handling (should strip leading '-')
    assert _tag_token_is_blocked("-shota") is True
    assert _tag_token_is_blocked("-cub") is True

    # Unblocked tags
    assert _tag_token_is_blocked("1girl") is False
    assert _tag_token_is_blocked("cat") is False
    assert _tag_token_is_blocked("dog") is False
    assert _tag_token_is_blocked("safe") is False
    assert _tag_token_is_blocked("") is False

def test_tag_token_is_blocked_custom_globals(monkeypatch):
    monkeypatch.setattr(japanese_translator, 'ANIME_HARD_BLOCKED_TAGS', {"test_blocked"})
    monkeypatch.setattr(japanese_translator, 'ANIME_HARD_BLOCKED_PREFIXES', ("test_prefix_",))

    assert _tag_token_is_blocked("test_blocked") is True
    assert _tag_token_is_blocked("test_prefix_something") is True
    assert _tag_token_is_blocked("other_tag") is False


def test_loli_negative_tags_allow_explicit_and_keep_quality_and_toddler_guards():
    neg = set(japanese_translator.LOLI_IMAGE_NEGATIVE_TAGS)
    assert "-rating:e" not in neg
    assert "-explicit" not in neg
    for must_keep in ("-shota", "-shotacon", "-toddler", "-lowres", "-sketch", "-bad_anatomy"):
        assert must_keep in neg


@pytest.mark.asyncio
async def test_new_extra_anime_fetchers_parse_cleanly():
    from unittest.mock import MagicMock

    class _FakeResp:
        def __init__(self, status=200, json_data=None, raw_bytes=b""):
            self.status = status
            self._json = json_data
            self._raw = raw_bytes
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def json(self):
            return self._json
        async def read(self):
            return self._raw

    xml_body = (
        b'<posts count="2">'
        b'<post tags="loli toddler" file_url="https://tbib.org/images/1/bad.jpg" />'
        b'<post tags="loli 1girl bikini" sample_url="https://tbib.org/samples/2/good.jpg" file_url="https://tbib.org/images/2/good.png" />'
        b'</posts>'
    )
    session = MagicMock()
    session.get = MagicMock(return_value=_FakeResp(raw_bytes=xml_body))
    u_tbib = await japanese_translator._fetch_from_tbib_xml(session, {}, base_tags="loli", rating_tag="rating:explicit")
    assert u_tbib == "https://tbib.org/samples/2/good.jpg"

    session.get = MagicMock(return_value=_FakeResp(json_data={
        "images": [
            {"id": "skip1", "tags": ["catgirl", "toddler"]},
            {"id": "good42", "tags": ["catgirl", "kemonomimi"]},
        ]
    }))
    u_moe = await japanese_translator._fetch_from_nekos_moe(session, {}, nsfw=True)
    assert u_moe == "https://nekos.moe/image/good42.jpg"

    session.get = MagicMock(return_value=_FakeResp(json_data={"error": False, "link": "https://cdn.purrbot.site/nsfw/neko/img/neko_1.jpg"}))
    assert await japanese_translator._fetch_from_purrbot(session, {}) == "https://cdn.purrbot.site/nsfw/neko/img/neko_1.jpg"

    session.get = MagicMock(return_value=_FakeResp(json_data={"url": "https://cdn.nekos.life/lewd/lewd_neko1.jpg"}))
    assert await japanese_translator._fetch_from_nekos_life(session, {}) == "https://cdn.nekos.life/lewd/lewd_neko1.jpg"


@pytest.mark.asyncio
async def test_xbooru_tbib_fallback_and_4chan_safety():
    from unittest.mock import MagicMock, patch

    class _Resp:
        def __init__(self, status=200, json_data=None, raw_bytes=b""):
            self.status = status
            self._json = json_data
            self._raw = raw_bytes
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def json(self):
            return self._json
        async def read(self):
            return self._raw

    calls = []
    def _xb_get(url, params=None, **kw):
        calls.append((url, dict(params or {})))
        if (params or {}).get("pid", 0) > 0:
            return _Resp(raw_bytes=b"[]")
        return _Resp(raw_bytes=b'[{"sample": true, "sample_url": "https://img.xbooru.com/samples/1/good.jpg", "file_url": "https://img.xbooru.com/images/1/good.png", "tags": "1girl solo", "created": 1700000000, "hash": "xbh1"}]')

    sess = MagicMock()
    sess.get = MagicMock(side_effect=_xb_get)
    with patch("japanese_translator.is_image_recent", return_value=False), \
         patch("japanese_translator.record_served_image"):
        u_xb = await japanese_translator._fetch_from_xbooru_nsfw(sess, {}, base_tags="1girl solo", rating_tag="rating:explicit", max_page=5, proxy=None)
    assert u_xb == "https://img.xbooru.com/samples/1/good.jpg"

    # TBIB accepts proxy kwarg and falls back when pid > available page
    def _tb_get(url, params=None, **kw):
        if (params or {}).get("pid", 0) > 0:
            return _Resp(raw_bytes=b'<posts count="5"></posts>')
        return _Resp(raw_bytes=b'<posts count="5"><post tags="1girl" file_url="https://tbib.org/images/1/ok.jpg" md5="tb1" /></posts>')

    sess.get = MagicMock(side_effect=_tb_get)
    with patch("japanese_translator.is_image_recent", return_value=False), \
         patch("japanese_translator.record_served_image"):
        u_tb = await japanese_translator._fetch_from_tbib_xml(sess, {}, base_tags="1girl", max_page=8, proxy=None)
    assert u_tb == "https://tbib.org/images/1/ok.jpg"

    # 4chan skips .webm & blocked threads, picks static .jpg
    pages_payload = [{
        "threads": [
            {"sub": "gore thread", "tim": 111, "ext": ".jpg"},
            {"sub": "webm dump", "tim": 222, "ext": ".webm"},
            {"sub": "cute anime", "tim": 333, "ext": ".jpg"},
        ]
    }]
    sess.get = MagicMock(return_value=_Resp(json_data=pages_payload))
    with patch("japanese_translator.is_image_recent", return_value=False), \
         patch("japanese_translator.record_served_image"):
        u_4c = await japanese_translator.fetch_4chan_live_image(sess, {}, board="c", proxy=None)
    assert u_4c == "https://i.4cdn.org/c/333.jpg"
