# Campaign Metric Alerts Specification

## Purpose

An operator of advertising campaigns monitors a set of campaigns through a
self-hosted Flask dashboard (`http://177.7.32.52:5001/`, Werkzeug). The
dashboard renders a table of per-campaign metrics, including **cost/result**
(exposed in both USD `$` and PEN `S/`) and **ROAS**. Today the operator must
open the page manually and watch the numbers to know when a campaign exceeds
its cost target or drops below a healthy ROAS.

This change introduces a **detached, independent monitor** that:

- polls the server-rendered HTML fragment `/main-content` (the same fragment
  the dashboard frontend already refreshes via htmx every 30s);
- normalizes and persists the metrics locally;
- evaluates configurable per-campaign thresholds; and
- pushes **Telegram** alerts on threshold crossings (FIRED) and periodic
  reminders while a violation persists (REMINDER). When the metric returns
  inside the threshold the incident closes to **OK silently** — resolved
  messages are disabled by product decision, so no RESOLVED notification is
  sent.

The monitor is fully external: it **does not modify, restart, or depend on** the
head of the Flask application. Its only interaction with the dashboard is an
anonymous HTTP GET of `/main-content` on the configured poll cadence.

This specification defines the **WHAT** (required behavior and contracts) that
must be true after the change is implemented, independently of any particular
code layout. Implementation details such as exact module filenames, library
calls, and UI choices are illustrative where given; the contractual requirements
below are normative.

---

## Scope note and domain inference

The proposal does not declare a `Capabilities` section. Based on the proposal's
"Impact / affected areas" and the decision constraints, the affected domain is
**`campaign-metric-alerts`** (the new external monitor system). This is the sole
domain in scope for this change. The monitor introduces new, self-contained
behavior; no pre-existing canonical spec exists for this domain, so this change
spec is a **full specification** for the domain.

The monitor is a greenfield process. It owns the following new artifacts:

- a Python-based polling pipeline (module layout per §1);
- an SQLite state store (§2);
- a YAML threshold/config file (§3);
- an incident finite-state machine (§4);
- an HTML parser contract (§5);
- a Telegram notifier contract (§6); and
- deployment/configuration guidance (§7).

---

## Requirements

### Requirement: Independent external monitoring (isolation)

The system MUST operate as a completely independent monitor that does not modify,
restart, deploy, or otherwise alter the Flask dashboard application at
`http://177.7.32.52:5001/`. The monitor MUST obtain all data exclusively by
fetching the server-rendered HTML fragment at `/main-content` via HTTP and MUST
NOT call any internal dashboard API, MUST NOT write to the dashboard's database,
and MUST NOT use a headless browser (Playwright) for the MVP.

#### Scenario: Monitor never touches the dashboard application

- GIVEN a running monitor and the user's self-hosted Flask dashboard
- WHEN the monitor executes any poll
- THEN the only interaction with the dashboard is a single HTTP GET of
  `/main-content` on each check
- AND no dashboard source file, configuration, process, or database is modified
- AND no browser-automation engine (e.g. Playwright) is launched

### Requirement: Polling with interval and jitter

The system MUST poll the `/main-content` fragment on a configured interval with
a default of 5 minutes, and MUST add a randomized jitter delay to each scheduled
check to avoid lock-step cadence. The monitor MUST support both a long-running
daemon (in-process scheduler) and a cron-driven execution mode.

#### Scenario: Default 5-minute poll with jitter

- GIVEN a monitor started with no explicit override for polling
- WHEN the scheduler triggers a check
- THEN the check runs at the 5-minute cadence plus a randomized jitter offset
  bounded by the configured `jitter_seconds`
- AND no two scheduled checks fire at a fixed identical interval without jitter

### Requirement: HTTP fetch with timeout and retries

The system MUST fetch `/main-content` over HTTP with a configurable timeout and
MUST apply a bounded number of retries with exponential backoff when the fetch
fails (connection error, timeout, or server error). On a non-2xx HTTP status the
system MUST record a failed snapshot and MUST NOT evaluate thresholds against
stale or missing data for that check without explicit handling.

#### Scenario: Transient fetch failure is retried and not evaluated

- GIVEN the dashboard returns an HTTP 500 on the first attempt
- WHEN the fetcher retries within the configured retry budget
- THEN the fetch is retried with exponential backoff
- AND if all retries fail, a failed snapshot is persisted with an error marker
- AND no threshold evaluation or alert is emitted for that check

### Requirement: HTML parsing contract for `/main-content`

The system MUST parse the server-rendered HTML fragment served at
`/main-content` using an HTML parser (e.g. BeautifulSoup). The parser MUST
produce a canonical row-per-campaign record containing the fields defined in
§5 (campaign name, account, metrics, status, raw text). The parser selectors
MUST be anchored to the currently observed structural/class markers and MUST be
maintained in a single, documented location because HTML-snippet structure is
brittle and may change.

