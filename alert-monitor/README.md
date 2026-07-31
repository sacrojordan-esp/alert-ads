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

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml   # edit thresholds; NEVER commit real secrets
cp .env.example .env                 # optional; fill TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID
```

The config path can be overridden via `CONFIG_PATH`.

## Secrets + demo mode

The real Telegram token/chat do **not** exist in this PR. The monitor reads
`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` from the env vars named in `telegram.*_env`
(config). If either is unset, the monitor runs in **demo mode**: the message that would
be sent is **logged** instead of delivered to Telegram, and delivery is treated as a
success so the FSM / incident state still advances. This makes the daemon and cron
entry fully testable **without any secret**. Set real values in `.env` for actual
Telegram delivery (PR3 / e2e).

> Never commit a real token / chat id. `.env`, `config.yaml` (if it resolves secrets)
> and `monitor.db` / `*.db` are gitignored.

## Run (daemon, canonical)

```bash
.venv/bin/python main.py
```

Loads config, opens `monitor.db`, seeds the incident FSM from SQLite (so a restart does
not duplicate FIRED — AC #10), and starts an `APScheduler` `BlockingScheduler` running
`check()` every `poll_interval_minutes` with a random jitter. Ctrl-C / SIGTERM shuts
down cleanly and closes the store.

## Run (cron, alternative)

```bash
.venv/bin/python fetch_eval_notify.py   # one pipeline pass, exit 0
```

Suggested crontab entry (5-minute cadence; state is in SQLite so cron is safe across
runs, and `poll_interval_minutes` only documents intent):

```
*/5 * * * * cd /path/to/alert-monitor && .venv/bin/python fetch_eval_notify.py >> monitor.log 2>&1
```

## Logging / observability

Each check logs `check done: rows=N events=M duration=..s` (or a `failed_fetch` audit
when the target is unreachable / structure mismatches). Failures do not crash the
process; the next check re-attempts. A failed Telegram send is logged at error level
and does **not** advance `last_notified_at`, so the pending notification is re-attempted.

## Ops

- The SQLite database `monitor.db` is the single source of persisted state; it is never
  committed.
- Rollback = stop the process/cron and delete `monitor.db`.
- Thresholds live in the YAML config only (no redeploy to change them).
