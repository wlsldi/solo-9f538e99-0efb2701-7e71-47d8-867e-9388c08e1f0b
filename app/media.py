"""Shared program/media constants for the HLS drill.

This module is intentionally dependency-free (standard library only) so the
state-machine engine and the offline verification harness can import it without
FastAPI installed.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict

# ---- Program timeline -------------------------------------------------------
# Both renditions use segment boundaries on the SAME program-time grid:
# segment i of either tier covers [i * SEGMENT_DURATION, (i + 1) * D).
SEGMENT_COUNT = 12
SEGMENT_DURATION: float = 2.0  # seconds per TS segment (both tiers aligned 1:1)
WINDOW_SIZE = 3  # "low tier's most recent three segments" reference window

# Fixed program origin used for #EXT-X-PROGRAM-DATE-TIME so the two variant
# playlists carry identical wall-clock program timelines.
PROGRAM_EPOCH_ISO = "2026-12-07T00:00:00+00:00"

# ---- Renditions -------------------------------------------------------------
@dataclass(frozen=True)
class Rendition:
    key: str
    label: str
    bandwidth: int  # bits/s advertised in the master playlist
    width: int
    height: int
    # Target TS file size in bytes (the generator pads TS packets to this).
    target_bytes: int

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}"


RENDITIONS: Dict[str, Rendition] = {
    "low": Rendition(
        key="low",
        label="low-360p",
        bandwidth=600_000,
        width=640,
        height=360,
        target_bytes=150_000,  # ~600 kbps * 2 s
    ),
    "high": Rendition(
        key="high",
        label="high-720p",
        bandwidth=2_400_000,
        width=1280,
        height=720,
        target_bytes=600_000,  # ~2.4 Mbps * 2 s
    ),
}
RENDITION_ORDER = ("low", "high")

# ---- Standby (backup) rendition ---------------------------------------------
# The independent standby feed is a third TS set served by the same local HTTP
# origin. It backs up the LOW tier only: a confirmed schedule replaces two low
# playlist entries with standby TS segments. It is intentionally kept OUT of
# RENDITIONS so the existing two-tier drill behaviour is untouched.
STANDBY_KEY = "standby"
STANDBY_RENDITION = Rendition(
    key=STANDBY_KEY,
    label="standby-backup",
    bandwidth=600_000,      # same bitrate class as the low tier it replaces
    width=640,
    height=360,
    target_bytes=150_000,
)
# How many original low segments must remain on each side of the two-segment
# replacement window (one before the cut-in, one after the cut-back).
STANDBY_MARGIN = 1
STANDBY_REPLACE_COUNT = 2

TS_PACKET_SIZE = 188
TS_SYNC = 0x47
PID_PAT = 0x0000
PID_PMT = 0x1000
PID_MEDIA = 0x0100
PID_NULL = 0x1FFF


def seg_name(rendition: str, index: int) -> str:
    return f"seg_{index:03d}.ts"


def seg_relpath(rendition: str, index: int) -> str:
    return f"{rendition}/{seg_name(rendition, index)}"


def window_indices(edge: int, size: int = WINDOW_SIZE) -> tuple[int, int]:
    """Return (start, end_exclusive) low-segment indices for the current window.

    ``edge`` is the number of low segments already advanced/published.
    Before ``size`` advances the window clamps to what exists ([0, edge)).
    """
    if edge <= 0:
        return (0, 0)
    start = max(0, edge - size)
    return (start, edge)


def load_manifest(media_dir: str | Path) -> Dict[str, Any] | None:
    path = Path(media_dir) / "manifest.json"
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def iso_for_program_time(seconds: float) -> str:
    """Render an ISO-8601 UTC timestamp for a point on the program timeline."""
    from datetime import datetime, timedelta, timezone

    epoch = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
    return (epoch + timedelta(seconds=seconds)).isoformat()
