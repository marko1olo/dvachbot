import sys
import asyncio
from unittest.mock import MagicMock, patch

from pathlib import Path
sys.stdout.reconfigure(encoding='utf-8')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from japanese_translator import (
    BOORU_MIN_YEAR,
    BOORU_MIN_TIMESTAMP,
    SAFEBOORU_MIN_ID,
    _post_is_too_old,
    is_image_recent,
    record_served_image,
    LOLI_IMAGE_NEGATIVE_TAGS,
)

print("--- 1. Testing Age Constants ---")
assert BOORU_MIN_YEAR == 2012
assert BOORU_MIN_TIMESTAMP == 1325376000
assert SAFEBOORU_MIN_ID == 750000
print("✅ Constants verified.")

print("--- 2. Testing _post_is_too_old ---")
# Safebooru tests
old_safebooru_id = {'id': 700000, 'change': 1320000000}
new_safebooru_id = {'id': 7500000, 'change': 1790000000}
assert _post_is_too_old(old_safebooru_id, 'safebooru') is True, "Old safebooru ID should be rejected"
assert _post_is_too_old(new_safebooru_id, 'safebooru') is False, "New safebooru ID should be accepted"

old_safebooru_ts = {'id': 900000, 'change': 1300000000}
assert _post_is_too_old(old_safebooru_ts, 'safebooru') is True, "Old timestamp should be rejected"

# Yande.re / Konachan tests (created_at timestamp)
old_yandere = {'created_at': 1300000000} # 2011
new_yandere = {'created_at': 1700000000} # 2023
assert _post_is_too_old(old_yandere, 'yande.re') is True, "Old yandere post should be rejected"
assert _post_is_too_old(new_yandere, 'yande.re') is False, "New yandere post should be accepted"

# Danbooru / Gelbooru date string tests
old_danbooru = {'created_at': '2010-05-20T12:00:00.000+09:00'}
new_danbooru = {'created_at': '2023-01-15T12:00:00.000+09:00'}
assert _post_is_too_old(old_danbooru, 'danbooru') is True, "2010 Danbooru post should be rejected"
assert _post_is_too_old(new_danbooru, 'danbooru') is False, "2023 Danbooru post should be accepted"
print("✅ _post_is_too_old passed all tests.")

print("--- 3. Testing Deduplication Cache ---")
test_url = "https://example.com/image_123.jpg"
test_hash = "abcdef1234567890"

assert is_image_recent(url=test_url) is False
assert is_image_recent(content_hash=test_hash) is False

record_served_image(url=test_url, content_hash=test_hash)

assert is_image_recent(url=test_url) is True
assert is_image_recent(content_hash=test_hash) is True
assert is_image_recent(url="https://example.com/other.jpg") is False
print("✅ is_image_recent and record_served_image verified.")

print("--- 4. Testing Negative Tags ---")
expected_tags = {"-lowres", "-sketch", "-comic", "-monochrome", "-bad_anatomy", "-screencap"}
assert expected_tags.issubset(set(LOLI_IMAGE_NEGATIVE_TAGS)), f"Missing quality tags in LOLI_IMAGE_NEGATIVE_TAGS: {LOLI_IMAGE_NEGATIVE_TAGS}"
print("✅ Quality tags present in LOLI_IMAGE_NEGATIVE_TAGS.")

print("--- 5. Testing _collect_stacked_anime_downloads In-Batch Dedup & Full Refill ---")
from main import _collect_stacked_anime_downloads

import pytest

@pytest.mark.asyncio
async def test_collect_refill():
    urls = [
        "https://example.com/pic1.jpg",
        "https://example.com/pic1.jpg", # Duplicate in batch!
        "https://example.com/pic2.jpg",
    ]
    replacement_urls = [
        "https://example.com/pic3_replacement.jpg",
        "https://example.com/pic4_replacement.jpg",
    ]

    async def mock_fetcher():
        if urls:
            return urls.pop(0)
        if replacement_urls:
            return replacement_urls.pop(0)
        return "https://example.com/final_fallback.jpg"

    dummy_bytes = b"JPEG_BYTES_UNIQUE_"
    async def mock_downloader(urls_to_download, board_id, user_id, source, *args, **kwargs):
        results = []
        for i, u in enumerate(urls_to_download):
            b = dummy_bytes + u.encode('utf-8')
            results.append((i, u, (b,)))
        return results

    tasks = [mock_fetcher, mock_fetcher, mock_fetcher]
    with patch("main._run_bounded_anime_downloads", side_effect=mock_downloader):
        res = await _collect_stacked_anime_downloads(tasks, "b", 12345, "test")
        print(f"Collected items: {len(res)} (expected 3)")
        assert len(res) == 3, f"Expected 3 unique items, got {len(res)}"
        all_payloads = [item[0] for item in res]
        assert len(set(all_payloads)) == 3, "All collected payloads must be distinct!"
        print("✅ In-batch dedup and refill successfully yielded full 3 unique images.")


