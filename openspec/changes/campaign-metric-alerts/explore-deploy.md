# Explore — Deployment: Docker / Docker Compose (sub-phase `deploy`)

**Project:** alert-ads
**Change:** `campaign-metric-alerts`
**Phase artifact:** exploration for the deployment sub-phase `deploy`
**Normative sources (read, not re-opened):** `design.md` (§0, §5, file layout, deps), `spec.md` (§2 SQLite, §7 config/deployment, §8 AC), `alert-monitor/main.py`, `alert-monitor/fetch_eval_notify.py`, `alert-monitor/config.yaml` (local), `.env.example`, `requirements.txt`, `README.md` (Ops / E2E section).
**Trigger / goal:** user wants to move the monitor from a bare process / systemd to **Docker or Docker Compose**, keeping a single Python daemon alive 24/7. Decide between the two, argued.

> Scope boundary: the monitor's core logic is already implemented and verified. This document only decides *containerization*. No monitor source code is changed. No secrets are baked. No Engram save (server down, verified).

---

## 0. Decision (summary)

**Recommendation: Docker Compose**, with a single declared service, even though this is a one-service MVP.

Rationale in one line: this is not "Compose for many services" — it is **Compose as the declarative runtime for one service**, trading a tiny bit of YAML for (a) a repeatable, checkable deploy, (b) deterministic volume + env seeding, and (c) a single `docker compose up -d` / `logs -f` / `restart` command surface that is far easier for an operator who is coming from "systemd, run the process" and wants it *kept alive* without remembering bespoke `docker run` flags.

The alternative (`docker run --restart=always`) is fully viable and is the leanest possible path; it wins on zero extra tooling. It is recommended **only** when the operator wants to avoid any extra file and is fine re-typing flags / keeping them in a shell alias. Because the artifact lives in a repository, is meant to be re-provisioned, and the whole point is *reliability over 24/7*, the Compose file earns its place.

---

## 1. Source-of-truth facts that constrain the design

- **Runtime state lives in one SQLite file** `monitor.db` (3 tables: `metric_snapshots`, `failed_fetches`, `incident_state`) — spec §2. It is the single source of persisted state, and AC #10 (no duplicate FIRED / no stale RESOLVED after restart) depends on this file **surviving container restarts and re-creates**. It must never live inside the container's writable layer.
- **Entrypoint is `python main.py`** — a `BlockingScheduler` daemon. It installs graceful signal handling for **SIGINT and SIGTERM** (`signal.signal(SIGINT/_stop)` / `signal.signal(SIGTERM/_stop)`), calls `scheduler.shutdown(wait=False)` in the handler, and always `store.close()` in `finally`. So the container's default PID-1 process (Python) shuts down cleanly on `docker stop`'s SIGTERM, then exits → clean restart. **Verification: no extra init/supervisor is required for clean shutdown.**
- **Alternative cron entrypoint** `fetch_eval_notify.py` runs one pass and exits (safe because state is in SQLite). Useful as a fallback/`docker run --rm` one-shot smoke, but the daemon is canonical.
- **Hardcoded DB path in `main.py`:** `Store("monitor.db")` — i.e. relative to the WORKDIR; the cron entry uses `MONITOR_DB_PATH`. For Docker we standardize the container working directory (`/app`) and let `monitor.db` land there, mounted to a volume. We also set `MONITOR_DB_PATH=/app/monitor.db` explicitly so both entrypoints agree regardless of CWD.
- **Config is YAML, file-only, threshold edits need no redeploy** (spec: "no code change and no redeploy"). `config.yaml` is the gitignored local config pointing at `http://177.7.32.52:5001/` and declaring **env-var names** `TL_TOKEN` / `CHAT_ID` (values never in the config). `CONFIG_PATH` overrides the config location.
- **`requirements.txt` pins with a documented warning** (verbatim intent): the *original* design pins (e.g. `lxml==5.2.2`) had **no binary wheels for Python ≥ 3.14** and built from source, missing `libxml2/libxslt`. The current pins were raised so that **all packages ship wheels for 3.14** (`lxml==6.1.1`, `httpx==0.28.1`, `beautifulsoup4==4.15.0`, `APScheduler==3.11.3`, `PyYAML==6.0.3`, `python-dotenv==1.2.2`). This is the decisive input for the base image decision (§5).
- No Docker artifacts exist in the change yet (verified: no `Dockerfile`, `docker-compose`, `compose.yaml`, `docker run`, or `systemd` references anywhere in the change).

