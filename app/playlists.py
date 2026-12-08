"""HLS playlist rendering.

The master playlist is the single entry point. In the healthy state it lists
both variant playlists. The high variant is only published while the high
tier has fully fetched every segment of the low tier's latest-three window
(the engine decides ``healthy``/``dropped``).

Both media playlists are rendered from the SAME window indices, the same
segment duration and the same program-time epoch, so the windows opened from
one master are guaranteed consistent.
"""
from __future__ import annotations

import math
from typing import Iterable

from .media import RENDITIONS, WINDOW_SIZE, iso_for_program_time, window_indices

MASTER_PATH = "/hls/master.m3u8"
LOW_PLAYLIST_PATH = "/hls/low.m3u8"
HIGH_PLAYLIST_PATH = "/hls/high.m3u8"
STANDBY_PLAYLIST_PATH = "/hls/standby.m3u8"


def _extinf(duration: float) -> str:
    # HLS EXTINF values are decimal seconds; keep three decimals.
    return f"#EXTINF:{duration:.3f},"


def render_master(*, edge: int, status: str, drop_reason: str | None = None,
                  missing: Iterable[int] = (),
                  standby_listed: bool = False) -> str:
    """Render the master (main) playlist.

    The low variant is always present because the low progression is the
    control clock and never faults. The high variant line is included only when
    the high tier completely covers the current low last-3 window. While the
    high tier is dropped it exits the master entirely (an explicit drill
    signal; details live in /api/state).

    The independent standby backup variant is listed only while a standby
    replacement is confirmed.
    """
    win_start, win_end = window_indices(edge, WINDOW_SIZE)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f"# Drill: edge={edge} window=[{win_start},{win_end}) high={status}",
    ]
    if status == "dropped":
        miss = ",".join(str(i) for i in missing) or "-"
        lines.append(f"# Drill: high variant EXITED (missing=[{miss}] "
                     f"reason={drop_reason or 'incomplete_window'})")
    # Low first: a default HLS client lands on the healthy tier.
    low = RENDITIONS["low"]
    lines.append(
        f'#EXT-X-STREAM-INF:BANDWIDTH={low.bandwidth},'
        f'RESOLUTION={low.resolution},NAME="{low.label}"'
    )
    lines.append("low.m3u8")
    if status == "healthy":
        high = RENDITIONS["high"]
        lines.append(
            f'#EXT-X-STREAM-INF:BANDWIDTH={high.bandwidth},'
            f'RESOLUTION={high.resolution},NAME="{high.label}"'
        )
        lines.append("high.m3u8")
    if standby_listed:
        lines.append(
            f'#EXT-X-STREAM-INF:BANDWIDTH={low.bandwidth},'
            f'RESOLUTION={low.resolution},NAME="standby-backup"'
        )
        lines.append("standby.m3u8")
        lines.append("# Drill: standby backup feed active (two-segment replacement)")
    return "\n".join(lines) + "\n"


def _segment_uri(index: int, rendition: str, replaced: Iterable[int]) -> str:
    """Relative URI for a low-grid segment inside the low/standby playlist.

    Replaced positions serve the standby TS via the standby segment endpoint;
    every other position keeps the original low program.
    """
    replaced_set = set(replaced)
    rend = "standby" if index in replaced_set else rendition
    return f"segments/{rend}/seg_{index:03d}.ts"


def render_media_playlist(rendition: str, *, edge: int,
                         segment_duration: float,
                         window_size: int = WINDOW_SIZE,
                         replaced_positions: Iterable[int] = (),
                         discontinuity_boundaries: Iterable[int] = (),
                         drill_label: str | None = None) -> str:
    """Render a variant media playlist for the current shared window.

    ``replaced_positions`` are low-grid indices whose bytes come from the
    standby feed (their URI points at the standby segment endpoint).
    ``discontinuity_boundaries`` are low-grid indices that must be preceded by
    ``#EXT-X-DISCONTINUITY``; the playlist-level
    ``#EXT-X-DISCONTINUITY-SEQUENCE`` is derived from the boundary ordinals so
    that, once a marker slides out of the window, the segments still listed
    keep the same discontinuity sequence numbers.
    """
    if rendition not in RENDITIONS:
        raise ValueError(f"unknown rendition {rendition!r}")
    replaced_set = set(replaced_positions)
    boundaries = sorted(discontinuity_boundaries)
    start, end = window_indices(edge, window_size)
    target = max(1, int(math.ceil(segment_duration - 1e-9)))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target}",
        f"#EXT-X-MEDIA-SEQUENCE:{start}",
        f"#EXT-X-PROGRAM-DATE-TIME:{iso_for_program_time(start * segment_duration)}",
        f"# Drill: rendition={drill_label or rendition} window=[{start},{end}) "
        f"program_time=[{start * segment_duration:.1f}s,"
        f"{end * segment_duration:.1f}s)",
    ]
    if boundaries:
        # Stable global ordinals: boundary b is the (b's rank)-th
        # discontinuity of the stream; the first segment in this window starts
        # at the ordinal equal to the number of boundaries at or before it.
        ordinal_at_start = sum(1 for b in boundaries if b <= start)
        lines.append(f"#EXT-X-DISCONTINUITY-SEQUENCE:{ordinal_at_start}")
        lines.append(
            "# Drill: discontinuity ordinals cut-in="
            + ",".join(str(b) for b in boundaries)
        )
    for index in range(start, end):
        if index in boundaries:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.append(_extinf(segment_duration))
        lines.append(_segment_uri(index, rendition, replaced_set))
    # The drill is a manually advanced live edge, so no ENDLIST (sliding window).
    return "\n".join(lines) + "\n"


def parse_media_window(text: str) -> dict:
    """Tiny parser used by verification: extract sequence + segment URIs + PDT."""
    sequence = None
    pdt = None
    uris: list[str] = []
    durations: list[float] = []
    pending_dur: float | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            sequence = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            pdt = line.split(":", 1)[1]
        elif line.startswith("#EXTINF:"):
            pending_dur = float(line.split(":", 1)[1].rstrip(","))
        elif line and not line.startswith("#"):
            uris.append(line)
            if pending_dur is not None:
                durations.append(pending_dur)
                pending_dur = None
    return {"sequence": sequence, "pdt": pdt, "uris": uris, "durations": durations}
