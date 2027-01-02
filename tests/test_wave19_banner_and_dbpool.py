# -*- coding: utf-8 -*-
"""Wave 19 tests for banner_manager persistent dimension cache and LazyLock diagnostics."""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

import banner_manager
from common.db_pool import LazyLock


class _BannerSandbox:
    """Isolates banner_manager module globals for deterministic unit tests."""

    def __init__(self, tmp_root: Path):
        self.tmp_root = tmp_root
        self.banners_dir = tmp_root / "assets" / "banners"
        self.data_banners_dir = tmp_root / "data" / "banners"
        self.cache_file = tmp_root / "data" / "banners_cache.json"
        self.dim_cache_file = tmp_root / "data" / "banners_dim_cache.json"
        self.banners_dir.mkdir(parents=True, exist_ok=True)
        self.data_banners_dir.mkdir(parents=True, exist_ok=True)

    def __enter__(self):
        self._orig = {
            "PROJECT_ROOT": banner_manager.PROJECT_ROOT,
            "BANNERS_DIR": banner_manager.BANNERS_DIR,
            "DATA_BANNERS_DIR": banner_manager.DATA_BANNERS_DIR,
            "CACHE_FILE": banner_manager.CACHE_FILE,
            "DIM_CACHE_FILE": banner_manager.DIM_CACHE_FILE,
            "_BANNER_PATHS": dict(banner_manager._BANNER_PATHS),
            "_CATEGORIZED_BANNERS": {k: list(v) for k, v in banner_manager._CATEGORIZED_BANNERS.items()},
            "_CATEGORY_DECKS": {k: v.copy() for k, v in banner_manager._CATEGORY_DECKS.items()},
            "_BANNER_CACHE": dict(banner_manager._BANNER_CACHE),
            "_CACHE_BY_FILENAME": dict(banner_manager._CACHE_BY_FILENAME),
            "QUARANTINED_BANNERS": set(banner_manager.QUARANTINED_BANNERS),
            "_VALIDATED_DIMENSIONS_CACHE": dict(banner_manager._VALIDATED_DIMENSIONS_CACHE),
            "_PERSISTED_DIM_CACHE": dict(banner_manager._PERSISTED_DIM_CACHE),
            "_DIM_CACHE_DIRTY": banner_manager._DIM_CACHE_DIRTY,
        }
        banner_manager.PROJECT_ROOT = self.tmp_root
        banner_manager.BANNERS_DIR = self.banners_dir
        banner_manager.DATA_BANNERS_DIR = self.data_banners_dir
        banner_manager.CACHE_FILE = self.cache_file
        banner_manager.DIM_CACHE_FILE = self.dim_cache_file
        banner_manager._VALIDATED_DIMENSIONS_CACHE.clear()
        banner_manager._PERSISTED_DIM_CACHE.clear()
        banner_manager._DIM_CACHE_DIRTY = False
        return self

    def __exit__(self, exc_type, exc, tb):
        banner_manager.PROJECT_ROOT = self._orig["PROJECT_ROOT"]
        banner_manager.BANNERS_DIR = self._orig["BANNERS_DIR"]
        banner_manager.DATA_BANNERS_DIR = self._orig["DATA_BANNERS_DIR"]
        banner_manager.CACHE_FILE = self._orig["CACHE_FILE"]
        banner_manager.DIM_CACHE_FILE = self._orig["DIM_CACHE_FILE"]
        banner_manager._BANNER_PATHS.clear()
        banner_manager._BANNER_PATHS.update(self._orig["_BANNER_PATHS"])
        banner_manager._CATEGORIZED_BANNERS.clear()
        banner_manager._CATEGORIZED_BANNERS.update(self._orig["_CATEGORIZED_BANNERS"])
        banner_manager._CATEGORY_DECKS.clear()
        banner_manager._CATEGORY_DECKS.update(self._orig["_CATEGORY_DECKS"])
        banner_manager._BANNER_CACHE.clear()
        banner_manager._BANNER_CACHE.update(self._orig["_BANNER_CACHE"])
        banner_manager._CACHE_BY_FILENAME.clear()
        banner_manager._CACHE_BY_FILENAME.update(self._orig["_CACHE_BY_FILENAME"])
        banner_manager.QUARANTINED_BANNERS.clear()
        banner_manager.QUARANTINED_BANNERS.update(self._orig["QUARANTINED_BANNERS"])
        banner_manager._VALIDATED_DIMENSIONS_CACHE.clear()
        banner_manager._VALIDATED_DIMENSIONS_CACHE.update(self._orig["_VALIDATED_DIMENSIONS_CACHE"])
        banner_manager._PERSISTED_DIM_CACHE.clear()
        banner_manager._PERSISTED_DIM_CACHE.update(self._orig["_PERSISTED_DIM_CACHE"])
        banner_manager._DIM_CACHE_DIRTY = self._orig["_DIM_CACHE_DIRTY"]


def _write_png(path: Path, size=(64, 64), color=(12, 34, 56)):
    Image.new("RGB", size, color).save(path, format="PNG")


