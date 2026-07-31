"""Daemon bootstrap + full pipeline check for the campaign-metric alert monitor.

Design contract (design.md §2/§5.2/§5.3, spec §7, §8):
- ``main()``: load+validate config, init ``Store``, build pipeline components, load
  persisted incidents to seed the FSM, then start a ``BlockingScheduler`` daemon. Clean
  Ctrl-C / SIGTERM shutdown closes the store.
- ``check(store, cfg, *, bot_token, chat_id)`` replicates design §5.2 ``check()``:
  fetch -> (fail -> ``record_failed_fetch``, no eval) -> parse (fail ->
  ``record_failed_fetch``) -> normalize -> ``insert_snapshots`` -> evaluate per rule ->
  ``transition`` -> on non-NONE event notify; only on ``SendResult.ok`` advance
  ``touch_last_notified`` (REMINDER increments reminders) and
  ``compare_and_swap_incident``; on send failure log and do NOT advance the timestamp
  (re-attempt next check).

**Demo mode (no secrets):** in this PR the real Telegram token/chat do NOT exist.
``main()`` reads ``TELEGRAM_BOT_TOKEN`` / ``TELEGRAM_CHAT_ID`` from env (names from
config). If either is absent, ``check`` runs in **demo mode**: it logs the message that
would be sent without calling Telegram, and treats the delivery as a success so the
FSM/state advances and the daemon is fully testable offline. See README.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Optional

from config import AppConfig, load_config, CONFIG_PATH_ENV
from fetcher import fetch_html
from fsm import (
    EVENT_NONE,
    IncidentKey,
    IncidentState,
    transition,
)
from normalizer import normalize_rows
from notifier import format_message, send_telegram
from parser import ParseError, default_selectors, parse_rows
from rules import evaluate
from scheduler import build_daemon
from store import Store

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional dev convenience
    load_dotenv = None

# Load secrets from a local ``.env`` file (gitignored) when present, so running
# ``python main.py`` directly (or a container image with the file mounted at CWD) picks
# up TL_TOKEN / CHAT_ID without manual env exporting.
#
# ``override=True`` is intentional: in the compose deploy the container's environment may
# already carry TL_TOKEN/CHAT_ID injected by ``env_file`` — possibly as EMPTY strings
# (which os.environ.get() then treats as missing, forcing demo mode). The mounted
# ``.env`` at /app/.env holds the real values; overriding ensures they always win so the
# monitor never silently falls into demo mode. Harmless when no ``.env`` is present.
if load_dotenv is not None:
    load_dotenv(override=True)

try:
    from apscheduler.schedulers.blocking import BlockingScheduler
except ImportError:  # pragma: no cover - surfaced by build_daemon at call time
    BlockingScheduler = None  # type: ignore[assignment]

log = logging.getLogger(__name__)


@dataclass
class Report:
    """Outcome of one full pipeline ``check`` (for logging / cron exit)."""

    rows: int = 0
    events: int = 0
    failed_fetch: Optional[str] = None
    demo: bool = False
    duration: float = 0.0


def _utc_now_ms() -> str:
    return (
        datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def _metric_currency(metric: str) -> Optional[str]:
    """Human currency tag used in notifications per metric key."""
    if metric == "cost_result_pen":
        return "PEN"
    if metric == "cost_result_usd":
        return "USD"
    return None  # ROAS has no currency


def check(
    store: Store,
    cfg: AppConfig,
    *,
    bot_token: str,
    chat_id: str,
) -> Report:
    """Run one full pipeline pass (design §5.2). Never raises on data/fetch/notify.

    ``bot_token``/``chat_id`` are the resolved credentials; if either is empty the run is
    in **demo mode** (message logged, delivery treated as success).
    """
    start = time.monotonic()
    demo = not (bot_token and chat_id)
    url = cfg.target_url.rstrip("/") + "/" + cfg.html_url.lstrip("/")

    # --- fetch (fail -> record_failed_fetch, no eval) ---
    result = fetch_html(
        url,
        timeout=cfg.http.timeout_seconds,
        retries=cfg.http.retries,
        backoff_base_seconds=cfg.http.backoff_base_seconds,
    )
    if not result.ok:
        store.record_failed_fetch(
            error=result.error or "fetch failed",
            http_status=result.http_status,
            attempts=result.attempts,
        )
        report = Report(failed_fetch=result.error, demo=demo)
        report.duration = time.monotonic() - start
        return report

    # --- parse (fail -> record_failed_fetch, no eval) ---
    try:
        raw_rows = parse_rows(result.html or "", default_selectors())
    except ParseError as exc:
        store.record_failed_fetch(error=f"parse: {exc}", http_status=result.http_status, attempts=result.attempts)
        report = Report(failed_fetch=f"parse: {exc}", demo=demo)
        report.duration = time.monotonic() - start
        return report

    # --- normalize -> persist snapshots ---
    metrics = normalize_rows(raw_rows, check_ts=result.check_ts)
    store.insert_snapshots(metrics)

    # --- load current incident state (seed FSM for this check) ---
    incidents: Dict[IncidentKey, IncidentState] = store.load_incidents()

    events = 0
    now = _utc_now_ms()
    for eval_ in evaluate(metrics, cfg):
        key = IncidentKey(campaign=eval_.campaign, metric=eval_.metric, rule_id=eval_.metric)
        state = incidents.get(key) or IncidentState(state="OK")
        event, next_state = transition(
            state, eval_, now=now, reminder_interval_minutes=cfg.reminder_interval_minutes
        )

        if event.kind == EVENT_NONE:
            store.compare_and_swap_incident(key, state, next_state)
            continue

        # An actionable event: notify (with the per-metric currency tag).
        if event.kind != EVENT_NONE and event.currency is None:
            event = dataclasses.replace(event, currency=_metric_currency(event.metric))

        # Demo mode: log what would be sent; treat as success so state advances.
        if demo:
            log.info(
                "DEMO (no TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID) would send [%s]:\n%s",
                event.kind,
                format_message(event),
            )
            ok = True
        else:
            res = send_telegram(
                event,
                bot_token=bot_token,
                chat_id=chat_id,
                timeout=cfg.http.timeout_seconds,
                retries=cfg.http.retries,
                backoff_base_seconds=cfg.http.backoff_base_seconds,
            )
            ok = res.ok
            if not ok:
                log.error(
                    "notify failed for %s (attempts=%d, status=%s, err=%s); will re-attempt next check; NOT advancing last_notified_at",
                    key,
                    res.attempts,
                    res.http_status,
                    res.error,
                )

        if ok:
            events += 1
            store.touch_last_notified(
                key,
                now,
                increments_reminders=(event.kind == "REMINDER"),
            )
            store.compare_and_swap_incident(key, state, next_state)
        # else: do NOT advance last_notified_at and do NOT persist the candidate state,
        # so the next check re-attempts the pending notification.

    report = Report(rows=len(raw_rows), events=events, demo=demo)
    report.duration = time.monotonic() - start
    return report


def _resolve_credentials(cfg: AppConfig) -> tuple[str, str]:
    """Read token/chat from env (names from config). Empty strings mean demo mode.

    Defensive fallback: if the configured env-var name is absent from the process
    environment, but the canonical ``TL_TOKEN`` / ``CHAT_ID`` names are present (the
    ones the Docker compose deploy injects via ``env_file``), use those. This
    prevents a silent demo-mode fall-through when a ``config.yaml`` copied from
    ``config.example.yaml`` still declares the legacy default names
    (``TELEGRAM_BOT_TOKEN`` / ``TELEGRAM_CHAT_ID``) instead of the deploy names.
    """
    token_env = cfg.telegram.bot_token_env or "TELEGRAM_BOT_TOKEN"
    chat_env = cfg.telegram.chat_id_env or "TELEGRAM_CHAT_ID"
    token = os.environ.get(token_env, "")
    chat = os.environ.get(chat_env, "")
    if not token:
        token = os.environ.get("TL_TOKEN", "")
    if not chat:
        chat = os.environ.get("CHAT_ID", "")
    return token, chat

def main(argv: Optional[list[str]] = None) -> None:
    """Daemon bootstrap: load config, init store, wire pipeline, start scheduler."""
    cfg = load_config()
    # Resolve the SQLite path consistently with the cron entrypoint: honor
    # ``MONITOR_DB_PATH`` so the container volume persistence works for the daemon too
    # (AC #10: incident state must survive restarts / container restarts).
    db_path = os.environ.get("MONITOR_DB_PATH", "monitor.db")
    store = Store(db_path)
    bot_token, chat_id = _resolve_credentials(cfg)
    if not (bot_token and chat_id):
        log.warning(
            "DEMO MODE: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set; messages will be "
            "logged instead of sent. Set them (or use .env) for real delivery."
        )

    def _run() -> None:
        report = check(store, cfg, bot_token=bot_token, chat_id=chat_id)
        if report.failed_fetch:
            log.error(
                "check done: failed_fetch=%s rows=0 events=0 duration=%.2fs",
                report.failed_fetch,
                report.duration,
            )
        else:
            mode = " (demo mode)" if report.demo else ""
            log.info(
                "check done: rows=%d events=%d duration=%.2fs%s",
                report.rows,
                report.events,
                report.duration,
                mode,
            )

    holder: dict[str, Optional["BlockingScheduler"]] = {"scheduler": None}

    def _stop(_signum, _frame) -> None:
        log.info("shutdown signal received; closing store and stopping daemon")
        sched = holder["scheduler"]
        if sched is not None:
            try:
                sched.shutdown(wait=False)
            except Exception:  # noqa: BLE001 - scheduler may already be stopped
                pass

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    try:
        scheduler = build_daemon(
            _run,
            interval_minutes=cfg.poll_interval_minutes,
            jitter_seconds=cfg.jitter_seconds,
        )
        holder["scheduler"] = scheduler
        log.info(
            "Alert monitor daemon started (interval=%d min, jitter=%ds)",
            cfg.poll_interval_minutes,
            cfg.jitter_seconds,
        )
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        pass  # graceful shutdown handled in finally
    finally:
        store.close()
        log.info("Alert monitor daemon stopped; store closed")


if __name__ == "__main__":
    main()
