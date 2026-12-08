"""Standby (backup-broadcast) scheduling for the low HLS tier.

A duty operator schedules, from /docs, a not-yet-published low segment number
``first`` and two consecutive standby TS segments are pulled from the local
HTTP origin. If, and only if:

  * BOTH standby segments are read successfully, and
  * the first replacement position has not been published yet
    (``edge <= first``),

the replacement is confirmed: low playlist entries ``first`` and
``first + 1`` point at the standby TS bytes, with an HLS discontinuity marker
on cut-in (before ``first``) and on cut-back (before ``first + 2``).

If either read fails, or the live edge reaches the first replacement position
before both segments are ready, the schedule is aborted and BOTH positions
keep playing the original program; the API response explains the reason.

The standby fetches happen on their own small worker pool while the low live
edge keeps advancing normally (serial or parallel fetches are both supported).
Only one schedule per round is accepted; ``reset()`` clears it and allows a new
schedule.

This module is framework-free (stdlib only), mirroring ``app/engine.py``.
"""
from __future__ import annotations

import logging
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .httputil import http_request, iso_now
from .media import (
    SEGMENT_COUNT,
    STANDBY_KEY,
    STANDBY_MARGIN,
    STANDBY_REPLACE_COUNT,
    TS_SYNC,
)

logger = logging.getLogger("hlsdrill.standby")


class StandbyError(RuntimeError):
    pass


# Terminal schedule states.
TERMINAL_STATES = ("confirmed", "aborted_read_failure", "aborted_position_published")


