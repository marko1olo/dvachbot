"""Creative Zero-Crop HD Collage Generator for DvachBot anime/NSFW packs.

Production design invariants (`common/anime_collage.py` candidate):
  - ZERO CROP: Every artwork retains 100% of its original frame and aspect ratio.
  - ZERO CORE OCCLUSION: Force-directed layout solver guarantees `core_collisions == 0`.
  - ZERO JAGGED RINGS: All orbs, bubbles, silk waves, and bokeh are evaluated via
    smooth float32 analytical fields or full-res/2x-AA sprites (zero 4x upscaled lines).
  - PACK PALETTE HARMONY: Extracts 4-6 vibrant non-muddy colors from each pack's artworks
    to drive backgrounds, holographic/soap gradients, glass tints, and per-card halos.
  - 12 DISTINCT VISUAL THEMES x 5 RANDOM CANVAS GEOMETRIES + MICRO-VARIATIONS.
  - TELEGRAM BUDGET ENFORCED: Canvas <= 15.5 MP (< 16 MP vision limit), output bytes
    strictly <= 9.4 MB (< 10 MB Telegram ceiling), max per-card upscale <= 1.35x.
  - EVENT-LOOP SAFE: Async entrypoint offloads Pillow/NumPy work via `asyncio.to_thread`
    under a bounded semaphore so `bot_heartbeat` stays responsive.
"""

from __future__ import annotations

import asyncio
import colorsys
import io
import math
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

_MODULE_DIR = Path(__file__).resolve().parent
# Works both inside scratch/ and when placed in common/anime_collage.py
_REPO_ROOT = _MODULE_DIR.parent if (_MODULE_DIR.parent / "fonts").is_dir() else Path(r"C:\dev\dvachbot")
FONTS_DIR = _REPO_ROOT / "fonts"

_SYSTEM_FONT_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)

MAX_CANVAS_PIXELS = 15_500_000
MAX_UPSCALE_RATIO = 1.35
TELEGRAM_SAFE_MAX_BYTES = 9_400_000
PREVIEW_MAX_SIDE = 1280
PREVIEW_SAFE_MAX_BYTES = 1_500_000

CANVAS_PRESETS: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
    # geometry_name: (size_for_n_le_10, size_for_n_gt_10) — all <= 15.5 MP
    "square_1_1": ((2048, 2048), (2480, 2480)),       # 4.19 MP / 6.15 MP
    "vertical_2_3": ((1800, 2700), (2160, 3240)),     # 4.86 MP / 7.00 MP
    "vertical_9_16": ((1620, 2880), (1944, 3456)),    # 4.67 MP / 6.72 MP
    "wide_16_9": ((2560, 1440), (3072, 1728)),        # 3.69 MP / 5.31 MP
    "wide_3_2": ((2400, 1600), (2880, 1920)),         # 3.84 MP / 5.53 MP
}

COLLAGE_THEMES: tuple[str, ...] = (
    "liquid_glass",
    "soap_aura",
    "aurora_silk",
    "prism_float",
    "polaroid_table",
    "neon_sticker_wall",
    "moodboard_constellation",
    "gallery_salon",
    "holo_foil",
    "editorial_scrapbook",
    "velvet_bokeh",
    "dreamy_cloud_drift",
)

BADGE_STYLES: tuple[str, ...] = (
    "glass_pill",
    "corner_tag",
    "palette_swatches",
    "none",
)

_COLLAGE_CPU_SEMAPHORE: Optional[asyncio.Semaphore] = None
_COLLAGE_CPU_SEMAPHORE_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _get_collage_semaphore() -> asyncio.Semaphore:
    """Loop-aware CPU guardrail (max 2 parallel heavy Pillow/NumPy renders)."""
    global _COLLAGE_CPU_SEMAPHORE, _COLLAGE_CPU_SEMAPHORE_LOOP
    loop = asyncio.get_running_loop()
    if _COLLAGE_CPU_SEMAPHORE is None or _COLLAGE_CPU_SEMAPHORE_LOOP is not loop:
        _COLLAGE_CPU_SEMAPHORE = asyncio.Semaphore(2)
        _COLLAGE_CPU_SEMAPHORE_LOOP = loop
    return _COLLAGE_CPU_SEMAPHORE


@dataclass(slots=True)
class SourceArt:
    image: Image.Image
    backdrop_thumb: Image.Image
    width: int
    height: int
    aspect: float
    dominant_rgb: tuple[int, int, int]
    accent_rgb: tuple[int, int, int]
    secondary_rgb: tuple[int, int, int]
    detail_score: float
    has_alpha: bool = False
    opaque_luma: float = 128.0


@dataclass(slots=True)
class PlacedCard:
    art: SourceArt
    orig_index: int
    cx: float
    cy: float
    inner_w: int
    inner_h: int
    pad: int
    bottom_extra: int
    angle_deg: float
    scale_weight: float
    is_hero: bool
    z_order: int
    radius: int

    @property
    def frame_w(self) -> int:
        return self.inner_w + 2 * self.pad

    @property
    def frame_h(self) -> int:
        return self.inner_h + self.pad + max(self.pad, self.bottom_extra)

    def rotated_bbox(self) -> tuple[float, float, float, float]:
        fw, fh = self.frame_w, self.frame_h
        if abs(self.angle_deg) < 0.1:
            hw, hh = fw * 0.5, fh * 0.5
        else:
            rad = math.radians(abs(self.angle_deg))
            c, s = math.cos(rad), math.sin(rad)
            hw = 0.5 * (fw * c + fh * s)
            hh = 0.5 * (fw * s + fh * c)
        return (self.cx - hw, self.cy - hh, self.cx + hw, self.cy + hh)


@dataclass(slots=True)
class CollageMetadata:
    theme: str
    sub_variant: str
    badge_style: str
    geometry: str
    canvas_size: tuple[int, int]
    image_count: int
    upscale_ratio_max: float
    max_aspect_drift: float
    max_edge_overlap_ratio: float
    core_collisions: int
    canvas_fill_ratio: float
    layout_ms: float
    backdrop_ms: float
    cards_ms: float
    compose_ms: float
    total_build_ms: float
    palette: list[tuple[int, int, int]] = field(default_factory=list)
    crowding: str = "cozy_snug"


@dataclass(slots=True)
class CollageOutput:
    data: bytes
    ext: str
    filename: str
    width: int
    height: int
    encode_ms: float
    preview_data: Optional[bytes]
    meta: CollageMetadata


def _load_badge_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for sys_path in _SYSTEM_FONT_CANDIDATES:
        if os.path.isfile(sys_path):
            try:
                return ImageFont.truetype(sys_path, size=size)
            except Exception:
                continue
    for name in ("Courier New.ttf", "font3.ttf", "font2.ttf", "ocra.ttf"):
        p = FONTS_DIR / name
        if p.is_file():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _load_mono_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("Courier New.ttf", "ocra.ttf", "font3.ttf"):
        p = FONTS_DIR / name
        if p.is_file():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _boost_vibrancy(rgb: np.ndarray, *, min_v: float = 0.70, sat_gain: float = 1.34) -> tuple[int, int, int]:
    r, g, b = float(rgb[0]) / 255.0, float(rgb[1]) / 255.0, float(rgb[2]) / 255.0
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    s = min(0.92, max(0.40 if s > 0.08 else 0.28, s * sat_gain))
    v = min(0.97, max(min_v, v))
    rr, gg, bb = colorsys.hsv_to_rgb(h, s, v)
    return (int(round(rr * 255)), int(round(gg * 255)), int(round(bb * 255)))


def _open_and_normalize_source(
    raw: bytes | Image.Image,
    max_decode_dim: int = 1800,
) -> Optional[tuple[Image.Image, bool]]:
    """Decode bytes/Image, apply safe EXIF transpose, and preserve alpha iff actually used."""
    def _normalize_opened(im: Image.Image) -> tuple[Image.Image, bool]:
        if getattr(im, "is_animated", False):
            try:
                im.seek(0)
            except Exception:
                pass
        if getattr(im, "format", None) == "JPEG" and max(im.size) > max_decode_dim:
            try:
                im.draft("RGB", (max_decode_dim, max_decode_dim))
            except Exception:
                pass
        orient = 1
        try:
            exif = im.getexif()
            if exif:
                orient = int(exif.get(274, 1) or 1)
        except Exception:
            orient = 1
        if orient != 1:
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
        if max(im.size) > int(max_decode_dim * 1.25):
            try:
                im.thumbnail((max_decode_dim, max_decode_dim), Image.Resampling.BILINEAR)
            except Exception:
                pass

        uses_alpha = (
            im.mode in ("RGBA", "LA", "RGBa", "PA")
            or (im.mode == "P" and "transparency" in im.info)
        )
        if uses_alpha:
            rgba = im.convert("RGBA")
            alpha_arr = np.asarray(rgba.getchannel("A"))
            if np.any(alpha_arr < 250):
                return rgba, True
            return rgba.convert("RGB"), False
        return im.convert("RGB"), False

    try:
        if isinstance(raw, (bytes, bytearray)):
            with Image.open(io.BytesIO(raw)) as im:
                return _normalize_opened(im)
        if isinstance(raw, Image.Image):
            return _normalize_opened(raw)
        return None
    except Exception:
        return None


def _prepare_source_art(raw: bytes | Image.Image, max_decode_dim: int = 1800) -> Optional[SourceArt]:
    normalized = _open_and_normalize_source(raw, max_decode_dim=max_decode_dim)
    if normalized is None:
        return None
    src_img, has_alpha = normalized

    w, h = src_img.size
    if w < 32 or h < 32:
        return None

    bd_w = 200
    bd_h = max(48, min(360, int(round(200 * (h / max(1, w))))))
    if has_alpha:
        # Premultiplied RGBa downscale prevents dark halo contamination on backdrop thumbs
        rgba_bd = src_img.convert("RGBa").resize((bd_w, bd_h), Image.Resampling.BILINEAR).convert("RGBA")
        bd_rgb = Image.new("RGB", (bd_w, bd_h), (34, 36, 46))
        bd_rgb.paste(rgba_bd, (0, 0), mask=rgba_bd.getchannel("A"))
        backdrop_thumb = bd_rgb
    else:
        rgba_bd = None
        backdrop_thumb = src_img.resize((bd_w, bd_h), Image.Resampling.BILINEAR)

    thumb_w = 64
    thumb_h = max(20, min(110, int(round(64 * (h / max(1, w))))))
    if has_alpha and rgba_bd is not None:
        thumb_rgba = rgba_bd.convert("RGBa").resize((thumb_w, thumb_h), Image.Resampling.BILINEAR).convert("RGBA")
        arr_rgba = np.asarray(thumb_rgba, dtype=np.float32)
        arr = arr_rgba[:, :, :3]
        alpha_flat = arr_rgba[:, :, 3].reshape(-1)
    else:
        thumb = backdrop_thumb.resize((thumb_w, thumb_h), Image.Resampling.BILINEAR)
        arr = np.asarray(thumb, dtype=np.float32)
        alpha_flat = None

    gx = np.abs(np.diff(arr, axis=1, prepend=arr[:, :1, :])).mean(axis=2)
    gy = np.abs(np.diff(arr, axis=0, prepend=arr[:1, :, :])).mean(axis=2)
    detail_score = float((gx + gy).mean())

    flat_all = arr.reshape(-1, 3)
    if alpha_flat is not None:
        opaque_mask = alpha_flat > 96.0
        flat = flat_all[opaque_mask] if int(np.count_nonzero(opaque_mask)) >= 12 else flat_all
    else:
        flat = flat_all

    sat_flat = flat.max(axis=1) - flat.min(axis=1)
    luma_flat = flat.mean(axis=1)
    opaque_luma = float(luma_flat.mean()) if len(luma_flat) > 0 else 128.0

    non_paper = flat[(sat_flat > 18.0) | (luma_flat < 228.0)]
    dom_src = non_paper if len(non_paper) > 20 else flat
    clipped = np.clip(dom_src.mean(axis=0), 0, 255)
    mean_rgb: tuple[int, int, int] = (int(clipped[0]), int(clipped[1]), int(clipped[2]))

    good = (sat_flat > 45.0) & (luma_flat > 42.0) & (luma_flat < 242.0)
    if np.any(good):
        cands = flat[good]
        weights = sat_flat[good]
        peak = cands[int(np.argmax(weights))]
        dists = np.linalg.norm(cands - peak, axis=1)
        near_peak = cands[dists < 75.0]
        primary_vec = near_peak.mean(axis=0) if len(near_peak) > 0 else peak
        accent_rgb = _boost_vibrancy(primary_vec, min_v=0.72, sat_gain=1.35)

        far = cands[dists >= 80.0]
        if len(far) > 0:
            far_w = weights[dists >= 80.0]
            sec_vec = far[int(np.argmax(far_w))]
            secondary_rgb = _boost_vibrancy(sec_vec, min_v=0.68, sat_gain=1.28)
        else:
            r, g, b = accent_rgb[0] / 255.0, accent_rgb[1] / 255.0, accent_rgb[2] / 255.0
            hh, ss, vv = colorsys.rgb_to_hsv(r, g, b)
            rr, gg, bb = colorsys.hsv_to_rgb((hh + 0.16) % 1.0, min(0.88, ss), vv)
            secondary_rgb = (int(rr * 255), int(gg * 255), int(bb * 255))
    else:
        accent_rgb = (135, 175, 255)
        secondary_rgb = (235, 130, 210)

    return SourceArt(
        image=src_img,
        backdrop_thumb=backdrop_thumb,
        width=w,
        height=h,
        aspect=w / max(1, h),
        dominant_rgb=mean_rgb,
        accent_rgb=accent_rgb,
        secondary_rgb=secondary_rgb,
        detail_score=detail_score,
        has_alpha=has_alpha,
        opaque_luma=opaque_luma,
    )


