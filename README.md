# alert-ads

A read-only watchdog for advertising dashboards. It polls the dashboard you already
have, evaluates your own thresholds against it, and pushes a Telegram alert the moment
a campaign starts burning money — or stops earning it.

No SDK to integrate, no dashboard to replace, no access to the ad platform's API. If a
number is visible on a screen, this can watch it.

---

## The problem

Ad budgets do not fail loudly. A campaign drifts over its cost-per-result target on a
Friday night, nobody opens the panel until Monday, and the week's margin is gone. The
data was always there — the panel had it the whole time. What was missing was someone
looking at it every five minutes and telling the right person when something crossed a
line.

That is the entire job of this project: it is the person who looks at the dashboard
every five minutes, so your team only looks when there is something to do.

## What it does

1. Fetches the dashboard's campaign table on a schedule (default: every 5 minutes).
2. Parses each campaign row: cost per result, ROAS, currency, active/inactive state.
3. Evaluates them against **your** thresholds, per campaign, from a config file.
4. Sends a Telegram message naming the campaign, the metric and the actual value.
5. Remembers what it already told you, so it does not tell you again.

## Why it is not "just a Telegram bot"

Most alerting scripts work once and get muted within a week. Four things make the
difference between a demo and something someone leaves installed for six months:

**1. A connector, not an integration.** It reads the rendered dashboard page. That means
it works with the panel you already pay for or already built, including the ones with no
API, no webhooks and no export.

**2. Rules that belong to the operator, not to the code.** Thresholds live in YAML. A
client changes "alert me above 60 soles" to "above 45" without a redeploy and without
touching Python.

**3. Anti-noise, in three parts.** This is the actual engineering:

- It fires when an incident **starts**, not on every poll.
- It repeats a reminder on its own cadence (default hourly), not every five minutes.
- It stays quiet once resolved, and it will not re-alert while the value oscillates
  around the threshold — that is hysteresis, and it is why the alerts stay credible.

**4. State that survives restarts.** Incidents are persisted in SQLite and re-seeded
into the state machine at startup, so restarting the process never re-fires everything
you already acknowledged. Every write is a compare-and-swap, so a stale in-memory view
cannot silently overwrite a newer incident.

