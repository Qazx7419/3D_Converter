"""Helpers for reading display-relevant metadata from FFprobe streams."""
from __future__ import annotations

from fractions import Fraction
import math
from typing import Any, Mapping, Optional


def _parse_rate(value: Any) -> Optional[float]:
    """Parse FFprobe rate values such as 24000/1001, 25/1, or 29.97."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.upper() in {"N/A", "NA", "0/0", "0"}:
        return None
    try:
        rate = float(Fraction(text))
    except (ValueError, ZeroDivisionError, TypeError, OverflowError):
        try:
            rate = float(text)
        except (ValueError, TypeError, OverflowError):
            return None
    if not math.isfinite(rate) or rate <= 0 or rate > 1000:
        return None
    return rate


def get_video_frame_rate(stream: Mapping[str, Any]) -> Optional[float]:
    """Prefer average frame rate; fall back to the stream's nominal rate."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        rate = _parse_rate(stream.get(key))
        if rate is not None:
            return rate
    return None


def format_frame_rate(rate: Optional[float]) -> str:
    """Format FPS compactly for the Russian UI."""
    if rate is None:
        return "—"
    text = f"{rate:.3f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")