#### Scenario: Parse the observed table structure

- GIVEN a `/main-content` fragment with the observed `<table>` structure — a
  TWO-LEVEL header (row 1: group cells `Campaña-`/`Cuenta`/`Importe`/`ROAS`/
  `REVISION`/`NOTAS` with `rowspan=2`, plus `FACEBOOK`/`SHOPIFY` with
  `colspan=2`; row 2: `RESULT`/`C/R` sub-columns), `<td class="cuenta-cell">`
  with `rowspan`, and a `roas-bajo` marker class on ROAS cells
- AND the `C/R` sub-column under FACEBOOK is the cost/result column, while the
  `C/R` under SHOPIFY is a different derived metric and MUST be ignored
- AND an OFF campaign row is signalled by the `inactive-row` CSS class on any
  cell of the row (the old `td.estado-cell` status column is gone from the page)
- WHEN the parser ingests the fragment
- THEN it emits one canonical record per child row, propagating the account
  across `rowspan`-merged Cuenta cells
- AND each record carries campaign, account, the per-metric numeric values
  (cost/result, ROAS, Importe) with currency tags, and the row status derived
  from the `inactive-row` marker

### Requirement: Value normalization (currency, decimals, rowspan)

The system MUST normalize parsed numeric values so they are directly comparable
with configured thresholds, applying the following rules:

- **Comma decimals**: values such as `$ 2,78` or `S/ 60,34` MUST be parsed to
  the numerics `2.78` and `60.34` (comma as decimal separator; the dot, when
  present, MUST be treated as grouping separator or handled according to the
  locale formatting actually emitted).
- **Currency tagging**: each cost value MUST be tagged with its currency label
  (`$` → USD, `S/` → PEN) as parsed from the cell text.
- **PEN conversion**: a cost expressed in USD MUST be converted to PEN using the
  fixed rate `$ × 3.5 = S/` before threshold evaluation when the governing rule
  is expressed in PEN (the default).
- **Rowspan account propagation**: when the "Cuenta" column uses `rowspan`, the
  account value MUST be applied to all child metric rows in the group.

#### Scenario: Convert a comma-decimal USD cost to PEN

- GIVEN a cost/result cell rendered as `$ 10,89`
- WHEN the value is parsed and normalized
- THEN it becomes the numeric `10.89` tagged as USD
- AND its PEN equivalent is computed as `10.89 × 3.5 = 38.115` for threshold
  comparison against a PEN-configured rule

#### Scenario: Propagate the account across a rowspan group

- GIVEN a `<td class="cuenta-cell">` with `rowspan="3"` followed by three child
  metric rows
- WHEN the parser produces canonical records
- THEN the same account value is attached to all three child rows

### Requirement: Snapshot persistence to SQLite

The system MUST persist each successfully normalized check to a SQLite
`metric_snapshots` table (schema in §2). The system MUST retain the normalized
value, currency, campaign, metric, raw text, and the check timestamp. Persisting
snapshots serves auditability and feeds the incident state machine.

#### Scenario: A successful check is persisted

- GIVEN a parsed and normalized set of campaign rows for a check
- WHEN the store commits the check
- THEN one row is written to `metric_snapshots` per campaign/metric with the
  normalized value, currency, campaign, metric key, raw text, and the check time

### Requirement: Threshold configuration via file (no code edits)

The system MUST read all thresholds and behavior parameters from a **config
file** (YAML), not from source code. The config MUST support global defaults
(`rules.default`) and per-campaign overrides (`rules.campaigns.<name>`). Changing
a threshold MUST require only an edit to the config file with **no code change
and no redeploy**. The config file MUST be file-only for the MVP; there is no
runtime `config` table in SQLite and no public config API.

#### Scenario: Override a campaign threshold without code changes

- GIVEN a config file containing `rules.default.cost_result_pen: { threshold: 60, direction: "above" }`
- WHEN the operator adds
  `rules.campaigns."Mi Campaña".cost_result_pen: { threshold: 45, direction: "above" }`
  and restarts/reloads the monitor
- THEN the campaign "Mi Campaña" is evaluated against `45` while all other
  campaigns continue to use the default `60`
- AND no source code was changed and no redeploy was performed

### Requirement: Incident finite-state machine per campaign/metric/rule

The system MUST track a per-rule incident state (per campaign + metric + rule_id)
through the states and transitions defined in §4, specifically
`OK → FIRED → (RESOLVED transient) → OK`. `RESOLVED` persists **only as an
internal machine state**; no RESOLVED event or message is emitted. The state
machine MUST guarantee:

