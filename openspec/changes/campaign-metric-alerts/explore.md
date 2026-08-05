# Exploration: alert-ads — Campaign Metric Monitoring & Alerts

- **Phase**: exploration (SDD)
- **Project**: alert-ads (greenfield, empty repo, openspec scaffold only)
- **Status**: success
- **Date**: 2026-07-31
- **skill_resolution**: none (project skill registry is empty)

---

## 1. Problem / Goal

The user wants to **observe a web page** that contains tables of advertising campaign
metrics (columns such as `cost` / `result` per campaign). Whenever a metric crosses a
user-defined threshold, they want to receive an **alert** on a channel such as Telegram,
WhatsApp, or another channel. There is no defined architecture yet.

A "page" here is almost certainly a **third-party analytics/ad-management dashboard**
(the user speaks of *"una página web que contiene tablas con métricas"* and in question 1
explicitly mentions "scraping/monitoreo de una página web ajena" — a foreign/external page).
This external, possibly login-protected, JS-rendered dashboard is the dominant constraint.

> **LATER CORRECTION (2026-07-31, after live site mapping):** the dashboard is **the user's
> own Flask app** running on their own VPS (probed live: `http://177.7.32.52:5001/` → HTTP 200,
> `Server: Werkzeug/3.1.8 Python/3.9.25` = Flask; auto-refresh via htmx `hx-trigger="load, every 30s"`
> on `/main-content`; internal endpoints include `/main-content` (HTML fragment w/ sorting) and
> `/api/revisiones/save` (POST). Table columns: Campaña, Cuenta, RESUL, cost/result ($), importe ($),
> ROAS, Estado, REVISION, NOTAS; ~20-30 rows; user wants data updated every 5 min, threshold config
> via file, Telegram as first channel). This **changes the optimal ingest approach**: because the
> target is the user's own code/data, scraping the emitted HTML is the *worst* option. The robust,
> simplest path is a **JSON endpoint added to the existing Flask app** (or reading the same DB the
> app consumes), consumed by a separate small polling service. This removes all scraping fragility.
> See §8 "Owner-site correction". The generic foreign-page analysis below still holds as context
> and as a fallback if the JSON/DB path is deferred.

---

## 2. Question 1 — WebSocket vs Polling for observing a foreign page

### Key reality

You **cannot** open a WebSocket to a page you do not control unless the page's own
javascript exposes a websocket endpoint that you are authorized to consume. For a
*foreign* dashboard, WebSocket is almost never an option because:

- The WS endpoint is not documented and its payload/protocol is internal.
- Connecting to it may violate ToS / trigger anti-bot.
- Authentication/session semantics (cookies, tokens) for a WS handshake are brittle when
  the page is owned by someone else and can change at any time.

Therefore, for a foreign page, **polling is the default**: you periodically re-fetch the
metrics and diff them.

### When each is appropriate

| Approach | Best for | Tradeoffs |
| --- | --- | --- |
| **Polling (chosen for MVP)** | Foreign/anonymous pages, any HTML/JSON/README endpoint; simple to reason about. | Latency = interval (5s–15min). Wasted fetches when nothing changes. Throttling/backoff needed to avoid bans. Easy to implement, easy to backfill. |
| **WebSocket (page-side push)** | Pages you **own** or that explicitly expose a public/authorized WS, or very high-frequency/low-latency requirements (e.g. <1s). | Push removes polling overhead; but adds persistent connection management, reconnects, auth, heartbeat. Not available on foreign pages in practice. |
| **Hybrid / Event hooks** | Owned pages with webhook/SSE support. | Not applicable for foreign pages. |

### Recommendation for this system

Use **polling with a configurable interval per scrape job** (default e.g. every 5 minutes,
tunable per campaign/site). Add **jitter** (randomized delay) and **adaptive backoff** on
failure. This is the pragmatic answer for a foreign page; revisit WebSocket push only if a
controlled endpoint becomes available (then it is an optimization, not a redesign).

---

## 3. Question 2 — How to obtain the data

Four approaches, from most to least desirable:

### (a) Native API / JSON endpoint (PREFERRED whenever possible)

- **What**: The page loads its table from an XHR/fetch to `/api/...` returning JSON, often
  even if the visible page is JS-rendered.
- **How to find**: Use the browser DevTools Network tab → reload → look at `XHR`/`Fetch`
  requests that return the metric payloads. Inspect whether a static JSON/CSV export also
  exists on the dashboard.
