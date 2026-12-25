# -*- coding: utf-8 -*-
"""
Safe, resumable, rate-limited CLI utility to backfill missing FileRegistry.phash
values from verified external HTTP FileMirrors URLs.

Defaults strictly to --dry-run (opens the database with SQLite mode=ro URI and
performs zero writes and zero HTTP requests). Pass --apply explicitly to fetch
media and persist phash values inside db_transaction batches.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Sequence
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import quote, urljoin

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import aiosqlite
import httpx
import imagehash
from PIL import Image

from common import config as common_config
from common import db_pool
from site_tgach.security import is_safe_url

ELIGIBLE_FILE_TYPES: tuple[str, ...] = ("photo", "image", "video", "animation")
EXTERNAL_MIRROR_TYPES: tuple[str, ...] = (
    "catbox",
    "pixhost",
    "imgbb",
    "0x0",
    "freeimage",
    "r2",
    "r2_url",
    "huggingface",
)
IMAGE_MIRROR_PRIORITY: dict[str, int] = {
    "pixhost": 0,
    "imgbb": 1,
    "catbox": 2,
    "freeimage": 3,
    "0x0": 4,
    "r2": 5,
    "r2_url": 6,
    "huggingface": 7,
}
VIDEO_MIRROR_PRIORITY: dict[str, int] = {
    "catbox": 0,
    "0x0": 1,
    "r2": 2,
    "r2_url": 3,
    "huggingface": 4,
    "pixhost": 5,
    "imgbb": 6,
    "freeimage": 7,
}
TERMINAL_TAGS: frozenset[str] = frozenset({
    "download_failed",
    "not_found",
    "format_unsupported",
    "safety_rejected",
    "audio",
    "sticker_animated",
    "error_too_large",
    "error",
    "no_tags",
    "parse_error",
    "error_no_tags",
})

MAX_IMAGE_PIXELS = 16_000_000
DEFAULT_BATCH_SIZE = 50
DEFAULT_DELAY_SEC = 0.5
DEFAULT_MAX_BYTES = 25 * 1024 * 1024
DEFAULT_TIMEOUT_SEC = 20.0
MAX_REDIRECTS = 3
SQLITE_IN_CHUNK_SIZE = 400
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def make_readonly_sqlite_uri(db_path: Path | str) -> str:
    """Build a strict SQLite read-only URI that works on Windows and POSIX paths."""
    resolved = Path(db_path).resolve()
    posix_path = resolved.as_posix()
    if os.name == "nt" and not posix_path.startswith("/"):
        encoded = quote(posix_path, safe="/:")
        return f"file:{encoded}?mode=ro"
    encoded = quote(posix_path, safe="/:")
    return f"file:{encoded}?mode=ro"


def _sql_placeholders(count: int) -> str:
    return ",".join("?" for _ in range(count))


def order_mirror_urls(
    mirrors: Sequence[tuple[str, str]],
    file_type: str | None,
) -> list[tuple[str, str]]:
    """Filter to external HTTP(S) mirror URLs ordered by host suitability for the file type."""
    priority = VIDEO_MIRROR_PRIORITY if file_type in ("video", "animation") else IMAGE_MIRROR_PRIORITY
    filtered: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for mirror_type, url in mirrors:
        if not mirror_type or not url:
            continue
        mt = str(mirror_type).strip().lower()
        clean_url = str(url).strip()
        if mt not in priority:
            continue
        if not clean_url.lower().startswith(("http://", "https://")):
            continue
        if clean_url in seen_urls:
            continue
        seen_urls.add(clean_url)
        filtered.append((mt, clean_url))
    filtered.sort(key=lambda item: (priority.get(item[0], 99), item[1]))
    return filtered


def _is_video_magic(data: bytes) -> bool:
    return (
        data.startswith(b"\x00\x00\x00")
        or b"ftyp" in data[:32]
        or (len(data) >= 8 and data[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"))
        or data.startswith(b"\x1a\x45\xdf\xa3")
        or (data.startswith(b"RIFF") and (b"WEBM" in data[:16] or data[8:12] == b"AVI "))
        or data.startswith(b"FLV\x01")
        or data.startswith(b"\x30\x26\xb2\x75")
    )


def _extract_video_frame_ffmpeg(video_bytes: bytes) -> bytes | None:
    """Extract a single JPEG frame from video/animation bytes via ffmpeg."""
    if not video_bytes:
        return None
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(video_bytes)
        for seek_ts in ("00:00:00.500", "00:00:00.000"):
            res = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    seek_ts,
                    "-i",
                    tmp_path,
                    "-vframes",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=12,
                check=False,
            )
            if res.returncode == 0 and res.stdout and len(res.stdout) > 100:
                return res.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def compute_phash_from_bytes(data: bytes, file_type: str | None = None) -> str | None:
    """Compute perceptual hash (imagehash.phash) safely with decompression-bomb protection."""
    if not data:
        return None
    # Skip gzipped Lottie stickers (.tgs)
    if data.startswith(b"\x1f\x8b"):
        return None

    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    img: Image.Image | None = None
    try:
        try:
            opened = Image.open(io.BytesIO(data))
            opened.load()
            img = opened.convert("RGB") if opened.mode != "RGB" else opened
            if img is not opened:
                opened.close()
        except Image.DecompressionBombError:
            return None
        except Exception:
            if file_type in ("video", "animation") or _is_video_magic(data):
                frame_bytes = _extract_video_frame_ffmpeg(data)
                if not frame_bytes:
                    return None
                try:
                    opened = Image.open(io.BytesIO(frame_bytes))
                    opened.load()
                    img = opened.convert("RGB") if opened.mode != "RGB" else opened
                    if img is not opened:
                        opened.close()
                except (Image.DecompressionBombError, Exception):
                    return None
            else:
                return None

        return str(imagehash.phash(img))
    finally:
        if img is not None:
            img.close()
        Image.MAX_IMAGE_PIXELS = prev_max


def collect_dry_run_stats(
    db_path: Path | str,
    file_types: tuple[str, ...] = ELIGIBLE_FILE_TYPES,
    limit: int = 0,
    cursor_sha: str | None = None,
) -> dict[str, Any]:
    """Read-only inspection of FileRegistry rows missing phash and available external mirrors."""
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Database not found: {resolved}")

    uri = make_readonly_sqlite_uri(resolved)
    type_ph = _sql_placeholders(len(file_types))
    mirror_ph = _sql_placeholders(len(EXTERNAL_MIRROR_TYPES))
    cursor_clause = " AND fr.sha256 > ?" if cursor_sha else ""
    cursor_params: tuple[Any, ...] = (cursor_sha,) if cursor_sha else ()

    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    try:
        total_by_type_rows = conn.execute(
            f"""
            SELECT fr.file_type, COUNT(*)
            FROM FileRegistry fr
            WHERE fr.phash IS NULL
              AND fr.file_type IN ({type_ph})
              {cursor_clause}
            GROUP BY fr.file_type
            ORDER BY COUNT(*) DESC
            """,
            (*file_types, *cursor_params),
        ).fetchall()
        total_by_type = {str(ft): int(cnt) for ft, cnt in total_by_type_rows}

        mirror_by_type_rows = conn.execute(
            f"""
            SELECT fr.file_type, COUNT(DISTINCT fr.sha256)
            FROM FileRegistry fr
            JOIN FileMirrors fm ON fm.file_id = fr.file_id
            WHERE fr.phash IS NULL
              AND fr.file_type IN ({type_ph})
              AND fm.mirror_type IN ({mirror_ph})
              AND (fm.url LIKE 'http://%' OR fm.url LIKE 'https://%')
              {cursor_clause}
            GROUP BY fr.file_type
            ORDER BY COUNT(DISTINCT fr.sha256) DESC
            """,
            (*file_types, *EXTERNAL_MIRROR_TYPES, *cursor_params),
        ).fetchall()
        mirror_by_type = {str(ft): int(cnt) for ft, cnt in mirror_by_type_rows}

        term_ph = _sql_placeholders(len(TERMINAL_TAGS))
        terminal_rows = conn.execute(
            f"""
            SELECT fr.file_type, fr.tags, COUNT(*)
            FROM FileRegistry fr
            WHERE fr.phash IS NULL
              AND fr.file_type IN ({type_ph})
              AND fr.tags IN ({term_ph})
              {cursor_clause}
            GROUP BY fr.file_type, fr.tags
            ORDER BY COUNT(*) DESC
            """,
            (*file_types, *sorted(TERMINAL_TAGS), *cursor_params),
        ).fetchall()
        terminal_breakdown = [
            {"file_type": str(ft), "tag": str(tag), "count": int(cnt)}
            for ft, tag, cnt in terminal_rows
        ]

        sample_sql = f"""
            SELECT fr.sha256, fr.file_id, fr.file_type, fr.tags
            FROM FileRegistry fr
            WHERE fr.phash IS NULL
              AND fr.file_type IN ({type_ph})
              AND EXISTS (
                  SELECT 1
                  FROM FileMirrors fm
                  WHERE fm.file_id = fr.file_id
                    AND fm.mirror_type IN ({mirror_ph})
                    AND (fm.url LIKE 'http://%' OR fm.url LIKE 'https://%')
              )
              {cursor_clause}
            ORDER BY fr.sha256 ASC
        """
        sample_params: list[Any] = [*file_types, *EXTERNAL_MIRROR_TYPES, *cursor_params]
        if limit and limit > 0:
            sample_sql += " LIMIT ?"
            sample_params.append(int(limit))
        sample_rows = conn.execute(sample_sql, tuple(sample_params)).fetchall()

        sample_by_type: dict[str, int] = {}
        for _, _, ft, _ in sample_rows:
            key = str(ft)
            sample_by_type[key] = sample_by_type.get(key, 0) + 1

        next_cursor = str(sample_rows[-1][0]) if sample_rows else cursor_sha
        return {
            "dry_run": True,
            "db_path": str(resolved),
            "file_types": list(file_types),
            "limit": int(limit),
            "total_null_phash": sum(total_by_type.values()),
            "null_phash_by_type": total_by_type,
            "with_external_mirror": sum(mirror_by_type.values()),
            "with_external_mirror_by_type": mirror_by_type,
            "terminal_tag_null_phash_breakdown": terminal_breakdown,
            "planned_batch_count": len(sample_rows),
            "planned_batch_by_type": sample_by_type,
            "next_cursor": next_cursor,
            "updated": 0,
            "skipped_ssrf": 0,
            "failed_download": 0,
            "failed_decode": 0,
        }
    finally:
        conn.close()


async def fetch_mirror_bytes(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    url_validator: Callable[[str], bool] = is_safe_url,
) -> tuple[bytes | None, str | None]:
    """Fetch external mirror bytes with SSRF validation on initial URL and every redirect hop."""
    current_url = (url or "").strip()
    if not current_url:
        return None, "ssrf_blocked"

    for hop in range(MAX_REDIRECTS + 1):
        safe = await asyncio.to_thread(url_validator, current_url)
        if not safe:
            return None, "ssrf_blocked"

        try:
            async with client.stream(
                "GET",
                current_url,
                headers={"User-Agent": "tgach-phash-backfill/1.0"},
                follow_redirects=False,
                timeout=timeout,
            ) as resp:
                if resp.status_code in _REDIRECT_STATUSES:
                    if hop >= MAX_REDIRECTS:
                        return None, "too_many_redirects"
                    location = resp.headers.get("location")
                    if not location:
                        return None, f"http_status_{resp.status_code}"
                    current_url = urljoin(current_url, location.strip())
                    continue

                if resp.status_code != 200:
                    return None, f"http_status_{resp.status_code}"

                content_length = resp.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > max_bytes:
                            return None, "too_large"
                    except ValueError:
                        pass

                buf = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return None, "too_large"
                if not buf:
                    return None, "empty_body"
                return bytes(buf), None
        except httpx.HTTPError as exc:
            return None, f"network_error:{type(exc).__name__}"

    return None, "too_many_redirects"


async def _load_mirrors_for_file_ids(
    db: aiosqlite.Connection,
    file_ids: Sequence[str],
) -> dict[str, list[tuple[str, str]]]:
    """Load external HTTP FileMirrors rows using chunked IN clauses (SQLite variable safety)."""
    mirrors_map: dict[str, list[tuple[str, str]]] = {}
    unique_ids = list(dict.fromkeys(fid for fid in file_ids if fid))
    mirror_ph = _sql_placeholders(len(EXTERNAL_MIRROR_TYPES))

    for idx in range(0, len(unique_ids), SQLITE_IN_CHUNK_SIZE):
        chunk = unique_ids[idx : idx + SQLITE_IN_CHUNK_SIZE]
        id_ph = _sql_placeholders(len(chunk))
        async with db.execute(
            f"""
            SELECT file_id, mirror_type, url
            FROM FileMirrors
            WHERE file_id IN ({id_ph})
              AND mirror_type IN ({mirror_ph})
              AND (url LIKE 'http://%' OR url LIKE 'https://%')
            """,
            (*chunk, *EXTERNAL_MIRROR_TYPES),
        ) as cur:
            rows = await cur.fetchall()
        for file_id, mirror_type, url in rows:
            mirrors_map.setdefault(str(file_id), []).append((str(mirror_type), str(url)))
    return mirrors_map


async def _flush_phash_updates(
    db: aiosqlite.Connection,
    updates: Sequence[tuple[str, str]],
) -> int:
    """Persist computed phash values atomically inside db_transaction without overwriting existing ones."""
    if not updates:
        return 0
    async with db_pool.db_transaction(db):
        await db.executemany(
            "UPDATE FileRegistry SET phash = ? WHERE sha256 = ? AND phash IS NULL",
            list(updates),
        )
    return len(updates)


async def run_backfill(
    db_path: Path | str | None = None,
    *,
    dry_run: bool = True,
    limit: int = 0,
    batch_size: int = DEFAULT_BATCH_SIZE,
    delay: float = DEFAULT_DELAY_SEC,
    file_types: tuple[str, ...] = ELIGIBLE_FILE_TYPES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    cursor_sha: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    url_validator: Callable[[str], bool] = is_safe_url,
    close_shared_pool: bool = False,
) -> dict[str, Any]:
    """Run phash backfill in read-only dry-run mode (default) or explicit --apply mode."""
    target_path = Path(db_path) if db_path is not None else Path(common_config.DB_NAME)
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    if delay < 0:
        raise ValueError("delay must be >= 0")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    if not file_types:
        raise ValueError("file_types must not be empty")

    if dry_run:
        return collect_dry_run_stats(
            target_path,
            file_types=file_types,
            limit=limit,
            cursor_sha=cursor_sha,
        )

    resolved_target = target_path.resolve()
    if not resolved_target.exists():
        raise FileNotFoundError(f"Database not found: {resolved_target}")

    configured_db = Path(common_config.DB_NAME).resolve()
    owns_db = resolved_target != configured_db
    if owns_db:
        db = await aiosqlite.connect(str(resolved_target), timeout=30.0, isolation_level=None)
        await db.execute("PRAGMA busy_timeout = 15000;")
    else:
        db = await db_pool.get_pool()

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        verify=True,
        follow_redirects=False,
        timeout=timeout,
    )

    stats: dict[str, Any] = {
        "dry_run": False,
        "db_path": str(resolved_target),
        "file_types": list(file_types),
        "limit": int(limit),
        "batch_size": int(batch_size),
        "delay": float(delay),
        "scanned": 0,
        "updated": 0,
        "skipped_ssrf": 0,
        "no_mirror": 0,
        "failed_download": 0,
        "failed_decode": 0,
        "next_cursor": cursor_sha,
    }

    type_ph = _sql_placeholders(len(file_types))
    mirror_ph = _sql_placeholders(len(EXTERNAL_MIRROR_TYPES))
    current_cursor = cursor_sha
    remaining = limit if limit > 0 else None
    did_request = False

    try:
        while remaining is None or remaining > 0:
            fetch_count = batch_size if remaining is None else min(batch_size, remaining)
            cursor_clause = " AND fr.sha256 > ?" if current_cursor else ""
            params: list[Any] = [*file_types, *EXTERNAL_MIRROR_TYPES]
            if current_cursor:
                params.append(current_cursor)
            params.append(fetch_count)

            # Read candidate metadata without holding db_lock across network I/O
            async with db.execute(
                f"""
                SELECT fr.sha256, fr.file_id, fr.file_type
                FROM FileRegistry fr
                WHERE fr.phash IS NULL
                  AND fr.file_type IN ({type_ph})
                  AND EXISTS (
                      SELECT 1
                      FROM FileMirrors fm
                      WHERE fm.file_id = fr.file_id
                        AND fm.mirror_type IN ({mirror_ph})
                        AND (fm.url LIKE 'http://%' OR fm.url LIKE 'https://%')
                  )
                  {cursor_clause}
                ORDER BY fr.sha256 ASC
                LIMIT ?
                """,
                tuple(params),
            ) as cur:
                rows = await cur.fetchall()

            if not rows:
                break

            mirrors_map = await _load_mirrors_for_file_ids(
                db, [str(r[1]) for r in rows]
            )
            pending_updates: list[tuple[str, str]] = []

            for sha256, file_id, file_type in rows:
                sha_str = str(sha256)
                fid_str = str(file_id)
                ftype_str = str(file_type)
                current_cursor = sha_str
                stats["next_cursor"] = current_cursor
                stats["scanned"] += 1
                if remaining is not None:
                    remaining -= 1

                ordered_mirrors = order_mirror_urls(
                    mirrors_map.get(fid_str, ()),
                    ftype_str,
                )
                if not ordered_mirrors:
                    stats["no_mirror"] += 1
                    continue

                computed_phash: str | None = None
                saw_ssrf_block = False
                saw_download_failure = False
                saw_decode_failure = False

                for _, url in ordered_mirrors:
                    if did_request and delay > 0:
                        await asyncio.sleep(delay)
                    did_request = True

                    data, err = await fetch_mirror_bytes(
                        client,
                        url,
                        max_bytes=max_bytes,
                        timeout=timeout,
                        url_validator=url_validator,
                    )
                    if err == "ssrf_blocked":
                        saw_ssrf_block = True
                        continue
                    if data is None:
                        saw_download_failure = True
                        continue

                    computed_phash = await asyncio.to_thread(
                        compute_phash_from_bytes,
                        data,
                        ftype_str,
                    )
                    if computed_phash is not None:
                        break
                    saw_decode_failure = True

                if computed_phash is not None:
                    pending_updates.append((computed_phash, sha_str))
                elif saw_decode_failure:
                    stats["failed_decode"] += 1
                elif saw_download_failure:
                    stats["failed_download"] += 1
                elif saw_ssrf_block:
                    stats["skipped_ssrf"] += 1

            stats["updated"] += await _flush_phash_updates(db, pending_updates)
    finally:
        if owns_client:
            await client.aclose()
        if owns_db:
            await db.close()
        elif close_shared_pool:
            await db_pool.close_pool()

    return stats


def _parse_file_types(raw: str) -> tuple[str, ...]:
    items = [part.strip().lower() for part in raw.split(",") if part.strip()]
    invalid = [item for item in items if item not in ELIGIBLE_FILE_TYPES]
    if not items or invalid:
        raise argparse.ArgumentTypeError(
            f"Invalid --types value {raw!r}; allowed: {','.join(ELIGIBLE_FILE_TYPES)}"
        )
    return tuple(dict.fromkeys(items))


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Safe, resumable FileRegistry.phash backfill using verified external HTTP FileMirrors."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Read-only inspection only (default). Makes zero DB writes and zero HTTP calls.",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Download eligible mirror media and persist missing phash values in batches.",
    )
    parser.add_argument(
        "--db",
        default=str(common_config.DB_NAME),
        help="Path to SQLite database (default: common.config.DB_NAME).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of eligible rows to inspect/process (0 = all).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"DB batch size for --apply (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY_SEC,
        help=f"Delay in seconds between external HTTP downloads (default: {DEFAULT_DELAY_SEC}).",
    )
    parser.add_argument(
        "--types",
        type=_parse_file_types,
        default=ELIGIBLE_FILE_TYPES,
        help=f"Comma-separated file_type filter (default: {','.join(ELIGIBLE_FILE_TYPES)}).",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Maximum download size per mirror file in bytes (default: {DEFAULT_MAX_BYTES}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"HTTP timeout per request in seconds (default: {DEFAULT_TIMEOUT_SEC}).",
    )
    parser.add_argument(
        "--cursor-sha",
        default=None,
        help="Resume strictly after this FileRegistry.sha256 value.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    try:
        result = asyncio.run(
            run_backfill(
                db_path=args.db,
                dry_run=not args.apply,
                limit=args.limit,
                batch_size=args.batch_size,
                delay=args.delay,
                file_types=args.types,
                max_bytes=args.max_bytes,
                timeout=args.timeout,
                cursor_sha=args.cursor_sha,
                close_shared_pool=True,
            )
        )
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