- dedup: no duplicate FIRED on consecutive in-threshold checks;
- cooldown: no reminder more often than the configured reminder cadence; and
- silent close: a resolved incident transitions FIRED → OK with **no
  notification** (resolved messages are disabled by product decision).

#### Scenario: No duplicate FIRED on consecutive violating checks

- GIVEN a campaign/metric is FIRED after crossing the threshold on check N
- WHEN check N+1 also shows the value above the threshold
- THEN no second FIRED alert is sent for that rule (dedup on consecutive checks)
- AND the incident remains in FIRED state

### Requirement: Reminder cadence while a violation persists

While an incident remains FIRED, the system MUST send a REMINDER notification at
most once per configured reminder interval (default ~1 hour) and MUST NOT send a
notification on every 5-minute check. Reminders MUST continue periodically as
long as the violation persists.

#### Scenario: Reminder repeats at cadence, not every check

- GIVEN a FIRED incident whose last notification was at time T0
- WHEN 20 minutes elapse with the value still above threshold
- THEN no reminder is sent (interval not yet elapsed)
- WHEN 1 hour (the configured reminder cadence) has elapsed since T0
- THEN a single REMINDER is sent and `last_notified_at` is updated

### Requirement: Hysteresis with two levels

The system MUST apply two-level hysteresis per metric (fire level vs resolve
level) so that a FIRED incident only resolves after the metric returns **below
the lower resolve level**, not merely below the fire level, avoiding flapping.
Default behavior: cost/result resolves when it falls back below the resolve
level; ROAS resolves when it rises back above the resolve level. Separate
`resolve_factor` / explicit resolve levels are configurable.

#### Scenario: Value between fire and resolve levels does not resolve

- GIVEN a cost/result incident FIRED above the fire level (e.g. fire at 60)
- WHEN the value drops to 62 (still above 60 but at/above the resolve band)
- THEN the incident stays FIRED
- AND no message is emitted (hysteresis band)
- AND the incident only closes to OK (silently) when the value drops below the
  resolve level

### Requirement: Telegram notifications for FIRED and REMINDER

The system MUST send Telegram Bot API messages for the two notification event
types — FIRED (threshold crossing) and REMINDER (persistent violation) — using a
bot token and chat id read from environment variables. RESOLVED messages were
removed by product decision: the incident closes to OK silently and emits no
notification. The message formats and the send-failure handling MUST follow §6.
Sends MUST be tracked in SQLite (`last_notified_at`) so failures can be retried
and idempotency is maintained.

#### Scenario: A FIRED alert is delivered to Telegram

- GIVEN a campaign whose normalized cost/result crosses above the configured
  threshold
- WHEN the state machine transitions OK → FIRED
- THEN a FIRED message (per the §6 template) is sent to the configured chat
- AND the send is recorded in SQLite with the notification timestamp

### Requirement: Incident state survives process restart

The system MUST restore incident state (OK/FIRED/RESOLVED) and notification
timestamps from SQLite when the process restarts, so that a restart does not
re-fire an already-FIRED incident, does not emit stale resolution bookkeeping
(resolved messages are disabled by product decision), and does not reset
reminder cadence incorrectly.

#### Scenario: Restart does not duplicate alerts

- GIVEN a FIRED incident persisted in SQLite with a known `last_notified_at`
- WHEN the monitor process is stopped and restarted
- THEN the incident is reloaded in FIRED state with its timestamps preserved
- AND no duplicate FIRED is emitted
- AND the next REMINDER is only due after the remainder of the reminder cadence
  has elapsed

---

## Detailed contracts (reference for implementation)

### 1. Component / module architecture

The following modules are the normative decomposition of the monitor into
single-responsibility units. Data flows in a one-way pipeline per check.

**Module layout (proposed):**

