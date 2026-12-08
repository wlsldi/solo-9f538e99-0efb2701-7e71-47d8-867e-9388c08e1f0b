"""Unit checks for the standby backup feed: replacement URIs, discontinuity
ordinals, sequence stability when markers slide out of the window, and the
standby state machine (confirm / read-failure abort / missed cut-in).

Stdlib only (the engine/standby core has no FastAPI dependency).

Run:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from app.media import SEGMENT_DURATION, SEGMENT_COUNT
from app.playlists import parse_media_window, render_media_playlist
from app.standby import StandbyManager

REPO_ROOT = Path(__file__).resolve().parent.parent
MEDIA_DIR = REPO_ROOT / "media"


class _OriginHandler(BaseHTTPRequestHandler):
    """Tiny origin serving the committed standby/low TS with optional faults."""

    faults: dict[int, str] = {}          # position -> "error" | "delay:<secs>"
    hits: dict[int, int] = {}

    def log_message(self, *args: Any) -> None:  # silence
        pass

    def do_GET(self) -> None:  # noqa: N802
        path = self.path
        # /standby/seg_NNN.ts
        try:
            name = path.rsplit("/", 1)[-1]
            index = int(name[4:7])
            rendition = path.strip("/").split("/", 1)[0]
        except (ValueError, IndexError):
            self.send_response(404)
            self.end_headers()
            return
        _OriginHandler.hits[index] = _OriginHandler.hits.get(index, 0) + 1
        kind = _OriginHandler.faults.get(index)
        if kind == "error":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"injected failure")
            return
        if kind and kind.startswith("delay:"):
            import time as _time
            _time.sleep(float(kind.split(":", 1)[1]))
        target = MEDIA_DIR / rendition / f"seg_{index:03d}.ts"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Origin:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _OriginHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_Origin":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def events() -> list[dict]:
    return []


class PlaylistDiscontinuityTests(unittest.TestCase):
    def _playlist(self, edge: int):
        return render_media_playlist(
            "low", edge=edge, segment_duration=SEGMENT_DURATION,
            replaced_positions=[4, 5], discontinuity_boundaries=[4, 6],
        )

    @staticmethod
    def _marker_count(text: str) -> int:
        # Count standalone EXT-X-DISCONTINUITY lines, excluding the
        # EXT-X-DISCONTINUITY-SEQUENCE header.
        return sum(1 for line in text.splitlines() if line == "#EXT-X-DISCONTINUITY")

    def test_markers_and_standby_uris_inside_window(self):
        text = self._playlist(6)  # window [3,6)
        parsed = parse_media_window(text)
        self.assertEqual(parsed["sequence"], 3)
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:0", text)
        self.assertEqual(
            parsed["uris"],
            ["segments/low/seg_003.ts", "segments/standby/seg_004.ts",
             "segments/standby/seg_005.ts"],
        )
        # Exactly one in-window marker (cut-in before 4; cut-back boundary 6
        # is outside the window).
        self.assertEqual(self._marker_count(text), 1)

    def test_ordinal_stays_stable_when_marker_slides_out(self):
        # edge 7 -> window [4,7): the cut-in marker left, DISCONTINUITY-SEQUENCE
        # must now be 1 so seg4 keeps discontinuity sequence number 1.
        text7 = self._playlist(7)
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:1", text7)
        parsed = parse_media_window(text7)
        self.assertEqual(parsed["sequence"], 4)
        self.assertEqual(
            parsed["uris"],
            ["segments/standby/seg_004.ts", "segments/standby/seg_005.ts",
             "segments/low/seg_006.ts"],
        )
        # Both boundaries (4 and 6) are now inside window [4,7): cut-in marker
        # before seg4 and cut-back marker before seg6.
        self.assertEqual(self._marker_count(text7), 2)

        # edge 8 -> window [5,8): seg4 and the cut-in marker left; seg5 keeps
        # ordinal 1 and only the cut-back marker before seg6 remains.
        text8 = self._playlist(8)
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:1", text8)
        self.assertEqual(self._marker_count(text8), 1)
        parsed8 = parse_media_window(text8)
        self.assertEqual(
            parsed8["uris"],
            ["segments/standby/seg_005.ts", "segments/low/seg_006.ts",
             "segments/low/seg_007.ts"],
        )

    def test_no_discontinuity_header_without_schedule(self):
        text = render_media_playlist("low", edge=5, segment_duration=SEGMENT_DURATION)
        self.assertNotIn("DISCONTINUITY", text)
        parsed = parse_media_window(text)
        self.assertTrue(all(u.startswith("segments/low/") for u in parsed["uris"]))


class StandbyManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        _OriginHandler.faults = {}
        _OriginHandler.hits = {}
        self._origin = _Origin()
        self._origin.__enter__()
        self.edge = 0
        self.manager = StandbyManager(
            self._origin.base, get_edge=lambda: self.edge,
            emit_event=lambda *a, **k: {},
        )

    def tearDown(self) -> None:
        self.manager.close()
        self._origin.__exit__()

    def test_confirmed_replacement_fetches_two_and_serves_standby(self):
        snap = self.manager.schedule_replacement(4)
        self.assertEqual(snap["status"], "confirmed")
        self.assertEqual(snap["schedule"]["origin_fetch_count"], 2)
        self.assertEqual(snap["confirmed_positions"], [4, 5])
        self.assertEqual(snap["discontinuity_boundaries"], [4, 6])
        expected = (MEDIA_DIR / "standby" / "seg_004.ts").read_bytes()
        self.assertEqual(self.manager.serve_standby(4), expected)
        self.assertTrue(self.manager.is_replaced(5))
        self.assertFalse(self.manager.is_replaced(3))

    def test_one_schedule_per_round_until_reset(self):
        self.manager.schedule_replacement(4)
        with self.assertRaises(Exception):
            self.manager.schedule_replacement(6)
        self.manager.reset()
        # A fresh round accepts a new schedule.
        snap = self.manager.schedule_replacement(6)
        self.assertEqual(snap["status"], "confirmed")

    def test_margin_validation(self):
        with self.assertRaises(Exception):
            self.manager.schedule_replacement(0)   # no original segment before
        with self.assertRaises(Exception):
            self.manager.schedule_replacement(SEGMENT_COUNT - 1)  # no room after

    def test_read_failure_aborts_and_keeps_original(self):
        _OriginHandler.faults[5] = "error"
        snap = self.manager.schedule_replacement(4)
        self.assertEqual(snap["status"], "aborted_read_failure")
        self.assertIn("5", snap["schedule"]["abort_reason"])
        self.assertEqual(snap["confirmed_positions"], [])
        self.assertFalse(self.manager.is_replaced(4))
        self.assertFalse(self.manager.is_replaced(5))
        # One real GET attempt per segment regardless of failure.
        self.assertEqual(snap["counters"]["standby_fetch_count"], 2)
        self.assertEqual(snap["counters"]["standby_fetch_failure"], 1)

    def test_missed_cut_in_aborts_when_edge_publishes_first(self):
        _OriginHandler.faults[4] = "delay:1.5"
        result: dict = {}
        t = threading.Thread(
            target=lambda: result.update(self.manager.schedule_replacement(4, fetch_mode="serial")))
        t.start()
        # Live keeps advancing and publishes position 4 before fetches finish.
        self.edge = 5
        self.manager.note_edge(self.edge)
        t.join(timeout=5)
        self.assertEqual(result["status"], "aborted_position_published")
        self.assertEqual(result["confirmed_positions"], [])
        self.assertFalse(self.manager.is_replaced(4))

    def test_serial_and_parallel_both_return_preparation_metrics(self):
        s_serial = self.manager.schedule_replacement(2, fetch_mode="serial")
        self.assertEqual(s_serial["schedule"]["fetch_mode"], "serial")
        self.assertIsNotNone(s_serial["schedule"]["preparation_duration_ms"])
        self.manager.reset()
        s_parallel = self.manager.schedule_replacement(2, fetch_mode="parallel")
        self.assertEqual(s_parallel["status"], "confirmed")
        self.assertEqual(s_parallel["schedule"]["origin_fetch_count"], 2)


if __name__ == "__main__":
    unittest.main()
