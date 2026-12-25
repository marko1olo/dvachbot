# -*- coding: utf-8 -*-
"""Wave 8 tests for scripts/backfill_phash.py safety, SSRF blocking, and phash computation."""

from __future__ import annotations

import io
import sqlite3
from unittest.mock import patch

import httpx
import imagehash
from PIL import Image, ImageDraw
import pytest

from scripts import backfill_phash as bp


def _make_synthetic_jpeg(
    color: tuple[int, int, int] = (40, 120, 220),
    accent: tuple[int, int, int] = (255, 210, 30),
    quality: int = 92,
    alt_layout: bool = False,
) -> bytes:
    img = Image.new("RGB", (128, 128), color)
    draw = ImageDraw.Draw(img)
    if alt_layout:
        for i in range(0, 128, 16):
            draw.line([(0, i), (128, 128 - i)], fill=accent, width=6)
        draw.rectangle([8, 8, 120, 36], fill=(20, 20, 30))
    else:
        draw.rectangle([16, 16, 64, 112], fill=accent)
        draw.ellipse([72, 24, 116, 100], fill=(20, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    img.close()
    return buf.getvalue()


@pytest.mark.asyncio
async def test_backfill_dry_run_makes_zero_db_writes(isolated_test_db):
    import common.config

    db_path = common.config.DB_NAME
    await isolated_test_db.executemany(
        """
        INSERT INTO FileRegistry (sha256, phash, file_id, file_type, created_at, tags)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            ("aaa_photo_mirror", None, "fid_photo_1", "photo", 1.0, "download_failed"),
            ("bbb_photo_nomirror", None, "fid_photo_2", "photo", 2.0, None),
            ("ccc_video_mirror", None, "fid_video_1", "video", 3.0, "format_unsupported"),
            ("ddd_anim_nomirror", None, "fid_anim_1", "animation", 4.0, None),
            ("eee_photo_done", "0123456789abcdef", "fid_photo_3", "photo", 5.0, "meme"),
            ("fff_audio_ignored", None, "fid_audio_1", "audio", 6.0, None),
        ],
    )
    await isolated_test_db.executemany(
        "INSERT INTO FileMirrors (file_id, mirror_type, url) VALUES (?, ?, ?)",
        [
            ("fid_photo_1", "pixhost", "https://t3.pixhost.to/thumbs/1/sample.jpg"),
            ("fid_photo_2", "tg_shadow", "AgACAgIAAxkBAAI123"),
            ("fid_video_1", "catbox", "https://files.catbox.moe/sample.mp4"),
            ("fid_audio_1", "catbox", "https://files.catbox.moe/sample.mp3"),
        ],
    )
    await isolated_test_db.commit()

    def _forbid_http(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("dry-run must never issue HTTP requests")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_forbid_http)) as client:
        stats = await bp.run_backfill(
            db_path=db_path,
            dry_run=True,
            limit=20,
            http_client=client,
        )

    assert stats["dry_run"] is True
    assert stats["total_null_phash"] == 4
    assert stats["null_phash_by_type"] == {"photo": 2, "video": 1, "animation": 1}
    assert stats["with_external_mirror"] == 2
    assert stats["with_external_mirror_by_type"] == {"photo": 1, "video": 1}
    assert stats["planned_batch_count"] == 2
    assert stats["updated"] == 0

    check_conn = sqlite3.connect(bp.make_readonly_sqlite_uri(db_path), uri=True)
    try:
        null_rows = check_conn.execute(
            "SELECT COUNT(*) FROM FileRegistry WHERE phash IS NULL AND file_type IN ('photo', 'video', 'animation')"
        ).fetchone()[0]
    finally:
        check_conn.close()
    assert null_rows == 4


@pytest.mark.asyncio
async def test_backfill_ssrf_blocks_unsafe_mirror_urls_and_redirects():
    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if str(request.url) == "https://files.catbox.moe/redir.jpg":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/internal.jpg"})
        return httpx.Response(200, content=b"should-never-be-fetched")

    unsafe_urls = [
        "http://127.0.0.1/secret.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:127.0.0.1]/loopback.jpg",
        "file:///etc/passwd",
    ]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        follow_redirects=False,
    ) as client:
        for bad_url in unsafe_urls:
            data, err = await bp.fetch_mirror_bytes(client, bad_url)
            assert data is None
            assert err == "ssrf_blocked"

        # Initial hop allowed via validator, redirect target blocked by real SSRF check
        def _allow_catbox_only(candidate: str) -> bool:
            if candidate.startswith("https://files.catbox.moe/"):
                return True
            return bp.is_safe_url(candidate)

        data, err = await bp.fetch_mirror_bytes(
            client,
            "https://files.catbox.moe/redir.jpg",
            url_validator=_allow_catbox_only,
        )
        assert data is None
        assert err == "ssrf_blocked"

    assert requested_urls == ["https://files.catbox.moe/redir.jpg"]


@pytest.mark.asyncio
async def test_compute_phash_synthetic_image_and_apply_isolated_db(isolated_test_db):
    import common.config

    jpeg_hi = _make_synthetic_jpeg(quality=95)
    jpeg_reencoded = _make_synthetic_jpeg(quality=35)
    jpeg_other = _make_synthetic_jpeg(
        color=(220, 30, 30),
        accent=(20, 240, 120),
        quality=90,
        alt_layout=True,
    )

    phash_hi = bp.compute_phash_from_bytes(jpeg_hi, "photo")
    phash_reencoded = bp.compute_phash_from_bytes(jpeg_reencoded, "photo")
    phash_other = bp.compute_phash_from_bytes(jpeg_other, "photo")

    assert phash_hi is not None and len(phash_hi) == 16
    assert phash_reencoded is not None and len(phash_reencoded) == 16
    assert phash_other is not None and len(phash_other) == 16

    dist_same = imagehash.hex_to_hash(phash_hi) - imagehash.hex_to_hash(phash_reencoded)
    dist_diff = imagehash.hex_to_hash(phash_hi) - imagehash.hex_to_hash(phash_other)
    assert dist_same <= 2
    assert dist_diff > dist_same

    await isolated_test_db.executemany(
        """
        INSERT INTO FileRegistry (sha256, phash, file_id, file_type, created_at, tags)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            ("sha_01_safe", None, "fid_safe", "photo", 1.0, "download_failed"),
            ("sha_02_ssrf", None, "fid_ssrf", "photo", 2.0, "download_failed"),
            ("sha_03_keep", "fedcba9876543210", "fid_keep", "photo", 3.0, "meme"),
        ],
    )
    await isolated_test_db.executemany(
        "INSERT INTO FileMirrors (file_id, mirror_type, url) VALUES (?, ?, ?)",
        [
            ("fid_safe", "pixhost", "https://t3.pixhost.to/thumbs/1/ok.jpg"),
            ("fid_ssrf", "catbox", "http://127.0.0.1/blocked.jpg"),
            ("fid_keep", "pixhost", "https://t3.pixhost.to/thumbs/1/existing.jpg"),
        ],
    )
    await isolated_test_db.commit()

    def _handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://t3.pixhost.to/thumbs/1/ok.jpg"
        return httpx.Response(200, content=jpeg_hi)

    def _validator(candidate: str) -> bool:
        if candidate.startswith("https://t3.pixhost.to/"):
            return True
        return bp.is_safe_url(candidate)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        follow_redirects=False,
    ) as client:
        stats = await bp.run_backfill(
            db_path=common.config.DB_NAME,
            dry_run=False,
            limit=10,
            batch_size=2,
            delay=0.0,
            http_client=client,
            url_validator=_validator,
        )
        # Re-running is idempotent: already-populated row is skipped.
        stats_second = await bp.run_backfill(
            db_path=common.config.DB_NAME,
            dry_run=False,
            limit=10,
            batch_size=2,
            delay=0.0,
            http_client=client,
            url_validator=_validator,
        )

    assert stats["scanned"] == 2
    assert stats["updated"] == 1
    assert stats["skipped_ssrf"] == 1
    assert stats_second["updated"] == 0

    async with isolated_test_db.execute(
        "SELECT sha256, phash FROM FileRegistry ORDER BY sha256 ASC"
    ) as cur:
        rows = dict(await cur.fetchall())

    assert rows["sha_01_safe"] == phash_hi
    assert rows["sha_02_ssrf"] is None
    assert rows["sha_03_keep"] == "fedcba9876543210"


@pytest.mark.asyncio
async def test_backfill_rejects_invalid_bytes_and_oversized_response():
    assert bp.compute_phash_from_bytes(b"not an image at all", "photo") is None
    assert bp.compute_phash_from_bytes(b"\x1f\x8b\x08\x00fake-tgs", "animation") is None

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 2048)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        follow_redirects=False,
    ) as client:
        data, err = await bp.fetch_mirror_bytes(
            client,
            "https://files.catbox.moe/big.jpg",
            max_bytes=512,
            url_validator=lambda _u: True,
        )

    assert data is None
    assert err == "too_large"


def test_compute_phash_video_frame_fallback():
    frame_jpeg = _make_synthetic_jpeg(color=(10, 80, 140), accent=(250, 100, 40))
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"

    with patch.object(bp, "_extract_video_frame_ffmpeg", return_value=frame_jpeg) as mock_ff:
        phash = bp.compute_phash_from_bytes(fake_mp4, "video")

    assert mock_ff.called
    assert phash == bp.compute_phash_from_bytes(frame_jpeg, "photo")