| Module | Responsibility |
| --- | --- |
| `config` | Load and validate the YAML config file; expose typed access to `target`, `http`, `telegram`, and `rules`; fail fast on invalid/missing required fields. |
| `fetcher` | HTTP GET of `source.html_url` (`/main-content`) using `httpx`/`requests`; applies timeout, retry budget, and exponential backoff; returns the raw HTML fragment and request metadata or a structured fetch error. |
| `parser` | Parse the `/main-content` HTML with BeautifulSoup per the §5 contract; produce raw per-row records (campaign, account, per-metric cell text, raw HTML/row). Enforce structural validation; fail fast (log + flagged snapshot) on unexpected structure rather than silently emitting bad data. |
| `normalizer` | Convert raw row records into canonical numeric metrics: parse comma decimals, tag currency, apply `$ × 3.5 → S/` conversion, propagate rowspan accounts; output normalized campaign metrics. |
| `store` | Thin SQLite persistence wrapper over the §2 schema; write snapshots, read/write incident state and notification timestamps; thread-safe for the single-process MVP. |
| `rules_engine` / `threshold` | Given normalized metrics and the loaded `rules`, evaluate each campaign/metric against its effective threshold (default or override) with the correct direction (`above` for cost/result, `below` for ROAS); emit an evaluation result (within / cross-fire / in-hysteresis) per rule. |
| `fsm` / `incident` | Pure logic for the §4 state machine: maintain per-rule state, apply hysteresis, cooldown, dedup, and reminder cadence; emit discrete events (`FIRED`, `REMINDER`, `NONE`) to be notified. |
| `notifier` / `telegram` | Send Telegram Bot API messages per §6; read `TL_TOKEN` and `CHAT_ID` from env (the canonical deploy names injected by `compose.yaml` via `env_file: .env`; `main.py` also accepts the legacy `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` names as a defensive fallback); handle send failures (retry); report success/failure so the store can update `last_notified_at`. |
| `scheduler` | Drive the pipeline on the configured cadence with jitter (APScheduler in daemon mode, or a trivial loop for cron mode); catch per-check exceptions so one bad check does not kill the process. |

**Data-flow pipeline per check:**

```
            ┌─────────────────────────────────────────────────────────────┐
            │  SCHEDULER → trigger at poll_interval_minutes + jitter      │
            └──────────────────────────────┬──────────────────────────────┘
                                           ▼
            ┌─────────────────────────────────────────────────────────────┐
            │  FETCHER → GET {source.html_url}  (timeout, retries,        │
            │             exponential backoff)                            │
            └──────────────────────────────┬──────────────────────────────┘
                                           ▼
            ┌─────────────────────────────────────────────────────────────┐
            │  PARSER → BeautifulSoup → raw rows (campaign, account,      │
            │            metric cell text, status, raw)                   │
            └──────────────────────────────┬──────────────────────────────┘
                                           ▼
            ┌─────────────────────────────────────────────────────────────┐
            │  NORMALIZER → canonical metrics  (comma decimals,           │
            │               currency tag, $ × 3.5 → S/, rowspan)          │
            └──────────────────────────────┬──────────────────────────────┘
                                           ▼
            ┌─────────────────────────────────────────────────────────────┐
            │  STORE → persist metric_snapshots                           │
            └──────────────────────────────┬──────────────────────────────┘
                                           ▼
            ┌─────────────────────────────────────────────────────────────┐
            │  RULES_ENGINE → per-rule evaluation vs config thresholds    │
            └──────────────────────────────┬──────────────────────────────┘
                                           ▼
            ┌─────────────────────────────────────────────────────────────┐
            │  FSM / INCIDENT → OK→FIRED→OK (silent close on resolve),      │
            │                  cooldown, hysteresis, dedup, reminders       │
            └------------------┬──────────────────────────────────────────┘
                               ▼
            ┌─────────────────────────────────────────────────────────────┐
            │  NOTIFIER (Telegram) → send + record last_notified_at       │
            └─────────────────────────────────────────────────────────────┘
```

### 2. SQLite schema

One SQLite database file owned by the monitor (e.g. `monitor.db`), created and
migrated by the monitor at startup. The schema MUST include the tables below.
The `config` table is **not** required because config is file-only for MVP;
if present it MUST be empty/optional and MUST NOT be the source of truth.

```sql
-- metric_snapshots: one row per campaign/metric per successful check.
CREATE TABLE IF NOT EXISTS metric_snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign        TEXT    NOT NULL,               -- canonical campaign name
    account         TEXT,                           -- account (Cuenta), may be NULL
    metric          TEXT    NOT NULL,               -- 'cost_result_usd' | 'cost_result_pen' | 'roas'
    value_normalized REAL   NOT NULL,               -- normalized numeric (USD or PEN as tagged; PEN after conversion where applicable)
    currency        TEXT    NOT NULL,               -- 'USD' | 'PEN' | NULL for ROAS
    raw             TEXT,                           -- original cell text / raw row
    check_ts        TEXT    NOT NULL                -- ISO-8601 UTC timestamp of the check (e.g. '2026-07-31T12:00:00.000Z')
);

CREATE INDEX IF NOT EXISTS idx_snapshots_campaign_ts
    ON metric_snapshots (campaign, check_ts);
CREATE INDEX IF NOT EXISTS idx_snapshots_metric_ts
    ON metric_snapshots (metric, check_ts);

-- failed_fetches: audit of failed checks (helpful, optional for MVP but cheap).
CREATE TABLE IF NOT EXISTS failed_fetches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    check_ts    TEXT NOT NULL,
    error       TEXT,
    http_status INTEGER,
    attempts    INTEGER NOT NULL DEFAULT 0
);

-- incident_state: current FSM state per campaign+metric+rule.
CREATE TABLE IF NOT EXISTS incident_state (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign          TEXT    NOT NULL,
    metric            TEXT    NOT NULL,             -- 'cost_result_pen' | 'roas'
    rule_id           TEXT    NOT NULL,             -- human rule key, e.g. 'cost_result_pen' | 'roas'
    state             TEXT    NOT NULL,             -- 'OK' | 'FIRED' | 'RESOLVED'
    fired_at          TEXT,                         -- ISO-8601 UTC, set on OK→FIRED
    resolved_at       TEXT,                         -- ISO-8601 UTC, set on transition to RESOLVED
    last_notified_at  TEXT,                         -- last successful Telegram send time
    reminders_sent    INTEGER NOT NULL DEFAULT 0,   -- count of reminders in current incident
    fire_level        REAL,                         -- snapshot of effective fire threshold at fire time (optional)
    resolve_level     REAL,                         -- snapshot of effective resolve level at fire time (optional)
    updated_at        TEXT NOT NULL,                -- ISO-8601 UTC last write
    UNIQUE (campaign, rule_id, metric)
);
```

