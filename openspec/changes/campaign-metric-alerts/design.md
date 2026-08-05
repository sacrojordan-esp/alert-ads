# Technical Design — campaign-metric-alerts (alert-ads monitor)

**Status:** Design / Implementable
**Project:** alert-ads
**SDD phase artifact:** design (HOW) for the `campaign-metric-alerts` change
**Normative source of WHAT:** `proposal.md` + `spec.md` (both read; this document does not reopen closed decisions)

This document is the **implementation architecture** (the HOW) for the detached
campaign-metric Telegram alert monitor. It fixes concrete libraries, an exact file
layout, public API signatures, a data structure + transition-table design for the
incident FSM, a scheduler design, config handling, a testing strategy, a build
order, tradeoffs, and a cost/complexity estimate.

---

## 0. Deployment decision (already settled — not reopened)

- **Canonical/default mode: daemon with `APScheduler`** (`BlockingScheduler`,
  in-process, interval trigger, manual jitter). `python main.py` keeps a
  long-running loop.
- **Alternative mode: cron.** Documented but non-default. A `fetch_eval_notify.py`
  entrypoint performs exactly one pipeline pass; system cron supplies the cadence.
  SQLite persistence makes cron safe across runs.
- **Deployment / keep-alive (ADDED 2026-07-31, user decision): Docker Compose.** The
  user chose to run the monitor via **Docker Compose** to keep it alive 24/7 instead
  of a bare process/systemd. The container runs the APScheduler daemon (`main.py` as
  CMD) with `restart: unless-stopped` (restart on crash + on host boot, defers to an
  explicit `docker compose stop`). See `explore-deploy.md` for the full analysis and
  the concrete `Dockerfile` / `compose.yaml`. Key points that are now normative:
  - image is **stateless** (no secrets, config, or DB baked in);
  - SQLite state persists on a volume (`MONITOR_DB_PATH=/app/data/monitor.db`) so
