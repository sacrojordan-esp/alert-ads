# Implementation Tasks — campaign-metric-alerts

**Project:** alert-ads
**SDD phase artifact:** tasks (from design §8 build order)
**Normative inputs read:** `proposal.md`, `spec.md`, `design.md` (build order §8), `openspec/config.yaml`.

---

## Review Workload Forecast

| Field | Value |
| ------- | ------- |
| Estimated changed lines | ~1,830 (≈ 1,180 runtime + ~450 tests + ~150 docs/templates + ~50 scaffolding) |
| 400-line budget risk | **High** |
| Chained PRs recommended | **Yes** |
| Suggested split | PR 1 (scaffolding+core: steps 1–8) → PR 2 (delivery: steps 9–10) → PR 3 (e2e/deploy: step 11) |
| Delivery strategy | chain |
| Chain strategy | feature-branch-chain |

```text
Decision needed before apply: Yes
Chained PRs recommended: Yes
Chain strategy: feature-branch-chain
400-line budget risk: High
```

> **NOTE (workload review):** `openspec/config.yaml` sets `protect_review_workload: true`.
> The design §10 estimate puts the total at ~1,180 runtime LOC + ~450 test LOC + ~150 docs;
> this is **well above the 400 changed-line review budget**, so the change MUST be split
> into chained PRs (base → feature branches) as described below. Do NOT apply as a single PR.

---

## Build order → Task map

Each task is single-unit (one module / one verifiable delivery), dependency-ordered on the
design §8 build order (11 steps). Steps are grouped into three distinct workloads.

- **Workload A — Scaffolding/env (step 1, tasks T1–T2).** Environment and repository skeleton.
- **Workload B — Core (steps 2–8, tasks T3–T10).** config, fetcher, parser, normalizer, store,
  rules, fsm **plus their pure unit tests** (pur tests are the verification mechanism for the
  correctness-critical core — parser/normalizer/fsm—per design §7 and the closed
  strict_tdd:false note, testing is recommended but not blocking).
- **Workload C — Delivery (steps 9–10, tasks T11–T14).** notifier, scheduler, daemon `main.py`,
  cron entrypoint `fetch_eval_notify.py`.
- **Workload D — E2E / deployment (step 11, task T15).** Real-target run using a gitignored
  `.env`; never commit secrets.

> **Testing stance (`strict_tdd:false`, no runner):** no runner is configured and tests are
> **recommended but not blocking**. Pure unit tests (parser, normalizer, rules, fsm, config) are
> the chosen, cheap way to verify the build order of the core; they are included per workload but
> may be skipped only if the operator accepts relying on the final e2e verification. Recommended
> verification command is `python -m pytest tests/<file> -x`.

---

## No-commit rules (applies to ALL tasks)

These are hard gates enforced by `.gitignore` (task T2) and review before every merge of any PR:

- **Never commit** `monitor.db` / `*.db` (SQLite state).
- **Never commit** `.env` (holds `TL_TOKEN`, `CHAT_ID`, and real `config.yaml` path).
- **Never commit** `config.yaml` if it references resolved secrets or real token/chat values; only
  `config.example.yaml` with placeholders is committed.
- **Never commit** any fixture captured from the real live dashboard if it contains real campaign
  data — keep `tests/fixtures/*.html` synthetic/anonymized. A capture script used only to build a
  fixture in PR 3 must write an anonymized copy to `tests/fixtures/`, never commit the raw capture.
- **Never log or print** token / chat_id at any log level.

---

## Workload A — Scaffolding / environment

### T1. Create the project tree and dependency manifest — ✅ PR1a implemented

