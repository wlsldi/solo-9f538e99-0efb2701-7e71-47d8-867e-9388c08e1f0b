"""Shared stdlib HTTP/time helpers for the drill engine and standby scheduler.

Kept in its own module so ``app.engine`` and ``app.standby`` can share the
exact same HTTP client and timestamp formatting without a circular import.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

logger = logging.getLogger("hlsdrill.http")


def iso_now(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds")


def http_request(url: str, *, method: str = "GET", body: dict | None = None,
                 timeout: float = 15.0) -> tuple[int, bytes]:
    """Minimal stdlib HTTP client. Returns (status, raw_bytes)."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": "hls-drill/1.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (drill origin)
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() if exc.fp else b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Transport-level failure (connection reset / timeout) is represented
        # as status 0 so callers count it as a read failure.
        logger.warning("HTTP %s %s failed: %s", method, url, exc)
        return 0, str(exc).encode("utf-8")