class StandbyManager:
    def __init__(
        self,
        origin_base_url: str,
        *,
        get_edge: Callable[[], int],
        emit_event: Callable[..., dict],
        fetch_timeout: float = 20.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.origin_base = origin_base_url.rstrip("/")
        self._get_edge = get_edge
        self._emit = emit_event
        self.fetch_timeout = fetch_timeout
        self.clock = clock

        self._lock = threading.RLock()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="standby-fetch")
        # One schedule per round.
        self.schedule: dict[str, Any] | None = None
        # Confirmed replacement lookup: low segment index -> standby bytes.
        self.store: dict[int, bytes] = {}
        # Actual origin GET attempts for standby segments in the current round.
        self.fetch_count = 0
        self.fetch_success = 0
        self.fetch_failure = 0

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def reset(self) -> None:
        """Forget the round's schedule, fetched bytes and counters."""
        with self._lock:
            self.schedule = None
            self.store.clear()
            self.fetch_count = 0
            self.fetch_success = 0
            self.fetch_failure = 0

    # -- scheduling ---------------------------------------------------------
    def schedule_replacement(
        self,
        first: int,
        *,
        fetch_mode: str = "parallel",
        delay_seconds: list[float] | tuple[float, ...] | None = None,
        fail_segment: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Prepare one two-segment standby replacement (one per round).

        ``delay_seconds`` optionally injects a client-side per-segment delay
        before issuing each origin GET (index 0 -> standby segment at ``first``,
        index 1 -> the one at ``first + 1``). ``fail_segment`` marks the
        replacement position whose standby read must be forced to fail; the
        standard way is arming an origin fault instead, but this keeps the
        drill self-contained as well.
        """
        first = int(first)
        if fetch_mode not in ("serial", "parallel"):
            raise StandbyError("fetch_mode must be 'serial' or 'parallel'")
        # Operator input validation, including the >=1 original segment margin.
        if not (0 <= first < SEGMENT_COUNT):
            raise StandbyError(f"first must be in [0, {SEGMENT_COUNT - 1}]")
        last = first + STANDBY_REPLACE_COUNT - 1
        if last >= SEGMENT_COUNT:
            raise StandbyError(
                f"replacement window [{first},{last + 1}) exceeds segment count {SEGMENT_COUNT}"
            )
        if first - STANDBY_MARGIN < 0 or (last + 1 + STANDBY_MARGIN) > SEGMENT_COUNT:
            raise StandbyError(
                "the two-segment replacement must keep at least one original "
                f"segment before and after: need first>={STANDBY_MARGIN} and "
                f"last+1<={SEGMENT_COUNT - 1 - STANDBY_MARGIN}, got first={first}"
            )

        with self._lock:
            # Only one schedule is accepted per round; reset clears it.
            if self.schedule is not None:
                raise StandbyError(
                    "one schedule per round: a schedule already exists "
                    f"(status={self.schedule['status']}); POST /api/reset to schedule again"
                )
            if self._get_edge() > first:
                raise StandbyError(
                    f"first replacement position {first} is already published "
                    f"(current edge={self._get_edge()}); choose a not-yet-published segment"
                )
            if fail_segment is not None and fail_segment not in (first, first + 1):
                raise StandbyError("fail_segment must be one of the two replacement positions")

            positions = [first, first + 1]
            delays = list(delay_seconds) if delay_seconds else [0.0, 0.0]
            if len(delays) != STANDBY_REPLACE_COUNT:
                raise StandbyError("delay_seconds must provide exactly two values")
            self.schedule = {
                "id": "sb-" + time.strftime("%H%M%S") + f"-{first:03d}",
                "status": "preparing",          # preparing|confirmed|aborted_*
                "first": first,
                "positions": positions,
                "fetch_mode": fetch_mode,
                "requested_delay_seconds": delays,
                "fail_segment": fail_segment,
                "note": str(note)[:200],
                "created_at": iso_now(self.clock()),
                "created_edge": self._get_edge(),
                "confirmed_at": None,
                "finished_at": None,
                "preparation_ms": None,
                "origin_fetch_count": 0,
                "abort_reason": None,
                "segments": [
                    {
                        "position": p,
                        "origin_uri": f"/{STANDBY_KEY}/seg_{p:03d}.ts",
                        "status": "pending",    # pending|fetching|ready|failed
                        "attempts": 0,
                        "bytes": 0,
                        "elapsed_ms": None,
                        "last_error": None,
                    }
                    for p in positions
                ],
            }
            plan = self.schedule

        self._emit(
            "standby_scheduled",
            f"standby replacement scheduled at positions {positions} "
            f"(mode={fetch_mode}, delays={delays}s)",
            schedule_id=plan["id"], first=first, positions=positions,
            fetch_mode=fetch_mode, edge=plan["created_edge"],
        )

        # The HTTP work runs on worker threads; the request thread waits for
        # completion so the /docs response already carries the verdict.
        t0 = time.monotonic()
        if fetch_mode == "parallel":
            futures = [
                self._pool.submit(self._fetch_standby, p, delays[k],
                                  fail_segment == p)
                for k, p in enumerate(positions)
            ]
            for fut in futures:
                fut.result()
        else:
            for k, p in enumerate(positions):
                self._fetch_standby(p, delays[k], fail_segment == p)
        preparation_ms = round((time.monotonic() - t0) * 1000, 1)

        return self._finalize(preparation_ms)

    def _fetch_standby(self, position: int, pre_delay_s: float, force_fail: bool) -> None:
        with self._lock:
            plan = self.schedule
            if plan is None or plan["status"] != "preparing":
                return
            seg = next(s for s in plan["segments"] if s["position"] == position)
            if seg["status"] == "fetching":
                return
            seg["status"] = "fetching"
            seg["attempts"] += 1
            self.fetch_count += 1
            plan["origin_fetch_count"] += 1
            attempt = seg["attempts"]
        url = f"{self.origin_base}/{STANDBY_KEY}/seg_{position:03d}.ts"
        self._emit(
            "standby_fetch_start",
            f"GET {STANDBY_KEY}/seg_{position:03d}.ts (attempt {attempt})",
            position=position, attempt=attempt, url=url,
        )
        if pre_delay_s > 0:
            time.sleep(float(pre_delay_s))
        t0 = time.monotonic()
        if force_fail:
            # Self-contained failure injection (the origin fault API is the
            # primary mechanism); simulate an origin read failure without any
            # network call so the fetch counter still reflects one attempt.
            status, raw = 599, b"forced standby read failure"
        else:
            status, raw = http_request(url, timeout=self.fetch_timeout)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)

        ok = (
            not force_fail
            and status == 200
            and bool(raw)
            and raw[0] == TS_SYNC
            and len(raw) % 188 == 0
        )
        with self._lock:
            plan = self.schedule
            if plan is None:
                return
            seg = next(s for s in plan["segments"] if s["position"] == position)
            seg["elapsed_ms"] = elapsed_ms
            if ok:
                seg["status"] = "ready"
                seg["bytes"] = len(raw)
                self.store[position] = raw
                self.fetch_success += 1
                self._emit(
                    "standby_fetch_ok",
                    f"standby seg {position} fetched: {len(raw)} bytes in {elapsed_ms}ms",
                    position=position, bytes=len(raw), elapsed_ms=elapsed_ms,
                )
            else:
                seg["status"] = "failed"
                err = "forced failure" if force_fail else (
                    f"HTTP {status}" if status != 200 else "bad TS payload"
                )
                seg["last_error"] = f"{err}: {raw[:120]!r}"[:300]
                self.fetch_failure += 1
                self._emit(
                    "standby_fetch_failed",
                    f"standby seg {position} read failed: {seg['last_error']}",
                    position=position, error=seg["last_error"], elapsed_ms=elapsed_ms,
                )

    def _finalize(self, preparation_ms: float) -> dict[str, Any]:
        """Confirm only when both segments are ready AND the cut-in position
        has not been published; otherwise abort and keep the original program.
        """
        with self._lock:
            plan = self.schedule
            assert plan is not None
            plan["preparation_ms"] = preparation_ms
            if plan["status"] != "preparing":
                # note_edge() may already have aborted this schedule because the
                # live edge published the cut-in position while fetches were in
                # flight. The later fetch completion must never overturn that.
                if plan["status"] == "aborted_position_published":
                    for p in plan["positions"]:
                        self.store.pop(p, None)
                return self.snapshot()
            failed = [s["position"] for s in plan["segments"] if s["status"] != "ready"]
            edge_now = self._get_edge()
            if failed:
                plan["status"] = "aborted_read_failure"
                plan["abort_reason"] = (
                    f"standby read failed at position(s) {failed}; both positions "
                    "keep playing the original program"
                )
            elif edge_now > plan["first"]:
                plan["status"] = "aborted_position_published"
                plan["abort_reason"] = (
                    f"first replacement position {plan['first']} was published "
                    f"before both standby segments were ready (edge={edge_now}); "
                    "both positions keep playing the original program"
                )
            else:
                plan["status"] = "confirmed"
                plan["confirmed_at"] = iso_now(self.clock())
            plan["finished_at"] = iso_now(self.clock())
            verdict = plan["status"]
            reason = plan["abort_reason"]
            first = plan["first"]
            # An aborted schedule must never serve standby bytes.
            if verdict != "confirmed":
                for p in plan["positions"]:
                    self.store.pop(p, None)
        if verdict == "confirmed":
            self._emit(
                "standby_confirmed",
                f"standby replacement CONFIRMED at positions {first},{first + 1} "
                f"(edge={edge_now}, preparation={preparation_ms}ms, "
                f"origin GETs={plan['origin_fetch_count']})",
                schedule_id=plan["id"], first=first, edge=edge_now,
                preparation_ms=preparation_ms,
                origin_fetch_count=plan["origin_fetch_count"],
            )
        else:
            self._emit(
                "standby_aborted",
                f"standby replacement ABORTED ({verdict}): {reason}",
                schedule_id=plan["id"], status=verdict, reason=reason, edge=edge_now,
                preparation_ms=preparation_ms,
            )
        return self.snapshot()

    # -- runtime checks driven by live progression --------------------------
    def note_edge(self, edge: int) -> None:
        """Called after every low advance.

        A still-preparing schedule whose cut-in position got published before
        both standby segments are ready must be aborted immediately (the live
        stream does not wait for the origin).
        """
        with self._lock:
            plan = self.schedule
            if plan is None or plan["status"] != "preparing":
                return
            if edge <= plan["first"]:
                return
            plan["status"] = "aborted_position_published"
            plan["abort_reason"] = (
                f"first replacement position {plan['first']} was published while "
                f"the standby segments were still being fetched (edge={edge}); "
                "both positions keep playing the original program"
            )
            plan["finished_at"] = iso_now(self.clock())
            for p in plan["positions"]:
                self.store.pop(p, None)
            reason = plan["abort_reason"]
            first = plan["first"]
        self._emit(
            "standby_aborted",
            f"standby replacement ABORTED (aborted_position_published): {reason}",
            schedule_id=plan["id"], status="aborted_position_published",
            reason=reason, edge=edge, first=first,
        )

    # -- playlist / delivery support ----------------------------------------
    def confirmed_positions(self) -> tuple[int, ...]:
        """Low segment indices currently replaced by standby TS bytes."""
        with self._lock:
            if self.schedule is None or self.schedule["status"] != "confirmed":
                return ()
            return tuple(self.schedule["positions"])

    def discontinuity_boundaries(self) -> tuple[int, ...]:
        """Program-grid indices carrying an EXT-X-DISCONTINUITY marker.

        Cut-in before ``first`` and cut-back before ``first + 2``; each
        boundary keeps a stable global discontinuity ordinal for as long as the
        confirmed schedule exists, even after the marker slides out of the
        three-segment window.
        """
        with self._lock:
            if self.schedule is None or self.schedule["status"] != "confirmed":
                return ()
            first = self.schedule["first"]
            return (first, first + STANDBY_REPLACE_COUNT)

    def is_replaced(self, index: int) -> bool:
        return index in self.store

    def serve_standby(self, index: int) -> bytes:
        with self._lock:
            data = self.store.get(index)
        if data is None:
            raise StandbyError(f"no standby segment stored for position {index}")
        return data

    # -- snapshot ------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            boundaries = self.discontinuity_boundaries()
            if self.schedule is None:
                return {
                    "status": "idle",
                    "schedule": None,
                    "confirmed_positions": [],
                    "discontinuity_boundaries": [],
                    "counters": {
                        "standby_fetch_count": self.fetch_count,
                        "standby_fetch_success": self.fetch_success,
                        "standby_fetch_failure": self.fetch_failure,
                    },
                }
            plan = self.schedule
            return {
                "status": plan["status"],
                "schedule": {
                    "id": plan["id"],
                    "status": plan["status"],
                    "first": plan["first"],
                    "positions": list(plan["positions"]),
                    "fetch_mode": plan["fetch_mode"],
                    "requested_delay_seconds": list(plan["requested_delay_seconds"]),
                    "note": plan["note"],
                    "created_at": plan["created_at"],
                    "created_edge": plan["created_edge"],
                    "confirmed_at": plan["confirmed_at"],
                    "finished_at": plan["finished_at"],
                    "preparation_duration_ms": plan["preparation_ms"],
                    "origin_fetch_count": plan["origin_fetch_count"],
                    "abort_reason": plan["abort_reason"],
                    "segments": [dict(s) for s in plan["segments"]],
                },
                "confirmed_positions": list(self.confirmed_positions()),
                "discontinuity_boundaries": list(boundaries),
                "counters": {
                    "standby_fetch_count": self.fetch_count,
                    "standby_fetch_success": self.fetch_success,
                    "standby_fetch_failure": self.fetch_failure,
                },
            }