- `metric_snapshots.id`, `incident_state.id`: `INTEGER PRIMARY KEY AUTOINCREMENT`.
- `value_normalized`, `fire_level`, `resolve_level`, thresholds: `REAL`.
- Timestamps: stored as `TEXT` ISO-8601 UTC with millisecond precision for
  unambiguous ordering and easy serialization.
- `incident_state` has a uniqueness constraint on `(campaign, rule_id, metric)`
  so there is exactly one incident row per rule.
- Read/write access is single-threaded for the MVP; a `BEGIN IMMEDIATE` transaction
  wraps any read-modify-write of `incident_state` to keep it atomic.

### 3. Config file format (YAML)

The thresholds and behavior live in a YAML file (default path e.g.
`config.yaml` next to the module, overridable via env `CONFIG_PATH`). Fields:

- `target`:
  - `url`: base dashboard URL, e.g. `"http://177.7.32.52:5001/"`.
  - `source.html_url`: the fragment to scrape: `"/main-content"`, resolved
    against `target.url`.
- `poll_interval_minutes`: integer, default `5`.
- `jitter_seconds`: integer, default e.g. `30` (random delay `uniform(0, jitter_seconds)`).
- `http`:
  - `timeout_seconds`: integer, default `15`.
  - `retries`: integer, default `2` (total attempts = `retries + 1`).
  - `backoff_base_seconds`: float, default `2.0` (exponential: `base * 2^attempt`).
- `telegram`:
  - `bot_token_env`: env var holding the bot token. The shipped
    `config.example.yaml` sets `"TL_TOKEN"` (the canonical deploy name injected
    by `compose.yaml` via `env_file: .env`; `main.py` also accepts the legacy
    `TELEGRAM_BOT_TOKEN` as a defensive fallback). When the `telegram` section is
    omitted entirely, `config.py` falls back to the legacy
    `"TELEGRAM_BOT_TOKEN"` default.
  - `chat_id_env`: env var holding the target chat id. The shipped
    `config.example.yaml` sets `"CHAT_ID"` (`main.py` also accepts the legacy
    `TELEGRAM_CHAT_ID` as a defensive fallback); omitted section defaults to
    `"TELEGRAM_CHAT_ID"`.
- `rules`:
  - `default`: metrics:
    - `cost_result_pen`: `threshold: 60`, `direction: "above"` (fires when PEN
      cost/result exceeds the threshold).
    - `roas`: `threshold: 2.0`, `direction: "below"` (fires when ROAS drops below).
  - `reminder_interval_minutes`: integer, default `60`.
  - `resolve_factor`: float, default `0.9` (resolve level = fire threshold ×
    `resolve_factor` for an `above` metric; or threshold × `(1 + (1 - resolve_factor))`
    for a `below` metric — the spec only requires two distinct levels, see §4).
  - `campaigns`:
    - `<campaign_name>`: map of metric keys to `{threshold, direction, resolve_factor}` overrides.

**Full example YAML:**

```yaml
target:
  url: "http://177.7.32.52:5001/"
  source:
    html_url: "/main-content"

poll_interval_minutes: 5
jitter_seconds: 30

http:
  timeout_seconds: 15
  retries: 2
  backoff_base_seconds: 2.0

telegram:
  bot_token_env: "TL_TOKEN"
  chat_id_env: "CHAT_ID"

rules:
  default:
    cost_result_pen:
      threshold: 60
      direction: "above"      # fires when cost/result PEN exceeds 60
    roas:
      threshold: 2.0
      direction: "below"      # fires when ROAS drops below 2.0

  reminder_interval_minutes: 60
  resolve_factor: 0.9

  campaigns:
    "Campana Alpha":
      cost_result_pen:
        threshold: 45
        direction: "above"
      roas:
        threshold: 3.0
        direction: "below"
    "Campana Beta":
      roas:
        threshold: 2.5
        direction: "below"
```