**Files:** `alert-monitor/requirements.txt`, `alert-monitor/README.md` (initial skeleton).
**Depends:** none.
**Description:** Create an `alert-monitor/` directory with a pinned `requirements.txt`:
`httpx>=0.27`, `beautifulsoup4>=4.12`, `lxml>=4.9`, `APScheduler>=3.10`, `PyYAML>=6.0`,
`python-dotenv>=1.0` (dev only). Pin exact `==` versions. Python `>=3.10`. The folder is the repo
root for the monitor (per design §2); if `alert-monitor/` sits inside an existing repo, add the gitignore entries there too.
**Verify:** `python -m venv .venv && .venv/bin/pip install -r alert-monitor/requirements.txt` succeeds
without errors. `python --version` is `>= 3.10`.
<!-- sdd-owner: implementation -->

### T2. Env/safety scaffolding (.gitignore, .env.example, config.example.yaml) — ✅ PR1a implemented

**Files:** `alert-monitor/.gitignore`, `alert-monitor/.env.example`, `alert-monitor/config.example.yaml`.
**Depends:** T1.
**Description:** `.gitignore` must exclude `.venv/`, `*.db`, `.env`, `__pycache__/`, `*~`, and any
`config.yaml` that is not the `.example`. `.env.example` documents `TL_TOKEN=`,
`CHAT_ID=`, `CONFIG_PATH=` with placeholder values only. `config.example.yaml` mirrors the
spec §3 example (target, poll/jitter, http, telegram env names, rules.default, reminder interval,
resolve_factor 0.9, rules.campaigns) with placeholder values.
**Verify:** `git status` shows no `.env`/`*.db`/`.venv` as tracked after they are created; an attempt
to add `.env` is ignored. Confirm `config.example.yaml` loads under a stub config loader OR visually
matches the spec §3 schema pending T3.
<!-- sdd-owner: implementation -->

---

## Workload B — Core (config, fetcher, parser, normalizer, store, rules, fsm) + tests

### T3. `config.py` — typed dataclasses, load_config, effective_threshold, fail-fast validation (+ test_config.py) — ✅ PR1a implemented

**Files:** `alert-monitor/config.py`, `alert-monitor/tests/__init__.py`, `alert-monitor/tests/test_config.py`.
**Depends:** T2 (config.example.yaml).
**Description:** Implement the design §2/§6 `config.py`: frozen dataclasses `HttpConfig`,
`TelegramConfig`, `RuleSpec`, `CampaignRules`, `AppConfig`; `load_config(path)` using
`yaml.safe_load`; strict validation (required keys, `direction ∈ {above, below}`, finite
positive thresholds and `resolve_factor > 0`, `reminder_interval_minutes > 0`, `timeout>0`,
`retries>=0`, `backoff_base>0`); on violation `log.error` + `sys.exit(2)`; `effective_threshold`
merge rule = campaign-override → default, per-metric (Campana Beta inherits default
cost_result_pen). Env override `CONFIG_PATH`.
**Verify:** `python -c "from config import load_config; print(load_config('config.example.yaml'))"` prints
a valid object. `python -m pytest tests/test_config.py -x` — covers AC #9 (override applies, others keep default) and invalid-YAML/bad-direction/missing-key fail-fast.
<!-- sdd-owner: implementation -->

### T4. `fetcher.py` — fetch_html with timeout, retries, exponential backoff — ✅ PR1a implemented

**Files:** `alert-monitor/fetcher.py`.
**Depends:** none (consumed later by scheduler).
**Description:** Implement design §2/§3 `fetcher.FetchResult` dataclass and `fetch_html(url, *,
timeout, retries, backoff_base_seconds)` using `httpx`. Retry on connection error/timeout/server
error up to `retries` with backoff `base * 2^attempt`; non-2xx records a failed result; returns
structured `FetchResult` with `http_status`, `attempts`, `error`, `ok`.
**Verify:** `python -c "from fetcher import fetch_html; r=fetch_html('http://127.0.0.1:1/main-content', timeout=2, retries=1, backoff_base_seconds=0.1); print(r)"` returns `ok=False` with an error (fast, local unreachable).
<!-- sdd-owner: implementation -->

