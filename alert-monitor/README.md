# alert-monitor

Detached campaign-metric Telegram alert monitor.

A self-contained Python process that polls a server-rendered HTML fragment
(`/main-content`) served by a self-hosted Flask advertising dashboard, parses and
normalizes per-campaign metrics, evaluates configurable thresholds, tracks incident
state through a finite-state machine, and pushes **Telegram** alerts for FIRED and
REMINDER events. Incident recovery (cross-resolve) closes the incident silently in
the state machine without a RESOLVED notification.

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
cp config.example.yaml config.yaml   # edit thresholds / target; NEVER commit real secrets
# create .env with the REAL credential env-var names and values (optional)
```

The config path can be overridden via `CONFIG_PATH`.

## Secrets + env-var names + demo mode

The monitor reads the **env var names** declared in `telegram.bot_token_env` /
`telegram.chat_id_env` in the active config. On the local deployment (`config.yaml`)
these are:

- `TL_TOKEN` — the Telegram bot token.
- `CHAT_ID` — the Telegram chat id to deliver alerts to.

Put them in `.env` (gitignored, never committed):

```
TL_TOKEN=<your-bot-token>
CHAT_ID=<your-chat-id>
MONITOR_DB_PATH=/path/to/monitor.db   # optional override of the DB file
```

and export `CONFIG_PATH` pointing at the local config (or place `config.yaml` next to
the modules):

```bash
export CONFIG_PATH="$(pwd)/config.yaml"
```

If either `TL_TOKEN` or `CHAT_ID` is **unset** in the environment, the monitor runs in
**demo mode**: the message that would be sent is **logged** instead of delivered to
Telegram, and delivery is treated as a success so the FSM / incident state still
advances. This makes the daemon and cron entry fully testable **without any secret**.
Set the real values in `.env` (and have them loaded into the environment) for actual
Telegram delivery.

> Never commit a real token / chat id. `.env`, `config.yaml`, `monitor.db` / `*.db` and
> `tests/fixtures/live/*.html` are gitignored.

    ## Deploy with Docker / Docker Compose (recommended for 24/7)

    Keeping the monitor alive is best done with Docker Compose: a declared, version-controlled
    runtime that restarts the container automatically (on crash and on host boot) and keeps the
    SQLite state on a persistent volume (so incident state — and AC #10 — survive container
    restarts).

    ```bash
    # build + start (restart: unless-stopped keeps it awake)
    docker compose up -d --build

    # live logs
    docker compose logs -f

    # apply config.yaml threshold edits (config is mounted read-only; no rebuild)
    docker compose restart

    # stop (monitor.db on ./data survives)
    docker compose down

    # one-shot pass / smoke (cron-alternative)
    docker compose exec monitor python fetch_eval_notify.py
    ```

    Key points:
    - **State persists** on the host `./data` bind mount (`monitor.db`), so a `down`/`up` or a
      container crash does NOT lose incident state (no duplicate FIRED after restart).
    - **Secrets** come from `env_file: .env` (`TL_TOKEN`, `CHAT_ID`) — gitignored, never baked
      into the image. As a belt-and-suspenders backup, the compose also **mounts `./.env` at
      `/app/.env`** and `main.py` runs `load_dotenv()`, so credentials are picked up even if
      the compose `env_file` resolution differs across Docker hosts/versions.
    - **Thresholds** live in `config.yaml` which is mounted read-only at `/config/config.yaml`;
      edit it on the host and `docker compose restart` — no redeploy.
    - **Daemon vs cron**: the container runs `main.py` (APScheduler daemon) as CMD. The
      `fetch_eval_notify.py` one-shot is available via `docker compose exec`.
    - The image is stateless: only app code + `requirements.txt` are built in. `MONITOR_DB_PATH`
      is set in compose to `/app/data/monitor.db` so BOTH `main.py` and `fetch_eval_notify.py`
      write to the same persistent volume (consistency fix applied).

    **Pre-requisites**: `docker` + `docker compose` plugin; a host `config.yaml` (from
    `config.example.yaml`) and a `./data/` dir owned by UID 10001 (or use a named volume).

    > **Volume permissions (non-root)**: the container runs as UID 10001 (`monitor`). With a
    > host **bind mount** (`./data:/app/data`), the host `./data` dir must be writable by UID
    > 10001 or the app fails on first DB write with `sqlite3.OperationalError: unable to
    > open database file`. On the VPS, prepare it once with:
    >
    > ```bash
    > sudo mkdir -p data && sudo chown -R 10001:10001 data
    > ```
    >
    > (Named volumes avoid this entirely — Docker initializes them with the image's dir
    > ownership — but then the DB is inside the Docker volume, not directly on the host.)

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

## E2E verification procedure (against the real target)

Reachability smoke test:

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:5001/main-content
curl -s http://localhost:5001/main-content | head -c 500
```

Run one real pipeline pass (cron mode) against the live target, forcing demo mode by
leaving `TL_TOKEN`/`CHAT_ID` unset:

```bash
export CONFIG_PATH="$(pwd)/config.yaml"
export MONITOR_DB_PATH="$(pwd)/monitor.db"
.venv/bin/python fetch_eval_notify.py   # log shows rows=N events=M and DEMO messages
```

Synthetic incident (no token needed):

1. In the local `config.yaml`, temporarily lower a campaign's `cost_result_pen`
   threshold below the live value so a `cross-fire` occurs.
2. Run `fetch_eval_notify.py` again and confirm the log shows a DEMO `FIRED` event.
3. **Restore the threshold** to its original value (60 / 2.0 default) in `config.yaml`.
   Never leave modified thresholds in the config.

> **Live markup vs synthetic fixture.** The live `/main-content` differs from
> `tests/fixtures/main_content.html` in two ways, both of which the code already
> handles: the campaign header is `Campaña-` (trailing hyphen) and the grid carries a
> single mixed-currency `COSTE/RESULT` column (`$` for Facebook Ads, `S/` for TikTok
> Ads) instead of separate USD and `S/` columns. Header normalization strips the
> trailing punctuation (`parser.py:106-108`), the grid walk maps both header rows, and
> the normalizer tags and converts the mixed-currency column into
> `cost_result_usd`/`cost_result_pen` (`normalizer.py`).
>
> The remaining gap is test coverage, not a parser defect: the synthetic fixture is
> still closer to an older markup shape, so a full end-to-end pass against the live
> target has not been asserted in the suite. Treat the live smoke test above as a
> manual step after any dashboard markup change.
>
> **Docker note.** The monitor runs as its own container, so `localhost` inside it is
> not the host. When deploying alongside the dashboard on the same host, point
> `target.url` at the Docker bridge gateway (`http://172.17.0.1:5001/`) so the
> monitor keeps working when the host's public IP changes.