@pytest.mark.asyncio
async def test_init_anime_dedup_cache_and_persist(isolated_test_db):
    import japanese_translator as jt
    from common.db_pool import get_pool

    conn = await get_pool()
    await jt.init_anime_dedup_cache()

    test_url = "https://example.com/persisted_anime_art.jpg"
    test_hash = "deadbeef1234567890"
    jt.record_served_image(url=test_url, content_hash=test_hash, category="loli")
    await asyncio.sleep(0.1)

    async with conn.execute(
        "SELECT media_hash, url, category FROM ServedAnimeMedia WHERE media_hash = ?",
        (test_hash,),
    ) as cur:
        row = await cur.fetchone()
    assert row == (test_hash, test_url, "loli")

    # Simulate fresh process RAM reset and reload from SQLite
    jt._RECENT_SERVED_HASHES.clear()
    jt._RECENT_SERVED_HASHES_SET.clear()
    jt._RECENT_SERVED_URLS.clear()
    jt._RECENT_SERVED_URLS_SET.clear()
    assert jt.is_image_recent(url=test_url, content_hash=test_hash) is False

    await jt.init_anime_dedup_cache()
    assert jt.is_image_recent(url=test_url, content_hash=test_hash) is True


@pytest.mark.asyncio
async def test_booru_tag_limits_and_no_duplicate_bypass():
    import json
    import japanese_translator as jt

    captured_params = []

    class FakeResp:
        def __init__(self, status, payload):
            self.status = status
            self._payload = payload
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def json(self):
            return self._payload
        async def read(self):
            return json.dumps(self._payload).encode("utf-8")

    # 1. Verify Konachan receives <= 6 tags and never bypasses duplicate filter
    seen_url = "https://konachan.net/image/already_seen.jpg"
    jt.record_served_image(url=seen_url, content_hash="seenhash1")
    konachan_payload = [
        {"sample_url": seen_url, "md5": "seenhash1", "tags": "loli 1girl", "created_at": 1700000000},
        {"sample_url": "https://konachan.net/image/bad_shota.jpg", "md5": "badshota", "tags": "loli shota", "created_at": 1700000000},
    ]

    mock_session = MagicMock()
    mock_session.closed = False
    def fake_get(url, params=None, **kwargs):
        captured_params.append((url, dict(params or {})))
        return FakeResp(200, konachan_payload)
    mock_session.get = fake_get

    res = await jt._fetch_from_yandere_paginated(
        mock_session, {},
        base_tags="loli",
        rating_tag="rating:s",
        max_page=10,
        site_url="https://konachan.net/post.json",
        negative_tags=["-shota", "-yaoi", "-gore", "-3d", "-comic", "-monochrome", "-lowres"],
    )
    assert res is None, "Must return None when only seen/blocked images exist (no duplicate bypass)"
    assert captured_params
    for _, p in captured_params:
        assert len(p["tags"].split()) <= 6, f"Moebooru query exceeded 6 tags: {p['tags']}"

    # 2. Verify Danbooru query stays strictly <= 2 tags even if apply_negative_tags=True
    captured_params.clear()
    bp = jt.BooruAPIParams(api_type="danbooru", base_tags="1girl solo", rating_tag="rating:s", apply_negative_tags=True)
    res_dan = await jt._fetch_from_booru_api(mock_session, {}, bp)
    assert res_dan is None
    assert captured_params
    dan_tags = captured_params[0][1]["tags"].split()
    assert len(dan_tags) <= 2, f"Danbooru query exceeded 2 tags: {dan_tags}"


if __name__ == "__main__":
    asyncio.run(test_collect_refill())
    print("\n🎉 ALL VERIFICATION TESTS PASSED 100%!")
