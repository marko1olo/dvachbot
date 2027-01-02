"""Unit & extreme stress tests for common.anime_collage (offline, zero DB/API)."""

from __future__ import annotations

import asyncio
import io
import random
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.anime_collage import (  # noqa: E402
    BADGE_STYLES,
    CANVAS_PRESETS,
    COLLAGE_THEMES,
    MAX_CANVAS_PIXELS,
    MAX_UPSCALE_RATIO,
    PREVIEW_MAX_SIDE,
    PREVIEW_SAFE_MAX_BYTES,
    TELEGRAM_SAFE_MAX_BYTES,
    _prepare_source_art,
    build_anime_collage,
    build_anime_collage_sync,
    encode_collage_for_telegram,
    generate_collage,
)


def _make_synthetic_art_bytes(
    w: int,
    h: int,
    *,
    bg_rgb: tuple[int, int, int] = (230, 120, 170),
    fg_rgb: tuple[int, int, int] = (45, 70, 165),
    mode: str = "RGB",
    fmt: str = "JPEG",
    exif_orientation: int | None = None,
    seed: int = 0,
) -> bytes:
    rng = random.Random(seed + w * 7 + h * 13)
    if mode in ("L", "LA"):
        base_col = (bg_rgb[0], 0) if mode == "LA" else bg_rgb[0]
        im = Image.new(mode, (w, h), base_col)
        d = ImageDraw.Draw(im)
        fg_val = (fg_rgb[0], 255) if mode == "LA" else fg_rgb[0]
        d.ellipse((w // 5, h // 5, 4 * w // 5, 4 * h // 5), fill=fg_val)
    elif mode == "RGBA":
        im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle(
            (w // 8, h // 8, 7 * w // 8, 7 * h // 8),
            radius=max(6, min(w, h) // 10),
            fill=(bg_rgb[0], bg_rgb[1], bg_rgb[2], 255),
            outline=(fg_rgb[0], fg_rgb[1], fg_rgb[2], 255),
            width=max(2, min(w, h) // 40),
        )
        d.ellipse(
            (w // 3, h // 4, 2 * w // 3, 2 * h // 3),
            fill=(fg_rgb[0], fg_rgb[1], fg_rgb[2], 210),
        )
    else:
        im = Image.new("RGB", (w, h), bg_rgb)
        d = ImageDraw.Draw(im)
        for _ in range(3):
            x0 = rng.randint(0, max(1, w // 2))
            y0 = rng.randint(0, max(1, h // 2))
            x1 = rng.randint(min(w - 1, x0 + w // 4), w - 1)
            y1 = rng.randint(min(h - 1, y0 + h // 4), h - 1)
            col = (
                rng.randint(30, 240),
                rng.randint(30, 240),
                rng.randint(30, 240),
            )
            d.ellipse((x0, y0, x1, y1), fill=col)
        d.rectangle((w // 4, h // 5, 3 * w // 4, 4 * h // 5), outline=fg_rgb, width=max(3, min(w, h) // 50))

    buf = io.BytesIO()
    if exif_orientation is not None and fmt == "JPEG":
        exif = im.getexif()
        exif[0x0112] = exif_orientation
        im.save(buf, format="JPEG", exif=exif, quality=92)
    else:
        im.save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture(scope="module")
def varied_pack_20() -> list[bytes]:
    specs = [
        (900, 1350, (240, 145, 195), (60, 40, 120)),
        (1600, 900, (70, 175, 245), (240, 210, 95)),
        (1000, 1000, (250, 190, 90), (185, 50, 120)),
        (800, 1150, (125, 235, 190), (35, 55, 110)),
        (1500, 1000, (175, 115, 245), (245, 130, 165)),
        (1100, 1100, (235, 95, 125), (45, 165, 210)),
        (850, 1280, (105, 155, 245), (245, 225, 160)),
        (1440, 960, (250, 135, 105), (50, 45, 85)),
    ]
    out: list[bytes] = []
    for i in range(20):
        w, h, bg, fg = specs[i % len(specs)]
        out.append(_make_synthetic_art_bytes(w, h, bg_rgb=bg, fg_rgb=fg, seed=100 + i))
    return out


@pytest.mark.parametrize("t_idx,theme", list(enumerate(COLLAGE_THEMES)))
def test_all_themes_and_geometries_zero_crop_and_limits(
    varied_pack_20: list[bytes],
    t_idx: int,
    theme: str,
) -> None:
    geom_keys = list(CANVAS_PRESETS.keys())
    # Cover both <=10 and >10 presets + every count (3, 4, 6, 10, 15, 20) & all 5 geometries across themes
    counts = (3, 10, 20) if (t_idx % 2 == 0) else (4, 6, 15)
    for c_idx, n in enumerate(counts):
        geom = geom_keys[(t_idx + c_idx) % len(geom_keys)]
        out = build_anime_collage_sync(
            varied_pack_20[:n],
            board_id="sex" if n > 10 else "b",
            category_tag="fap" if n % 2 == 0 else None,
            theme=theme,
            geometry=geom,
            badge_style=BADGE_STYLES[(t_idx + c_idx) % len(BADGE_STYLES)],
            prefer_png=False,
            with_spoiler_preview=(c_idx == 0),
            seed=700 + t_idx * 31 + n,
        )
        assert len(out.data) <= TELEGRAM_SAFE_MAX_BYTES
        assert out.width * out.height <= MAX_CANVAS_PIXELS
        assert out.meta.image_count == n
        assert out.meta.max_aspect_drift <= 0.016
        assert out.meta.upscale_ratio_max <= MAX_UPSCALE_RATIO + 0.005
        assert out.meta.core_collisions == 0
        assert out.filename.startswith("tgach_")
        with Image.open(io.BytesIO(out.data)) as decoded:
            assert decoded.size == (out.width, out.height)
            assert decoded.mode == "RGB"
        if out.preview_data is not None:
            assert len(out.preview_data) <= PREVIEW_SAFE_MAX_BYTES
            with Image.open(io.BytesIO(out.preview_data)) as prev:
                assert max(prev.size) <= PREVIEW_MAX_SIDE


@pytest.mark.parametrize("geom", list(CANVAS_PRESETS.keys()))
def test_extreme_panoramas_4_to_1_and_1_to_4(geom: str) -> None:
    pan_imgs = [
        _make_synthetic_art_bytes(2400, 600, bg_rgb=(220, 75, 130), seed=1),
        _make_synthetic_art_bytes(600, 2400, bg_rgb=(65, 175, 240), seed=2),
        _make_synthetic_art_bytes(2000, 500, bg_rgb=(110, 225, 145), seed=3),
        _make_synthetic_art_bytes(500, 2000, bg_rgb=(245, 195, 85), seed=4),
    ]
    for n in (4, 20):
        out = build_anime_collage_sync((pan_imgs * 5)[:n], geometry=geom, theme="organic_scatter", seed=42)
        assert out.meta.max_aspect_drift <= 0.015
        assert out.meta.core_collisions == 0
        assert out.meta.upscale_ratio_max <= MAX_UPSCALE_RATIO + 0.005
        assert len(out.data) <= TELEGRAM_SAFE_MAX_BYTES


def test_small_extreme_panoramas_adapt_canvas() -> None:
    small_pan = [
        _make_synthetic_art_bytes(40, 160, seed=11),
        _make_synthetic_art_bytes(160, 40, seed=12),
        _make_synthetic_art_bytes(48, 192, seed=13),
        _make_synthetic_art_bytes(192, 48, seed=14),
    ]
    out_small = build_anime_collage_sync(small_pan, geometry="square_1_1", theme="liquid_glass", category_tag="fap", seed=99)
    assert out_small.meta.max_aspect_drift <= 0.02
    assert out_small.meta.upscale_ratio_max <= MAX_UPSCALE_RATIO + 0.005
    assert out_small.meta.core_collisions == 0
    assert len(out_small.data) <= TELEGRAM_SAFE_MAX_BYTES


def test_rgba_la_alpha_and_no_dark_halos() -> None:
    # Dark ink lineart + bright white opaque sticker + LA + palette PNG with transparency
    dark_lineart = Image.new("RGBA", (500, 700), (0, 0, 0, 0))
    ImageDraw.Draw(dark_lineart).rectangle((80, 80, 420, 620), outline=(12, 12, 18, 255), width=20)

    white_sticker = Image.new("RGBA", (520, 520), (255, 255, 255, 0))
    ImageDraw.Draw(white_sticker).ellipse((70, 70, 450, 450), fill=(252, 250, 255, 255))

    la_img = Image.new("LA", (440, 620), (190, 0))
    ImageDraw.Draw(la_img).ellipse((70, 90, 370, 530), fill=(235, 255))

    pal = Image.new("P", (480, 480), 0)
    pal.putpalette([0, 0, 0, 240, 95, 165] + [0] * (256 - 2) * 3)
    ImageDraw.Draw(pal).rectangle((80, 80, 400, 400), fill=1)
    pal_buf = io.BytesIO()
    pal.save(pal_buf, format="PNG", transparency=0)

    dark_art = _prepare_source_art(dark_lineart)
    white_art = _prepare_source_art(white_sticker)
    la_art = _prepare_source_art(la_img)
    pal_art = _prepare_source_art(pal_buf.getvalue())
    assert dark_art is not None and dark_art.has_alpha and dark_art.opaque_luma < 40.0
    assert white_art is not None and white_art.has_alpha and white_art.opaque_luma > 240.0
    assert la_art is not None and la_art.has_alpha
    assert pal_art is not None and pal_art.has_alpha

    # Verify bright opaque white sticker keeps vivid light backing while dark lineart gets light polaroid/glass backing
    for theme in ("liquid_glass", "polaroid_table", "gallery_salon", "neon_sticker_wall", "holo_foil"):
        out = build_anime_collage_sync(
            [dark_lineart, white_sticker, la_img, pal_buf.getvalue()],
            theme=theme,
            with_spoiler_preview=True,
            seed=555,
        )
        assert out.meta.core_collisions == 0
        assert len(out.data) <= TELEGRAM_SAFE_MAX_BYTES
        assert out.preview_data is not None and len(out.preview_data) <= PREVIEW_SAFE_MAX_BYTES
        with Image.open(io.BytesIO(out.data)) as dec:
            arr = np.asarray(dec, dtype=np.float32)
            # Canvas must contain visible bright pixels (no collapsed all-black frame render)
            assert float(arr.max()) >= 220.0
            assert float(np.percentile(arr.mean(axis=2), 85)) >= 80.0


def test_monochrome_white_black_gray_packs() -> None:
    pure_white = _make_synthetic_art_bytes(700, 900, bg_rgb=(254, 254, 254), fg_rgb=(250, 250, 250), seed=1)
    pure_black = _make_synthetic_art_bytes(900, 700, bg_rgb=(2, 2, 2), fg_rgb=(6, 6, 6), seed=2)
    grayscale_l = _make_synthetic_art_bytes(800, 800, bg_rgb=(128, 128, 128), fg_rgb=(220, 220, 220), mode="L", fmt="PNG", seed=3)
    neutral = _make_synthetic_art_bytes(750, 1000, bg_rgb=(210, 210, 210), fg_rgb=(90, 90, 90), seed=4)

    for theme in ("soap_aura", "aurora_silk", "holo_foil", "gallery_salon"):
        out = build_anime_collage_sync(
            [pure_white, pure_black, grayscale_l, neutral],
            theme=theme,
            geometry="vertical_2_3",
            seed=77,
        )
        assert len(out.meta.palette) >= 4
        assert out.meta.core_collisions == 0
        assert len(out.data) <= TELEGRAM_SAFE_MAX_BYTES


def test_corrupt_frames_graceful_degradation_and_rejection() -> None:
    valid_a = _make_synthetic_art_bytes(800, 1000, seed=10)
    valid_b = _make_synthetic_art_bytes(1000, 800, seed=20)
    valid_c = _make_synthetic_art_bytes(900, 900, seed=30)
    tiny_invalid = _make_synthetic_art_bytes(16, 16, seed=40)

    # 2 corrupt frames among 5 -> degrades cleanly to 3 valid artworks
    out = build_anime_collage_sync(
        [valid_a, b"not_an_image", valid_b, b"", tiny_invalid, valid_c],
        min_valid_images=3,
        seed=123,
    )
    assert out.meta.image_count == 3
    assert "3arts" in out.filename

    # < min_valid_images remaining -> raises clear ValueError
    with pytest.raises(ValueError):
        build_anime_collage_sync([valid_a, b"bad1", b"bad2", valid_b, b"bad3"], min_valid_images=3)


def test_exif_orientation_preserved_and_matches_upright_aspect() -> None:
    # Raw stored dimensions 1200x600 with EXIF Orientation=6/8 -> effective portrait 600x1200 (ar=0.5)
    orient6 = _make_synthetic_art_bytes(1200, 600, fmt="JPEG", exif_orientation=6, seed=1)
    orient8 = _make_synthetic_art_bytes(1200, 600, fmt="JPEG", exif_orientation=8, seed=2)
    orient3 = _make_synthetic_art_bytes(1200, 600, fmt="JPEG", exif_orientation=3, seed=3)

    a6 = _prepare_source_art(orient6)
    a8 = _prepare_source_art(orient8)
    a3 = _prepare_source_art(orient3)
    assert a6 is not None and (a6.width, a6.height) == (600, 1200) and abs(a6.aspect - 0.5) < 0.01
    assert a8 is not None and (a8.width, a8.height) == (600, 1200) and abs(a8.aspect - 0.5) < 0.01
    assert a3 is not None and (a3.width, a3.height) == (1200, 600) and abs(a3.aspect - 2.0) < 0.01

    img, meta = generate_collage([orient6, orient8, orient3], theme="gallery_salon", geometry="square_1_1", seed=88)
    assert img.size == meta.canvas_size
    assert meta.max_aspect_drift <= 0.015
    assert meta.core_collisions == 0


def test_adaptive_byte_budget_and_megapixel_cap_on_20_noisy_photos() -> None:
    rng = np.random.default_rng(2027)
    noisy_pack: list[bytes] = []
    for _ in range(20):
        arr = rng.integers(0, 256, size=(900, 900, 3), dtype=np.uint8)
        buf = io.BytesIO()
        Image.fromarray(arr).save(buf, format="JPEG", quality=95)
        noisy_pack.append(buf.getvalue())

    # PNG of 20 random-noise images at ~7 MP exceeds 9.4 MB -> must auto-fallback cleanly to JPEG <= 9.4 MB
    out = build_anime_collage_sync(
        noisy_pack,
        geometry="vertical_2_3",
        theme="liquid_glass",
        prefer_png=True,
        with_spoiler_preview=True,
        seed=999,
    )
    assert out.ext == "jpg"
    assert len(out.data) <= TELEGRAM_SAFE_MAX_BYTES
    assert out.width * out.height <= MAX_CANVAS_PIXELS
    assert out.preview_data is not None
    assert len(out.preview_data) <= PREVIEW_SAFE_MAX_BYTES
    with Image.open(io.BytesIO(out.preview_data)) as prev:
        assert max(prev.size) <= PREVIEW_MAX_SIDE

    # Wait: test ultra-tight target_max_bytes forces scale+quality adaptation gracefully
    tiny_img = Image.fromarray(rng.integers(0, 256, size=(1200, 1200, 3), dtype=np.uint8))
    tight_bytes, ext, size, _ = encode_collage_for_telegram(tiny_img, target_max_bytes=400_000, prefer_png=True)
    assert ext == "jpg"
    assert len(tight_bytes) <= 400_000
    assert min(size) >= 480


@pytest.mark.asyncio
async def test_random_uniqueness_and_async_entrypoint(varied_pack_20: list[bytes]) -> None:
    # Build 6 independent runs across varied seeds (semaphore caps active threads to 2)
    outputs = await asyncio.gather(
        *(
            build_anime_collage(varied_pack_20[:6], board_id="b", with_spoiler_preview=(i < 2), seed=101 + i * 73)
            for i in range(6)
        )
    )
    themes_seen = {o.meta.theme for o in outputs}
    geoms_seen = {o.meta.geometry for o in outputs}
    assert len(themes_seen) >= 3
    assert len(geoms_seen) >= 2
    assert len({o.data for o in outputs}) == 6
    for o in outputs:
        assert len(o.data) <= TELEGRAM_SAFE_MAX_BYTES
    assert outputs[0].preview_data is not None and outputs[1].preview_data is not None


def test_randomized_crowding_modes_tight_bias_and_zero_core_collisions(varied_pack_20: list[bytes]) -> None:
    modes: list[str] = []
    fills: list[float] = []
    for s_idx in range(12):
        out = build_anime_collage_sync(
            varied_pack_20[:8],
            theme="liquid_glass" if s_idx % 2 == 0 else "polaroid_table",
            geometry="vertical_2_3",
            seed=1200 + s_idx * 19,
        )
        modes.append(out.meta.crowding)
        fills.append(out.meta.canvas_fill_ratio)
        assert out.meta.core_collisions == 0
        assert len(out.data) <= TELEGRAM_SAFE_MAX_BYTES

    assert "tight_cluster" in modes
    assert sum(1 for m in modes if m in ("tight_cluster", "cozy_snug")) >= 6
    assert (sum(fills) / len(fills)) >= 0.63