def test_dim_cache_avoids_pil_reopen_and_keeps_file_id_cache_clean(tmp_path):
    with _BannerSandbox(tmp_path) as sb:
        img_a = sb.banners_dir / "alpha.png"
        nested_dir = sb.data_banners_dir / "pack1"
        nested_dir.mkdir()
        img_b = nested_dir / "beta.png"
        _write_png(img_a)
        _write_png(img_b)

        # First scan probes both files via PIL and persists banners_dim_cache.json
        banner_manager._init_banners()
        assert sb.dim_cache_file.exists()
        assert not sb.cache_file.exists()
        data = json.loads(sb.dim_cache_file.read_text(encoding="utf-8"))
        assert data["v"] == 1
        assert "assets/alpha.png" in data["entries"]
        assert "data/pack1/beta.png" in data["entries"]
        assert sorted(banner_manager._CATEGORIZED_BANNERS["all"]) == ["alpha.png", "beta.png"]

        # Simulate fresh process startup: wipe in-memory caches and ensure PIL.Image.open is never called
        banner_manager._VALIDATED_DIMENSIONS_CACHE.clear()
        banner_manager._PERSISTED_DIM_CACHE.clear()
        with patch("PIL.Image.open", side_effect=AssertionError("PIL.Image.open must not run on warm dim cache")):
            banner_manager._init_banners()
        assert sorted(banner_manager._CATEGORIZED_BANNERS["all"]) == ["alpha.png", "beta.png"]


def test_dim_cache_invalidates_on_size_or_mtime_change(tmp_path):
    with _BannerSandbox(tmp_path) as sb:
        target = sb.banners_dir / "mutable.png"
        _write_png(target, size=(64, 64))
        banner_manager._init_banners()
        assert "mutable.png" in banner_manager._CATEGORIZED_BANNERS["all"]

        # Overwrite with an invalid extreme-aspect-ratio image and bump mtime_ns explicitly
        _write_png(target, size=(20, 500))
        st_before = os.stat(target)
        os.utime(target, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 5_000_000))

        banner_manager._VALIDATED_DIMENSIONS_CACHE.clear()
        banner_manager._PERSISTED_DIM_CACHE.clear()
        banner_manager._init_banners()

        assert "mutable.png" in banner_manager.QUARANTINED_BANNERS
        assert "mutable.png" not in banner_manager._CATEGORIZED_BANNERS["all"]

        # Simulate another cold restart: invalid result stays cached & quarantined without reopening PIL
        banner_manager._VALIDATED_DIMENSIONS_CACHE.clear()
        banner_manager._PERSISTED_DIM_CACHE.clear()
        banner_manager.QUARANTINED_BANNERS.discard("mutable.png")
        with patch("PIL.Image.open", side_effect=AssertionError("Cached invalid result should skip PIL")):
            banner_manager._init_banners()
        assert "mutable.png" in banner_manager.QUARANTINED_BANNERS
        assert "mutable.png" not in banner_manager._CATEGORIZED_BANNERS["all"]


def test_dim_cache_persists_corrupt_file_and_prunes_deleted(tmp_path):
    with _BannerSandbox(tmp_path) as sb:
        good = sb.banners_dir / "good.png"
        bad = sb.banners_dir / "broken.jpg"
        _write_png(good)
        bad.write_bytes(b"not-a-valid-image-payload")

        banner_manager._init_banners()
        assert "broken.jpg" in banner_manager.QUARANTINED_BANNERS
        assert banner_manager._CATEGORIZED_BANNERS["all"] == ["good.png"]

        # Deleting broken.jpg prunes its entry from banners_dim_cache.json
        bad.unlink()
        banner_manager.QUARANTINED_BANNERS.discard("broken.jpg")
        banner_manager._init_banners()
        saved = json.loads(sb.dim_cache_file.read_text(encoding="utf-8"))
        assert "assets/broken.jpg" not in saved["entries"]
        assert "assets/good.png" in saved["entries"]


def test_dim_cache_handles_corrupt_json_gracefully(tmp_path):
    with _BannerSandbox(tmp_path) as sb:
        good = sb.banners_dir / "ok.png"
        _write_png(good)
        sb.dim_cache_file.parent.mkdir(parents=True, exist_ok=True)
        sb.dim_cache_file.write_text("{corrupt json!!!", encoding="utf-8")

        banner_manager._init_banners()
        assert banner_manager._CATEGORIZED_BANNERS["all"] == ["ok.png"]
        rebuilt = json.loads(sb.dim_cache_file.read_text(encoding="utf-8"))
        assert rebuilt["v"] == 1
        assert "assets/ok.png" in rebuilt["entries"]


def test_dim_cache_skips_disk_write_when_only_dirs_monkeypatched(tmp_path):
    orig_banners = banner_manager.BANNERS_DIR
    orig_data = banner_manager.DATA_BANNERS_DIR
    try:
        banner_manager.BANNERS_DIR = tmp_path / "b"
        banner_manager.DATA_BANNERS_DIR = tmp_path / "d"
        assert banner_manager._get_dim_cache_file() is None
    finally:
        banner_manager.BANNERS_DIR = orig_banners
        banner_manager.DATA_BANNERS_DIR = orig_data


@pytest.mark.asyncio
async def test_lazylock_watchdog_logs_owner_label_and_multiframe_stack(caplog):
    lock = LazyLock()
    lock._watchdog_timeout = 0.05
    started = asyncio.Event()
    release_holder = asyncio.Event()

    async def inner_db_work():
        started.set()
        await release_holder.wait()

    async def outer_handler():
        async with lock.prioritized(owner_label="test_create_post"):
            await inner_db_work()

    holder = asyncio.create_task(outer_handler(), name="holder_task")
    await started.wait()
    lock._acquired_at = time.monotonic() - 1.0

    with caplog.at_level(logging.CRITICAL, logger="db_pool"):
        waiter = asyncio.create_task(lock.acquire(timeout=0.5, owner_label="next_waiter"), name="waiter_task")
        assert await waiter is True

    assert "label='test_create_post'" in caplog.text
    assert "inner_db_work" in caplog.text
    assert "outer_handler" in caplog.text
    assert lock._owner_label == "next_waiter"
    lock.release()
    assert lock._owner_label is None
    assert not lock.locked()

    release_holder.set()
    await holder