The `config` module MUST validate the file at load: required keys present, the
metrics referenced exist in `default`, directions are `above`/`below`, and
thresholds are finite positive numbers. On invalid config, the monitor MUST fail
fast with a clear error and exit rather than run with partial/incorrect rules.

### 4. Incident finite-state machine (FSM)

Per rule (campaign + metric + rule_id) the state machine tracks an incident.
States and transitions must map to the module contract so the FSM is pure and
deterministic given the current persisted state plus the current evaluation.

**States:**

- `OK` — metric within threshold; no incident.
- `FIRED` — threshold crossed and a FIRED alert has been sent; incident open and
  possibly being reminded.
- `RESOLVED` — metric has returned inside the (hysteresis) resolve band. It
  persists **only as an internal machine state**; no RESOLVED event or message is
  emitted. On cross-resolve the incident closes to `OK` silently (`resolved_at`
  is set for bookkeeping). This is a product decision (commit "Corregido
  RESOLVED"): resolved messages were removed from the notifier.

**Hysteresis levels:** each rule carries a `fire_level` (the configured threshold
and direction) and a `resolve_level` derived from `resolve_factor`:

- `direction == "above"` (cost/result PEN): fires when `value > fire_level`;
  resolves when `value < resolve_level` where `resolve_level = fire_level × resolve_factor`
  (e.g. `60 × 0.9 = 54`).
- `direction == "below"` (ROAS): fires when `value < fire_level` (below 2);
  resolves when `value > resolve_level = fire_level × (1 + (1 - resolve_factor))`
  (e.g. `2 × (1 + 0.1) = 2.2`).

While `value` sits between the fire and resolve levels after having fired, the
incident stays FIRED (the hysteresis band prevents flapping).

**Transition table** (inputs: current state, current evaluation, elapsed time
since `last_notified_at`; outputs: (event, next state)):

| From | Event / condition (guard) | Action | Next |
| --- | --- | --- | --- |
| `OK` | value crosses the fire level (fires) | send `FIRED`; set `fired_at`; set `last_notified_at`; `reminders_sent = 0`; record `fire_level`/`resolve_level` | `FIRED` |
| `OK` | value within threshold (no fire) | none (silent); no snapshot of incident needed | `OK` |
| `FIRED` | value still at/above fire level (check N) | **dedup**: no new FIRED; no event this check | `FIRED` |
| `FIRED` | value still violating and `elapsed >= reminder_interval_minutes` | send `REMINDER`; `reminders_sent += 1`; update `last_notified_at` | `FIRED` |
| `FIRED` | value still violating and `elapsed < reminder_interval_minutes` | **cooldown**: no message, update nothing | `FIRED` |
| `FIRED` | value drops below resolve level (cross-resolve) | **no event** (resolved messages disabled by product decision); state closes to `OK` silently; set `resolved_at` | `OK` |
| `FIRED` | value between resolve level and fire level (hysteresis band) | **no resolution, no new fire**: stay FIRED, no message | `FIRED` |

Rules enforced by the FSM:

- **Dedup**: a second check with the value still beyond the fire level does NOT
  re-send FIRED.
- **Cooldown/reminder cadence**: REMINDER only when `elapsed >= reminder_interval_minutes`;
  never more often than that.
- **Silent resolution**: resolved messages are disabled by product decision — a
  cross-resolve closes the incident to `OK` silently (no event, no message);
  the internal `RESOLVED` state remains only as transient machine state.
- **Hysteresis**: resolution requires the lower resolve level (or higher, for
  ROAS), not merely a return below the fire level.
- **Restart continuity**: state and timestamps persist in `incident_state`
  (§2), so a restart reloads `state`, `fired_at`, `last_notified_at`,
  `reminders_sent`, and levels.

### 5. HTML parser contract (`/main-content`)

The parser MUST extract, from each table row, the canonical fields:

| Canonical field | Type | Source / notes |
| --- | --- | --- |
| `campaign` | `str` | Campaign name (Campaña cell). |
| `account` | `str` | "Cuenta" cell value; when the cell uses `rowspan`, propagate to all subsequent child rows until the next Cuenta cell. |
| `cost_result_usd` | `float?` | cost/result in USD parsed from the `$`-labelled cell (comma-decimal normalized). |
| `cost_result_pen` | `float?` | cost/result in PEN from the `S/`-labelled cell). |
| `roas` | `float?` | ROAS numeric value. |
| `importe` | `str` | raw "Importe" cell text (column 6 of the live grid), passed through unprocessed. |
| `status` | `str` | row state derived from the `inactive-row` marker: `estado-inactivo` if ANY cell of the row carries the class, else `estado-activo`. (The old `td.estado-cell` status column is gone from the page.) |
| `raw` | `str` | full raw row HTML / cell text for auditability. |

