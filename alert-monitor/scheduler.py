"""APScheduler wiring + per-check exception isolation for the alert monitor.

Design contract (design.md §5.1/§5.3, spec §Requirement "Polling with interval and
jitter" / "HTTP fetch"):
- ``build_daemon(run_check, *, interval_minutes, jitter_seconds) -> BlockingScheduler``
  builds a ``BlockingScheduler`` with a single ``interval`` job; a manual
  ``uniform(0, jitter_seconds)`` sleep runs before each check so the jitter is explicit
  and testable; the job runs ``run_check_safe(run_check)`` guarded by
  ``max_instances=1``, ``coalesce=True``, ``misfire_grace_time=600``.
- ``run_check_safe(run_check) -> bool`` wraps ``run_check()`` in ``try/except Exception``,
  logs the traceback at error level, and returns whether the check succeeded. A single
  bad check never kills the daemon process (design §5.3).
"""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timezone
from typing import Callable, Optional

try:
    from apscheduler.schedulers.blocking import BlockingScheduler
except ImportError:  # pragma: no cover - surfaced clearly at call time
    BlockingScheduler = None  # type: ignore[assignment]

log = logging.getLogger(__name__)


def run_check_safe(run_check: Callable[[], None]) -> bool:
    """Run ``run_check`` guarding per-check exceptions.

    Returns ``True`` if the check ran without raising; ``False`` if it raised
    (the traceback is logged at error level and the process keeps running).
    """
    try:
        run_check()
        return True
    except Exception:  # noqa: BLE001 - one bad check must not kill the daemon
        log.exception("run_check raised an exception; check is being skipped")
        return False


def build_daemon(
    run_check: Callable[[], None],
    *,
    interval_minutes: int,
    jitter_seconds: int,
) -> "BlockingScheduler":
    """Build a ``BlockingScheduler`` running ``run_check`` every interval with jitter.

    The jitter is implemented as a manual ``uniform(0, jitter_seconds)`` sleep before
    each check (explicit and deterministic to test), so no two checks fire at a fixed
    identical cadence (spec). The job is guarded by ``max_instances=1``,
    ``coalesce=True`` and ``misfire_grace_time=600``.
    """
    if BlockingScheduler is None:  # pragma: no cover - dependency missing
        raise ImportError("APScheduler is not installed; cannot build the daemon")

    scheduler = BlockingScheduler()

    def _job() -> None:
        delay = random.uniform(0, jitter_seconds)
        log.debug("jitter sleep=%.2fs before check", delay)
        time.sleep(delay)
        run_check_safe(run_check)

    scheduler.add_job(
        _job,
        "interval",
        minutes=max(int(interval_minutes), 1),
        next_run_time=datetime.now(timezone.utc),  # fire first check immediately on start
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )
    return scheduler
