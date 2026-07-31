# alert-monitor

Detached campaign-metric Telegram alert monitor.

A self-contained Python process that polls a server-rendered HTML fragment
(`/main-content`) served by a self-hosted Flask advertising dashboard, parses and
normalizes per-campaign metrics, evaluates configurable thresholds, tracks incident
state through a finite-state machine, and pushes **Telegram** alerts for FIRED,
REMINDER, and RESOLVED events.

The monitor is fully external: it only performs an anonymous HTTP GET of
`/main-content` on the configured poll cadence. It does **not** modify, restart, or
depend on the Flask application.

> **Skeleton.** This README is the initial scaffold and is expanded as the monitor
> is built. Setup, run (daemon/cron), configuration, and operations guidance will be
> documented in full in later milestones.

## Requirements

- Python `>= 3.10`
- Dependencies in `requirements.txt` (exact `==` pins)

## Project layout

- `main.py` — daemon entrypoint (APScheduler loop).
- `fetch_eval_notify.py` — cron entrypoint (one pipeline pass).
- `config.py` — load + validate YAML config; fail fast.
- `fetcher.py` — HTTP fetch with timeout / retries / backoff.
- `parser.py` — BeautifulSoup → raw per-campaign rows.
- `normalizer.py` — raw rows → canonical normalized metrics.
- `store.py` — SQLite persistence (snapshots, failures, incident state).
- `rules.py` — effective-threshold resolution + evaluation.
- `fsm.py` — pure incident state machine.
- `notifier.py` — Telegram Bot API sender.
- `scheduler.py` — APScheduler wiring + per-check exception isolation.
- `config.example.yaml`, `.env.example`, `.gitignore`, `requirements.txt`, `README.md`.
- `tests/` — pytest unit tests + synthetic fixtures.
