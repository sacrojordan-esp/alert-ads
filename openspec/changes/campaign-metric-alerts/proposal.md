# Change proposal: campaign-metric-alerts

**Status:** Proposed
**Project:** alert-ads
**SDD phase artifact:** proposal / PRD

---

## Problem statement

An operator of advertising campaigns monitors a set of campaigns through a
self-hosted Flask dashboard (`http://177.7.32.52:5001/`, Werkzeug). The
dashboard shows key metrics per campaign, including **cost/result** (in a mix
of USD `$` and PEN `S/`) and **ROAS**. Today the operator must open the page
manually and watch the numbers to know when a campaign exceeds its cost target
or drops below a healthy ROAS. That is slow, error-prone, and easy to miss
outside business-hours attention windows.

This change introduces a detached, independent monitor that watches the same
metrics and pushes timely Telegram alerts when a campaign crosses a threshold,
so the operator is notified without touching (or modifying) the dashboard
application itself.

## Why / objective

- **What it solves:** automatic, threshold-driven alerting for cost/result and
  ROAS on a campaign dashboard that the user owns but does not want to modify.
- **For whom:** the campaign operator (single user initially).
- **Outcome:** the operator only opens the dashboard when an incident matters;
  critical threshold crossings and recoveries arrive on Telegram without manual
  polling.

### Decision constraints (already resolved in the explore phase — not reconsidered here)

- **Independence:** the user decided **NOT to touch the dashboard app**. Total
  isolation; the monitor is an external system.
- **Data source:** scrape the server-rendered HTML fragment `/main-content`
  already served via htmx every 30s. **No Playwright in the MVP** — the target
  is plain server-rendered HTML, not a SPA.
- **Mechanism:** polling every **5 min with jitter** (no WebSocket).
- **Stack (MVP):** Python + `httpx`/`requests` + BeautifulSoup +
  APScheduler/cron + SQLite. Notifications via **Telegram Bot API**.
- **Thresholds** live in a **config file** (YAML/JSON), not in code. ~20–30 rows.
- **Channels (MVP):** Telegram only.
- **Liveness alert** (no-data scenario): out of scope for MVP.

---

## User stories

- **As a campaign operator,** I want to be alerted via Telegram when a campaign's
  `cost/result` exceeds S/ 60.00 (or the configured threshold), so I can react
  without continuously watching the dashboard.
- **As a campaign operator,** I want to be alerted when ROAS drops below 2 (or the
  configured threshold), so I can protect return on ad spend early.
- ~~**As a campaign operator,** I want a recovery ("resolved") message when the metric
  comes back inside the threshold, so I know the incident is closed.~~ **SUPERSEDED
  by product decision (commit "Corregido RESOLVED"): resolved messages are
  disabled — the incident closes to OK silently.**
- **As a campaign operator,** I want periodic reminders while a violation persists
  (so I do not rely on a single first-fire alert), but **not** a message on every
  5-minute check.
- **As a campaign operator,** I want thresholds to be changeable in a config file
  without editing code or redeploying.
- **As a campaign operator,** I want the monitor to keep track of incidents across
  restarts, so a restart does not re-fire or re-resolve stale alerts incorrectly.

---

## Scope — MVP (in-scope)

- **Source integration:** scrape the `/main-content` HTML fragment of the Flask
  dashboard.
- **Polling:** every 5 minutes with jitter; no WebSocket.
- **Thresholds:** per-metric and per-campaign thresholds defined in a **config file**
  (YAML/JSON); shipped defaults apply when a campaign has no override.
- **Parsing & normalization:**
  - extract `cost/result` and `ROAS` per campaign row;
  - handle **comma decimals** (e.g. `$ 2,78`, `S/ 60,34`);
  - handle `rowspan` on the **"Cuenta"** (account) column, where the account is
    repeated across multiple child rows;
  - detect currency label (USD `$` vs PEN `S/`);
  - **normalize cost to PEN (`S/`) using `$ × 3.5 = S/`** before evaluating
    thresholds.
- **Incident state machine (FSM):** per campaign/metric states
  `OK → FIRED → RESOLVED`, with cooldown, hysteresis, dedup, and reminder logic.
- **Telegram notifier:** Bot API notifications for fire and remind events (a
  resolved incident closes to OK silently — no message; resolved notifications
  removed by product decision).
- **SQLite snapshot store:** persisted current status/metrics for state continuity
  and auditability across restarts.
- **Scheduler:** APScheduler (or cron) driving the polling loop.

---

## Business rules (confirmed with the user — normative)

1. **Re-alert:** alert when crossing the threshold (OK→FIRED) **and** periodic
   reminder (~every 1h) while the violation persists. **Not** on every check.
2. **Resolution:** yes — the incident closes to **OK silently** when the metric
   returns within the threshold. No "resolved" message is sent: resolved messages
   are disabled by product decision (commit "Corregido RESOLVED").
3. **Hysteresis:** two levels — fire above the threshold; resolve after falling back
   below a lower level (avoids flapping).