- **Pros**: Small payload, stable structure, no DOM parsing, easy to normalize.
- **Cons**: Usually requires the **same session/cookies** as the logged-in page; the API is
  unofficial, may be rate-limited, and can change. Must authenticate first.
- **MVP fit**: **Yes, primary path.** Even when the screen is React-rendered, the data often
  arrives over a JSON endpoint. Reverse-engineering this endpoint is usually a 1-day effort
  and far more robust than DOM scraping.

### (b) Static HTML scraping

- **What**: If the page is server-rendered, parse the returned HTML with an HTML parser
  (BeautifulSoup / Cheerio) and extract `<table>` cells.
- **Pros**: Simple; no browser needed; fast and light.
- **Cons**: Structure-sensitive (CSS class changes break it); cannot handle client-side
  rendering; needs careful selectors.
- **MVP fit**: **Yes, only for genuinely static pages** (rare for ad dashboards, which are
  almost always SPAs).

### (c) Browser automation / headless (Playwright, Puppeteer) for JS-rendered pages

- **What**: Drive a headless Chromium that executes JS, waits for the table to render, and
  extracts cells (`page.locator('table tr')…` → cell text).
- **Pros**: Handles React/Vue SPAs, element hydration, tables that render after async
  fetch; can click pagination/filters if the table requires interaction.
- **Cons**: Heaviest option (memory, CPU), slowest, most fragile, easiest for the target to
  block (headless detection), more moving parts to maintain.
- **MVP fit**: **Yes, as fallback** only for tables reachable **only** via client-side
  rendering and interaction. Prefer the JSON API (a) first — the browser automation for
  those cases is usually just a "fetch the underlying JSON" step.

### Note on tables requiring interaction (pagination, date filters)

Two sub-cases:

1. If interaction just triggers an API call, reuse approach (a) by calling that API directly.
2. If data only exists after real UI interaction (clicking "Next"), Playwright is required.

### (d) Exposing your own "webhook"

- **What**: Expose an HTTP endpoint on your own service (e.g. `/ingest/{campaign}`) that the
  *target owner* or the user can POST metric payloads to.
- **Pros**: Zero scraping; the owner/user push the data; most reliable and ToS-friendly.
- **Cons**: Requires the data producer to cooperate. Only viable when the user can obtain an
  export, integration token, or the page owner offers webhooks.
- **MVP fit**: **Design the ingest boundary now** (so ingestion is source-agnostic), but
  *activate it only if* a partner/owner or paid export becomes available. For the raw
  foreign page, the scraper/API path covers it.

### Recommendation (combined pipeline)

1. For each monitored site, try to **capture the underlying JSON API** after login.
2. If none/fragile, fall back to **headless Playwright** for that site.
3. Keep the ingest layer **source-agnostic** so a real webhook/export can be plugged later
   with no changes downstream.

### Authentication / login

- Credentials are per-site secrets. Use a credential store (env for MVP, secret manager
  later). Keep sessions: store the session cookie/token after a first login and refresh it
  on 401. Prefer token/SAML/SSO credentials over passwords where the site allows.
- Design login as a distinct module so each target's auth flow is isolated.

---

## 4. Question 3 — Stack recommendation

### Options compared

| Stack | Learning curve | Maintenance | Scraping ecosystem | Scheduling | Alerts | Verdict |
| --- | --- | --- | --- | --- | --- | --- |
| **Python + Playwright + APScheduler/FastAPI** | Low–med | Low | Excellent (Playwright, BeautifulSoup, requests, httpx) | Good (APScheduler) | Easy (huge lib env: python-telegram-bot, whatspy/APIs) | **Recommended for MVP** |
| **Node/TS + Playwright** | Med | Med | Very good (Playwright is native-Node) | Good (node-cron / BullMQ) | Good | Contender if team is JS-only |
| **Go + chromedp** | High | Med–high | Weaker DOM/parse toolkit, hand-rolled | Good | Fine | Overkill for MVP; prefer for high-scale daemons |
| ASP.Net / Java / etc. | High | High | Worse scraping/first-class browser tooling | — | — | Not recommended |

### Chosen: **Python + Playwright + APScheduler (+ optional FastAPI)**

Rationale (with the criteria given):