incident state survives container restarts (AC #10);
  - secrets come from `env_file: .env` (gitignored);
  - `config.yaml` is mounted read-only (edit thresholds without redeploy);
  - `main.py` was aligned to honor `MONITOR_DB_PATH` (consistency with the cron
entrypoint) so both write to the same persistent volume.
- Everything else (poll cadence 5 min + jitter, scrape-only HTTP GET of
  `/main-content`, no Playwright, Telegram-only) is inherited from the proposal/spec
  and is normative. This design only makes them concrete and implementable.

---

## 1. Stack and exact dependencies

| Library | Version (min) | Purpose | Choice rationale |
| --- | --- | --- | --- |
| `httpx` | `0.27` | Async/sync-capable HTTP client for `FETCHER` and `NOTIFIER` | Chosen over `requests` (see Tradeoffs #1). |
| `beautifulsoup4` | `4.12` | HTML parsing of `/main-content` | Industry standard for tolerant HTML tree walking. |
| `lxml` | `4.9` | BeautifulSoup tree backend (`features="lxml"`) | Faster + better `rowspan`/attribute handling than the pure-Python `html.parser` backend (Tradeoffs #3). |
| `apscheduler` | `3.10` | In-process daemon scheduler | Chosen over `schedule` and cron-as-primary (Tradeoffs #2). |
| `PyYAML` | `6.0` | YAML config loading (`yaml.safe_load`) | Standard, strict-safe loader. |
| `python-dotenv` | `1.0` | Optional `.env` loading in dev only | Keeps secrets out of committed files. |
| stdlib `sqlite3` | n/a | SQLite persistence | Zero extra dependency; single-process MVP is a perfect fit. |
| stdlib `logging`, `os`, `random`, `time`, `datetime`, `dataclasses`, `typing` | n/a | Boilerplate | stdlib only. |

- **Use Python `>= 3.10`** (match-dataclasses pattern, union types `X | None`, clean
  `typing`). `httpx >= 0.27`, `beautifulsoup4 >= 4.12`, `lxml >= 4.9`,
  `apscheduler >= 3.10`, `PyYAML >= 6.0`.
- **Dependency management:** a `requirements.txt` (pinned, e.g. `==`) + a
  `virtualenv` (`.venv`, gitignored). This is a single greenfield process on a
  VPS, not a library; a plain requirements.txt is the pragmatic, low-friction
  choice over a full `pyproject.toml` + build backend. `pyproject.toml` is
  unnecessary complexity here (no packaging/distribution).

---

## 2. File layout / project structure

```
alert-monitor/
├── main.py                      # Daemon entrypoint: load config, init store, start APScheduler.
├── fetch_eval_notify.py         # Cron-entrypoint (alternative mode): run one pipeline pass.
├── config.py                    # Load + validate YAML config; typed accessors; fail fast.
├── fetcher.py                   # HTTP GET of /main-content with timeout/retries/backoff.
├── parser.py                    # BeautifulSoup → raw per-campaign rows (selector config + validation).
├── normalizer.py                # Raw rows → canonical numeric metrics (decimals, currency, ^ conversion).
├── store.py                     # SQLite wrapper: snapshots, failed_fetches, incident_state, notifications.
├── rules.py                     # Effective-threshold resolution (default + per-campaign override) + evaluation.
├── fsm.py                       # Pure incident state machine → events (FIRED/REMINDER/NONE).
├── notifier.py                  # Telegram Bot API sender with retry + success reporting.
├── scheduler.py                 # APScheduler wiring + per-check exception isolation.
├── config.example.yaml          # Documented YAML template with placeholders (committed).
├── .env.example                 # Documented secret env names (committed; no real values).
├── .gitignore                   # .venv, .env, *.db, __pycache__, etc.
├── requirements.txt             # Pinned runtime deps.
├── README.md                    # Setup, run (daemon/cron), config, secrets, ops.
└── tests/
    ├── __init__.py
    ├── fixtures/
    │   ├── main_content.html    # Sample /main-content fragment (observed structure + edge cases).
    │   └── main_content_empty.html  # Structural-mismatch fragment for validation tests.
    ├── test_parser.py
    ├── test_normalizer.py
    ├── test_fsm.py
    ├── test_rules.py
    └── test_config.py
```

### Module responsibilities and main public symbols

**`main.py`** — daemon bootstrap. Loads config (validate), initializes the SQLite
store (schema/migrations), builds the pipeline components, loads persisted
incident state, and starts the scheduler. Runs forever; Ctrl-C/SIGTERM shuts down
cleanly.

```python
def main(argv: list[str] | None = None) -> None
```

**`fetch_eval_notify.py`** — cron/batch mode: exactly **one** pipeline pass and exit.
Reuses the same components; used by system cron when the operator prefers cron over
daemon mode.

```python
def run_once() -> None
```

**`config.py`**

```python
@dataclass(frozen=True)
class HttpConfig: timeout_seconds: int; retries: int; backoff_base_seconds: float
@dataclass(frozen=True)
class TelegramConfig: bot_token_env: str; chat_id_env: str
@dataclass(frozen=True)
class RuleSpec: threshold: float; direction: str; resolve_factor: float
@dataclass(frozen=True)
class CampaignRules: cost_result_pen: RuleSpec | None; roas: RuleSpec | None
@dataclass(frozen=True)
class AppConfig:
    target_url: str; html_url: str
    poll_interval_minutes: int; jitter_seconds: int
    http: HttpConfig; telegram: TelegramConfig
    reminder_interval_minutes: int
    default_rules: dict[str, RuleSpec]
    campaign_overrides: dict[str, CampaignRules]

def load_config(path: Path | None = None) -> AppConfig          # fail fast, validate, exit on invalid
def effective_threshold(cfg: AppConfig, campaign: str, metric: str) -> RuleSpec
CONFIG_PATH_ENV = "CONFIG_PATH"
```

**`fetcher.py`**

```python
@dataclass(frozen=True)
class FetchResult:
    ok: bool
    html: str | None
    http_status: int | None
    error: str | None
    attempts: int
    check_ts: str

def fetch_html(url: str, *, timeout: int, retries: int,
               backoff_base_seconds: float) -> FetchResult
```

**`parser.py`**

```python
@dataclass(frozen=True)
class SelectorConfig:
    table_css: str
    header_cell: str
    account_cell: str            # e.g. 'td.cuenta-cell'
    inactive_row_marker: str     # e.g. 'inactive-row' — row-level OFF marker (any cell
                                 # carrying the class ⇒ row inactive). The old
                                 # 'td.estado-cell' status column is gone from the page.
    roas_low_marker: str         # e.g. 'roas-bajo'

@dataclass(frozen=True)
class RawRow:
    campaign: str
    account: str | None
    cost_result_usd_text: str | None
    cost_result_pen_text: str | None
    roas_text: str | None
    importe_text: str | None     # raw 'Importe' cell text (col 6 of the live grid)
    status: str                  # 'estado-activo' | 'estado-inactivo'; derived from the
                                 # row-level inactive-row marker (ANY cell carrying the
                                 # class ⇒ estado-inactivo), not from a status column
    raw: str

class ParseError(Exception): ...

def parse_rows(html: str, selectors: SelectorConfig) -> list[RawRow]  # raises ParseError on structure mismatch
def default_selectors() -> SelectorConfig
```

**`normalizer.py`**

```python
@dataclass(frozen=True)
class NormMetric:
    campaign: str
    account: str | None
    metric: str                 # 'cost_result_usd' | 'cost_result_pen' | 'roas'
    value_normalized: float
    currency: str | None        # 'USD' | 'PEN' | None
    raw: str
    check_ts: str

FX_USD_TO_PEN: float = 3.5

def normalize_rows(raw: list[RawRow], *, fx_usd_to_pen: float = FX_USD_TO_PEN,
                   check_ts: str) -> list[NormMetric]
def parse_comma_decimal(text: str) -> float   # '2,78' -> 2.78 ; '1.234,56' -> 1234.56
```

**`store.py`**

```python
class Store:
    def __init__(self, db_path: str) -> None          # creates schema / migrates
    def insert_snapshots(self, metrics: list[NormMetric]) -> None
    def record_failed_fetch(self, *, error: str, http_status: int | None, attempts: int) -> None
    def load_incidents(self) -> dict[IncidentKey, IncidentState]
    def compare_and_swap_incident(self, key: IncidentKey, expected: IncidentState, new: IncidentState) -> bool  # atomic
    def touch_last_notified(self, key: IncidentKey, ts: str, increments_reminders: bool) -> None
    def close(self) -> None
```

**`rules.py`**

```python
@dataclass(frozen=True)
class RuleEval:
    campaign: str
    metric: str
    value: float
    effective: RuleSpec
    level: str                  # 'within' | 'cross-fire' | 'in-hysteresis' | 'cross-resolve'

def evaluate(metrics: list[NormMetric], cfg: AppConfig) -> list[RuleEval]
def classify(value: float, rule: RuleSpec) -> str     # pure; uses fire/resolve levels
def resolve_level(rule: RuleSpec) -> float
```

**`fsm.py`**

```python
@dataclass(frozen=True)
class IncidentKey:
    campaign: str
    metric: str                 # 'cost_result_pen' | 'roas'
    rule_id: str

@dataclass
class IncidentState:
    state: str                  # 'OK' | 'FIRED' | 'RESOLVED'
    fired_at: str | None
    resolved_at: str | None
    last_notified_at: str | None
    reminders_sent: int
    fire_level: float | None
    resolve_level: float | None
    updated_at: str

@dataclass(frozen=True)
class IncidentEvent:
    kind: str                   # 'FIRED' | 'REMINDER' | 'NONE'  (RESOLVED removed by
                                # product decision — cross-resolve closes silently to OK)
    campaign: str
    metric: str
    value: float
    threshold: float
    currency: str | None
    fired_at: str | None
    check_ts: str

def new_incident(key: IncidentKey) -> IncidentState
def transition(state: IncidentState, eval: RuleEval,
               now: str, reminder_interval_minutes: int) -> tuple[IncidentEvent, IncidentState]
```

**`notifier.py`**

```python
@dataclass(frozen=True)
class SendResult:
    ok: bool
    http_status: int | None
    error: str | None
    attempts: int

def format_message(event: IncidentEvent) -> str          # HTML markup per spec §6
def send_telegram(event: IncidentEvent, *, bot_token: str, chat_id: str,
                  timeout: int, retries: int, backoff_base_seconds: float,
                  client: httpx.Client | None = None) -> SendResult  # injectable client for tests (§7.2)
```

**`scheduler.py`**

```python
def build_daemon(run_check: Callable[[], None], *, interval_minutes: int,
                 jitter_seconds: int) -> BlockingScheduler
def run_check_safe(run_check: Callable[[], None]) -> bool   # catches per-check exceptions; returns success
```

**`config.example.yaml`** / **`.env.example`** / **`.gitignore`** / **`requirements.txt`**
— documented templates (see §6 and §5).

---

## 3. Public API signatures (quick scanner)

| Module | Symbol | Signature |
| --- | --- | --- |
| config | `load_config` | `(path: Path \| None = None) -> AppConfig` |
| config | `effective_threshold` | `(cfg, campaign: str, metric: str) -> RuleSpec` |
| fetcher | `fetch_html` | `(url: str, *, timeout: int, retries: int, backoff_base_seconds: float) -> FetchResult` |
| parser | `parse_rows` | `(html: str, selectors: SelectorConfig) -> list[RawRow]` |
| parser | `default_selectors` | `() -> SelectorConfig` |
| normalizer | `normalize_rows` | `(raw: list[RawRow], *, fx_usd_to_pen: float, check_ts: str) -> list[NormMetric]` |
| normalizer | `parse_comma_decimal` | `(text: str) -> float` |
| store | `Store.__init__` | `(db_path: str) -> None` |
| store | `Store.insert_snapshots` | `(metrics: list[NormMetric]) -> None` |
| store | `Store.load_incidents` | `() -> dict[IncidentKey, IncidentState]` |
| store | `Store.compare_and_swap_incident` | `(key, expected, new) -> bool` |
| rules | `evaluate` | `(metrics: list[NormMetric], cfg: AppConfig) -> list[RuleEval]` |
| rules | `classify` | `(value: float, rule: RuleSpec) -> str` |
| rules | `resolve_level` | `(rule: RuleSpec) -> float` |
| fsm | `transition` | `(state, eval, now: str, reminder_interval_minutes: int) -> tuple[IncidentEvent, IncidentState]` |
| notifier | `send_telegram` | `(event, *, bot_token, chat_id, timeout, retries, backoff_base_seconds) -> SendResult` |
| notifier | `format_message` | `(event: IncidentEvent) -> str` |
| scheduler | `build_daemon` | `(run_check, *, interval_minutes, jitter_seconds) -> BlockingScheduler` |

---

## 4. FSM designed as code

### 4.1 State data structure

`IncidentState` (a mutable `@dataclass`, see §2) is the persisted per-rule row.
Its fields map 1:1 to `incident_state` columns in the spec's §2 schema. The FSM is a
**pure function** of `(current IncidentState, current RuleEval, now, reminder interval)`
that returns `(IncidentEvent, next IncidentState)`; `main.py`/`scheduler.py` then
persist the next state and, only on confirmed successful notify, advance
`last_notified_at`.

### 4.2 Transition table (implementable)

Independent of the spec's §4 table; this design maps it 1:1.

Levels per `RuleSpec`:

- `direction == "above"`: `fire_level = threshold`; resolve when `value < resolve_level`,
  `resolve_level = threshold * resolve_factor`.
- `direction == "below"` (ROAS): `fire_level = threshold`; resolve when `value > resolve_level`,
  `resolve_level = threshold * (1 + (1 - resolve_factor))`.

| From | classify(state, eval) guard | Event | Next state |
| --- | --- | --- | --- |
| `OK` | `cross-fire` | `FIRED` (set fired_at, last_notified_at, reminders_sent=0, record fire/resolve levels) | `FIRED` |
| `OK` | `within` | `NONE` | `OK` |
| `FIRED` | `cross-fire` | dedup → `NONE` (no message) | `FIRED` |
| `FIRED` | `cross-fire` AND `elapsed >= reminder_interval_minutes` | `REMINDER`; reminders_sent+=1; update last_notified_at | `FIRED` |
| `FIRED` | `cross-fire` AND `elapsed < reminder_interval_minutes` | cooldown → `NONE` | `FIRED` |
| `FIRED` | `in-hysteresis` | `NONE` (stay FIRED, hysteresis band) | `FIRED` |
| `FIRED` | `cross-resolve` | **no event** (resolved messages disabled by product decision); state closes to `OK` silently; set `resolved_at` | `OK` |
| `RESOLVED` | (transient internal state, legacy) | `NONE` | `OK` |

### 4.3 Pseudocode of `transition`

```text
def transition(state, eval, now, reminder_interval_minutes):
    level = classify(eval.value, eval.effective)     # within | cross-fire | in-hysteresis | cross-resolve
    event = IncidentEvent(kind="NONE", ...)

    if state.state == "OK":
        if level == "cross-fire":
            event = FIRED(...)
            next = IncidentState("FIRED", fired_at=now, last_notified_at=now,
                                 reminders_sent=0, fire_level=..., resolve_level=..., updated_at=now)
        else:
            next = state                               # OK stays OK, silent
    elif state.state == "FIRED":
        elapsed = now - state.last_notified_at        # minutes
        if level == "cross-resolve":
            event = NONE                                    # resolved messages disabled
            next = state.copy(resolved_at=now, updated_at=now)
            next.state = "OK"                               # silent close, no event
        elif level == "in-hysteresis":
            next = state                               # flapping guard, no message
        elif level == "cross-fire" and elapsed >= reminder_interval_minutes:
            event = REMINDER(...)
            next = state.copy(reminders_sent += 1, last_notified_at=now, updated_at=now)
        else:                                          # cross-fire but cooldown, OR within (below fire but above resolve)
            next = state                               # dedup / no-op
    else:                                              # RESOLVED (transient internal state, legacy)
        next = IncidentState("OK", ...)

    return event, next
```

> Note: `last_notified_at` is advanced **within** the next-state here; the notifier
> contract (§spec §6) says only confirmed successful sends should advance it. This is
> reconciled by the caller: `transition` returns a "candidate" next state; the notifier
> is called; only on `SendResult.ok` is `touch_last_notified` persisted. The FSM
> remains pure — persistence of notification timestamps is delegated to `main.py`.

### 4.4 Where state persists

- Persisted in SQLite `incident_state` via `Store.load_incidents()` at startup and
  `Store.compare_and_swap_incident(...)` (a `BEGIN IMMEDIATE` transactional
  read-modify-write) at each check — see spec §2 schema.
- On restart, `load_incidents()` restores every `(campaign, rule_id, metric)` row, so
  no duplicate FIRED is emitted and no stale resolution bookkeeping appears (AC #10).

---

## 5. Scheduler design

### 5.1 Daemon (canonical) — APScheduler

`main.py` builds a `BlockingScheduler` with a single `interval` job at
`poll_interval_minutes`, plus **manual jitter** applied before each run:

```text
def build_daemon(run_check, *, interval_minutes, jitter_seconds) -> BlockingScheduler:
    scheduler = BlockingScheduler()

    def job():
        delay = random.uniform(0, jitter_seconds)     # manual jitter before the work
        time.sleep(delay)
        run_check_safe(run_check)

    scheduler.add_job(job, 'interval', minutes=interval_minutes,
                      max_instances=1, coalesce=True, misfire_grace_time=600)
    return scheduler
```

- **Chosen over APScheduler's built-in `IntervalTrigger(jitter=...)`** for two
  reasons: (a) manual jitter lets us test the jitter logic deterministically, and
  (b) the spec's `jitter_seconds` semantics ("random delay before each check") is
  implemented as a `uniform(0, jitter_seconds)` sleep with no ambiguity. The
  `IntervalTrigger(jitter=...)` variant is mentioned as the built-in alternative.

### 5.2 Loop that joins scheduler → pipeline → notify

```text
check():
    start = now()
    result = fetch_html(target_url + html_url, **http_cfg)
    if not result.ok:
        store.record_failed_fetch(error=result.error, ...)   # no eval, no alerts
        log.error(...); return
    try:
        raw = parse_rows(result.html, selectors)             # may raise ParseError
    except ParseError:
        store.record_failed_fetch(error="parse", ...); log.error(...); return
    metrics = normalize_rows(raw, check_ts=result.check_ts)
    store.insert_snapshots(metrics)
    for eval in evaluate(metrics, cfg):                      # per rule
        event, next_state = transition(load_state(eval.key), eval, now, reminder_interval)
        if event.kind not in ("NONE",):
            res = send_telegram(event, **telegram)
            if res.ok:
                store.touch_last_notified(eval.key, now, increments_reminders=(event.kind == 'REMINDER'))
                store.compare_and_swap_incident(eval.key, expected, next_state)
            else:
                log.error("notify failed; will re-attempt next check", ...)   # do NOT advance last_notified_at
        else:
            store.compare_and_swap_incident(eval.key, expected, next_state)
    log.info("check done: rows=%d events=%d duration=%0.2fs", ...)
```

### 5.3 Per-check exception isolation

`run_check_safe` wraps `check()` in `try/except Exception`, logs the traceback at
error level, and returns `False`; the daemon loop continues. A single bad check
(corrupt HTML, transient DB error, notify outage) must **never** kill the process
(spec: "catches per-check exceptions so one bad check does not kill the process").

---

## 6. Config handling

- **Path resolution:** `CONFIG_PATH` env override; else default
  `config.yaml`/`config.example.yaml` next to the module (dev: `.env` via
  `load_dotenv()`).
- **Strict validation, fail fast:** `load_config` checks — every required key
  present; `rules.default` defines every referenced metric; each metric's
  `direction ∈ {"above", "below"}`; thresholds and `resolve_factor` finite and
  `> 0`; `reminder_interval_minutes > 0`; `http.timeout_seconds > 0`,
  `retries >= 0`, `backoff_base_seconds > 0`. On any violation:
  `log.error(...)` + `sys.exit(2)` rather than running with partial rules.
- **Schema-free but typed:** no JSON-schema dependency; a small explicit validator
  in `config.py` is enough for ~30 fields and gives better messages.
- **Per-campaign override merge:** `effective_threshold(cfg, campaign, metric)`:
  1. look up `rules.campaigns.<campaign>.<metric>` → if present, return it;
  2. else return `rules.default.<metric>`;
  3. merge only per-metric, so a campaign may override ROAS while inheriting the
     default `cost_result_pen` (see the "Campana Beta" example in the spec).
- `resolve_factor` merge: a campaign metric override *may* also carry its own
  `resolve_factor`; if absent, the global `rules.resolve_factor` is used for that
  metric's resolve level.

---

## 7. Testing strategy

### 7.1 Unit tests (recommended; manual, non-blocking given `strict_tdd=false`)

The core pure modules (**parser, normalizer, rules, fsm, config-validation**) are
tested with `pytest` against HTML/eval fixtures. These are pure and cheap to test.

- **`test_parser.py`** — `tests/fixtures/main_content.html`:
  - DADO the observed table with a `rowspan` Cuenta cell, CUANDO parsed, ENTONCES
    one `RawRow` per child row with the account propagated (AC #7).
  - DADO a structural mismatch fragment, CUANDO parsed, ENTONCES `ParseError`
    raised (fail-fast, AC none but spec requirement).
- **`test_normalizer.py`**:
  - DADO `$ 2,78` CUANDO parsed ENTONCES `2.78` tagged USD (AC #6).
  - DADO `$ 1.234,56` (dot grouping) CUANDO parsed ENTONCES `1234.56`.
  - DADO `$ 10,89` evaluated ENTONCES PEN `10.89 × 3.5 = 38.115` (AC #5).
- **`test_fsm.py`** (pure) — mock-free:
  - AC #1 OK→FIRED crosses above fire level → `FIRED` event.
  - AC #2 second consecutive cross-fire → `NONE` (dedup), state stays FIRED.
  - AC #3 elapsed < reminder cadence → `NONE` (cooldown); elapsed >= cadence →
    `REMINDER`, and stays FIRED.
  - AC #4 in-hysteresis (e.g. 62, between 54 and 60) → `NONE`; value < resolve
    level → silent close to OK (no RESOLVED event — messages disabled by product
    decision).
  - AC #8 ROAS below 2 fires an alert.
- **`test_rules.py`** — default vs override resolution (AC #9): campaign override
  applies, others keep default.
- **`test_config.py`** — invalid YAML / bad direction / missing key → fail-fast.

### 7.2 Mocked tests (recommended)

- `fetcher` mocked with a fake HTTP client to exercise retries/backoff on 500
  timeouts.
- `notifier` mocked to verify `SendResult.ok` controls `touch_last_notified`
  (send-failure does not advance the timestamp → re-attempt next check).
- `store` mocked around `compare_and_swap_incident` for the atomic update path.
- Restart-restore test (AC #10): seed `incident_state` FIRED in a temp DB, load via
  `Store.load_incidents()`, run a cross-fire `transition`, assert no duplicate FIRED.

### 7.3 Per the proposal/spec

`strict_tdd=false` (from config context) → tests are **recommended, not
blocking**. We still advocate for the pure-core tests because parser/normalizer/fsm
are the correctness-critical and cheapest-to-test surface.

---

## 8. Build order (implementation sequence)

1. **Scaffolding:** create `alert-monitor/` tree, `requirements.txt`, `.gitignore`,
   `.env.example`, `config.example.yaml`, `pyproject`-free venv.
   Verify: `python -m venv .venv && pip install -r requirements.txt`.
2. **`config.py`** (+ `test_config.py`): typed dataclasses, `load_config`,
   `effective_threshold` merge, fail-fast validation.
   Verify: `python -c "from config import load_config; load_config('config.example.yaml')"`.
3. **`fetcher.py`**: `fetch_html` with timeout/retries/backoff.
   Verify: `python -c "from fetcher import fetch_html; print(fetch_html('http://177.7.32.52:5001/main-content', timeout=15, retries=2, backoff_base_seconds=2.0))"`.
4. **`parser.py`** (+ fixture + `test_parser.py`): `default_selectors`,
   `parse_rows`, rowspan + status + column mapping, `ParseError`.
   Verify: `python -m pytest tests/test_parser.py -x`.
5. **`normalizer.py`** (+ `test_normalizer.py`): `parse_comma_decimal`,
   currency tagging, `$ × 3.5 → S/`, `normalize_rows`.
   Verify: `python -m pytest tests/test_normalizer.py -x`.
6. **`store.py`**: schema/migration, snapshot insert, failed_fetch record,
   incident load + atomic CAS. Verify a temp-DB smoke test with
   `python -c "from store import Store; s=Store(':memory:'); print('ok')"`.
7. **`rules.py`** (+ `test_rules.py`): `resolve_level`, `classify`, `evaluate`,
   default/override resolution. Verify: `python -m pytest tests/test_rules.py -x`.
8. **`fsm.py`** (+ `test_fsm.py`): dataclasses, `transition` pure function.
   Verify: `python -m pytest tests/test_fsm.py -x`.
9. **`notifier.py`**: `format_message` + `send_telegram` with retry; mockable.
   Verify with a fake token against the Telegram API (will return an error; confirm
   the error path is handled) OR a mocked client in tests.
10. **`scheduler.py` + `main.py`** (daemon) and **`fetch_eval_notify.py`** (cron):
    wire the pipeline; `run_check_safe`; startup state restore.
    Verify: run daemon briefly, watch logs, then Ctrl-C.
11. **E2E against the real target:** set real env secrets in `.env` (gitignored),
    use `config.yaml` with `target.url = http://177.7.32.52:5001/`,
    `source.html_url = /main-content`. Run the daemon for one full cycle
    (`python main.py`), then:
    - `curl -s http://177.7.32.52:5001/main-content | head -c 500` to confirm reachability;
    - observe the daemon log for `rows=N ... events=...`;
    - trigger a synthetic incident by temporarily lowering a campaign threshold and
      confirm a FIRED → REMINDER Telegram sequence (no RESOLVED message — the
      close is silent), then revert the threshold.

---

## 9. Tradeoffs (documented — `require_tradeoffs: true`)

1. **`httpx` vs `requests`** — chosen **httpx** (0.27). Alternative `requests` is
   simpler/more familiar, but httpx offers sync+async in one API, native HTTP/2
   readiness (not used in MVP), and typed request/response. The fetch/notify surface
   is thin; both work, httpx is the more future-proof and consistent choice across
   both fetcher and notifier. Cost: slightly higher learning curve for some devs,
   negligible here.
2. **`APScheduler` daemon vs cron vs `schedule`** — chosen **APScheduler daemon as
   canonical**. Alternative: `schedule` is lighter but has no robust persistence,
   cron control, or in-process cadence+jitter semantics, and doesn't give us
   `max_instances`/`misfire_grace_time`/`coalesce` guards. cron is documented as the
   alternative mode (and is safe thanks to SQLite state), but as *default* cron
   delegates timekeeping to the OS and makes jitter awkward without cron's `~`
   random-delay extension. APScheduler keeps everything in-process, testable, and
   daemon-friendly.
3. **`lxml` vs `html.parser` backend** — chosen **lxml** for BeautifulSoup. `lxml`
   is faster and its C tree handles `rowspan` attribute reading and malformed/nested
   table fragments more robustly than the pure-Python `html.parser`. Cost: a compiled
   dependency to install on the VPS. Given HTML-brittleness is the top risk, the
   more capable parser is worth it.
4. **`dataclasses` vs plain `dicts`** — chosen **frozen `dataclasses`** for records
   and mutable `dataclasses` for `IncidentState`. Dataclasses give typed, readable,
   immutable-by-default pipeline records (`FetchResult`, `RawRow`, `NormMetric`,
   `RuleEval`, `IncidentEvent`) and a single mutating object for FSM state. plain
   dicts are lighter but untyped → errors surface late. Cost: a little boilerplate.
5. **Mono-file SQLite store vs separate tables** — within SQLite, we keep the
   spec's three tables (`metric_snapshots`, `failed_fetches`, `incident_state`) in
   **one `.db` file**. Alternative: one file per concern adds management overhead
   with zero benefit at single-process scale. Chosen: single `monitor.db` with
   clear table separation and indexes.
6. **`sqlite3` stdlib vs an ORM (SQLAlchemy/peewee)** — chosen **stdlib sqlite3**.
   The schema is fixed, small, and single-process; an ORM adds dependency weight
   with no payoff. Cost: hand-written SQL (fine and explicit here).
7. **`PyYAML` vs a TOML/JSON config** — chosen **YAML** to match the spec's example
   (readability, comments for operators). Cost: YAML edge cases (aliases) handled by
   forcing `yaml.safe_load` to reject arbitrary object construction.

---

## 10. Complexity / cost estimate

Estimated lines per module (representative, on a clean MVP):

| Module | Est. LOC | Cyclomatic complexity (est.) | Notes |
| --- | --- | --- | --- |
| `config.py` | ~200 | moderate (many branches over fields) | validation is branchy but simple |
| `fetcher.py` | ~60 | low | retry/backoff state |
| `parser.py` | ~140 | **moderate-high** | rowspan + column mapping + structural validation (critical) |
| `normalizer.py` | ~120 | **moderate** | decimals + currency + conversion (critical) |
| `store.py` | ~180 | low | thin SQL wrapper + CAS |
| `rules.py` | ~90 | low-moderate | level resolution + classify |
| `fsm.py` | ~130 | **moderate** | the transition table core (critical) |
| `notifier.py` | ~90 | low | format + send + retry |
| `scheduler.py` | ~60 | low | loop + exception isolation |
| `main.py` | ~80 | low | wiring + state restore |
| `fetch_eval_notify.py` | ~30 | low | cron entry |
| tests | ~450 | — | parser/normalizer/fsm/rules/config |
| docs/templates | ~150 | — | README, example config, env |

**Total runtime (~1,180 LOC)** across ~10 modules (excluding tests/docs), each module
small and single-responsibility.

**Critical core (highest risk / correctness):** `parser.py` + `normalizer.py` +
`fsm.py`. These are the pure, testable parts that carry the brittle-HTML risk and the
business-rule correctness (hysteresis, dedup, reminder cadence, resolve levels).
They are deliberately kept free of I/O so they can be unit-tested in isolation. The
most cyclomatic-complex branchiness concentrates in `parser.py` (structure
validation) and `config.py` (field validation), both of which should have explicit
unit coverage as recommended in §7.

**Runtime cost:** dominated by the 5-minute poll (1 HTTP GET + trivial parsing +
SQLite writes). Negligible CPU/RAM for a ~30-row table. Total effort roughly a
1–2 day implementation plus ½ day for the pure-core tests.
