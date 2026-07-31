"""HTTP fetch of the /main-content fragment with timeout, retries, backoff.

Design contract (design.md §2/§3, spec §Requirement "HTTP fetch"):
- ``FetchResult`` frozen dataclass;
- ``fetch_html(url, *, timeout, retries, backoff_base_seconds)`` uses httpx;
- retries on connection error / timeout / server error (>= 500) up to ``retries``
  with exponential backoff ``base * 2^attempt``;
- a non-2xx status records a failed result (not an exception);
- returns a structured ``FetchResult`` with ``http_status``, ``attempts``,
  ``error``, ``ok``.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

try:
    import httpx
except ImportError:  # pragma: no cover - import error surfaced clearly at call time
    httpx = None  # type: ignore[assignment]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FetchResult:
    """Structured outcome of a single ``fetch_html`` call."""

    ok: bool
    html: str | None
    http_status: int | None
    error: str | None
    attempts: int
    check_ts: str


def _utc_now_ms() -> str:
    """ISO-8601 UTC timestamp with millisecond precision (e.g. ...Z)."""
    return (
        datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def _backoff(attempt: int, base: float) -> float:
    """Exponential backoff ``base * 2^attempt`` (first retry pauses ``base``)."""
    return base * (2**attempt)


def fetch_html(
    url: str,
    *,
    timeout: int,
    retries: int,
    backoff_base_seconds: float,
) -> FetchResult:
    """GET ``url`` with bounded retries and exponential backoff.

    Retries on connection errors, timeouts, and HTTP server errors (>= 500). A
    non-2xx status returns a failed ``FetchResult`` without raising. On success
    returns ``ok=True`` with the HTML body.
    """
    if httpx is None:  # pragma: no cover - dependency missing
        return FetchResult(
            ok=False,
            html=None,
            http_status=None,
            error="httpx is not installed",
            attempts=1,
            check_ts=_utc_now_ms(),
        )

    request_id = uuid.uuid4().hex[:8]
    attempts = 0
    last_error: str | None = None
    last_status: int | None = None
    body: str | None = None
    ok = False

    try:
        client = httpx.Client(timeout=httpx.Timeout(timeout))
    except Exception as exc:  # pragma: no cover - httpx client construction
        return FetchResult(
            ok=False,
            html=None,
            http_status=None,
            error=f"failed to create httpx client: {exc}",
            attempts=1,
            check_ts=_utc_now_ms(),
        )

    max_attempts = retries + 1
    with client:
        for attempt in range(max_attempts):
            attempts += 1
            try:
                resp = client.get(url)
                last_status = resp.status_code
                if resp.status_code >= 500:
                    last_error = f"HTTP {resp.status_code} server error"
                elif resp.is_success:
                    ok = True
                    body = resp.text
                    break
                else:
                    # 4xx / client error: do not treat as retryable.
                    last_error = f"non-2xx HTTP status {resp.status_code}"
                    break
            except httpx.TimeoutException as exc:
                last_error = f"timeout on attempt {attempts}: {exc}"
                log.debug("request_id=%s attempt=%d timeout", request_id, attempts)
            except httpx.HTTPError as exc:
                last_error = f"http error on attempt {attempts}: {exc}"
                log.debug("request_id=%s attempt=%d http error", request_id, attempts)
            except Exception as exc:  # pragma: no cover - defensive
                last_error = f"unexpected error on attempt {attempts}: {exc}"
                log.debug("request_id=%s attempt=%d unexpected error", request_id, attempts)

            if not ok and attempt < max_attempts - 1:
                delay = _backoff(attempt, backoff_base_seconds)
                log.debug(
                    "request_id=%s retrying in %.2fs (attempt %d/%d)",
                    request_id,
                    delay,
                    attempts,
                    max_attempts,
                )
                time.sleep(delay)

    check_ts = _utc_now_ms()
    if ok:
        assert body is not None
        return FetchResult(
            ok=True,
            html=body,
            http_status=last_status,
            error=None,
            attempts=attempts,
            check_ts=check_ts,
        )

    return FetchResult(
        ok=False,
        html=None,
        http_status=last_status,
        error=last_error or "unknown fetch failure",
        attempts=attempts,
        check_ts=check_ts,
    )