- **Learning curve & maintenance**: Python is approachable; Playwright's API is clean and
  has built-in auto-waiting, lowering selector fragility. Single language for scraping,
  normalization, rules, and notifiers.
- **Ecosystem**: Python has the deepest scraping library set (Playwright for JS pages,
  BeautifulSoup/selectolax for static HTML, httpx/requests for JSON APIs) plus mature bot
  libraries for channels (python-telegram-bot, WhatsApp Business API clients).
- **Scheduling**: APScheduler supports cron in-process — perfect for a single MV P process
  without a full task broker. FastAPI optional later if we need a webhook/HTTP ingest or a
  small config API.
- **Alerting**: lightweight wrappers around Telegram/WhatsApp HTTP APIs — trivial in Python.
- MVP keep-it-small: run **APScheduler in one long-running process**; no DB cluster, no
  Kubernetes.

---

## 5. Question 4 — System design (architectural model)

### Data flow (end to end)

```
[Target page / JSON API / CSV export]   ← sources
        │  (fetcher polls per job)
        ▼
+----------------------+
|    SCHEDULER         |  (APScheduler/Cron: per-site interval + jitter)
+----------------------+
        │ trigger
        ▼
+----------------------+
|    FETCHER           |  login/session → get raw payload (JSON/HTML)
+----------------------+
        ▼
+----------------------+
|    NORMALIZER        |  map raw→canonical CampaignMetrics{campaign_id,
+----------------------+  metric, value, ts, source}
        │  (validate, sanitize, backfill missing)
        ▼
+----------------------+
|   PERSIST SNAPSHOT   |  append/set current metric to store (history + latest)
+----------------------+
        ▼
+----------------------+
|    THRESHOLD ENGINE  |  evaluate rules per campaign → produce EVENTS
+----------------------+
        ▼
+----------------------+
|  ALERT DEDUPER/      |  cooldown, flapping guard, state machine →
+----------------------+  decide NOTIFY / RESOLVE / SILENT
        ▼
+----------------------+
|    NOTIFIER (per channel): Telegram / WhatsApp / webhook
+----------------------+
```

### Alert states (finite state machine per campaign+rule)

States and transitions for dedup/cooldown decisions:

- **OK** — metric within thresholds; no alert.
- **FIRED** — threshold crossed and alert sent. Enter now (timestamp) and remain fired
  while condition persists.
- **FIRED_NOTIFY_DUE** — still violated and (re)notify cooldown elapsed → resend a
  *reminder* (not a duplicate).
