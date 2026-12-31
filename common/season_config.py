# -*- coding: utf-8 -*-
"""
common/season_config.py — SSOT configuration for seasonal events and tax holidays.
All date/time boundaries are parsed as UTC ISO-8601 strings from environment variables.
When unset, seasonal flags default to False / "off" so pytest suites remain unaffected.
"""
from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

MSK_TZ = timezone(timedelta(hours=3))

_TRUE_VALUES = {"1", "true"}
_FALSE_VALUES = {"0", "false", "off"}


def _resolve_now_ts(now_ts: float | None = None) -> float:
    """Returns a finite UNIX timestamp in seconds."""
    if now_ts is None:
        return time.time()
    try:
        val = float(now_ts)
    except (TypeError, ValueError, OverflowError):
        return time.time()
    if not math.isfinite(val):
        return time.time()
    return val


def _parse_iso_utc(raw: str | None) -> Optional[float]:
    """Parses an ISO-8601 timestamp string (UTC if naive) into a UNIX timestamp."""
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def is_tax_holiday_active(now_ts: float | None = None) -> bool:
    """Returns True when the tax holiday window is active (or forced via env)."""
    force_raw = os.getenv("TAX_HOLIDAY_FORCE", "").strip().lower()
    if force_raw in _TRUE_VALUES:
        return True
    if force_raw in _FALSE_VALUES:
        return False

    until_ts = _parse_iso_utc(os.getenv("TAX_HOLIDAY_UNTIL"))
    if until_ts is None:
        return False

    now = _resolve_now_ts(now_ts)
    return now < until_ts


def is_ny_event_active(now_ts: float | None = None) -> bool:
    """Returns True when the New Year event window is enabled and active."""
    until_ts = _parse_iso_utc(os.getenv("NY_EVENT_UNTIL"))
    if until_ts is None:
        return False

    enabled_raw = os.getenv("NY_EVENT_ENABLED", "1").strip().lower()
    if enabled_raw in _FALSE_VALUES:
        return False
    if enabled_raw not in _TRUE_VALUES:
        return False

    now = _resolve_now_ts(now_ts)
    if now >= until_ts:
        return False

    start_ts = _parse_iso_utc(os.getenv("NY_EVENT_START"))
    if start_ts is not None and now < start_ts:
        return False

    return True


def get_ny_event_phase(now_ts: float | None = None) -> str:
    """
    Returns current New Year event phase in MSK (UTC+3):
    "nye" | "hangover" | "holidays" | "closing" | "off"
    """
    if not is_ny_event_active(now_ts):
        return "off"

    now = _resolve_now_ts(now_ts)
    dt_msk = datetime.fromtimestamp(now, tz=MSK_TZ)
    month, day, hour = dt_msk.month, dt_msk.day, dt_msk.hour

    if (month == 12 and day == 31) or (month == 1 and day == 1 and hour < 6):
        return "nye"
    if month == 1 and ((day == 1 and hour >= 6) or (day == 2 and hour < 12)):
        return "hangover"
    if month == 1 and ((day == 6 and hour >= 12) or (day == 7 and hour < 4)):
        return "closing"
    return "holidays"


def tax_holiday_remaining_str(now_ts: float | None = None) -> str:
    """Returns a human-readable Russian duration until TAX_HOLIDAY_UNTIL, or '' if inactive/unbounded."""
    if not is_tax_holiday_active(now_ts):
        return ""

    until_ts = _parse_iso_utc(os.getenv("TAX_HOLIDAY_UNTIL"))
    if until_ts is None:
        return ""

    rem_sec = until_ts - _resolve_now_ts(now_ts)
    if rem_sec <= 0:
        return ""
    if rem_sec < 60:
        return "< 1 мин."

    total_min = int(rem_sec // 60)
    days, rem_min = divmod(total_min, 1440)
    hours, minutes = divmod(rem_min, 60)
    if days > 0:
        return f"{days} дн. {hours} ч." if hours > 0 else f"{days} дн."
    if hours > 0:
        return f"{hours} ч. {minutes} мин." if minutes > 0 else f"{hours} ч."
    return f"{minutes} мин."