**Selectors (current observed structure — reference, maintained in one place):**

- table: the `<table>` inside the `/main-content` fragment;
- header: the TWO-LEVEL header row set — row 1 group cells (`Campaña-`/`Cuenta`/
  `Importe`/`ROAS`/`REVISION`/`NOTAS` with `rowspan=2`; `FACEBOOK`/`SHOPIFY`
  with `colspan=2`) plus row 2 sub-columns (`RESULT`/`C/R`). The FACEBOOK `C/R`
  sub-column (`th-fb`) is the cost/result column; the SHOPIFY `C/R` is a
  different derived metric and is ignored;
- account cell: `<td class="cuenta-cell">` possibly with `rowspan`;
- OFF marker: the `inactive-row` CSS class applied per-row (first campaign cell
  and cost/importe cells alike). Any cell carrying the class ⇒ row is
  `estado-inactivo`;
- ROAS cell with the low-ROAS marker class `roas-bajo`; and
- cost cells carrying currency labels `$` (USD) and `S/` (PEN).

**Decimal/currency handling** (per §Requirement "Value normalization"): strip the
currency symbol, parse the remaining text treating a comma as the decimal
separator and a dot as grouping separator (e.g. `$ 10,89 → 10.89`; `$ 1.234,56`
→ `1234.56`), tag currency, and for PEN evaluation convert any USD value with
`$ × 3.5 = S/`.

**Structural validation:** if the fragment lacks the expected table/header shape,
the parser MUST fail the check explicitly (persist a failed snapshot with a clear
error) rather than emit partial or silently-wrong rows. **Observability:** the two
anchors are load-bearing, so the parser MUST log a WARNING when (a) no
`cost_result` column could be mapped from the two-level header (cost alerts would
otherwise be silently disabled), or (b) no `inactive-row` marker appears on any
parsed row (a marker regression would silently flip OFF campaigns back to
active).

### 6. Telegram notifier contract

The notifier MUST send messages over the Telegram **Bot API** using the bot token
and chat_id from the environment variables named in `telegram.bot_token_env` /
`telegram.chat_id_env` (canonical deploy names `TL_TOKEN` / `CHAT_ID`, injected
by `compose.yaml` via `env_file: .env`). `main.py` also accepts the legacy
`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` names as a defensive fallback.

**Call:** `POST https://api.telegram.org/bot<token>/sendMessage` with
form/JSON body `{ chat_id, text, parse_mode: "HTML", disable_web_page_preview: true }`.

**Message formats (HTML markup) — FIRED and REMINDER only.** RESOLVED messages
were removed by product decision (commit "Corregido RESOLVED"); the notifier has
no template for them.

FIRED (metric exceeds threshold) — exactly 3 lines:

```
🚨 *ALERTA*
{campaign}
S/.80 > S/.60
```

REMINDER (violation persists, ≥ cadence) — exactly 3 lines:

```
🔁 *RECORDATORIO*
{campaign}
ROAS 1.47 < 2
```

Both templates share the same 3-line structure (header / campaign / comparison);
only the header emoji and title differ. FIRED does NOT render metric label,
threshold, status, or timestamp lines.

The third line is the metric-specific comparison, always in the operator's
measurement unit:

- ROAS (below-threshold signal, no currency): `ROAS {value} < {threshold}`, e.g.
  `ROAS 1.47 < 2`.
- cost/result (above-threshold): ALWAYS the PEN (soles) equivalent — e.g.
  `S/.80 > S/.60` — NEVER `$`. A USD event is converted (value AND threshold)
  with `FX_USD_TO_PEN = 3.5` before rendering.

**Send-failure handling:**

- On HTTP/network error, timeout, or HTTP server error (5xx), the notifier MUST
  retry with a short backoff (bounded attempts, e.g. 2 retries). A non-`ok`
  Telegram API response (e.g. bad token / chat) is NOT retried: the API-level
  failure is recorded and the send stops (`attempts=1`), since retrying cannot
  fix it.
- Only on confirmed-successful send does the notifier signal the store to update
  `last_notified_at` (and increment `reminders_sent`). A failed send MUST NOT
  advance `last_notified_at`, so the next check re-attempts the pending
  notification instead of "losing" it (no-duplicate via FSM; pending delivery is
  re-attempted, not duplicated).
- Repeated notification failures MUST be logged at error level; liveness alerting
  is out of scope (known gap).

### 7. Configuration and deployment