- **RESOLVED** — threshold no longer crossed → the incident closes to OK **silently**
  (no message; resolved messages are disabled by product decision, commit "Corregido
  RESOLVED").

Key decisions implemented in this layer:

1. **Deduplication**: only notify on state transition `OK→FIRED`. `FIRED→RESOLVED`
   closes the incident silently — no new message. Continuous violation while already
   `FIRED` produces **no** new message (unless a periodic reminder is enabled).
2. **Cooldown / incident age**: within a `FIRED` incident, a *minimum repeat interval*
  (e.g. re-alert every 1h if it persists) prevents spam; the incident is considered "current"
   until it resolves. An optional **escalation** bumps severity on a longer interval.
3. **Flapping guard**: if a rule oscillates across the threshold rapidly, suppress by:
   - **hysteresis band** (cross up at `trigger + ε`, clear down at `trigger − ε`), and/or
   - counting threshold crossings within a window before firing.
   Recommended: **hysteresis** default, plus optional min-duration-before-fire.
4. **Re-alert / resolution**: persistent problems → periodic reminders; when the metric
   returns to normal → close to OK silently (no message; never re-announce).

### Persistence

- Minimal for MVP: SQLite (via SQLAlchemy or plain sqlite3) holding:
  - `metric_snapshots` (campaign, source, metric_name, value, ts).
  - `alerts` (incident state: rule_id, state, fired_at, last_notified_at, resolved_at).
  - `runtime_meta` (last scrape status dry-run, etc.).
- SQLite qualifies for a single-process MVP. Postgres is a later scale-up, keep the storage
  interface behind a thin repository so the swap is cheap.

### Configuration (per campaign)

- Thresholds keyed by campaign: `campaign_id` → rule `{metric: 'cost', operator: '>',
  value: 1000}` with cooldown, hysteresis, channel. Stored as YAML/JSON file for MVP; a
  small config API (FastAPI) is an optional later slice.

### Channel abstraction

- Each channel implements a `Notifier` interface (`async def send(title, body, severity)`).
  Telegram via Bot API, WhatsApp via WhatsApp Business Cloud API / provider, "other channel"
  via a generic webhook. MVP ships Telegram first (easiest, free, no phone verification).

---

## 6. Question 5 — Concrete components (numbered) and slice ownership

| # | Component | Responsibility | Slice |
| --- | --- | --- | --- |
| 1 | **Scheduler** | Runs cron/interval per scrape job with jitter & backoff | **MVP** |
| 2 | **Fetcher** (per-source adapter) | Login/session handling; fetch JSON API or HTML; retries | **MVP** |
| 3 | **Playwright headless fetcher** | Browser automation fallback for JS-only tables | **Post-MVP** (or MVP if no JSON API found) |
| 4 | **Normalizer** | Map raw payload → canonical `CampaignMetrics`; validate types | **MVP** |
| 5 | **Snapshot store** | Persist metric history + latest value | **MVP** |
| 6 | **Threshold engine** | Evaluate rules per campaign → emit events | **MVP** |
| 7 | **Alert de-duper / state machine** | Incident state (OK/FIRED/RESOLVED), cooldown, hysteresis, flapping | **MVP** |
| 8 | **Notifier: Telegram adapter** | Format + send Telegram message | **MVP** |
| 9 | **Notifier: WhatsApp adapter** | WhatsApp messaging via provider API | **Post-MVP** |
| 10 | **Notifier: generic webhook** | POST to arbitrary URL (Slack/Discord/PagerDuty style) | **Post-MVP** |
| 11 | **Config store** | YAML/JSON thresholds + channel settings; later a config API | **MVP (file) / Post (API)** |
| 12 | **Credential/secret manager** | Load site credentials, bot tokens from env/.env; later vault | **MVP (env) / Post (vault)** |
| 13 | **Optional HTTP ingest/webhook endpoint** | Receive pushed metrics/CSV from owner | **Post-MVP** |
| 14 | **Dashboard/status (optional)** | Read-only view of last snapshots & alert states | **Post-MVP** |

MVP slice = items 1,2,4,5,6,7,8 + (3 only if required by target) + 11,12 via env/file.
Later slices = 3,9,10,13,14 + hardened secret management.

---

## 7. Additional considerations

### 7.1 Alert reliability

Patterned in §5 state machine: dedup, cooldown/incident age, flapping guard (hysteresis +
min-duration), re-alert on persistence, silent close on resolve (no message). Also worth adding in MVP: an
optional **data freshness/liveness alert** (if a scrape fails repeatedly or a campaign
disappears, notify the operator — "no data" is itself an anomaly).

### 7.2 Scraping risk / ToS / anti-bot (foreign page)

- Risks: IP blocking, ToS violation, CAPTCHA, bot detection, legal exposure (data is not
  always free to monitor at scale).
- **Mitigations**:
  - Prefer the underlying JSON API and limit frequency; add jitter + backoff.
  - Respect `robots.txt` and rate limits where visible.
  - Use rotating/paid residential proxies *only if* justified; prefer polite single-IP
    fetching for small scale.
  - Avoid aggressive headless-browser tricks (stealth) that skirt CAPTCHA — those are the
    most legally/ToS-fragile.
  - Cache aggressively and don't re-fetch identical data.
- **When to prefer export/API instead of scraper**: whenever the user actually owns the
  account/data or can get an official API/CSV export, or when the page is heavily
  anti-bot-protected (reCAPTCHA, WAF). A negotiated API or monthly CSV export is more
  sustainable, cheaper to run, and ToS-safe. Recommend negotiating access early.

### 7.3 Does it need its own backend / where to host?

- A **long-running daemon** (single process + APScheduler) is the MVP model: no external
  hosting requirement beyond a machine that stays on (small VPS, e.g. $5/mo, or a home VM).
  It does not need to be exposed to the internet unless the webhook ingest (item 13) is
  used.
- Alternative: **cron/contiki-style**: run `fetch+eval+notify.py` via system cron. Even
  simpler to operate and observability is trivial via logs. Downside: no in-memory state
  between runs for dedup — but state lives in SQLite anyway, so cron works fine for MVP.
- Recommended MVP hosting: a small always-on VPS (or cron on an always-on box). Since
  state is persisted, **cron is sufficient**; a daemon adds scheduler flexibility but no
  hard requirement.

### 7.4 Security

- Store site login credentials and channel bot tokens in env vars / a local `.env`
  (gitignored). Never commit secrets.
- For MVP, getenv-based credential loading; later move to a secret manager (Doppler, AWS SSM,
  Vault) and encrypt stored tokens at rest.
- Chat channel: restrict Telegram bot to a fixed chat_id (allowlist) so only the user's chat
  receives alerts; validate inbound webhook payloads if item 13 is ever enabled.
- TLS not required for cron/daemon unless exposing the webhook ingest (then put it behind
  HTTPS/reverse proxy).
- Keep normalizer sanitization strict (no arbitrary text rendering); messages should be
  formatted application-side.

### 7.5 Observability of the system itself

Out of strict scope but cheap and valuable for MVP: log each scrape (status, duration,
rows); record failures in `runtime_meta`; expose a `/health` only if a daemon/HTTP exists.

---

## 8. Recommended architecture (summary)

**Layer 1 — Ingest**: per-site fetcher adapter tries (a) JSON API after login → (b) static
HTML → (c) headless Playwright. Source-agnostic ingest boundary ready for a future
owner-push webhook.

**Layer 2 — Processing**: periodic polling (APScheduler or cron) with jitter/backoff →
normalize → persist snapshot to SQLite.

**Layer 3 — Intelligence**: threshold engine evaluates per-campaign rules → incident
state machine (OK/FIRED/RESOLVED) with cooldown, hysteresis, dedup → notifier.

**Layer 4 — Delivery**: Telegram MVP (`python-telegram-bot` / raw Bot API), pluggable for
WhatsApp/webhook later.

**Stack**: Python + Playwright + APScheduler + SQLite (+ optional FastAPI later). Single
always-on process or cron; hostile-to-scrape targets should be migrated to official
API/CSV where possible.

### 8.1 Rev after owner-site mapping (2026-07-31)

Given the dashboard is the user's **own Flask app on their own VPS**, the recommended
architecture simplifies decisively:

- **Ingest becomes FIRST-PARTY**: add a small read-only **JSON endpoint** (e.g. `/api/campaigns`)
  to the existing Flask app that returns the campaign rows as JSON, OR have the monitor read the
  same SQLite/DB the app uses. This eliminates scraping, selector fragility, and anti-bot risk
  entirely and is a trivial change on the user's side. This is the **recommended primary path**.
- Polling stays: the monitor polls the JSON endpoint **every 5 min** (matching the user's data
  freshness need) with jitter. htmx's 30s `/main-content` refresh on the frontend is a *view*
  concern; the monitor should NOT scrape that HTML fragment. A WebSocket is unnecessary for
  5-min polling.
- Stack: **Python + APScheduler + SQLite** (drop Playwright from the MVP since no headless
  browser is needed when reading JSON/DB). Add `requests`/`httpx` for the HTTP poll.
- Remaining components are unchanged: normalizer, threshold engine, incident FSM
  (OK/FIRED/RESOLVED + cooldown + hysteresis/dedup), Telegram notifier.
- As a fallback if the user does not want to (or cannot yet) modify the Flask app, the monitor
  can parse `/main-content` HTML (server-rendered, stable enough) — but this is strictly worse
  and should not be the default.

### 8.2 Scope decisions from interactive question round (2026-07-31)

- Site owner: **user's own VPS** (`http://177.7.32.52:5001/`) → prefer simplest path.
- Thresholds: **flat config file** (YAML/JSON), not per-campaign UI/API for MVP.
- Scale: **20-30 rows**, data refreshed **every 5 min**.
- No-data/failure liveness alerting: **not required** for MVP.
- First channel: **Telegram** (confirmed).

### 8.3 Revised recommended architecture (owner site)

- **Scheduler** (APScheduler or cron) → poll Flask JSON endpoint `/api/campaigns` every 5 min.
- **Fetcher**: `httpx` GET the JSON (same-VPS, or LAN/public with basic auth or token).
- **Normalizer**: map raw JSON rows → canonical campaign metrics (campaña, cost/result, importe,
  ROAS, resultado, estado).
- **Snapshot store**: SQLite (`metric_snapshots`, `alerts`, `config`).
- **Threshold engine**: evaluate per-campaign rules from a YAML config file.
- **Incident FSM**: OK/FIRED/RESOLVED with cooldown + hysteresis/dedup.
- **Telegram notifier**: send alert/resolved messages; channel de-dup via FSM.
- **Security**: protect `/api/campaigns` with a token or plaintext on localhost; bot token via env.

### 8.3a FINAL source-of-truth decision (user choice, 2026-07-31)

> The user chose **full independence from the Flask app**: do **NOT** modify the app, and obtain
> data by **scraping the HTML fragment served at `/main-content`** (same fragment the frontend
> already polls via htmx every 30s). This overrides §8.1's preferred JSON-endpoint/DB path and
> §8.3's JSON fetcher.
>
> **Consequence for the MVP fetcher:**
>
> - GET `http://177.7.32.52:5001/main-content` every 5 min (jitter + adaptive backoff on failure).
> - Parse the **server-rendered HTML table** with `BeautifulSoup` (column/row selectors anchored to
>   current class names, e.g. rows under the `<table>` and `<td class=countess-cell>` cells, the
>   the row-level `inactive-row` class marking OFF campaigns (the old Estado column is
>   gone from the page), `roas-bajo` marker, etc.). Keep selectors in one place.
> - **No headless browser (Playwright) required** — the fragment is server-rendered plain HTML, no
>   client-side rendering. Playwright stays only as a documented fallback should a future
>   third-party JSON-scraped feed or JS-only table appear.
> - Normalization must tolerate the locale formatting (e.g. `$ 2,78` comma-decimal, thousands
>   separators) and the `ROWSPAN`-merged Cuenta cells (account repeated across rows).
> - Accept the trade-off knowingly: HTML-snippet parsing is more brittle than a JSON/DB source;
>   note this as a maintenance risk. The live scrape already returned HTTP 200 and a stable,
>   repeatable structure during exploration, so the approach is feasible.
> - Scope decisions confirmed: flat YAML/JSON threshold config file; 20-30 rows; 5-min cadence;
>   no liveness alerting for MVP; Telegram as first/only channel for MVP.

### 8.4 Final MVP architecture (as decided)

- Python (3.10+), no framework dependency for the monitor itself.
- **Scheduler**: simple loop or APScheduler (`cron`-style, every 5 min with jitter).
- **Fetcher**: `httpx`/`requests` GET `/main-content` → `BeautifulSoup` parse.
- **Normalizer**: rows → canonical metrics (handle `$ 2,78` comma decimals, rowspan Cuenta).
- **Snapshot store**: SQLite (`metric_snapshots`, `alerts`, `runtime_meta`, `config`).
- **Threshold engine**: YAML rules per campaign + global defaults.
- **Incident FSM**: OK/FIRED/RESOLVED + cooldown + hysteresis/dedup.
- **Telegram notifier**: via Bot API; token + chat_id from env; channel de-dup via FSM.

### 8.5 Product/business-rules round 2 (user answered, 2026-07-31)

Confirmed alert semantics to be built into the threshold/FSM design:

1. **Re-alert policy**: fire on **crossing** the threshold AND send a **periodic reminder**
   (e.g. every 1h) while the violation persists. Not on every check.
2. **Resolution message**: NO (later product decision) — the incident closes to OK
   **silently** when the metric returns inside the threshold; no "resolved" message
   is sent (see §5 and commit "Corregido RESOLVED").
3. **Hysteresis**: YES — two levels (fire above threshold, resolve below a lower rearm level) to
   avoid flapping.
4. **Per-metric thresholds** (confirmed, value clarified):
   - **cost/result**: fire when it **exceeds S/ 60.00** per result (user clarified the target
     value — the real table value is `S/ 60,34`, so a default of S/ 60 fires when the cost/result
     goes above ~S/ 60). The table shows `$ 10,89` and `S/ 60,34` — i.e. cost appears BOTH in USD
     and in PEN, and the conversion is **$ × 3.5 = S/**. The monitor must normalize/convert cost
     to S/ (applying `× 3.5` to any USD-denominated cost) before evaluating this threshold.
   - **ROAS**: fire when it **drops below 2.0** (lower-side metric).
   - All threshold values remain overridable in the config file; these are the default rules.

- **Data interpretation note**: the same table mixes currency columns (USD `$` vs PEN `S/`); the
  normalizer must tag currency and apply `× 3.5` where a rule is configured in S/. Default rule
  in PEN. Metadata: this confirms the rowset (~20-30 rows) and the `ROAS` and cost columns are
  the primary alerted metrics.