The same four parts are what make it reusable elsewhere — see
[Reusing it for other dashboards](#reusing-it-for-other-dashboards).

## Quick start

### Docker (recommended)

```bash
cd alert-monitor
cp .env.example .env          # then fill TL_TOKEN and CHAT_ID
cp config.example.yaml config.yaml   # then set target.url and your thresholds
docker compose up -d --build
```

The container is stateless: `config.yaml` is mounted read-only, state lives in
`./data/monitor.db`, and `restart: unless-stopped` brings it back after a reboot.

> **Running next to the dashboard on the same host?** Inside the container,
> `localhost` is the container itself. Point `target.url` at the Docker bridge
> gateway instead (`http://172.17.0.1:5001/`). That also survives the host's public
> IP changing, which is the failure mode that silently killed this monitor once.

### Locally, without Docker

```bash
cd alert-monitor
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env
cp config.example.yaml config.yaml
.venv/bin/python main.py
```

**Demo mode.** If `TL_TOKEN` / `CHAT_ID` are unset, every message is logged instead of
sent and treated as delivered. You can exercise the whole pipeline without a bot.

**One-shot mode.** `fetch_eval_notify.py` runs a single fetch-evaluate-notify pass and
exits — useful for cron, or to test a config change.

## Configuration

Everything lives in `config.yaml` (gitignored; `config.example.yaml` is the committed
template). Secrets are never in it — only the *names* of the environment variables that
hold them.

| Key | What it controls |
| --- | --- |
| `target.url`, `target.source.html_url` | Dashboard base URL and the HTML fragment holding the table |
| `poll_interval_minutes`, `jitter_seconds` | Cadence, plus random spread so instances do not sync up |
| `http.timeout_seconds`, `retries`, `backoff_base_seconds` | Fetch timeout and exponential backoff |
| `telegram.bot_token_env`, `chat_id_env` | **Names** of the env vars holding the bot token and chat id |
| `rules.default` | Default `cost_result_pen` and `roas` thresholds and directions |
| `rules.campaigns` | Per-campaign overrides, merged over the defaults per metric |
| `rules.reminder_interval_minutes` | How often to repeat a reminder while an incident persists |
| `rules.resolve_factor` | Hysteresis band that decides when an incident is considered resolved |

Thresholds are validated at startup and the process exits with code `2` on a bad
config, rather than running half-configured.

## How one check runs

```
fetch ──parse──normalize──store──evaluate──transition──notify──persist
```

| Module | Responsibility |
| --- | --- |
| `scheduler.py` | Interval schedule, jitter, single-flight, misfire grace, per-check exception isolation |
| `fetcher.py` | HTTP GET with timeout, bounded retries, exponential backoff |
| `parser.py` | Two-row header and rowspan-aware grid walk into one row per campaign |
| `normalizer.py` | Decimal-comma parsing, currency tagging, conversion into cost per result and ROAS |
| `rules.py` | Effective rule resolution, threshold classification, hysteresis band |
| `fsm.py` | Pure state machine: `OK` → `FIRED` (→ reminder) → `OK` |
| `store.py` | SQLite snapshots, failed fetches, incident state with compare-and-swap |
| `notifier.py` | Telegram send with retry; an accepted-but-rejected API reply is not retried |
| `config.py` | YAML loading and validation, fail-fast |
| `main.py` | Wiring, signal handling, demo mode |

Behavior worth knowing:

- **A failed fetch evaluates nothing.** The failure is recorded and the last known
  incident state is left alone. The system never invents data.
- **A failed send does not advance the reminder clock**, so the next check retries it.
- **Resolution is silent by design** — you get told when something breaks, not when it
  recovers.
- **Inactive campaigns never alert**, and a ROAS of exactly `0` is treated as missing
  data rather than as a catastrophic collapse.

## Reusing it for other dashboards

The engine knows nothing about advertising. It knows about *values crossing thresholds
and people who need to hear about it*. Change the connector and the rules, and it is a
different product:

| If the client has… | It becomes… |
| --- | --- |
| an e-commerce panel | alert when stock drops below X or margin collapses |
| a billing panel | alert when today's collections fall behind expectation |
| an uptime or metrics API | alert when a service stops responding or latency climbs |
| a tenders portal | alert when an opportunity matching a profile appears |
| a forecast sheet or report | alert when a number leaves its expected range |
| an ad dashboard | alert on cost per result and ROAS — what this ships with |

## Tests

```bash
cd alert-monitor && python -m pytest -q
```

77 tests across 7 files, behavior-first. They pin the parts that are easy to get subtly
wrong: fire-once semantics, reminder cadence, hysteresis, silent close, no duplicate
`FIRED` after a restart, compare-and-swap insert/update/stale-reject, per-campaign
override merging, fail-fast validation, rowspan account propagation, mixed-currency
conversion, and Telegram retry versus non-retry on an API-level rejection.

## Known limitations

These are real and worth stating plainly:

- **It depends on the dashboard's rendered markup.** If the provider reshapes the
  table, the connector needs adjusting. That is maintenance, not breakage.
- **There is no liveness alert.** If the monitor stops being able to read data, it says
  nothing — silence is ambiguous. This is the most important missing feature, and the
  cheapest to add: alert on absence of data.
- **Currency conversion uses a fixed rate**, not a live feed, so cross-currency cost
  figures are approximations.
- **The synthetic test fixture lags the live markup.** Both known markup differences are
  handled in code, but the end-to-end pass against a live target is a manual step, not
  an automated test.
- **Alerting is Telegram-only**, and delivery is best-effort with retries rather than a
  guaranteed queue.
- **It does not report or visualize anything.** It watches what you already have; it is
  not a replacement for a dashboard.

## Layout

```
alert-monitor/          the service: flat Python modules, Dockerfile, compose, tests
openspec/changes/       the specification the service was built against
```

The service was specified before it was written — acceptance criteria, design
trade-offs and a task breakdown live under `openspec/`, which is why the behavior above
can be described precisely instead of roughly.