- **Run (daemon):** `python main.py` starts an APScheduler loop polling at
  `poll_interval_minutes` with jitter. Prefer a small always-on host/VPS.
- **Run (cron):** an equivalent entry `fetch_eval_notify.py` runs once via system
  cron every N minutes; state lives in SQLite so cron is sufficient and safe
  across restarts. If cron mode is used, the interval is scheduler-managed
  (cron) and `poll_interval_minutes` only documents the intended cadence.
- **Environment variables (secrets, never committed):**
  - `TL_TOKEN`: Telegram bot token (canonical deploy name, injected by
    `compose.yaml` via `env_file: .env`).
  - `CHAT_ID`: target chat id (allowlist — only the operator's chat).
  - The legacy names `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` are still accepted
    by `main.py` as a defensive fallback.
  - `CONFIG_PATH` (optional): path to the YAML config file.
  - `.env` file is gitignored; no token/chat id appears in the repo or config file.
- **What MUST NOT be committed:** the SQLite database file, `.env`, the YAML
  config if it contains/or references resolved secrets, and any logged token/chat id.
  Only a `config.example.yaml` with placeholder values should be committed.
- **Health/observability (minimal):** structured logging per check (status,
  duration, rows parsed, counts of events). No persistent HTTP health endpoint is
  required for MVP.

### 8. Acceptance criteria (consolidated))

1. **DADO** a campaign whose `cost/result` is below the threshold, **CUANDO** the
   normalized cost crosses **above** the threshold, **ENTONCES** a Telegram FIRED
   alert is sent with the campaign and metric details.
2. **DADO** a FIRED incident triggered in the same check, **CUANDO** the next
   check is also above threshold, **ENTONCES** **no** second FIRED alert is sent
   (dedup on consecutive checks).
3. **DADO** a FIRED incident that persists, **CUANDO** ~1 hour (the reminder
   cadence) has elapsed since the last notification, **ENTONCES** a periodic
   REMINDER is sent; repeated while the violation persists, never more often than
   the reminder cadence.
4. **DADO** a FIRED incident with the metric still at/above the fire level,
   **CUANDO** the metric drops **below the lower (resolve) level**, **ENTONCES**
   the incident closes to OK **silently** — no RESOLVED message is sent (resolved
   messages are disabled by product decision).
5. **DADO** a value in USD (`$`) for cost/result, **CUANDO** it is evaluated,
   **ENTONCES** it is converted to `S/` with `$ × 3.5` before the threshold check.
6. **DADO** a `cost/result` value displayed with a comma decimal (e.g. `$ 2,78`),
   **CUANDO** it is parsed, **ENTONCES** it is normalized to the numeric `2.78`
   with correct currency.
7. **DADO** a campaign row group using `rowspan` on "Cuenta", **CUANDO** rows are
   parsed, **ENTONCES** the account applies to all child metric rows correctly.
8. **DADO** a campaign with ROAS below the configured threshold (default 2),
   **CUANDO** it is evaluated, **ENTONCES** it fires an alert.
9. **DADO** the default thresholds and ~20–30 campaign rows, **CUANDO** the monitor
   starts, **ENTONCES** all thresholds can be overridden per campaign from the
   config file without editing code.
10. **DADO** a persisted incident, **CUANDO** the monitor process restarts,
    **ENTONCES** the incident state (OK/FIRED/RESOLVED, dedup timestamps) is
    restored so no duplicate alert fires and no stale resolution bookkeeping is
    emitted.

---

## Known risks (retained from proposal, relevant to implementation)

- **HTML parsing fragility:** the scraper depends on `/main-content` markup; any
  change to classnames/table structure can silently break parsing. Mitigation:
  strict parse-and-validate, fail fast with clear logs on structural mismatch.
- **Currency conversion assumption:** `$ × 3.5` is a fixed exchange-rate
  heuristic; if real FX diverges, cost comparisons shift. The rate is centralized
  (accessible for easy adjustment) and the simplification documented.
- **Value-normalization edge cases:** mixed decimals (`2.78` vs `2,78`), currency
  labels that drift, or rowspan layout changes could produce wrong metrics or
  missed rows.
- **Notification reliability/idempotency:** Telegram send failures could cause
  missed reminders; reliable send tracking in SQLite (`last_notified_at`,
  re-attempt on failure) avoids duplicate or lost notifications.
- **No-data vs in-threshold ambiguity:** without a liveness alert (out of scope),
  a silent scrape failure could be confused with "everything is fine" — an
  acknowledged MVP gap; each failed check is at least audited in
  `failed_fetches` and logged.

## Rollback

Because the monitor is fully external and touches neither the dashboard app nor
its data, rollback is trivial: stop the polling process and remove the SQLite
database file. The Flask dashboard remains unaffected in all cases.