---

## 2. Question 1 — Docker pure `docker run` vs Docker Compose?

### Bare `docker run --restart=always`

One command, one container. Pros: minimal tooling, no extra files, nothing to explain. Cons for *this* deployment:

- All operational flags (`--restart`, `--volume`, `--env-file`, `--read-only`, workdir, name) live only in the operator's history/shell. They drift and are not reviewable.
- Re-provisioning a fresh VPS (or another host) means retyping the whole command; no record in the repo.
- Nothing enforces the volume mount or env-file — easy to silently run an **ephemeral DB** (violating AC #10) by forgetting `-v`.

### Docker Compose (one service)

A `compose.yaml` files declares name, image, `restart: unless-stopped`, volume, `env_file`, `read_only`, and mounts as **text a human can review**, and it is reproducible (`docker compose up -d` on any host with the same file). For a single service this is still a single file, ~25 lines.

### When does Compose add real value vs friction for ONE service?

- **Real value:** (1) declarative and version-controlled runtime = repeatable deploy; (2) `restart`, volumes, env seeding and config mount are all pinned together so a missing `-v` (ephemeral DB) becomes a review-time error instead of a runtime surprise; (3) `docker compose logs -f` and `docker compose restart` are the natural "keep it alive" UX the operator is asking for (the systemd analog); (4) if the operator later adds a health watchdog or a second container, the file already exists.
- **Friction added:** one small YAML file and the `docker compose` (vs `docker`) prefix. Negligible risk of over-engineering because it is not a service mesh — it is literally a declarative wrapper around the same single `docker run`, which is a pragmatic and low-ceremony tool.

### Verdict

Compose for the default MVP deploy. It reframes the goal — *reliability over 24/7, reproducible* — without adding a second moving part. `docker run --restart=always` is documented as the valid fallback for an operator who wants zero extra files (and is comfortable with an alias/notes) but is not the recommendation.

---

## 3. Question 2 — Keeping the process alive: restart policy + signals/init

### Restart policy

- `restart: unless-stopped`: restart on crash **and** on daemon/VPS boot, but **not** if the operator manually `docker stop`s it. Best fit: "keeps running forever unless I explicitly stop it" — the systemd `WantedBy=multi-user.target` + `Restart=always` analog without the "won't respect an explicit stop" surprise.
- `restart: always`: restarts on crash **and** on boot **and even after an explicit `docker stop`** until the container is `docker rm`ed. Ambiguous intent here — the operator explicitly stopping the monitor to "stop it for good" should stay stopped; `always` would fight that. For a long-running sensitive monitor, `always` is defensible, but `unless-stopped` matches operator intent better.
- `restart: on-failure`: only on non-zero exit. **Rejected** — a clean SIGTERM shutdown also exits 0 (desired), but a policy keyed to "did it crash" is the wrong tool for "keep it running on host reboot"; `unless-stopped` is strictly more aligned.

**Recommended: `restart: unless-stopped`.**

### Why a single container + APScheduler daemon is sufficient (no supervisor/init needed)

`main.py` is a self-contained daemon:

- APScheduler's `BlockingScheduler` runs the loop in-process; one bad check is isolated by `run_check_safe` (per-check exceptions that never kill the process) — the container does not need a supervisor to restart on a worker crash because worker crashes are already contained.
- SIGTERM/SIGINT → clean `scheduler.shutdown(wait=False)` + `store.close()`. So Docker's default `docker stop` (SIGTERM then SIGKILL after grace) gets a clean exit and the DB is flushed/closed.
- **No `supervisord`, no shell wrapper needed.** PID 1 is Python itself, and it forwards/acts on SIGTERM correctly.

### Do we need `tini`?

- **Formally: no.** The documented single risk of Python-as-PID-1 — that it must reap zombie children and forward signals — is a non-issue here because `main.py` handles SIGTERM directly and (in the daemon path) spawns no child processes. `httpx`/`lxml`/Telegram are intra-process. Zombies are not a realistic failure mode.
- **Recommendation:** optional, not required. If the operator already keeps a `python:3.XX-slim` with `tini` installed via `apt` or wants a hardened image, adding `tini --` as ENTRYPOINT is harmless, zero-cost insurance for any future sub-`subprocess` (e.g. if a parser ever shells out). It is a small, self-contained static binary. **Decision for the default artifact: skip tini in v1** (KISS); document it as a one-line hardening option. The key correctness point — clean shutdown — is already satisfied by the app's own signal handling.

---

## 4. Question 3 — Persistence / state: the volume and DB path

- **Requirement:** `monitor.db` (with `incident_state` → AC #10) must survive `docker stop`, crash-restart, and `docker compose down`/`up`.
- **Rule:** the DB must live on a **named volume** (or a host bind mount), never in the container's writable layer.
- **Path:** set WORKDIR `/app`; run the daemon from `/app`. The app opens `monitor.db` relative to CWD, so it lands at `/app/monitor.db`.
- **Explicit env to make entrypoints agree:** define `MONITOR_DB_PATH=/app/monitor.db` in the container. `main.py` ignores it (hardcoded `"monitor.db"`) but the cron entry honors it; setting it makes `main.py` and `fetch_eval_notify.py` point at the same file no matter the CWD. (Small code-consistency note: `main.py` hardcodes the path while the cron entry reads the env — worth aligning in a later PR, but not required for this deploy; both resolve to `/app/monitor.db` under WORKDIR `/app`.)
- **Mount declaration (Compose):**

  ```yaml
  volumes:
    - alert_monitor_data:/app/data
  environment:
    MONITOR_DB_PATH: /app/data/monitor.db   # DB lives on the named volume
  env_file: .env
  ```

  Using a **named volume** (`alert_monitor_data`) rather than a host bind keeps the container self-contained and portable across hosts. Using a **host bind mount** (`./data:/app/data`) is the friendlier option for an operator who wants to `sqlite3 ./data/monitor.db` directly on the VPS; both are valid. **Recommendation: host bind mount `./data:/app/data`** for this single-operator MVP, because inspecting the DB with `sqlite3` on the host is a real ops need here and the volume is otherwise opaque.
- **Avoid ephemeral DB accidentally:** putting the mount in the Compose file *is* the guard. With `docker run`, forgetting `-v` silently produces an ephemeral DB and violates AC #10 — one more reason Compose wins.
- **Never layer-copy the DB into the image.** If a seed `data/` dir exists, mount over it; do not bake `monitor.db` into the image (it would be overwritten by the mount anyway, but the point is the image must be stateless).

---

## 5. Question 4 — Credentials & config

### Secrets (`TL_TOKEN`, `CHAT_ID`)

- **Never bake into the image.** The config declares only env-var *names* (`telegram.bot_token_env: "TL_TOKEN"`, `chat_id_env: "CHAT_ID"`); values come from the environment at runtime.
- **Pattern — `.env` (gitignored) + Compose `env_file`:** the operator keeps `alert-monitor/.env` (already gitignored) with `TL_TOKEN=...`, `CHAT_ID=...`, and `CONFIG_PATH`. Compose loads it via `env_file: .env`. This is better than `environment:` (which bakes plaintext values into the Compose file / repo history) and better than docker `--env-file` because it is one declarative field.
- `env_file` rejects missing files at `up` time (good fail-fast signal).
- **Demo-mode safety net is preserved:** if `TL_TOKEN`/`CHAT_ID` are absent in the container, `main.py` runs in **demo mode** (logs instead of sending) — the same behavior as local dev. Lowers the "oops I forgot the secret and now it's emailing nothing to Telegram" risk to a logged demo.

### Config file

- `config.yaml` must be **injected read-only** as a mount, so threshold edits are a bind-mount edit + `docker compose restart` — matching the spec's "no redeploy, no code change" guarantee.
- Pattern: mount the gitignored local `config.yaml` (or a dedicated deploy config) read-only and point `CONFIG_PATH` at it:

  ```yaml
  volumes:
    - ./config.yaml:/config/config.yaml:ro
  environment:
    CONFIG_PATH: /config/config.yaml
  ```

- Do **not** copy `config.yaml` into the image (it is gitignored and would have to be baked per deploy; a bind mount keeps it an ops-time file). The committed image source has only `config.example.yaml`.

---

## 6. Question 5 — Base image & build strategy

### Base image

- **`python:3.12-slim`** is the pragmatic default — stable LTS-ish, tiny, universally wheel-supported, and the requirements already ship 3.14 wheels too.
- `python:3.14-slim` is viable because the **current pins have 3.14 wheels** (the requirements comment explicitly bumped them for this). But 3.14 is very new; `slim` + wheels gives the same small image with more proven-stable runtime. **Recommendation: `python:3.12-slim`** for stability + `slim` size; optionally 3.14-slim later once its runtime has settled. Either satisfies `>= 3.10`.
- **`lxml` is the only compiled dep to watch.** The requirement comment is explicit: the new pins (`lxml==6.1.1`) ship binary wheels for the supported runtimes, so **no build tools are needed** — `python:3.12-slim` will `pip install lxml` from a wheel. Only if a pin is ever rolled back to a version without a wheel for the chosen runtime would we need `apt-get install -y --no-install-recommends build-essential libxml2-dev libxslt1-dev`. The Dockerfile therefore does **not** need them for the current pins.
- **slim has no git** (irrelevant) and no curl (only used for E2E on the host, not in the container).

### Build strategy

- **Simple single-stage build** is enough for this MVP. Multi-stage buys smaller final images, which is over-engineering for a container whose runtime footprint is dominated by Python + lxml and whose redeploys are infrequent. Keep it simple:

  ```dockerfile
  FROM python:3.12-slim
  WORKDIR /app
  COPY requirements.txt .
  RUN pip install --no-cache-dir -r requirements.txt
  COPY --chown=... . .
  # stateless image: NO .env, NO config.yaml, NO monitor.db
  ```

  (If multi-stage is later wanted to drop test/lint tooling, it changes nothing about the runtime container.)
- **Non-root user:** run as an unprivileged UID (e.g. `createuser`/`useradd`) so the app cannot write outside the mounted volume. DB write permissions must be granted on the mounted volume path.
- **Image must be stateless:** `COPY` app code and `requirements.txt` only; `.env`, `config.yaml`, `monitor.db` come from env_file + bind mounts + the volume at runtime (none are `COPY`d).

---

## 7. Question 6 — Observability / logs

- The monitor already logs enough per check: `check done: rows=N events=M duration=..s` (+ `failed_fetch` audit lines, and `DEMO` lines when a secret is missing). Design §5.2 / README confirm this is the intended minimal structured logging. **Sufficient for this MVP.**
- **Viewing:** `docker compose logs -f` (stream) or `docker compose logs --tail=100 <svc>`; with bare Docker it is `docker logs -f <container>`. The Python logging goes to stdout/stderr by default (the app calls `logging.basicConfig` in the entrypoints), so no log-volume/driver config is needed for basic use.
- **Optional (documented, not built):** a `restart: always` healthcheck/liveness could curl a health endpoint — but the monitor has no HTTP endpoint, and adding one is out of scope; the design already logs failed fetches (no-data is flagged in `failed_fetches` + error logs, acknowledged MVP gap).

---

## 8. `deploy_design` — concrete Compose + Dockerfile

### 8.1 Dockerfile (single-stage)

```dockerfile
# alert-monitor/Dockerfile
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install deps from wheels (current pins have wheels; no build tools needed).
COPY requirements.txt .
RUN pip install -r requirements.txt

# App code only. State (monitor.db) and secrets/config live on mounts/env at runtime.
COPY . /app

# Run as an unprivileged user who can still write the mounted volume.
RUN useradd --create-home --uid 10001 monitor \
    && mkdir -p /app/data \
    && chown -R monitor:monitor /app
USER monitor

# Daemon entrypoint. tini optional (see §3); not required because main.py handles SIGTERM.
CMD ["python", "main.py"]
```

### 8.2 compose.yaml

```yaml
# alert-monitor/compose.yaml
services:
  monitor:
    build: .
    image: alert-monitor:local
    restart: unless-stopped          # keep alive 24/7: restart on crash + on boot, defer to explicit stop
    env_file: .env                   # TL_TOKEN, CHAT_ID, CONFIG_PATH... (gitignored; never baked)
    environment:
      MONITOR_DB_PATH: /app/data/monitor.db   # DB on the persistent volume
      CONFIG_PATH: /config/config.yaml
    volumes:
      - ./data:/app/data             # PERSISTENT SQLite state (survives restarts / down-up) — host bind
      - ./config.yaml:/config/config.yaml:ro  # editable thresholds, read-only, no redeploy
    # read_only handling: the base image/app only need to write the mounted volume,
    # but a fully read-only root FS needs a tmp for Python bytecode. Keep it simple:
    # read_only: true  +  tmpfs: /tmp  — uncomment for hardening.
    logging:
      driver: json-file
    # tini hardening (optional, §3): uncomment to add an init.
    # entrypoint: ["/usr/bin/tini", "--"]   # only if you install tini in the Dockerfile
```

### 8.3 Ops cheat-sheet

```bash
docker compose up -d --build      # build + start
docker compose logs -f            # live logs
docker compose restart            # apply config.yaml threshold edits
docker compose down               # stop; monitor.db on ./data survives
docker compose exec monitor python fetch_eval_notify.py   # one-shot pass (cron-alt / smoke)
sqlite3 data/monitor.db "select * from incident_state;"  # inspect on host (bind mount wins)
```

---

## 9. Decision summary (criteria)

| Criterion | Docker pure | **Compose (chosen)** |
| --- | --- | --- |
| Repeatable / in-repo | flags live in shell history | file is version-controlled, reviewable |
| Reliability guard (never ephemeral DB) | easy to forget `-v` | volume + env pinned declaratively |
| Ops UX ("keep it alive") | bespoke `docker run` memory | `up -d` / `logs -f` / `restart` one surface |
| Future-proofing (watchdog / 2nd svc) | rewrite command | add a service block |

Chosen: **Docker Compose**, single service, `restart: unless-stopped`.

---

## 10. Risks (top 3)

1. **`main.py` hardcodes `"monitor.db"` while the cron entry honors `MONITOR_DB_PATH`.** If the WORKDIR/`CONFIG_PATH`/volume combo is ever mis-wired, `main.py` could write a DB outside the mounted volume → ephemeral `incident_state` → AC #10 violated (duplicate FIRED after restart). Mitigated here by fixed WORKDIR `/app` + explicit `MONITOR_DB_PATH` + the bind-mount guard; should be aligned in code eventually.
2. **Base-image / wheel drift.** If a dependency pin is rolled back to a version without wheels for `python:3.12-slim` (as happened with the original pins for 3.14), the final image silently needs `build-essential`/`libxml2`. Mitigation: keep current wheel-bearing pins; add the apt packages **only** if a rollback forces source builds.
3. **Read / write permissions on the mounted volume as a non-root user.** If the host `./data` dir or `config.yaml` ownership/permissions don't allow the `monitor` UID, the app fails fast on the first DB write or reading config. Mitigation: bind from a dir owned by UID 10001 (or use a named volume, which Docker initializes with the image's dir ownership).

---

## 11. Artifacts & next step

- **Artifact produced:** `openspec/changes/campaign-metric-alerts/explore-deploy.md` (this file).
- **Next recommended:** a `design-deploy` sub-phase (`design.md.deploy` or a `deploy` design doc) that turns this exploration into a concrete `Dockerfile` + `compose.yaml` as a proposal/implementation-ready spec — this is a small, well-scoped deliverable and does **not** need a full PRD.
