"""Cron-entrypoint: one full pipeline pass for the campaign-metric alert monitor.

Design contract (design.md §0/§8 step 10, spec §7): ``run_once()`` performs exactly one
pipeline pass reusing the same components as ``main.py`` (config / fetch / parse /
normalize / store / evaluate / fsm / notify) and then exits. State lives in SQLite
(``monitor.db``), so the cron-driven cadence is safe across runs: the incident FSM,
dedup timestamps, and reminder cadence all survive between crons.

The intended cadence is ``*/5 * * * *`` (see README). Here ``poll_interval_minutes`` in
the config only documents the intended cadence; the scheduler is system cron.

Usage:
    python fetch_eval_notify.py            # runs one check, exits 0
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from config import load_config
from main import check, _resolve_credentials
from store import Store

log = logging.getLogger(__name__)


def run_once() -> None:
    """Execute a single pipeline pass and log its outcome (never raises)."""
    cfg = load_config()
    store = Store(os.environ.get("MONITOR_DB_PATH", "monitor.db"))
    try:
        bot_token, chat_id = _resolve_credentials(cfg)
        report = check(store, cfg, bot_token=bot_token, chat_id=chat_id)
        if report.failed_fetch:
            log.error(
                "cron pass done: failed_fetch=%s rows=0 events=0 duration=%.2fs",
                report.failed_fetch,
                report.duration,
            )
        else:
            mode = " (demo mode)" if report.demo else ""
            log.info(
                "cron pass done: rows=%d events=%d duration=%.2fs%s",
                report.rows,
                report.events,
                report.duration,
                mode,
            )
    finally:
        store.close()


def main(argv: Optional[list[str]] = None) -> int:
    """Entrypoint: run one pass and return exit code (0 always for a completed pass)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run_once()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