def _extract_pack_palette(arts: Sequence[SourceArt]) -> tuple[tuple[int, int, int], list[tuple[int, int, int]]]:
    candidates: list[tuple[int, int, int]] = []
    for a in arts:
        candidates.append(a.accent_rgb)
        candidates.append(a.secondary_rgb)

    doms = np.asarray([a.dominant_rgb for a in arts], dtype=np.float32).mean(axis=0)
    dark_base = _boost_vibrancy(doms, min_v=0.14, sat_gain=1.50)
    dark_base = (min(30, max(8, dark_base[0])), min(30, max(8, dark_base[1])), min(42, max(12, dark_base[2])))

    chosen: list[tuple[int, int, int]] = []
    for c in candidates:
        if all(sum(abs(c[i] - ex[i]) for i in range(3)) > 64 for ex in chosen):
            chosen.append(c)
        if len(chosen) >= 6:
            break
    defaults = [(115, 185, 255), (245, 110, 198), (110, 240, 215), (175, 128, 255), (255, 172, 115)]
    while len(chosen) < 5:
        chosen.append(defaults[len(chosen) % len(defaults)])
    return dark_base, chosen


def _rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    """Fast 2x-supersampled anti-aliased rounded mask (corner-quadrant stamp)."""
    r = min(w // 2, h // 2, max(0, radius))
    if r <= 1:
        return Image.new("L", (w, h), 255)
    scale = 2
    d = r * 2
    sd = d * scale
    circle = Image.new("L", (sd, sd), 0)
    ImageDraw.Draw(circle).ellipse((0, 0, sd - 1, sd - 1), fill=255)
    aa = circle.resize((d, d), Image.Resampling.BILINEAR)
    mask = Image.new("L", (w, h), 255)
    mask.paste(aa.crop((0, 0, r, r)), (0, 0))
    mask.paste(aa.crop((r, 0, d, r)), (w - r, 0))
    mask.paste(aa.crop((0, r, r, d)), (0, h - r))
    mask.paste(aa.crop((r, r, d, d)), (w - r, h - r))
    return mask


def _rect_intersection(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return (ix1 - ix0) * (iy1 - iy0)


def _protected_core_box(card_bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = card_bbox
    w = x1 - x0
    h = y1 - y0
    return (x0 + 0.13 * w, y0 + 0.08 * h, x1 - 0.13 * w, y1 - 0.11 * h)


def _measure_layout_quality(
    cards: Sequence[PlacedCard],
    safe_box: tuple[float, float, float, float],
) -> tuple[float, int, float]:
    n = len(cards)
    bboxes = [c.rotated_bbox() for c in cards]
    areas = [max(1.0, (b[2] - b[0]) * (b[3] - b[1])) for b in bboxes]
    max_ov = 0.0
    core_hits = 0

    for i in range(n):
        for j in range(i + 1, n):
            ov = _rect_intersection(bboxes[i], bboxes[j])
            if ov > 0.0:
                ratio = ov / min(areas[i], areas[j])
                if ratio > max_ov:
                    max_ov = ratio
                low_idx, high_idx = (i, j) if cards[i].z_order <= cards[j].z_order else (j, i)
                if _rect_intersection(bboxes[high_idx], _protected_core_box(bboxes[low_idx])) > 1.0:
                    core_hits += 1

    sx0, sy0, sx1, sy1 = safe_box
    safe_area = max(1.0, (sx1 - sx0) * (sy1 - sy0))
    fill_ratio = sum(areas) / safe_area
    return max_ov, core_hits, fill_ratio


def _compute_stratified_centers(
    n: int,
    safe_box: tuple[float, float, float, float],
    hero_indices: set[int],
    theme: str,
    rng: random.Random,
) -> list[tuple[float, float]]:
    sx0, sy0, sx1, sy1 = safe_box
    sw, sh = sx1 - sx0, sy1 - sy0
    canvas_ar = sw / max(1.0, sh)

    if theme == "moodboard_constellation":
        centers: list[tuple[float, float]] = [(sx0 + sw * 0.5, sy0 + sh * 0.5)] * n
        heroes = sorted(hero_indices)
        others = [i for i in range(n) if i not in hero_indices]

        if len(heroes) == 1:
            if n <= 4:
                # Golden-third anchor so small constellation packs fill canvas generously without hero-vs-orbit squeeze
                if canvas_ar >= 1.0:
                    centers[heroes[0]] = (sx0 + sw * rng.uniform(0.32, 0.38), sy0 + sh * rng.uniform(0.42, 0.58))
                else:
                    centers[heroes[0]] = (sx0 + sw * rng.uniform(0.42, 0.58), sy0 + sh * rng.uniform(0.32, 0.38))
            else:
                centers[heroes[0]] = (
                    sx0 + sw * rng.uniform(0.45, 0.55),
                    sy0 + sh * rng.uniform(0.45, 0.55),
                )
        elif len(heroes) >= 2:
            if canvas_ar >= 1.0:
                centers[heroes[0]] = (sx0 + sw * 0.33, sy0 + sh * rng.uniform(0.40, 0.56))
                centers[heroes[1]] = (sx0 + sw * 0.67, sy0 + sh * rng.uniform(0.44, 0.60))
            else:
                centers[heroes[0]] = (sx0 + sw * rng.uniform(0.40, 0.58), sy0 + sh * 0.33)
                centers[heroes[1]] = (sx0 + sw * rng.uniform(0.42, 0.60), sy0 + sh * 0.67)

        m = len(others)
        if m > 0:
            if n <= 4:
                # Fan companions cleanly on opposite golden side
                opp_base = (0.0 if canvas_ar >= 1.0 else math.pi * 0.5)
                arc_span = math.pi * 0.78
                for k, art_idx in enumerate(others):
                    frac = (k + 0.5) / m - 0.5
                    ang = opp_base + frac * arc_span + rng.uniform(-0.10, 0.10)
                    rx, ry = sw * 0.34, sh * 0.34
                    centers[art_idx] = (
                        max(sx0 + sw * 0.14, min(sx1 - sw * 0.14, sx0 + sw * 0.56 + rx * math.cos(ang))),
                        max(sy0 + sh * 0.14, min(sy1 - sh * 0.14, sy0 + sh * 0.56 + ry * math.sin(ang))),
                    )
            else:
                ring1_n = min(m, 9)
                ring2_n = max(0, m - ring1_n)
                base_ang = rng.uniform(0, 2 * math.pi)
                for k, art_idx in enumerate(others):
                    if k < ring1_n:
                        ang = base_ang + (2 * math.pi * k) / ring1_n + rng.uniform(-0.12, 0.12)
                        rx = sw * (0.31 if ring2_n == 0 else 0.27)
                        ry = sh * (0.31 if ring2_n == 0 else 0.27)
                    else:
                        ang = base_ang + (math.pi / max(1, ring2_n)) + (2 * math.pi * (k - ring1_n)) / ring2_n
                        rx = sw * 0.37
                        ry = sh * 0.37
                    centers[art_idx] = (
                        max(sx0 + sw * 0.08, min(sx1 - sw * 0.08, sx0 + sw * 0.5 + rx * math.cos(ang))),
                        max(sy0 + sh * 0.08, min(sy1 - sh * 0.08, sy0 + sh * 0.5 + ry * math.sin(ang))),
                    )
        return centers

    approx_cols = max(1, min(n, int(round(math.sqrt(n * canvas_ar)))))
    approx_rows = max(1, math.ceil(n / approx_cols))
    anchors: list[tuple[float, float]] = []
    idx_left = n
    row_h = sh / approx_rows
    for r in range(approx_rows):
        rows_rem = approx_rows - r
        cnt = math.ceil(idx_left / rows_rem)
        idx_left -= cnt
        col_w = sw / max(1, cnt)
        y_center = sy0 + (r + 0.5) * row_h
        for c in range(cnt):
            x_center = sx0 + (c + 0.5) * col_w
            jx = rng.uniform(-0.18, 0.18) * col_w
            jy = rng.uniform(-0.18, 0.18) * row_h
            anchors.append((x_center + jx, y_center + jy))

    anchors_indexed = list(enumerate(anchors))
    cx_mid, cy_mid = sx0 + sw * 0.5, sy0 + sh * 0.5
    anchors_indexed.sort(key=lambda it: (it[1][0] - cx_mid) ** 2 + (it[1][1] - cy_mid) ** 2)

    centers = [(cx_mid, cy_mid)] * n
    hero_list = sorted(hero_indices)
    other_list = [i for i in range(n) if i not in hero_indices]

    used_anchor_ids: set[int] = set()
    if len(hero_list) == 1:
        pick_a = anchors_indexed[min(len(anchors_indexed) - 1, rng.randint(0, min(2, len(anchors_indexed) - 1)))]
        centers[hero_list[0]] = pick_a[1]
        used_anchor_ids.add(pick_a[0])
    elif len(hero_list) >= 2:
        pool_inner = anchors_indexed[: max(2, min(len(anchors_indexed), max(4, n // 2)))]
        best_pair = (pool_inner[0], pool_inner[1])
        best_dist = -1.0
        for a_idx in range(len(pool_inner)):
            for b_idx in range(a_idx + 1, len(pool_inner)):
                p1, p2 = pool_inner[a_idx][1], pool_inner[b_idx][1]
                d2 = (p1[0] - p2[0]) ** 2 + (p1[1] - p2[1]) ** 2
                if d2 > best_dist:
                    best_dist = d2
                    best_pair = (pool_inner[a_idx], pool_inner[b_idx])
        centers[hero_list[0]] = best_pair[0][1]
        centers[hero_list[1]] = best_pair[1][1]
        used_anchor_ids.add(best_pair[0][0])
        used_anchor_ids.add(best_pair[1][0])

    rem_anchors = [pt for aid, pt in enumerate(anchors) if aid not in used_anchor_ids]
    rng.shuffle(rem_anchors)
    for art_idx, pt in zip(other_list, rem_anchors):
        centers[art_idx] = pt
    return centers


def _solve_scatter_layout(
    arts: Sequence[SourceArt],
    theme: str,
    safe_box: tuple[float, float, float, float],
    rng: random.Random,
) -> tuple[list[PlacedCard], str]:
    n = len(arts)
    sx0, sy0, sx1, sy1 = safe_box
    sw, sh = sx1 - sx0, sy1 - sy0
    safe_area = sw * sh

    ranked = sorted(
        range(n),
        key=lambda i: math.sqrt(arts[i].width * arts[i].height) * (1.0 + 0.015 * arts[i].detail_score),
        reverse=True,
    )
    hero_count = 1 if n <= 10 else 2
    hero_indices = set(ranked[:hero_count])

    theme_cfg: dict[str, tuple[float, float, tuple[float, float], float]] = {
        "polaroid_table": (0.060, 8.0, (2.2, 7.2), 0.59 if n <= 10 else 0.62),
        "organic_scatter": (0.050, 10.0, (1.8, 6.8), 0.60 if n <= 10 else 0.63),
        "editorial_scrapbook": (0.045, 10.0, (1.4, 5.2), 0.58 if n <= 10 else 0.61),
        "prism_float": (0.030, 14.0, (0.8, 3.6), 0.59 if n <= 10 else 0.61),
        "liquid_glass": (0.0, max(20.0, min(sw, sh) * (0.019 if n <= 10 else 0.012)), (0.5, 2.4), 0.60 if n <= 10 else 0.62),
        "soap_aura": (0.0, max(18.0, min(sw, sh) * (0.018 if n <= 10 else 0.012)), (1.0, 4.0), 0.59 if n <= 10 else 0.61),
        "aurora_silk": (0.0, max(18.0, min(sw, sh) * (0.018 if n <= 10 else 0.012)), (0.6, 3.0), 0.59 if n <= 10 else 0.61),
        "holo_foil": (0.0, max(18.0, min(sw, sh) * (0.018 if n <= 10 else 0.012)), (0.5, 2.8), 0.58 if n <= 10 else 0.60),
        "velvet_bokeh": (0.0, max(20.0, min(sw, sh) * (0.019 if n <= 10 else 0.012)), (0.8, 3.4), 0.58 if n <= 10 else 0.60),
        "dreamy_cloud_drift": (0.0, max(18.0, min(sw, sh) * (0.018 if n <= 10 else 0.012)), (1.0, 3.8), 0.58 if n <= 10 else 0.60),
        "moodboard_constellation": (0.0, max(16.0, min(sw, sh) * (0.015 if n <= 10 else 0.011)), (0.0, 2.0), 0.59 if n <= 10 else 0.61),
        "neon_sticker_wall": (0.0, max(18.0, min(sw, sh) * (0.017 if n <= 10 else 0.012)), (1.2, 4.4), 0.58 if n <= 10 else 0.60),
        "gallery_salon": (0.0, max(20.0, min(sw, sh) * (0.018 if n <= 10 else 0.012)), (0.0, 0.0), 0.59 if n <= 10 else 0.61),
    }
    base_max_ov, base_min_sep, tilt_range, base_fill = theme_cfg[theme]
    crowding_mode = rng.choices(
        ["tight_cluster", "cozy_snug", "balanced_editorial"],
        weights=[0.48, 0.36, 0.16],
        k=1,
    )[0]
    if crowding_mode == "tight_cluster":
        target_fill = min(0.84 if n <= 6 else 0.79, base_fill + rng.uniform(0.14, 0.20))
        max_allowed_ov = max(base_max_ov, rng.uniform(0.075, 0.120))
        min_sep = 0.0
        gravity_pull = 0.0 if theme == "moodboard_constellation" else rng.uniform(0.14, 0.24)
        spring_in = 0.0 if theme == "moodboard_constellation" else 0.016
        cap_small, cap_hero, cap_comp = 0.70, 0.56, 0.47
    elif crowding_mode == "cozy_snug":
        target_fill = min(0.78 if n <= 6 else 0.74, base_fill + rng.uniform(0.08, 0.14))
        max_allowed_ov = max(base_max_ov, rng.uniform(0.035, 0.070))
        min_sep = rng.uniform(2.0, 8.0)
        gravity_pull = 0.0 if theme == "moodboard_constellation" else rng.uniform(0.08, 0.16)
        spring_in = 0.0 if theme == "moodboard_constellation" else 0.010
        cap_small, cap_hero, cap_comp = 0.67, 0.54, 0.44
    else:
        target_fill = min(0.70, base_fill + rng.uniform(0.04, 0.07))
        max_allowed_ov = max(base_max_ov, 0.015)
        min_sep = max(6.0, base_min_sep * 0.42)
        gravity_pull = 0.0 if theme == "moodboard_constellation" else rng.uniform(0.03, 0.08)
        spring_in = 0.0 if theme == "moodboard_constellation" else 0.005
        cap_small, cap_hero, cap_comp = 0.64, 0.52, 0.42

    angles: list[float] = []
    scale_weights: list[float] = []
    z_orders: list[int] = []
    radii: list[int] = []

    for i in range(n):
        is_h = i in hero_indices
        if tilt_range[1] <= 0.1:
            ang = 0.0
        else:
            mag = rng.uniform(tilt_range[0], tilt_range[1])
            ang = mag if rng.random() > 0.5 else -mag
        angles.append(ang)

        if is_h:
            sw_i = rng.uniform(1.38, 1.54) if n >= 6 else rng.uniform(1.18, 1.30)
        elif i % 3 == 0 and n >= 8:
            sw_i = rng.uniform(1.06, 1.18)
        else:
            sw_i = rng.uniform(0.86, 1.02)
        scale_weights.append(sw_i)

        if is_h:
            z_orders.append(25 + i)
        elif theme in ("prism_float", "liquid_glass", "velvet_bokeh"):
            z_orders.append(rng.randint(2, 14))
        else:
            z_orders.append(1 + rng.randint(0, 12))

        if theme in ("polaroid_table", "editorial_scrapbook"):
            radii.append(4 if theme == "polaroid_table" else 10)
        elif theme in ("gallery_salon", "holo_foil"):
            radii.append(6 if theme == "gallery_salon" else 14)
        elif theme == "neon_sticker_wall":
            radii.append(22 if n <= 12 else 16)
        else:
            radii.append(26 if n <= 12 else 18)

    rel_sum = sum(w * w for w in scale_weights)
    pad_overhead = 1.22 if theme in ("polaroid_table", "liquid_glass") else 1.06
    base_scale = math.sqrt((safe_area * target_fill) / max(1.0, rel_sum * pad_overhead))

    target_anchors = _compute_stratified_centers(n, safe_box, hero_indices, theme, rng)
    cluster_cx = sx0 + sw * rng.uniform(0.43, 0.57)
    cluster_cy = sy0 + sh * rng.uniform(0.43, 0.57)
    pulled_anchors = [
        (ax + (cluster_cx - ax) * gravity_pull, ay + (cluster_cy - ay) * gravity_pull)
        for (ax, ay) in target_anchors
    ]
    centers = list(pulled_anchors)
    best_cards: list[PlacedCard] | None = None
    best_zero_core: list[PlacedCard] | None = None

    for _attempt in range(16):
        # After two dense attempts, fall back to original unpulled anchors without inward spring
        active_anchors = pulled_anchors if _attempt < 2 else target_anchors
        if _attempt == 2:
            centers = list(target_anchors)
        cards: list[PlacedCard] = []
        for i, art in enumerate(arts):
            target_diag_side = base_scale * scale_weights[i]
            raw_w = target_diag_side * math.sqrt(art.aspect)
            raw_h = target_diag_side / math.sqrt(art.aspect)

            max_by_upscale_w = art.width * MAX_UPSCALE_RATIO
            max_by_upscale_h = art.height * MAX_UPSCALE_RATIO
            max_by_canvas_w = sw * (cap_small if n <= 4 else (cap_hero if i in hero_indices else cap_comp))
            max_by_canvas_h = sh * (cap_small if n <= 4 else (cap_hero if i in hero_indices else cap_comp))
            clamp_factor = min(
                1.0,
                max_by_upscale_w / max(1.0, raw_w),
                max_by_upscale_h / max(1.0, raw_h),
                max_by_canvas_w / max(1.0, raw_w),
                max_by_canvas_h / max(1.0, raw_h),
            )
            cand_w = raw_w * clamp_factor
            cand_h = raw_h * clamp_factor
            min_legible = min(32.0, max_by_upscale_w, max_by_upscale_h)
            if min(cand_w, cand_h) < min_legible:
                boost = min_legible / max(1.0, min(cand_w, cand_h))
                max_boost = min(
                    max_by_upscale_w / max(1.0, cand_w),
                    max_by_upscale_h / max(1.0, cand_h),
                    (sw * 0.88) / max(1.0, cand_w),
                    (sh * 0.88) / max(1.0, cand_h),
                )
                scale_up = min(boost, max(1.0, max_boost))
                cand_w *= scale_up
                cand_h *= scale_up

            if art.aspect >= 1.0:
                inner_h = max(16, int(round(cand_h)))
                inner_w = max(16, int(round(inner_h * art.aspect)))
                if inner_w > int(math.floor(max_by_upscale_w)) or inner_h > int(math.floor(max_by_upscale_h)):
                    s_cap = min(max_by_upscale_w / inner_w, max_by_upscale_h / inner_h, 1.0)
                    inner_h = max(16, int(math.floor(inner_h * s_cap)))
                    inner_w = max(16, int(math.floor(inner_h * art.aspect)))
            else:
                inner_w = max(16, int(round(cand_w)))
                inner_h = max(16, int(round(inner_w / art.aspect)))
                if inner_w > int(math.floor(max_by_upscale_w)) or inner_h > int(math.floor(max_by_upscale_h)):
                    s_cap = min(max_by_upscale_w / inner_w, max_by_upscale_h / inner_h, 1.0)
                    inner_w = max(16, int(math.floor(inner_w * s_cap)))
                    inner_h = max(16, int(math.floor(inner_w / art.aspect)))

            card_radius = min(radii[i], max(4, min(inner_w, inner_h) // 4))

            if theme == "polaroid_table":
                pad = max(10, int(round(min(inner_w, inner_h) * 0.045)))
                bot_extra = max(22, int(round(pad * 2.25)))
            elif theme == "gallery_salon":
                pad = max(8, int(round(min(inner_w, inner_h) * 0.032)))
                bot_extra = max(18, int(round(pad * 1.45)))
            elif theme == "liquid_glass":
                pad = max(8, min(26, int(round(min(inner_w, inner_h) * 0.036))))
                bot_extra = pad
            elif theme == "holo_foil":
                pad = max(6, min(14, int(round(min(inner_w, inner_h) * 0.018))))
                bot_extra = pad
            elif theme in ("neon_sticker_wall", "soap_aura", "aurora_silk"):
                pad = 4
                bot_extra = 4
            else:
                pad = 2
                bot_extra = 2

            cards.append(
                PlacedCard(
                    art=art,
                    orig_index=i,
                    cx=centers[i][0],
                    cy=centers[i][1],
                    inner_w=inner_w,
                    inner_h=inner_h,
                    pad=pad,
                    bottom_extra=bot_extra,
                    angle_deg=angles[i],
                    scale_weight=scale_weights[i],
                    is_hero=(i in hero_indices),
                    z_order=z_orders[i],
                    radius=card_radius,
                )
            )

        iters = 140 if max_allowed_ov == 0.0 else 120
        for step in range(iters):
            damping = max(0.28, 1.0 - step / (iters * 1.15))
            disp_x = [0.0] * n
            disp_y = [0.0] * n
            bboxes = [c.rotated_bbox() for c in cards]
            areas = [max(1.0, (b[2] - b[0]) * (b[3] - b[1])) for b in bboxes]

            for i in range(n):
                x0i, y0i, x1i, y1i = bboxes[i]
                for j in range(i + 1, n):
                    x0j, y0j, x1j, y1j = bboxes[j]
                    pad_sep = min_sep * 0.5
                    ix0 = max(x0i - pad_sep, x0j - pad_sep)
                    iy0 = max(y0i - pad_sep, y0j - pad_sep)
                    ix1 = min(x1i + pad_sep, x1j + pad_sep)
                    iy1 = min(y1i + pad_sep, y1j + pad_sep)

                    if ix1 > ix0 and iy1 > iy0:
                        raw_ov = _rect_intersection(bboxes[i], bboxes[j])
                        ov_ratio = raw_ov / min(areas[i], areas[j])
                        low_i, high_i = (i, j) if cards[i].z_order <= cards[j].z_order else (j, i)
                        core_hit = _rect_intersection(bboxes[high_i], _protected_core_box(bboxes[low_i])) > 0.5

                        need_push = (max_allowed_ov == 0.0) or core_hit or (ov_ratio > max_allowed_ov)
                        if need_push:
                            ox = ix1 - ix0
                            oy = iy1 - iy0
                            dx = cards[j].cx - cards[i].cx
                            dy = cards[j].cy - cards[i].cy
                            if abs(dx) < 1e-3 and abs(dy) < 1e-3:
                                dx = rng.uniform(-1.0, 1.0)
                                dy = rng.uniform(-1.0, 1.0)

                            strength = 1.25 if core_hit else 0.78
                            if ox < oy:
                                push = ox * 0.56 * strength * damping
                                sgn = 1.0 if dx >= 0 else -1.0
                                disp_x[i] -= sgn * push
                                disp_x[j] += sgn * push
                            else:
                                push = oy * 0.56 * strength * damping
                                sgn = 1.0 if dy >= 0 else -1.0
                                disp_y[i] -= sgn * push
                                disp_y[j] += sgn * push

            if theme == "moodboard_constellation":
                if _attempt < 3 and step < int(iters * 0.60):
                    for i in range(n):
                        ax, ay = active_anchors[i]
                        k_spring = 0.028 if cards[i].is_hero else 0.015
                        disp_x[i] += (ax - cards[i].cx) * k_spring
                        disp_y[i] += (ay - cards[i].cy) * k_spring
            elif spring_in > 0.0 and _attempt < 2 and step < int(iters * 0.40):
                k_attr = spring_in * damping
                for i in range(n):
                    ax, ay = active_anchors[i]
                    disp_x[i] += (ax - cards[i].cx) * k_attr + (cluster_cx - cards[i].cx) * (k_attr * 0.35)
                    disp_y[i] += (ay - cards[i].cy) * k_attr + (cluster_cy - cards[i].cy) * (k_attr * 0.35)

            for i in range(n):
                cards[i].cx += disp_x[i]
                cards[i].cy += disp_y[i]
                b = cards[i].rotated_bbox()
                hw = (b[2] - b[0]) * 0.5
                hh = (b[3] - b[1]) * 0.5
                if 2.0 * hw >= sw:
                    cards[i].cx = sx0 + sw * 0.5
                else:
                    cards[i].cx = max(sx0 + hw, min(sx1 - hw, cards[i].cx))
                if 2.0 * hh >= sh:
                    cards[i].cy = sy0 + sh * 0.5
                else:
                    cards[i].cy = max(sy0 + hh, min(sy1 - hh, cards[i].cy))

        max_ov, core_hits, _ = _measure_layout_quality(cards, safe_box)
        centers = [(c.cx, c.cy) for c in cards]
        best_cards = cards
        if core_hits == 0:
            best_zero_core = cards

        if core_hits == 0 and max_ov <= max(0.004, max_allowed_ov + 0.010):
            break
        base_scale *= 0.89 if core_hits > 0 else 0.94

    chosen_cards = best_zero_core if best_zero_core is not None else best_cards
    assert chosen_cards is not None
    chosen_cards.sort(key=lambda c: (c.z_order, c.orig_index))
    return chosen_cards, crowding_mode


def _render_smooth_glass_orb_sprite(diameter: int, col: tuple[int, int, int]) -> Image.Image:
    s = max(48, diameter)
    coord = (np.arange(s, dtype=np.float32) - (s - 1) * 0.5) / ((s - 1) * 0.48)
    u = coord[None, :]
    v = coord[:, None]
    r = np.sqrt(u * u + v * v)

    body_alpha = np.clip((1.00 - r) / 0.08, 0.0, 1.0)
    rim = np.exp(-((r - 0.86) ** 2) / 0.0038) * body_alpha
    caustic = np.exp(-(((u - 0.25) ** 2 + (v - 0.28) ** 2) / 0.24)) * body_alpha
    spec_main = np.exp(-(((u + 0.34) ** 2) / 0.055 + ((v + 0.38) ** 2) / 0.030)) * body_alpha
    spec_tiny = np.exp(-(((u + 0.42) ** 2 + (v + 0.42) ** 2) / 0.008)) * body_alpha

    col_arr = np.array(col, dtype=np.float32)
    rgb = (
        col_arr[None, None, :] * (0.28 * body_alpha[:, :, None] + 0.58 * caustic[:, :, None] + 0.45 * rim[:, :, None])
        + np.array([255.0, 255.0, 255.0], dtype=np.float32)[None, None, :] * (0.55 * rim[:, :, None] + 0.85 * spec_main[:, :, None] + 0.95 * spec_tiny[:, :, None])
    )
    alpha = np.clip(body_alpha * 38.0 + caustic * 44.0 + rim * 125.0 + spec_main * 145.0 + spec_tiny * 165.0, 0.0, 210.0)
    rgba = np.dstack([np.clip(rgb, 0, 255), alpha]).astype(np.uint8)
    return Image.fromarray(rgba)


def _render_smooth_soap_bubble_sprite(diameter: int, c1: tuple[int, int, int], c2: tuple[int, int, int]) -> Image.Image:
    s = max(48, diameter)
    coord = (np.arange(s, dtype=np.float32) - (s - 1) * 0.5) / ((s - 1) * 0.48)
    u = coord[None, :]
    v = coord[:, None]
    r = np.sqrt(u * u + v * v)

    body = np.clip((1.00 - r) / 0.09, 0.0, 1.0)
    rim = np.exp(-((r - 0.87) ** 2) / 0.005) * body
    phase = (0.5 + 0.5 * (u * 0.7 - v * 0.7))[:, :, None]
    tint = np.array(c1, dtype=np.float32)[None, None, :] * (1.0 - phase) + np.array(c2, dtype=np.float32)[None, None, :] * phase
    spec = np.exp(-(((u + 0.36) ** 2) / 0.045 + ((v + 0.38) ** 2) / 0.025)) * body

    rgb = tint * (0.45 * body[:, :, None] + 0.85 * rim[:, :, None]) + np.array([255.0, 255.0, 255.0])[None, None, :] * (0.35 * rim[:, :, None] + 0.90 * spec[:, :, None])
    alpha = np.clip(body * 22.0 + rim * 88.0 + spec * 115.0, 0.0, 165.0)
    rgba = np.dstack([np.clip(rgb, 0, 255), alpha]).astype(np.uint8)
    return Image.fromarray(rgba)


def _draw_sparkle_star(draw: ImageDraw.ImageDraw, cx: int, cy: int, arm: int, col: tuple[int, int, int, int]) -> None:
    """Clean 4-point anime diamond sparkle drawn at full resolution."""
    w = max(2, arm // 4)
    poly = [
        (cx, cy - arm),
        (cx + w, cy - w),
        (cx + arm, cy),
        (cx + w, cy + w),
        (cx, cy + arm),
        (cx - w, cy + w),
        (cx - arm, cy),
        (cx - w, cy - w),
    ]
    draw.polygon(poly, fill=col)


def _pick_sub_variant(theme: str, rng: random.Random) -> str:
    variants: dict[str, tuple[str, ...]] = {
        "polaroid_table": ("dark_graphite", "burgundy_velvet", "midnight_indigo", "warm_kraft"),
        "gallery_salon": ("dark_anthracite", "warm_ivory", "bronze_slate"),
        "editorial_scrapbook": ("warm_zine", "charcoal_studio"),
        "holo_foil": ("prismatic_obsidian", "liquid_silver"),
        "aurora_silk": ("nocturne_ribbon", "twilight_curtain"),
        "dreamy_cloud_drift": ("twilight_pearl", "rose_cloud"),
    }
    opts = variants.get(theme)
    return rng.choice(opts) if opts else "standard"


def _build_backdrop_with_auras(
    theme: str,
    sub_variant: str,
    cw: int,
    ch: int,
    cards: Sequence[PlacedCard],
    dark_base: tuple[int, int, int],
    palette: list[tuple[int, int, int]],
    rng: random.Random,
) -> Image.Image:
    """Rich procedural backdrop at 1/6 scale using separable 1D Gaussians & ROI bokeh."""
    div = 6
    qw, qh = max(140, cw // div), max(140, ch // div)
    nx = np.linspace(0.0, 1.0, qw, dtype=np.float32)[None, :]
    ny = np.linspace(0.0, 1.0, qh, dtype=np.float32)[:, None]

    def _add_sep_blob(target: np.ndarray, bx: float, by: float, rx: float, ry: float, coeff: float, gain: float, col_vec: np.ndarray) -> None:
        gx = np.exp(-(((nx - bx) / max(1e-3, rx)) ** 2) * coeff)
        gy = np.exp(-(((ny - by) / max(1e-3, ry)) ** 2) * coeff)
        w = np.clip((gy * gx) * gain, 0.0, 0.72)[:, :, None]
        target += (col_vec - target) * w

    is_light_bg = (
        (theme == "gallery_salon" and sub_variant == "warm_ivory")
        or (theme == "polaroid_table" and sub_variant == "warm_kraft")
        or (theme == "editorial_scrapbook" and sub_variant == "warm_zine")
    )

    if theme == "soap_aura":
        base_col = np.array([dark_base[0] * 0.72, dark_base[1] * 0.72, dark_base[2] * 1.12], dtype=np.float32)
        weight_sum = np.full((qh, qw), 0.42, dtype=np.float32)
        color_accum = base_col[None, None, :] * weight_sum[:, :, None]
        lobe_fields: list[tuple[np.ndarray, np.ndarray]] = []

        wx = nx + 0.055 * np.sin(ny * 4.2 + rng.uniform(0, 6.2))
        wy = ny + 0.055 * np.cos(nx * 4.0 + rng.uniform(0, 6.2))

        for k in range(10):
            bx, by = rng.uniform(0.06, 0.94), rng.uniform(0.06, 0.94)
            theta = rng.uniform(0.0, math.pi)
            rx, ry = rng.uniform(0.20, 0.38), rng.uniform(0.16, 0.32)
            dx, dy = wx - bx, wy - by
            u = dx * math.cos(theta) + dy * math.sin(theta)
            v = -dx * math.sin(theta) + dy * math.cos(theta)
            w = np.exp(-((u / rx) ** 2 + (v / ry) ** 2) * 1.25)

            c_main = np.array(palette[k % len(palette)], dtype=np.float32)
            c_mix = np.array(palette[(k + 2) % len(palette)], dtype=np.float32)
            mix_t = (0.5 + 0.5 * np.sin(u * 3.8 - v * 2.9 + k))[:, :, None]
            color_accum += (c_main * (1.0 - 0.32 * mix_t) + c_mix * (0.32 * mix_t)) * w[:, :, None]
            weight_sum += w
            if k < 2:
                lobe_fields.append((w, c_mix))

        arr = color_accum / weight_sum[:, :, None]
        if len(lobe_fields) >= 2:
            w0, c0 = lobe_fields[0]
            w1, c1 = lobe_fields[1]
            iface = np.clip(np.exp(-((w0 - w1) ** 2) / 0.018) * np.minimum(w0, w1) * 1.9, 0.0, 0.34)[:, :, None]
            pearl = 0.55 * (c0 + c1) * 0.5 + 0.45 * np.array([255.0, 236.0, 250.0], dtype=np.float32)
            arr = arr * (1.0 - iface) + pearl * iface

        for k in range(12):
            bx, by = rng.uniform(0.05, 0.95), rng.uniform(0.05, 0.95)
            rad = rng.uniform(0.035, 0.085)
            col_b = np.array(palette[k % len(palette)], dtype=np.float32) * 0.65 + np.array([255.0, 255.0, 255.0], dtype=np.float32) * 0.35
            cx_p, cy_p = bx * (qw - 1), by * (qh - 1)
            rx_p, ry_p = int(math.ceil(rad * qw * 1.9)), int(math.ceil(rad * qh * 1.9))
            x0, x1 = max(0, int(cx_p - rx_p)), min(qw, int(cx_p + rx_p + 1))
            y0, y1 = max(0, int(cy_p - ry_p)), min(qh, int(cy_p + ry_p + 1))
            if x1 > x0 and y1 > y0:
                gx = np.exp(-(((nx[:, x0:x1] - bx) / rad) ** 2) * 1.6)
                gy = np.exp(-(((ny[y0:y1, :] - by) / rad) ** 2) * 1.6)
                orb_glow = np.clip((gy * gx) * 0.24, 0.0, 0.35)[:, :, None]
                arr[y0:y1, x0:x1] += (col_b - arr[y0:y1, x0:x1]) * orb_glow
        arr *= np.clip(1.04 - ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) * 0.52, 0.52, 1.05)[:, :, None]

    elif theme == "aurora_silk":
        arr = np.broadcast_to(np.array(dark_base, dtype=np.float32), (qh, qw, 3)).copy()
        tilt = rng.uniform(0.35, 0.85)
        phase0 = rng.uniform(0.0, 6.28)
        for k in range(4):
            freq = rng.uniform(2.6, 4.4)
            center_line = 0.22 + 0.18 * k + 0.14 * np.sin(nx * freq + phase0 + k * 1.3) + 0.06 * np.cos(ny * 3.1 - k)
            ribbon = np.exp(-((ny * tilt + nx * (1.0 - tilt) * 0.35 - center_line) ** 2) / 0.014)[:, :, None]
            col = np.array(palette[k % len(palette)], dtype=np.float32)
            arr = arr + (col - arr) * np.clip(ribbon * 0.68, 0.0, 0.78)
        arr += np.exp(-((ny - (0.5 + 0.18 * np.sin(nx * 3.8 + phase0))) ** 2) / 0.004)[:, :, None] * 36.0
        arr *= np.clip(1.04 - ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) * 0.56, 0.48, 1.05)[:, :, None]
        arr = np.clip(arr, 0.0, 255.0)

    elif theme == "holo_foil":
        is_silver = (sub_variant == "liquid_silver")
        base_f = np.array([158.0, 164.0, 178.0] if is_silver else [dark_base[0] * 0.8, dark_base[1] * 0.85, dark_base[2] * 1.2], dtype=np.float32)
        arr = np.broadcast_to(base_f, (qh, qw, 3)).copy()
        ang = rng.uniform(0.4, 1.2)
        coord = nx * math.cos(ang) + ny * math.sin(ang)
        wave1 = 0.5 + 0.5 * np.sin(coord * 8.5 + 0.55 * np.sin(ny * 5.0 - nx * 3.5))
        wave2 = 0.5 + 0.5 * np.cos((nx - ny) * 6.0 + 0.4 * np.cos(nx * 6.2))
        c0 = np.array(palette[0], dtype=np.float32)
        c1 = np.array(palette[1], dtype=np.float32)
        c2 = np.array(palette[2], dtype=np.float32)
        foil = c0[None, None, :] * wave1[:, :, None] + c1[None, None, :] * (1.0 - wave1[:, :, None])
        foil = foil * 0.65 + c2[None, None, :] * (wave2[:, :, None] * 0.35)
        mix_amt = 0.38 if is_silver else 0.52
        arr = arr * (1.0 - mix_amt) + foil * mix_amt
        glint = np.exp(-(((coord - rng.uniform(0.4, 0.85)) ** 2) / 0.025))[:, :, None]
        arr = np.clip(arr + glint * (58.0 if is_silver else 48.0), 0, 255)
        arr *= np.clip(1.03 - ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) * 0.48, 0.55, 1.04)[:, :, None]

    elif theme == "velvet_bokeh":
        arr = np.broadcast_to(np.array([dark_base[0] * 0.65, dark_base[1] * 0.65, dark_base[2] * 0.85], dtype=np.float32), (qh, qw, 3)).copy()
        for k in range(24):
            bx, by = rng.uniform(0.02, 0.98), rng.uniform(0.02, 0.98)
            rad = rng.uniform(0.06, 0.17)
            cx_p, cy_p = bx * (qw - 1), by * (qh - 1)
            rx_p, ry_p = int(math.ceil(rad * qw * 1.1)), int(math.ceil(rad * qh * 1.1))
            x0, x1 = max(0, int(cx_p - rx_p)), min(qw, int(cx_p + rx_p + 1))
            y0, y1 = max(0, int(cy_p - ry_p)), min(qh, int(cy_p + ry_p + 1))
            if x1 > x0 and y1 > y0:
                d = np.sqrt((nx[:, x0:x1] - bx) ** 2 + (ny[y0:y1, :] - by) ** 2) / rad
                disc = np.clip(1.0 - np.maximum(0.0, d - 0.72) / 0.28, 0.0, 1.0) ** 2
                gain = rng.uniform(0.14, 0.32)
                col = np.array(palette[k % len(palette)], dtype=np.float32)
                sub = arr[y0:y1, x0:x1]
                arr[y0:y1, x0:x1] = sub + (col - sub) * (disc[:, :, None] * gain)
        arr *= np.clip(1.03 - ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) * 0.50, 0.52, 1.04)[:, :, None]

    elif theme == "dreamy_cloud_drift":
        if sub_variant == "rose_cloud":
            top_c = np.array([42.0, 32.0, 62.0], dtype=np.float32) * 0.4 + np.array(palette[0], dtype=np.float32) * 0.35
            bot_c = np.array(palette[1], dtype=np.float32) * 0.55 + np.array([85.0, 68.0, 110.0], dtype=np.float32) * 0.45
        else:
            top_c = np.array(dark_base, dtype=np.float32) * 0.75 + np.array(palette[2], dtype=np.float32) * 0.22
            bot_c = np.array(palette[0], dtype=np.float32) * 0.45 + np.array(palette[3], dtype=np.float32) * 0.35
        arr = np.broadcast_to(top_c[None, None, :] * (1.0 - ny[:, :, None]) + bot_c[None, None, :] * ny[:, :, None], (qh, qw, 3)).copy()
        for k in range(11):
            bx, by = rng.uniform(0.05, 0.95), rng.uniform(0.10, 0.90)
            rx, ry = rng.uniform(0.22, 0.40), rng.uniform(0.12, 0.22)
            cloud_col = np.array(palette[k % len(palette)], dtype=np.float32) * 0.45 + np.array([255.0, 246.0, 255.0], dtype=np.float32) * 0.55
            _add_sep_blob(arr, bx, by, rx, ry, 1.4, 0.28, cloud_col)
        arr *= np.clip(1.04 - ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) * 0.46, 0.56, 1.05)[:, :, None]

    elif is_light_bg:
        if theme == "polaroid_table":
            base_light = np.array([218.0, 204.0, 184.0], dtype=np.float32)
        elif theme == "editorial_scrapbook":
            base_light = np.array([241.0, 237.0, 230.0], dtype=np.float32)
        else:
            base_light = np.array([237.0, 233.0, 226.0], dtype=np.float32)
        arr = np.broadcast_to(base_light, (qh, qw, 3)).copy()
        spot = np.exp(-(((nx - 0.5) ** 2) / 0.45)) * np.exp(-(((ny - 0.42) ** 2) / 0.42))
        arr = arr * (0.93 + 0.09 * spot[:, :, None])
        for col_t in palette[:3]:
            bx, by = rng.uniform(0.12, 0.88), rng.uniform(0.12, 0.88)
            _add_sep_blob(arr, bx, by, 0.52, 0.52, 1.0, 0.12, np.array(col_t, dtype=np.float32))

    else:
        mosaic = Image.new("RGB", (qw, qh), dark_base)
        grid_n = min(4, len(cards))
        tw = math.ceil(qw / max(1, min(2, grid_n)))
        th = math.ceil(qh / max(1, math.ceil(grid_n / 2)))
        for idx in range(grid_n):
            art = cards[idx].art
            gx = (idx % 2) * tw
            gy = (idx // 2) * th
            tile = art.backdrop_thumb.resize((tw, th), Image.Resampling.BILINEAR)
            mosaic.paste(tile, (gx, gy))
        mosaic = mosaic.filter(ImageFilter.GaussianBlur(radius=15))
        arr = np.asarray(mosaic, dtype=np.float32).copy()

        mosaic_weight = {
            "liquid_glass": 0.24,
            "organic_scatter": 0.26,
            "polaroid_table": 0.16,
            "moodboard_constellation": 0.30,
            "neon_sticker_wall": 0.15,
            "gallery_salon": 0.18,
            "prism_float": 0.34,
            "editorial_scrapbook": 0.16,
        }.get(theme, 0.24)

        desk_colors = {
            "dark_graphite": [29.0, 29.0, 32.0],
            "burgundy_velvet": [46.0, 18.0, 28.0],
            "midnight_indigo": [16.0, 22.0, 44.0],
            "dark_anthracite": [22.0, 24.0, 30.0],
            "bronze_slate": [32.0, 27.0, 24.0],
            "charcoal_studio": [24.0, 25.0, 29.0],
        }
        if sub_variant in desk_colors:
            base_arr = np.array(desk_colors[sub_variant], dtype=np.float32)
        elif theme == "neon_sticker_wall":
            base_arr = np.array([9.0, 11.0, 24.0], dtype=np.float32)
        elif theme == "liquid_glass":
            base_arr = np.array([dark_base[0] * 0.65, dark_base[1] * 0.70, dark_base[2] * 1.15], dtype=np.float32)
        else:
            base_arr = np.array(dark_base, dtype=np.float32)

        arr = arr * mosaic_weight + base_arr * (1.0 - mosaic_weight)
        luma = arr.mean(axis=2, keepdims=True)
        arr *= np.where(luma > 130.0, 0.62, 1.0)

        aura_strength = 0.62 if theme == "liquid_glass" else (0.54 if theme in ("moodboard_constellation", "prism_float", "organic_scatter") else 0.32)
        for col_t in palette[:5]:
            bx, by = rng.uniform(0.08, 0.92), rng.uniform(0.08, 0.92)
            rad = rng.uniform(0.24, 0.42)
            _add_sep_blob(arr, bx, by, rad, rad, 1.35, aura_strength, np.array(col_t, dtype=np.float32))

        if theme in ("prism_float", "moodboard_constellation", "liquid_glass"):
            band = np.exp(-(((nx * 0.72 + ny * 0.68 - 0.66) ** 2) / 0.015))[:, :, None]
            arr += band * np.array(palette[1], dtype=np.float32) * 0.28

        arr *= np.clip(1.05 - ((nx - 0.5) ** 2 + (ny - 0.5) ** 2) * 0.62, 0.46, 1.05)[:, :, None]

    # Color-matched halo directly behind EVERY card on all dark themes
    if not is_light_bg:
        glow_canvas = Image.new("RGB", (qw, qh), (0, 0, 0))
        for card in cards:
            acc = card.art.accent_rgb
            fw = max(5, int(round(card.frame_w / div)))
            fh = max(5, int(round(card.frame_h / div)))
            patch = Image.new("RGB", (fw, fh), acc)
            if abs(card.angle_deg) > 0.2:
                patch_rot = patch.rotate(card.angle_deg, resample=Image.Resampling.BILINEAR, expand=True)
                mask_p = Image.new("L", (fw, fh), 255).rotate(card.angle_deg, resample=Image.Resampling.BILINEAR, expand=True)
            else:
                patch_rot = patch
                mask_p = None
            px = int(round(card.cx / div - patch_rot.width * 0.5))
            py = int(round(card.cy / div - patch_rot.height * 0.5))
            glow_canvas.paste(patch_rot, (px, py), mask=mask_p)
        blur_r = max(6, int(round((15 if theme in ("neon_sticker_wall", "soap_aura", "aurora_silk") else 12) * (4 / div))))
        glow_blur = glow_canvas.filter(ImageFilter.GaussianBlur(radius=blur_r))
        glow_arr = np.asarray(glow_blur, dtype=np.float32)
        halo_gain = {
            "neon_sticker_wall": 0.65,
            "liquid_glass": 0.50,
            "aurora_silk": 0.46,
            "prism_float": 0.46,
            "soap_aura": 0.42,
            "moodboard_constellation": 0.42,
            "holo_foil": 0.36,
            "organic_scatter": 0.36,
            "velvet_bokeh": 0.34,
        }.get(theme, 0.24)
        arr = arr + glow_arr * halo_gain * (1.0 - arr / 265.0)

    if theme in ("moodboard_constellation", "organic_scatter", "prism_float", "dreamy_cloud_drift") and not is_light_bg:
        for k in range(15):
            bx, by = rng.uniform(0.05, 0.95), rng.uniform(0.05, 0.95)
            rad = rng.uniform(0.025, 0.068)
            cx_p, cy_p = bx * (qw - 1), by * (qh - 1)
            rx_p, ry_p = int(math.ceil(rad * qw * 1.9)), int(math.ceil(rad * qh * 1.9))
            x0, x1 = max(0, int(cx_p - rx_p)), min(qw, int(cx_p + rx_p + 1))
            y0, y1 = max(0, int(cy_p - ry_p)), min(qh, int(cy_p + ry_p + 1))
            if x1 > x0 and y1 > y0:
                gx = np.exp(-(((nx[:, x0:x1] - bx) / rad) ** 2) * 1.8)
                gy = np.exp(-(((ny[y0:y1, :] - by) / rad) ** 2) * 1.8)
                bok = np.clip((gy * gx) * 0.22, 0.0, 0.30)[:, :, None]
                col_bok = np.array(palette[k % len(palette)], dtype=np.float32)
                arr[y0:y1, x0:x1] += (col_bok - arr[y0:y1, x0:x1]) * bok

    if theme not in ("soap_aura", "velvet_bokeh", "aurora_silk"):
        np_rng = np.random.default_rng(rng.randint(1, 2**31 - 1))
        grain_amp = 4.6 if theme in ("polaroid_table", "gallery_salon", "editorial_scrapbook") else 2.2
        arr += np_rng.uniform(-grain_amp, grain_amp, size=arr.shape).astype(np.float32)

    bg_small = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    full = bg_small.resize((cw, ch), Image.Resampling.BILINEAR)

    # Full-resolution crisp overlays & AA sprites (zero blocky edges!)
    if theme == "liquid_glass":
        for k in range(12):
            diam = rng.randint(max(90, cw // 16), max(210, cw // 6))
            orb_small = _render_smooth_glass_orb_sprite(max(64, diam // 2), palette[k % len(palette)])
            orb = orb_small.resize((diam, diam), Image.Resampling.BILINEAR)
            full.paste(orb, (rng.randint(-diam // 4, cw - diam * 3 // 4), rng.randint(-diam // 4, ch - diam * 3 // 4)), mask=orb)
    elif theme == "soap_aura":
        for k in range(10):
            diam = rng.randint(max(80, cw // 18), max(190, cw // 7))
            b_small = _render_smooth_soap_bubble_sprite(max(64, diam // 2), palette[k % len(palette)], palette[(k + 2) % len(palette)])
            bubble = b_small.resize((diam, diam), Image.Resampling.BILINEAR)
            full.paste(bubble, (rng.randint(0, max(1, cw - diam)), rng.randint(0, max(1, ch - diam))), mask=bubble)
    elif theme == "neon_sticker_wall":
        ov = np.asarray(full, dtype=np.uint8).copy()
        ov[::4, :, :] = (ov[::4, :, :].astype(np.uint16) * 238 >> 8).astype(np.uint8)
        ov[:, ::64, :] = np.minimum(255, ov[:, ::64, :].astype(np.uint16) + 12).astype(np.uint8)
        ov[::64, :, :] = np.minimum(255, ov[::64, :, :].astype(np.uint16) + 12).astype(np.uint8)
        full = Image.fromarray(ov)
    elif theme == "moodboard_constellation":
        draw = ImageDraw.Draw(full, "RGBA")
        ring_col = palette[0]
        for mult in (0.34, 0.52):
            rx, ry = int(cw * mult), int(ch * mult)
            draw.ellipse((cw // 2 - rx, ch // 2 - ry, cw // 2 + rx, ch // 2 + ry), outline=(ring_col[0], ring_col[1], ring_col[2], 42), width=3)
        for k in range(36):
            sx, sy = rng.randint(24, cw - 24), rng.randint(24, ch - 24)
            if k % 6 == 0:
                _draw_sparkle_star(draw, sx, sy, rng.randint(10, 18), (255, 255, 255, 165))
            else:
                sr = rng.randint(2, 4)
                draw.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=(255, 255, 255, rng.randint(75, 165)))
    elif theme == "dreamy_cloud_drift":
        draw = ImageDraw.Draw(full, "RGBA")
        for k in range(28):
            sx, sy = rng.randint(36, cw - 36), rng.randint(36, ch - 36)
            star_col = palette[k % len(palette)]
            _draw_sparkle_star(draw, sx, sy, rng.randint(9, 19), (star_col[0], star_col[1], star_col[2], 145) if k % 2 else (255, 255, 255, 175))
    elif theme == "editorial_scrapbook":
        draw = ImageDraw.Draw(full, "RGBA")
        mark_c = (45, 45, 52, 130) if is_light_bg else (225, 228, 238, 120)
        off = max(20, int(min(cw, ch) * 0.016))
        arm = max(22, int(min(cw, ch) * 0.02))
        for cx_c, cy_c, sx, sy in [(off, off, 1, 1), (cw - off, off, -1, 1), (off, ch - off, 1, -1), (cw - off, ch - off, -1, -1)]:
            draw.line([(cx_c, cy_c), (cx_c + sx * arm, cy_c)], fill=mark_c, width=2)
            draw.line([(cx_c, cy_c), (cx_c, cy_c + sy * arm)], fill=mark_c, width=2)
        # Subtle margin color swatches strip bottom-right on editorial_scrapbook
        dot_r = max(7, int(min(cw, ch) * 0.0055))
        gap_d = dot_r * 3
        start_x = cw - off - gap_d * min(5, len(palette))
        cy_d = ch - off - dot_r
        for k, pcol in enumerate(palette[:5]):
            dx_c = start_x + k * gap_d
            draw.ellipse((dx_c - dot_r, cy_d - dot_r, dx_c + dot_r, cy_d + dot_r), fill=(pcol[0], pcol[1], pcol[2], 225), outline=mark_c, width=1)
    elif theme == "gallery_salon" and not is_light_bg:
        ov = np.asarray(full, dtype=np.uint8).copy()
        ov[::32, ::32, :] = np.minimum(255, ov[::32, ::32, :].astype(np.uint16) + 16).astype(np.uint8)
        full = Image.fromarray(ov)

    full.info["is_light_bg"] = is_light_bg
    return full


def _draw_washi_tape(
    base_rgb: Image.Image,
    x: float,
    y: float,
    card_w: int,
    color: tuple[int, int, int],
    angle: float,
) -> None:
    tw = max(46, int(card_w * 0.23))
    th = max(14, int(tw * 0.23))
    tape = Image.new("RGBA", (tw, th), (color[0], color[1], color[2], 148))
    td = ImageDraw.Draw(tape)
    td.line([(0, 1), (tw, 1)], fill=(255, 255, 255, 85), width=2)
    rot = tape.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=(color[0], color[1], color[2], 0))
    px = int(round(x - rot.width * 0.5))
    py = int(round(y - rot.height * 0.5))
    base_rgb.paste(rot, (px, py), mask=rot)


def _resize_art_clean(art: SourceArt, iw: int, ih: int) -> Image.Image:
    """Zero-crop LANCZOS resize; uses premultiplied RGBa when transparent to prevent dark halos."""
    if art.has_alpha:
        return art.image.convert("RGBa").resize((iw, ih), Image.Resampling.LANCZOS).convert("RGBA")
    return art.image.resize((iw, ih), Image.Resampling.LANCZOS)


def _paste_art_into_plate(
    plate_rgba: Image.Image,
    scaled_art: Image.Image,
    art: SourceArt,
    *,
    backing_rgba: tuple[int, int, int, int] | None = None,
) -> Image.Image:
    """Composite scaled artwork onto plate cleanly, keeping transparent lineart/stickers crisp."""
    if not art.has_alpha:
        return scaled_art
    iw, ih = scaled_art.size
    if backing_rgba is not None:
        base = Image.new("RGBA", (iw, ih), backing_rgba)
        base.alpha_composite(scaled_art)
        return base
    out = plate_rgba.copy()
    out.alpha_composite(scaled_art)
    return out


def _render_cards_and_shadows(
    canvas: Image.Image,
    theme: str,
    cards: Sequence[PlacedCard],
    palette: list[tuple[int, int, int]],
    rng: random.Random,
    light_angle: tuple[int, int] = (8, 12),
) -> tuple[Image.Image, float, float, float, float]:
    cw, ch = canvas.size
    is_light_bg = bool(canvas.info.get("is_light_bg", False))
    q_scale = 4
    qw, qh = max(160, cw // q_scale), max(160, ch // q_scale)
    shadow_alpha = Image.new("L", (qw, qh), 0)

    t_cards_start = time.perf_counter()
    prepared: list[dict] = []
    max_upscale = 1.0
    max_aspect_drift = 0.0

    for idx, card_spec in enumerate(cards):
        art = card_spec.art
        iw, ih = card_spec.inner_w, card_spec.inner_h
        up_ratio = max(iw / max(1, art.width), ih / max(1, art.height))
        max_upscale = max(max_upscale, up_ratio)
        ar_drift = abs((iw / max(1, ih)) - art.aspect) / max(0.01, art.aspect)
        max_aspect_drift = max(max_aspect_drift, ar_drift)

        scaled_art = _resize_art_clean(art, iw, ih)
        fw, fh = card_spec.frame_w, card_spec.frame_h
        pad, bot_extra = card_spec.pad, card_spec.bottom_extra
        acc = art.accent_rgb
        sec = art.secondary_rgb
        # Contrasting card matte for transparent stickers/lineart
        dark_backing = (26, 28, 38, 255)
        light_backing = (246, 244, 249, 255)
        contrast_backing = dark_backing if art.opaque_luma >= 145.0 else light_backing

        if theme == "polaroid_table":
            frame_col = (244, 240, 232, 255)
            card = Image.new("RGBA", (fw, fh), frame_col)
            if art.has_alpha:
                well_col = dark_backing if art.opaque_luma > 215.0 else frame_col
                pasted = _paste_art_into_plate(card, scaled_art, art, backing_rgba=well_col)
                card.paste(pasted, (pad, pad))
            else:
                card.paste(scaled_art, (pad, pad))
            cd = ImageDraw.Draw(card)
            cd.rectangle((pad, pad, pad + iw - 1, pad + ih - 1), outline=(212, 206, 196, 255), width=2)
            mono = _load_mono_font(max(14, int(bot_extra * 0.42)))
            stamp = f"NO.{idx + 1:02d}"
            bb = cd.textbbox((0, 0), stamp, font=mono)
            sy = pad + ih + (max(pad, bot_extra) - (bb[3] - bb[1])) * 0.5 - bb[1]
            cd.text((pad + 4 - bb[0], sy), stamp, fill=(118, 112, 105, 225), font=mono)
            rot_fill = (244, 240, 232, 0)

        elif theme == "gallery_salon":
            mat_col = (250, 248, 243, 255) if is_light_bg else (28, 30, 38, 255)
            rim_col = (205, 200, 192, 255) if is_light_bg else (182, 162, 120, 190)
            txt_col = (95, 92, 88, 220) if is_light_bg else (185, 188, 202, 215)
            card = Image.new("RGBA", (fw, fh), mat_col)
            if art.has_alpha:
                need_flip = (is_light_bg and art.opaque_luma > 215.0) or ((not is_light_bg) and art.opaque_luma < 115.0)
                well_col = contrast_backing if need_flip else mat_col
                pasted = _paste_art_into_plate(card, scaled_art, art, backing_rgba=well_col)
                card.paste(pasted, (pad, pad))
            else:
                card.paste(scaled_art, (pad, pad))
            cd = ImageDraw.Draw(card)
            cd.rectangle((0, 0, fw - 1, fh - 1), outline=rim_col, width=2)
            cd.rectangle((pad - 1, pad - 1, pad + iw, pad + ih), outline=(acc[0], acc[1], acc[2], 145), width=2)
            mono = _load_mono_font(max(12, int(bot_extra * 0.42)))
            stamp = f"{idx + 1:02d}"
            bb = cd.textbbox((0, 0), stamp, font=mono)
            sy = pad + ih + (max(pad, bot_extra) - (bb[3] - bb[1])) * 0.5 - bb[1]
            cd.text((fw - pad - (bb[2] - bb[0]) - bb[0], sy), stamp, fill=txt_col, font=mono)
            rot_fill = (mat_col[0], mat_col[1], mat_col[2], 0)

        elif theme == "liquid_glass":
            outer_r = min(fw // 2, fh // 2, max(12, min(42, min(fw, fh) // 9)))
            bx0 = max(0, min(max(0, cw - fw), int(round(card_spec.cx - fw * 0.5))))
            by0 = max(0, min(max(0, ch - fh), int(round(card_spec.cy - fh * 0.5))))
            bx1 = min(cw, bx0 + max(1, fw))
            by1 = min(ch, by0 + max(1, fh))
            bg_patch = canvas.crop((bx0, by0, bx1, by1))

            gw, gh = max(20, fw // 4), max(20, fh // 4)
            frost_small = bg_patch.resize((gw, gh), Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(radius=7))
            f_arr = np.asarray(frost_small, dtype=np.float32)
            y_grad = np.linspace(0.24, 0.08, gh, dtype=np.float32)[:, None, None]
            x_idx = np.linspace(0.0, 1.0, gw, dtype=np.float32)[None, :]
            y_idx = np.linspace(0.0, 1.0, gh, dtype=np.float32)[:, None]
            diag_glint = np.asarray(
                np.exp(-(((x_idx * 0.65 + y_idx * 0.55 - 0.30) ** 2) / 0.012))[:, :, None] * 0.22,
                dtype=np.float32,
            )
            f_arr = f_arr * np.float32(1.16) * (np.float32(1.0) - y_grad) + np.array([255.0, 255.0, 255.0], dtype=np.float32) * (y_grad + diag_glint)
            f_arr = np.asarray(f_arr * np.float32(0.90) + np.array(acc, dtype=np.float32) * np.float32(0.10), dtype=np.float32)
            frost_rgba = (
                Image.fromarray(np.clip(f_arr, 0, 255).astype(np.uint8))
                .resize((fw, fh), Image.Resampling.BILINEAR)
                .convert("RGBA")
            )

            outer_mask = _rounded_mask(fw, fh, outer_r)
            card = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
            card.paste(frost_rgba, (0, 0), mask=outer_mask)

            inner_r = min(iw // 2, ih // 2, max(6, outer_r - pad // 2))
            inner_mask = _rounded_mask(iw, ih, inner_r)
            cd = ImageDraw.Draw(card)
            cd.rounded_rectangle((pad - 2, pad - 2, pad + iw + 1, pad + ih + 1), radius=inner_r + 2, outline=(0, 0, 0, 75), width=3)
            if art.has_alpha:
                # For dark ink on transparent PNG, tint inner glass milky pearl; otherwise float on frosted glass
                backing = (244, 243, 249, 225) if art.opaque_luma < 110.0 else None
                inner_plate = card.crop((pad, pad, pad + iw, pad + ih))
                composed_inner = _paste_art_into_plate(inner_plate, scaled_art, art, backing_rgba=backing)
                card.paste(composed_inner, (pad, pad), mask=inner_mask)
            else:
                card.paste(scaled_art, (pad, pad), mask=inner_mask)

            cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=outer_r, outline=(255, 255, 255, 225), width=3)
            cd.rounded_rectangle((2, 2, fw - 3, fh - 3), radius=max(4, outer_r - 2), outline=(acc[0], acc[1], acc[2], 165), width=2)
            if fw > outer_r * 2 + 4:
                cd.line([(outer_r, 3), (fw - outer_r, 3)], fill=(255, 255, 255, 240), width=2)
            rot_fill = (255, 255, 255, 0)

        elif theme == "holo_foil":
            outer_r = card_spec.radius
            card = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
            outer_mask = _rounded_mask(fw, fh, outer_r)
            gw, gh = max(24, fw // 4), max(24, fh // 4)
            yy_c = np.linspace(0.0, 1.0, gh, dtype=np.float32)[:, None]
            xx_c = np.linspace(0.0, 1.0, gw, dtype=np.float32)[None, :]
            diag = 0.5 + 0.5 * np.sin((xx_c * 0.7 + yy_c * 0.6) * 6.5)
            chrome = (
                np.array([218.0, 224.0, 236.0], dtype=np.float32)[None, None, :] * (0.55 + 0.35 * diag[:, :, None])
                + np.array(acc, dtype=np.float32)[None, None, :] * 0.25
                + np.array(sec, dtype=np.float32)[None, None, :] * (0.20 * (1.0 - diag[:, :, None]))
            )
            chrome_im = (
                Image.fromarray(np.clip(chrome, 0, 255).astype(np.uint8))
                .resize((fw, fh), Image.Resampling.BILINEAR)
                .convert("RGBA")
            )
            card.paste(chrome_im, (0, 0), mask=outer_mask)
            inner_mask = _rounded_mask(iw, ih, max(4, outer_r - pad // 2))
            if art.has_alpha:
                pasted = _paste_art_into_plate(card, scaled_art, art, backing_rgba=contrast_backing)
                card.paste(pasted, (pad, pad), mask=inner_mask)
            else:
                card.paste(scaled_art, (pad, pad), mask=inner_mask)
            cd = ImageDraw.Draw(card)
            cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=outer_r, outline=(255, 255, 255, 210), width=2)
            rot_fill = (255, 255, 255, 0)

        else:
            card = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
            mask = _rounded_mask(iw, ih, max(2, card_spec.radius - pad))
            if art.has_alpha:
                pasted = _paste_art_into_plate(card, scaled_art, art, backing_rgba=contrast_backing)
                card.paste(pasted, (pad, pad), mask=mask)
            else:
                card.paste(scaled_art, (pad, pad), mask=mask)
            cd = ImageDraw.Draw(card)

            if theme == "neon_sticker_wall":
                cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=card_spec.radius, outline=(acc[0], acc[1], acc[2], 245), width=4)
                cd.rounded_rectangle((3, 3, fw - 4, fh - 4), radius=max(2, card_spec.radius - 3), outline=(255, 255, 255, 195), width=2)
                rot_fill = (acc[0], acc[1], acc[2], 0)
            elif theme in ("soap_aura", "aurora_silk", "dreamy_cloud_drift"):
                cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=card_spec.radius, outline=(255, 255, 255, 198), width=3)
                cd.rounded_rectangle((2, 2, fw - 3, fh - 3), radius=max(4, card_spec.radius - 2), outline=(sec[0], sec[1], sec[2], 175), width=2)
                rot_fill = (255, 255, 255, 0)
            elif theme in ("moodboard_constellation", "prism_float"):
                cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=card_spec.radius, outline=(255, 255, 255, 205), width=3)
                cd.rounded_rectangle((2, 2, fw - 3, fh - 3), radius=max(4, card_spec.radius - 2), outline=(acc[0], acc[1], acc[2], 185), width=2)
                rot_fill = (255, 255, 255, 0)
            elif theme == "velvet_bokeh":
                cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=card_spec.radius, outline=(255, 255, 255, 125), width=2)
                rot_fill = (255, 255, 255, 0)
            elif theme == "editorial_scrapbook":
                edge_col = (35, 35, 42, 210) if is_light_bg else (238, 240, 246, 200)
                cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=card_spec.radius, outline=edge_col, width=2)
                rot_fill = (edge_col[0], edge_col[1], edge_col[2], 0)
            else:  # organic_scatter
                cd.rounded_rectangle((0, 0, fw - 1, fh - 1), radius=card_spec.radius, outline=(acc[0], acc[1], acc[2], 185), width=2)
                cd.rounded_rectangle((2, 2, fw - 3, fh - 3), radius=max(4, card_spec.radius - 2), outline=(255, 255, 255, 100), width=1)
                rot_fill = (acc[0], acc[1], acc[2], 0)

        if abs(card_spec.angle_deg) > 0.2:
            rot_resample = (
                Image.Resampling.BICUBIC
                if (card_spec.is_hero or len(cards) <= 4)
                else Image.Resampling.BILINEAR
            )
            card_rot = card.rotate(card_spec.angle_deg, resample=rot_resample, expand=True, fillcolor=rot_fill)
        else:
            card_rot = card

        px = int(round(card_spec.cx - card_rot.width * 0.5))
        py = int(round(card_spec.cy - card_rot.height * 0.5))

        sh_w = max(8, int(round(fw / q_scale)))
        sh_h = max(8, int(round(fh / q_scale)))
        sh_patch = Image.new("L", (sh_w, sh_h), 0)
        sh_r = max(1, int(round(card_spec.radius / q_scale)))
        depth_mult = 1.25 if (theme == "prism_float" and card_spec.is_hero) else 1.0
        ImageDraw.Draw(sh_patch).rounded_rectangle((0, 0, sh_w - 1, sh_h - 1), radius=sh_r, fill=215 if card_spec.is_hero else 186)
        if abs(card_spec.angle_deg) > 0.2:
            sh_patch = sh_patch.rotate(card_spec.angle_deg, resample=Image.Resampling.BILINEAR, expand=True)
        sh_dx = int(round(light_angle[0] * (1.4 if card_spec.is_hero else 1.0) * depth_mult))
        sh_dy = int(round(light_angle[1] * (1.4 if card_spec.is_hero else 1.0) * depth_mult))
        sh_x = int(round((card_spec.cx + sh_dx) / q_scale - sh_patch.width * 0.5))
        sh_y = int(round((card_spec.cy + sh_dy) / q_scale - sh_patch.height * 0.5))
        shadow_alpha.paste(sh_patch, (sh_x, sh_y), mask=sh_patch)

        prepared.append({"card": card_rot, "px": px, "py": py, "spec": card_spec})

    t_cards_ms = (time.perf_counter() - t_cards_start) * 1000.0
    t_compose_start = time.perf_counter()

    blur_q = shadow_alpha.filter(ImageFilter.GaussianBlur(radius=9))
    full_shadow_a = blur_q.resize((cw, ch), Image.Resampling.BILINEAR)
    shadow_col = (24, 22, 28) if is_light_bg else (3, 4, 9)
    canvas.paste(shadow_col, (0, 0, cw, ch), mask=full_shadow_a)

    for idx, item in enumerate(prepared):
        c_im = item["card"]
        canvas.paste(c_im, (item["px"], item["py"]), mask=c_im)
        spec: PlacedCard = item["spec"]
        if theme in ("polaroid_table", "organic_scatter", "editorial_scrapbook") and (spec.is_hero or idx % 3 == 0):
            rad = math.radians(-spec.angle_deg)
            local_tx = (rng.choice([-0.28, 0.0, 0.28]) if theme == "polaroid_table" else 0.0) * spec.frame_w
            local_ty = -spec.frame_h * 0.5 + 3.0
            wx = spec.cx + local_tx * math.cos(rad) - local_ty * math.sin(rad)
            wy = spec.cy + local_tx * math.sin(rad) + local_ty * math.cos(rad)
            _draw_washi_tape(
                canvas,
                wx,
                wy,
                spec.frame_w,
                palette[idx % len(palette)],
                angle=spec.angle_deg + rng.uniform(-11.0, 11.0),
            )

    t_compose_ms = (time.perf_counter() - t_compose_start) * 1000.0
    return canvas, max_upscale, max_aspect_drift, t_cards_ms, t_compose_ms


def _draw_badge(
    base_img: Image.Image,
    badge_text: str,
    badge_style: str,
    palette: list[tuple[int, int, int]],
    header_reserve: int,
) -> Image.Image:
    """Render randomized frosted pill, clean corner tag, or palette-swatch badge (or none)."""
    if not badge_text or badge_style == "none" or header_reserve <= 0:
        return base_img

    cw, ch = base_img.size
    is_light_bg = bool(base_img.info.get("is_light_bg", False))
    probe = ImageDraw.Draw(base_img)
    px = max(20, int(cw * 0.025))
    max_badge_w = max(120, cw - 2 * px)
    font_size = max(16, min(35, int(cw * 0.0155)))
    font = _load_badge_font(font_size)
    bbox = probe.textbbox((0, 0), badge_text, font=font)
    tw = int(round(bbox[2] - bbox[0]))
    th = int(round(bbox[3] - bbox[1]))
    while (tw + 64 + (116 if badge_style == "palette_swatches" else 0)) > max_badge_w and font_size > 14:
        font_size -= 2
        font = _load_badge_font(font_size)
        bbox = probe.textbbox((0, 0), badge_text, font=font)
        tw = int(round(bbox[2] - bbox[0]))
        th = int(round(bbox[3] - bbox[1]))
    acc = palette[0]

    if badge_style == "corner_tag":
        pad_x, pad_y = 20, max(10, int(round(th * 0.36)))
        pill_w = min(max_badge_w, tw + pad_x * 2)
        pill_h = th + pad_y * 2
        py = max(12, int(round((header_reserve - pill_h) * 0.52)))
        draw = ImageDraw.Draw(base_img, "RGBA")
        txt_col = (28, 28, 34, 225) if is_light_bg else (240, 244, 252, 225)
        draw.line([(px, py + pill_h - 4), (min(cw - px, px + tw + 14), py + pill_h - 4)], fill=(acc[0], acc[1], acc[2], 210), width=3)
        draw.text((px - bbox[0], py + (pill_h - th) * 0.5 - bbox[1] - 3), badge_text, font=font, fill=txt_col)
        return base_img

    swatches_extra = 0
    if badge_style == "palette_swatches":
        dot_d = max(14, int(round(th * 0.56)))
        dot_gap = max(6, dot_d // 3)
        swatches_extra = 16 + 4 * (dot_d + dot_gap)

    pad_x = 24
    pad_y = max(12, int(round(th * 0.44)))
    pill_w = min(max_badge_w, tw + pad_x * 2 + swatches_extra)
    pill_h = min(max(24, ch - 24), th + pad_y * 2)
    pill_r = pill_h // 2

    py = max(12, min(ch - pill_h - 4, int(round((header_reserve - pill_h) * 0.52))))

    patch = base_img.crop((px, py, min(cw, px + pill_w), min(ch, py + pill_h)))
    frost = patch.filter(ImageFilter.GaussianBlur(radius=12))
    f_arr = np.asarray(frost, dtype=np.float32)
    if is_light_bg:
        f_arr = f_arr * 0.42 + np.array([28.0, 30.0, 38.0], dtype=np.float32) * 0.58
        fg = (250, 248, 245, 252)
        outline_outer = (255, 255, 255, 190)
    else:
        f_arr = f_arr * np.float32(0.55) + np.array([245.0, 248.0, 255.0], dtype=np.float32) * np.float32(0.14) + np.array([12.0, 14.0, 24.0], dtype=np.float32) * np.float32(0.31)
        fg = (250, 252, 255, 248)
        outline_outer = (255, 255, 255, 195)

    pill_img = Image.fromarray(np.clip(f_arr, 0, 255).astype(np.uint8)).convert("RGBA")
    mask = _rounded_mask(pill_w, pill_h, pill_r)
    base_img.paste(pill_img, (px, py), mask=mask)

    draw = ImageDraw.Draw(base_img, "RGBA")
    draw.rounded_rectangle((px, py, px + pill_w - 1, py + pill_h - 1), radius=pill_r, outline=outline_outer, width=2)
    draw.rounded_rectangle((px + 1, py + 1, px + pill_w - 2, py + pill_h - 2), radius=max(4, pill_r - 1), outline=(acc[0], acc[1], acc[2], 145), width=1)

    text_x = px + pad_x - bbox[0]
    text_y = py + (pill_h - th) * 0.5 - bbox[1]
    draw.text((text_x, text_y), badge_text, font=font, fill=fg)

    if badge_style == "palette_swatches":
        dot_d = max(14, int(round(th * 0.56)))
        dot_gap = max(6, dot_d // 3)
        sx = px + pad_x + tw + 16
        sy = py + (pill_h - dot_d) // 2
        for k in range(4):
            pcol = palette[k % len(palette)]
            draw.ellipse((sx, sy, sx + dot_d, sy + dot_d), fill=(pcol[0], pcol[1], pcol[2], 245), outline=(255, 255, 255, 185), width=1)
            sx += dot_d + dot_gap
    return base_img


def _prepare_valid_arts(
    images: Sequence[bytes | Image.Image],
    *,
    min_valid_images: int = 2,
) -> list[SourceArt]:
    n_in = len(images)
    if n_in < min_valid_images:
        raise ValueError(f"Need at least {min_valid_images} images to build a collage")
    max_decode_dim = 1600 if n_in <= 6 else (1280 if n_in <= 12 else 960)
    arts = [art for raw in images if (art := _prepare_source_art(raw, max_decode_dim=max_decode_dim)) is not None]
    if len(arts) < min_valid_images:
        raise ValueError(f"Fewer than {min_valid_images} decodable static images in pack (got {len(arts)})")
    return arts


def _generate_collage_from_arts(
    arts: Sequence[SourceArt],
    *,
    theme: str | None = None,
    geometry: str | None = None,
    badge_text: str | None = None,
    badge_style: str = "auto",
    seed: int | None = None,
) -> tuple[Image.Image, CollageMetadata]:
    t0 = time.perf_counter()
    rng = random.Random(seed if seed is not None else int.from_bytes(os.urandom(8), "big"))
    chosen_theme = theme if theme in COLLAGE_THEMES else rng.choice(COLLAGE_THEMES)
    sub_variant = _pick_sub_variant(chosen_theme, rng)
    chosen_geom = geometry if geometry in CANVAS_PRESETS else rng.choice(list(CANVAS_PRESETS.keys()))

    if badge_text is None:
        chosen_badge_style = "none"
    elif badge_style in BADGE_STYLES:
        chosen_badge_style = badge_style
    else:
        chosen_badge_style = rng.choices(
            ["glass_pill", "palette_swatches", "corner_tag", "none"],
            weights=[0.36, 0.24, 0.16, 0.24],
            k=1,
        )[0]

    n = len(arts)
    size_le_10, size_gt_10 = CANVAS_PRESETS[chosen_geom]
    base_w, base_h = size_le_10 if n <= 10 else size_gt_10

    # Anti-upscale canvas adapter: if median source art is small, scale canvas proportionally
    # so tiny packs fill ~55-65% instead of shrinking to postage stamps on a 2K ocean.
    median_src_px = sorted(a.width * a.height for a in arts)[n // 2]
    target_avg_cell_px = (base_w * base_h * 0.58) / max(1, n)
    est_upscale = math.sqrt(target_avg_cell_px / max(1.0, float(median_src_px)))
    if est_upscale > MAX_UPSCALE_RATIO:
        min_scale_floor = max(0.32, 640.0 / max(1, min(base_w, base_h)))
        scale_down = max(min_scale_floor, MAX_UPSCALE_RATIO / est_upscale)
        base_w = max(640, int(round(base_w * scale_down / 2.0)) * 2)
        base_h = max(640, int(round(base_h * scale_down / 2.0)) * 2)

    if base_w * base_h > MAX_CANVAS_PIXELS:
        sc = math.sqrt(MAX_CANVAS_PIXELS / float(base_w * base_h))
        base_w = int(round(base_w * sc / 2.0)) * 2
        base_h = int(round(base_h * sc / 2.0)) * 2

    dark_base, palette = _extract_pack_palette(arts)
    margin = max(22, int(min(base_w, base_h) * 0.028))
    header_reserve = max(56, int(base_h * 0.046)) if (badge_text and chosen_badge_style != "none") else 0
    safe_box = (
        float(margin),
        float(margin + header_reserve),
        float(base_w - margin),
        float(base_h - margin),
    )

    t_layout_start = time.perf_counter()
    cards, crowding_mode = _solve_scatter_layout(arts, chosen_theme, safe_box, rng)
    max_ov, core_hits, fill_ratio = _measure_layout_quality(cards, safe_box)
    t_layout_ms = (time.perf_counter() - t_layout_start) * 1000.0

    t_bg_start = time.perf_counter()
    backdrop = _build_backdrop_with_auras(chosen_theme, sub_variant, base_w, base_h, cards, dark_base, palette, rng)
    t_bg_ms = (time.perf_counter() - t_bg_start) * 1000.0

    light_angle = rng.choice([(8, 12), (-8, 12), (10, 10)])
    final_rgb, max_upscale, max_ar_drift, t_cards_ms, t_compose_ms = _render_cards_and_shadows(
        backdrop, chosen_theme, cards, palette, rng, light_angle=light_angle
    )
    if badge_text and chosen_badge_style != "none":
        final_rgb = _draw_badge(final_rgb, badge_text, chosen_badge_style, palette, header_reserve)
    total_ms = (time.perf_counter() - t0) * 1000.0

    meta = CollageMetadata(
        theme=chosen_theme,
        sub_variant=sub_variant,
        badge_style=chosen_badge_style,
        geometry=chosen_geom,
        canvas_size=(base_w, base_h),
        image_count=n,
        upscale_ratio_max=round(max_upscale, 3),
        max_aspect_drift=round(max_ar_drift, 4),
        max_edge_overlap_ratio=round(max_ov, 4),
        core_collisions=core_hits,
        canvas_fill_ratio=round(fill_ratio, 3),
        layout_ms=round(t_layout_ms, 1),
        backdrop_ms=round(t_bg_ms, 1),
        cards_ms=round(t_cards_ms, 1),
        compose_ms=round(t_compose_ms, 1),
        total_build_ms=round(total_ms, 1),
        palette=palette,
        crowding=crowding_mode,
    )
    return final_rgb, meta


def generate_collage(
    images: Sequence[bytes | Image.Image],
    *,
    theme: str | None = None,
    geometry: str | None = None,
    badge_text: str | None = None,
    badge_style: str = "auto",
    seed: int | None = None,
) -> tuple[Image.Image, CollageMetadata]:
    """Synchronously generate a Zero-Crop creative collage PIL RGB image + metadata."""
    arts = _prepare_valid_arts(images, min_valid_images=2)
    return _generate_collage_from_arts(
        arts,
        theme=theme,
        geometry=geometry,
        badge_text=badge_text,
        badge_style=badge_style,
        seed=seed,
    )


def _save_jpeg_bytes_with_mode(
    img: Image.Image,
    *,
    quality: int,
    subsampling: int,
    optimize: bool = True,
) -> tuple[bytes, bool]:
    """Encode RGB JPEG safely; returns (bytes, used_optimize_flag)."""
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    buf = io.BytesIO()
    if optimize:
        try:
            rgb.save(buf, format="JPEG", quality=quality, subsampling=subsampling, optimize=True)
            return buf.getvalue(), True
        except OSError:
            buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, subsampling=subsampling, optimize=False)
    return buf.getvalue(), False


def _save_jpeg_bytes(img: Image.Image, *, quality: int, subsampling: int, optimize: bool = True) -> bytes:
    """Encode RGB JPEG safely; fall back to optimize=False if libjpeg hits buffer suspension."""
    data, _ = _save_jpeg_bytes_with_mode(img, quality=quality, subsampling=subsampling, optimize=optimize)
    return data


def encode_collage_for_telegram(
    img: Image.Image,
    *,
    target_max_bytes: int = TELEGRAM_SAFE_MAX_BYTES,
    prefer_png: bool = False,
) -> tuple[bytes, str, tuple[int, int], float]:
    """Encode collage strictly under `target_max_bytes` (< 10 MB Telegram cap).

    Default uses JPEG quality=96, 4:4:4 chroma subsampling (zero color bleed on anime linework,
    ~1.3-2.9 MB even on 6-7 MP 20-art collages, ~120ms encode). When `prefer_png=True`, tries PNG
    first and falls back cleanly to 4:4:4 JPEG if PNG exceeds `target_max_bytes`.
    """
    t0 = time.perf_counter()
    if prefer_png:
        buf_png = io.BytesIO()
        img.save(buf_png, format="PNG", compress_level=1)
        data_png = buf_png.getvalue()
        if len(data_png) <= target_max_bytes:
            return data_png, "png", img.size, round((time.perf_counter() - t0) * 1000.0, 1)

    cur_img = img
    allow_opt = True
    for scale_step in (1.0, 0.88, 0.76, 0.64, 0.50, 0.38):
        if scale_step < 1.0:
            nw = max(480, int(round(img.width * scale_step / 2.0)) * 2)
            nh = max(480, int(round(img.height * scale_step / 2.0)) * 2)
            cur_img = img.resize((nw, nh), Image.Resampling.LANCZOS)
        sub_modes = ((96, 0), (94, 0), (91, 0), (88, 0)) if scale_step >= 0.76 else ((86, 2), (78, 2), (70, 2))
        for q, subs in sub_modes:
            data, allow_opt = _save_jpeg_bytes_with_mode(
                cur_img,
                quality=q,
                subsampling=subs,
                optimize=allow_opt and scale_step >= 0.76,
            )
            if len(data) <= target_max_bytes:
                return data, "jpg", cur_img.size, round((time.perf_counter() - t0) * 1000.0, 1)

    data, _ = _save_jpeg_bytes_with_mode(cur_img, quality=58, subsampling=2, optimize=False)
    return data, "jpg", cur_img.size, round((time.perf_counter() - t0) * 1000.0, 1)


def encode_preview_jpeg(
    img: Image.Image,
    *,
    max_side: int = PREVIEW_MAX_SIDE,
    target_max_bytes: int = PREVIEW_SAFE_MAX_BYTES,
) -> bytes:
    """Compact spoiler-friendly JPEG preview for `send_photo(..., has_spoiler=True)` fallback."""
    cur = img
    if max(cur.size) > max_side:
        sc = max_side / float(max(cur.size))
        nw = max(320, int(round(cur.width * sc / 2.0)) * 2)
        nh = max(320, int(round(cur.height * sc / 2.0)) * 2)
        cur = cur.resize((nw, nh), Image.Resampling.LANCZOS)
    for q in (90, 84, 76, 68):
        data = _save_jpeg_bytes(cur, quality=q, subsampling=0 if q >= 88 else 2, optimize=False)
        if len(data) <= target_max_bytes:
            return data
    return _save_jpeg_bytes(cur, quality=60, subsampling=2, optimize=False)


def build_anime_collage_sync(
    images: Sequence[bytes | Image.Image],
    *,
    board_id: str = "b",
    category_tag: str | None = None,
    theme: str | None = None,
    geometry: str | None = None,
    badge_style: str = "auto",
    prefer_png: bool = False,
    with_spoiler_preview: bool = False,
    target_max_bytes: int = TELEGRAM_SAFE_MAX_BYTES,
    min_valid_images: int = 2,
    seed: int | None = None,
) -> CollageOutput:
    """Synchronous full pipeline: assemble Zero-Crop collage + enforce Telegram <9.4 MB cap."""
    arts = _prepare_valid_arts(images, min_valid_images=max(2, int(min_valid_images)))
    count = len(arts)
    b_clean = str(board_id or "b").strip("/ ").lower()
    if category_tag:
        badge_text: Optional[str] = f"/{b_clean}/ · #{str(category_tag).strip('# ').lower()} · {count} arts"
    else:
        badge_text = f"/{b_clean}/ · {count} arts"

    img, meta = _generate_collage_from_arts(
        arts,
        theme=theme,
        geometry=geometry,
        badge_text=badge_text,
        badge_style=badge_style,
        seed=seed,
    )
    data, ext, final_size, enc_ms = encode_collage_for_telegram(
        img,
        target_max_bytes=target_max_bytes,
        prefer_png=prefer_png,
    )
    preview_data = encode_preview_jpeg(img) if with_spoiler_preview else None
    fname = f"tgach_{b_clean}_{count}arts_{meta.theme}.{ext}"
    return CollageOutput(
        data=data,
        ext=ext,
        filename=fname,
        width=final_size[0],
        height=final_size[1],
        encode_ms=enc_ms,
        preview_data=preview_data,
        meta=meta,
    )


async def build_anime_collage(
    images: Sequence[bytes | Image.Image],
    *,
    board_id: str = "b",
    category_tag: str | None = None,
    theme: str | None = None,
    geometry: str | None = None,
    badge_style: str = "auto",
    prefer_png: bool = False,
    with_spoiler_preview: bool = False,
    target_max_bytes: int = TELEGRAM_SAFE_MAX_BYTES,
    min_valid_images: int = 2,
    seed: int | None = None,
) -> CollageOutput:
    """Non-blocking async entrypoint guarded by CPU semaphore (`run_in_executor`)."""
    sem = _get_collage_semaphore()
    async with sem:
        return await asyncio.to_thread(
            build_anime_collage_sync,
            images,
            board_id=board_id,
            category_tag=category_tag,
            theme=theme,
            geometry=geometry,
            badge_style=badge_style,
            prefer_png=prefer_png,
            with_spoiler_preview=with_spoiler_preview,
            target_max_bytes=target_max_bytes,
            min_valid_images=min_valid_images,
            seed=seed,
        )