4. **Default thresholds:**
   - **cost/result:** fires when it **exceeds S/ 60,00**. The table mixes USD (`$`)
     and PEN (`S/`); conversion is **`$ × 3.5 = S/`**. The monitor must normalize (convert) cost to `S/` before evaluating.
   - **ROAS:** fires when it **drops below 2**.
   - All are configurable in the config file; the values above are the defaults.
5. **Normalization:** handle comma decimals (e.g. `$ 2,78`, `S/ 60,34`), rows with
   `rowspan` in the "Cuenta" column (account repeated across rows), and currency
   labelling (USD/PEN).

---

## Out of scope (non-goals)

- WhatsApp, webhook, or dashboard UI notification channels.
- Public REST API for configuring thresholds.
- **Liveness / no-data alert** (no alert when data stops arriving).
- Self-healing of the ingestion pipeline (e.g. retry backfill on scrape failure).
- Cluster/load-balanced/K8s deployment.
- Exposing a web backend of the monitor itself to the Internet.
- Alerting across multiple pages/platforms (single dashboard only in MVP).

---

## Acceptance criteria

- **DADO** a campaign whose `cost/result` is below the threshold, **CUANDO** the
  normalized cost crosses **above** the threshold, **ENTONCES** a Telegram FIRED
  alert is sent with the campaign and metric details.
- **DADO** a FIRED incident triggered in the same check, **CUANDO** the next check is
  also above threshold, **ENTONCES** **no** second FIRED alert is sent (dedup on
  consecutive checks).
- **DADO** a FIRED incident that persists, **CUANDO** ~1 hour has elapsed since the
  last notification, **ENTONCES** a periodic reminder is sent; repeated while the
  violation persists, never more often than the reminder cadence.
- **DADO** a FIRED incident with the metric still above the fire level, **CUANDO**
  the metric drops **below the lower (resolve) level**, **ENTONCES** the incident
  transitions to OK **silently** — no RESOLVED message is sent (resolved messages
  disabled by product decision).
- **DADO** a value in USD (`$`) for cost/result, **CUANDO** it is evaluated,
  **ENTONCES** it is converted to `S/` with `$ × 3.5` before the threshold check.
- **DADO** a `cost/result` value displayed with a comma decimal (e.g. `$ 2,78`),
  **CUANDO** it is parsed, **ENTONCES** it is normalized to a numeric value
  (2.78) with correct currency.
- **DADO** a campaign row group using `rowspan` on "Cuenta", **CUANDO** rows are
  parsed, **ENTONCES** the account applies to all child metric rows correctly.
- **DADO** a campaign with ROAS below 2 (default), **CUANDO** it is evaluated,
  **ENTONCES** it fires an alert.
- **DADO** the default thresholds and ~20–30 campaign rows, **CUANDO** the monitor
  starts, **ENTONCES** all thresholds can be overridden per campaign from the
  config file without editing code.
- **DADO** a persisted incident, **CUANDO** the monitor process restarts, **ENTONCES**
  the incident state (OK/FIRED/RESOLVED, dedup timestamps) is restored so no
  duplicate alert fires and no stale resolution bookkeeping is emitted.

---

## Success metrics / definition of ready

- Alerts are delivered within ~5 minutes of a threshold crossing (poll cadence).
- No duplicate fire/resolve events per incident; reminders respect the ~1h cadence.
- Zero false positives from parsing edge cases (comma decimals, currency, rowspan)
  on the monitored table across a 7-day observation window.
- Thresholds changeable purely by editing the config file (no code change).
- Incident state survives process restarts without duplicate notifications.

---

## Known risks

- **HTML parsing fragility:** the scraper depends on the dashboard's markup; any
  change to `/main-content` classnames/table structure can silently break parsing.
  Mitigation: strict parse-and-validate, fast failure and clear logs on structural
  mismatch.
- **Currency conversion assumption:** `$ × 3.5` is a fixed exchange-rate heuristic;
  if the real FX diverges, cost comparisons shift. Mitigation: centralize the rate
  so it is trivial to adjust and document the simplification.
- **Value normalization edge cases:** mixed decimals (`2.78` vs `2,78`), currency
  labels that may drift, or rowspan layout changes could produce wrong metrics or
  missed rows.
- **Market/idempotency:** Telegram send failures could cause missed reminders; need
  reliable send tracking in SQLite to avoid duplicate or lost notifications.
- **No-data vs in-threshold ambiguity:** without a liveness alert (out of scope), a
  silent scrape failure could be confused with "everything is fine"; acknowledged
  gap for MVP.

---

## Rollback

Because the monitor is fully external and touches neither the dashboard app nor its
data, rollback is trivial: stop the polling process and remove the SQLite file. The
Flask dashboard remains unaffected in all cases.

## Impact / affected areas

- New external monitor process (no changes to the Flask dashboard).
- SQLite state store (new, local to the monitor).
- Telegram bot token and target chat id (secrets, not committed).
- Config file for thresholds (new, owned by the operator).