### T5. `parser.py` — rows, rowspan, status, structural validation (+ fixture + test_parser.py) — ✅ PR1a implemented

**Files:** `alert-monitor/parser.py`, `alert-monitor/tests/fixtures/main_content.html`,
`alert-monitor/tests/fixtures/main_content_empty.html`, `alert-monitor/tests/test_parser.py`.
**Depends:** T3 (SelectorConfig shape).
**Description:** Implement design §2/§3 + spec §5 `parser.py`: `SelectorConfig`, `RawRow`,
`ParseError`, `default_selectors()` (anchored to `td.cuenta-cell`, the row-level
`inactive-row` OFF marker, `roas-bajo`, header `<th>`), and `parse_rows(html, selectors)` using
BeautifulSoup with `features="lxml"`. Propagate account across `rowspan` Cuenta cells; map columns
from header; collect status; set `raw` row HTML. Raise `ParseError` on structural mismatch (fail
fast, no silent partial rows).
**Verify:** `python -m pytest tests/test_parser.py -x` — synthetic `main_content.html` fixture
(no real data) exercises rowspan propagation (AC #7) and per-child-row records; `main_content_empty.html`
raises `ParseError`.
<!-- sdd-owner: implementation -->

### T6. `normalizer.py` — parse_comma_decimal, currency tagging, $×3.5→S/, normalize_rows (+ test_normalizer.py) — ✅ PR1a implemented

**Files:** `alert-monitor/normalizer.py`, `alert-monitor/tests/test_normalizer.py`.
**Depends:** T5 (`RawRow`).
**Description:** Implement design §2/§3 `normalizer.py`: `parse_comma_decimal(text)` treating comma as
decimal and dot as grouping separator (`'2,78'→2.78`, `'1.234,56'→1234.56`); `FX_USD_TO_PEN = 3.5`;
`normalize_rows(raw, *, fx_usd_to_pen, check_ts)` producing `NormMetric` records — tag currency
`$→USD`/`S/→PEN`, emit `cost_result_usd`, `cost_result_pen` (USD value converted ×3.5), `roas`.
**Verify:** `python -m pytest tests/test_normalizer.py -x` — AC #6 (`$ 2,78 → 2.78` USD), dot-grouping
case, and AC #5 (`$ 10,89 → PEN 10.89×3.5 = 38.115`).
<!-- sdd-owner: implementation -->

### T7. `store.py` — SQLite schema, snapshots, failed_fetch, incident load + atomic CAS — ✅ PR1b implemented

**Files:** `alert-monitor/store.py`.
**Depends:** none (only stdlib sqlite3 + dataclasses from design).
**Description:** Implement design §2/§3 `store.Store`: create/migrate the spec §2 tables
(`metric_snapshots`, `failed_fetches`, `incident_state` with UNIQUE(campaign, rule_id, metric) and
indexes); `insert_snapshots`, `record_failed_fetch`, `load_incidents -> dict[IncidentKey, IncidentState]`,
and `compare_and_swap_incident(key, expected, new) -> bool` wrapped in a `BEGIN IMMEDIATE`
read-modify-write transaction; `touch_last_notified`; `close`. Single-threaded, single `.db` file.
**Verify:** `python -c "from store import Store; s=Store(':memory:'); print('ok')"` prints `ok`;
a follow-up temp-DB smoke test seeds an incident and loads it back (restart-restore precondition for AC #10).
<!-- sdd-owner: implementation -->

### T8. `rules.py` — resolve_level, classify, evaluate, default/override resolution (+ test_rules.py) — ✅ PR1b implemented

**Files:** `alert-monitor/rules.py`, `alert-monitor/tests/test_rules.py`.
**Depends:** T3 (`effective_threshold`, `RuleSpec`), T6 (`NormMetric`).
**Description:** Implement `rules.py`: `resolve_level(rule)` for `above` = `threshold × resolve_factor`
and `below` = `threshold × (1 + (1 - resolve_factor))`; `classify(value, rule) -> within | cross-fire |
in-hysteresis | cross-resolve`; `evaluate(metrics, cfg) -> list[RuleEval]` resolving each metric's
effective threshold via `effective_threshold`.
**Verify:** `python -m pytest tests/test_rules.py -x` — level math and AC #9 override resolution
(Campana Alpha 45 vs default 60; Campana Beta ROAS 2.5 vs default 2).
<!-- sdd-owner: implementation -->

### T9. `fsm.py` — IncidentState, transition pure function (OK→FIRED→RESOLVED→OK) (+ test_fsm.py) — ✅ PR1b implemented

**Files:** `alert-monitor/fsm.py`, `alert-monitor/tests/test_fsm.py`.
**Depends:** T8 (`RuleEval`, `classify`).
**Description:** Implement design §4 + spec §4 `fsm.py`: `IncidentKey`, `IncidentState`, and the pure
`transition(state, eval, now, reminder_interval_minutes) -> (IncidentEvent, IncidentState)` covering
dedup (no 2nd FIRED on consecutive cross-fire), cooldown/reminder cadence (reminder only when
`elapsed >= reminder_interval_minutes`, `reminders_sent += 1`), hysteresis band (no resolve between
fire and resolve levels), silent close to OK on cross-resolve (no RESOLVED message —
RESOLVED remains an internal transient state). Notifier-timestamp
advancement is delegated to the caller (the FSM returns a candidate next state). Pure/no-I/O.
**Verify:** `python -m pytest tests/test_fsm.py -x` — mock-free cases for AC #1 (OK→FIRED on cross-fire),
AC #2 (2nd cross-fire → NONE), AC #3 (cooldown < cadence → NONE; ≥ cadence → REMINDER), AC #4
(hysteresis 62 stays FIRED; drop below resolve → silent close to OK), and AC #8 (ROAS < 2 fires).
<!-- sdd-owner: implementation -->

### T10. Restart-restore test wiring for incident state (AC #10) — ✅ PR1b implemented

**Files:** `alert-monitor/tests/test_fsm.py` (additional test) and/or `alert-monitor/tests/test_store.py`.
**Depends:** T7, T9.
**Description:** Seed `incident_state` FIRED in a temp SQLite DB, load via `Store.load_incidents()`,
run a cross-fire `transition`, and assert NO duplicate FIRED is emitted (design §7.2 restart-restore).
Pure/DB-local fixture, no real data.
**Verify:** `python -m pytest tests/test_fsm.py tests/test_store.py -x` passes the restart-restore case.
<!-- sdd-owner: implementation -->

---

## Workload C — Delivery (notifier, scheduler, daemon main, cron entry)

### T11. `notifier.py` — format_message (spec §6 HTML) + send_telegram with retry; mockable

**Files:** `alert-monitor/notifier.py`.
**Depends:** T9 (`IncidentEvent`).
**Description:** Implement `format_message(event)` producing the FIRED/REMINDER HTML-markup
templates from spec §6 (RESOLVED templates were removed by product decision); `send_telegram(event, *, bot_token, chat_id, timeout, retries,
backoff_base_seconds) -> SendResult` reading nothing from env directly (token/chat passed in, per
design §2), POSTing `https://api.telegram.org/bot<token>/sendMessage` with `{chat_id, text,
parse_mode:"HTML", disable_web_page_preview:true}`, bounded retry+backoff on failure. **Must be
injectable/mockable** so `SendResult.ok` can drive store timestamp advancement without a real token.
**Verify:** Run against a fake token to confirm the error path returns a non-ok `SendResult` with no
exception (message send will fail server-side); confirm the retry/backoff and failure surfaces are
exercised via a mocked `httpx` client in a test (design §7.2).
<!-- sdd-owner: implementation -->

### T12. `scheduler.py` — build_daemon + run_check_safe exception isolation

**Files:** `alert-monitor/scheduler.py`.
**Depends:** T4, T11 (pipeline pieces); tested independently.
**Description:** Implement `build_daemon(run_check, *, interval_minutes, jitter_seconds) ->
BlockingScheduler` (APScheduler, single `interval` job with manual `uniform(0, jitter_seconds)`
sleep before each run, `max_instances=1`, `coalesce=True`, `misfire_grace_time=600`) and
`run_check_safe(run_check)` that catches per-check `Exception`, logs the traceback at error, returns
bool, and never lets one bad check kill the process.
**Verify:** `python -c "from scheduler import build_daemon; s=build_daemon(lambda: None, interval_minutes=10, jitter_seconds=1); print(type(s).__name__)"` prints `BlockingScheduler`; a unit test injects a raising `run_check` and asserts `run_check_safe` returns `False` and the process survives.
<!-- sdd-owner: implementation -->

### T13. Wire the daemon — `main.py` (pipeline, state restore, scheduler)

**Files:** `alert-monitor/main.py`.
**Depends:** T3, T4, T5, T6, T7, T8, T9, T11, T12.
**Description:** Daemon bootstrap: load+validate config, init `Store`, build pipeline components,
load persisted incidents (`load_incidents`) to seed FSM, and replicate the design §5.2 `check()`
loop — fetch → (fail → `record_failed_fetch`, no eval) → parse (fail → `record_failed_fetch`) →
normalize → `insert_snapshots` → evaluate per rule → `transition` → on non-NONE event call
`send_telegram`; only on `SendResult.ok` advance `touch_last_notified` (REMINDER increments
reminders) and `compare_and_swap_incident`; on send-failure log error and do NOT advance the
timestamp (re-attempt next check) → `start()` scheduler and block, clean Ctrl-C/SIGTERM shutdown.
Clean shutdown closes the store.
**Verify:** run the daemon briefly against an unreachable/disposable target and confirm the log shows
per-check handling (`failed_fetch`, no crash), then Ctrl-C for graceful shutdown.
<!-- sdd-owner: implementation -->

### T14. Cron alternative — `fetch_eval_notify.py` (one pipeline pass)

**Files:** `alert-monitor/fetch_eval_notify.py`.
**Depends:** T13 (all pipeline pieces wired and importable).
**Description:** `run_once()`: exactly one pipeline pass reusing the same components as `main.py`
(config/fetch/parse/normalize/store/evaluate/fsm/notify) and exit (design §0, §8 step 10). State is
in SQLite so cron is safe across runs; cadence is scheduler-managed by cron, `poll_interval_minutes`
only documents intent. Document cron entry (`*/5 * * * *`) in README skeleton.
**Verify:** `python fetch_eval_notify.py` runs a single check against a safe/disabled target and
exits 0; log shows `rows=... events=...` (or a clean failed-fetch audit if unreachable).
<!-- sdd-owner: implementation -->

---

## Workload D — E2E / deployment vs the real target (step 11)

### T15. Real-target E2E verification + synthetic incident

**Files:** runtime-only `alert-monitor/.env` (gitignored), `alert-monitor/config.yaml` (local,
gitignored if it references secrets); no committed secrets. Optional anonymization helper to refresh
`tests/fixtures/*.html` from a real capture (must strip real campaign values).
**Depends:** T13/T14.
**Description:** Set real env secrets in gitignored `.env` (`TL_TOKEN`, `CHAT_ID`);
use a local `config.yaml` with `target.url = http://177.7.32.52:5001/`,
`source.html_url = /main-content`. Verify: (1) `curl -s http://177.7.32.52:5001/main-content | head -c 500`
confirms reachability; (2) run `python main.py` for ≥ one full cycle and observe `rows=N ... events=...`
in the log; (3) temporarily lower a campaign threshold to force a synthetic incident, confirm a real
FIRED → REMINDER (~1h cadence rule) Telegram sequence; on threshold restore the incident closes
silently (no RESOLVED message — product decision). Restart the process while FIRED and confirm no duplicate FIRED (AC #10).
Unit test fixtures must be refreshed only from anonymized data; the raw real capture is never committed.
**Verify:** end-to-end Telegram FIRED/REMINDER observed for a synthetic incident; restart
produces no duplicate; threshold restored to defaults and no residual incident in `incident_state`.
<!-- sdd-owner: implementation -->

---

## Workload grouping → PR split (chained)

| PR | Tasks | Focus | Est. changed lines |
| --- | --- | --- | --- |
| **PR 1 (base)** | T1–T10 | Scaffolding + core (config, fetcher, parser, normalizer, store, rules, fsm) + their unit tests | ~1,160 |
| **PR 2 (branch off PR 1)** | T11–T14 | Delivery: notifier, scheduler, daemon main, cron entry | ~300 |
| **PR 3 (branch off PR 2)** | T15 | E2E / deployment vs real target (no committed secrets) | ~120 (docs/verify, few LOC) |

All PRs merge to main sequentially: `main ← PR1 ← PR2 ← PR3`. Each PR keeps its own bounded-review
gate; no single PR exceeds the 400-line budget except PR 1 (~1,160), which is the unavoidable core
block — flag it to the reviewer explicitly, or further split PR 1 into two (T1–T6 → T7–T10) if the
reviewer wants each PR under budget. Recommended default: **split PR 1 into PR1a (T1–T6) + PR1b
(T7–T10)** so every PR stays ≤ ~700 changed lines and the correctness-critical parser/normalizer
(T5/T6) can be reviewed first and alone.

---

## Final verification checklist (maps all 10 acceptance criteria)

Each AC maps to how it is verified.

| # | Acceptance criterion (abbrev.) | How it is verified |
| --- | --- | --- |
| AC#1 | cost/result crosses ABOVE threshold → FIRED sent | `test_fsm.py` (OK→FIRED on cross-fire) + T15 e2e synthetic threshold drop |
| AC#2 | No 2nd FIRED on consecutive violating checks | `test_fsm.py` (2nd cross-fire → NONE, dedup) + restart-restore test |
| AC#3 | REMINDER ~1h cadence, never more often | `test_fsm.py` (cooldown < cadence → NONE; ≥ cadence → REMINDER) |
| AC#4 | Incident closes silently when below lower resolve level | `test_fsm.py` (hysteresis 62 stays FIRED; drop below resolve → silent close to OK) + T15 e2e |
| AC#5 | USD `$` converted to PEN with `× 3.5` | `test_normalizer.py` (`$ 10,89 → 38.115`) |
| AC#6 | Comma decimal normalized (`$ 2,78 → 2.78`) | `test_normalizer.py` + `parse_comma_decimal` case |
| AC#7 | `rowspan` Cuenta propagates to child rows | `test_parser.py` (synthetic fixture) |
| AC#8 | ROAS below 2 fires | `test_fsm.py` (ROAS cross-fire) + `test_rules.py` level math |
| AC#9 | Per-campaign override without code edit | `test_config.py` / `test_rules.py` (Campana Alpha 45 vs default 60) + `config.example.yaml` |
| AC#10 | Incident state restored across restart | `test_fsm.py`/`test_store.py` restart-restore test + T15 real restart, no duplicate FIRED |

Plus non-AC normative checks: structure-mismatch → `ParseError` (parser test), failed fetch recorded
and NOT evaluated (`test_fsm`/store/logger), send-failure does NOT advance `last_notified_at`
(mocked notifier test, design §7.2).

**Definition of ready:** AC#1–10 all green (unit + where applicable e2e), no secrets committed,
`.gitignore` gates verified, T15 synthetic incident fully observed on the real target.

---

## Rollback

Monitor is fully external; rollback = stop the process/cron and delete `monitor.db`. The Flask
dashboard is unaffected. Removing the chained PRs from the branch set reverts cleanly to no-op.
