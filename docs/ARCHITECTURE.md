# Architecture

How the pieces fit together, and what every line of the compose file and Dockerfile is doing. Read this before changing the code.

---

## 1. Runtime

```
carousell-monitor container (python:3.11-alpine, no ports)
  │
  ├─ once at start ─ bootstrap(): create/fix the NocoDB tables, backfill legacy
  │                  rows to ADMIN_EMAIL's Users row, seed the legacy Telegram
  │                  channel, load {(owner_id, product_url)} into an in-memory seen-set
  │
  └─ every TICK_SECONDS (default 60s):
       ├─ read the Settings table (watch list, per owner_id)
       ├─ per watch whose check_interval_minutes has elapsed:
       │     GET the Carousell search page
       │     parse the embedded JSON state → SearchListing.listingCards[]
       │     keep only (owner_id, url) not in seen
       │     INSERT them into Listings (carrying owner_id + watch_id)
       │        first pass for a watch (last_checked_at empty) → notified = true (silent seed)
       │        afterwards                                    → notified = false (queued)
       │     advance last_checked_at, then sleep FETCH_GAP_SECONDS
       ├─ send every queued listing to every enabled channel of its owner,
       │   applying that owner's filters; mark notified when all channels settle;
       │   write one NotificationLogs row per send/skip/failure
       ├─ prune NotificationLogs older than LOG_RETENTION_DAYS (every 6h)
       └─ write /data/health.json  →  the Docker HEALTHCHECK reads it

carousell-webui container (optional, python:3.11-alpine, 127.0.0.1:8788 -> 8080)
  └─ stdlib HTTP server: OIDC authorization-code+PKCE login, stateless signed
     session cookie, per-account watches/filters/channels CRUD, admin read-only
     "view as", admin-only NotificationLogs. Shares the JSON /data volume read-only
     and talks to the same NocoDB base; it never bootstraps schema (monitor owns it).
```

External calls: **Carousell** (search pages, and listing photos when alerting), **NocoDB** (REST on the private network), **Telegram** (Bot API), **OIDC provider** (discovery/token/userinfo, web console only), **webhook targets** (per-account channels). Only the optional web console accepts inbound requests, and it binds to loopback for a reverse proxy; the monitor accepts nothing.

## 2. The files

| File | Role |
|---|---|
| `monitor.py` | config, HTTP, NocoDB schema bootstrap/migration, extraction, IO, per-account channels, Telegram/webhook delivery, notification logs, health, alerting |
| `web.py` | optional web console: OIDC login, sessions/CSRF, per-account CRUD, admin view-as, admin logs, stdlib HTTP server |
| `healthcheck.py` | Docker HEALTHCHECK probe — exits 0 only if `health.json` is fresh **and** `ok: true` |
| `Dockerfile` | `python:3.11-alpine`, copies the scripts, declares the monitor healthcheck; the web service overrides `command` and `healthcheck` |
| `docker-compose.allinone.yml` | NocoDB + monitor, optional `webui` profile, private `carousell` network |
| `docker-compose.yml` | monitor + `carousell-webui`, joins an existing NocoDB network (production variant) |
| `test_pagination.py`, `test_notifications.py`, `test_web.py` | stdlib regression suites: paging/Telegram/thresholds, multi-account channels/webhooks/logs, OIDC/isolation/admin UI |
| `.env.example` | the settings, documented |

## 3. Why it is built this way

**Two containers minimum.** NocoDB holds all state; the monitor is disposable. You can delete the monitor container, rebuild it, or change `monitor.py` and nothing is lost — the seen-set is rebuilt from `Listings` on start.

**Archive and notify are decoupled.** A listing is inserted with `notified = false`; a later pass sends it and flips the flag. So a Telegram outage or a wrong token never loses a listing — the queue just drains later. It also means "no alert" and "no data" are distinguishable failures.

**Filters are data, not config.** Ignored sellers and keywords live in NocoDB tables that are re-read every cycle, so muting something is a UI action, not a redeploy. Operational knobs (which searches, how often, whether to notify) are in `Settings`; only credentials and tuning live in the environment.

**First pass is silent.** `last_checked_at` empty means "never seeded": the current listings are archived with `notified = true`. Otherwise the first start would fire hundreds of messages.

**Dedupe on the canonical product URL**, `https://www.carousell.com.my/p/<id>/` — never the search URL and never the raw listing id alone. The search page's own links carry tracking parameters that change between loads.

**The failure threshold matters.** `FAILURE_RATIO_THRESHOLD` (default `1.0`) means a tick only counts as failed if *every* watch failed. Carousell soft-blocks individual searches from time to time; without this, one flaky search would mark the container unhealthy and fire a failure alert every tick.

**Telegram failures are alerted on their own edge.** `ERROR_ALERT_AFTER` consecutive failed ticks send one alert, and clearing the failure state sends one recovery notice — a state machine debounce, not a per-tick message.

**Accounts are isolated by `owner_id`.** `Users.Id` is the owner key. Watches, `IgnoredSellers`, `IgnoredListings` and `NotificationChannels` carry `owner_id`; keywords inherit ownership through their watch; listings carry both `owner_id` and `watch_id`. The seen-set is keyed `(owner_id, normalized_product_url)`, so two accounts watching the same search do not swallow each other's alerts. The `ADMIN_EMAIL` account (role `admin`) can switch the web UI into a read-only "view as" mode for another active account; it cannot mutate that account's data. Legacy rows with blank `owner_id` are migrated to the admin on startup, and `load_*` falls back to the admin id when a row is blank.

**Notification channels fan out with per-channel idempotency.** A listing is pending (`notified=false`) until every enabled channel of its owner is settled. The ledger stores per-channel keys (`ch:<channel_id>:id:<listing_id>` and `ch:<channel_id>:url:<owner_id>:<url>`), so retrying channel B never re-sends channel A. `sent`/`assumed_sent` settle that channel; a permanent 4xx settles it without retry (`permfail:` key); retryable failures keep the row pending with a short backoff (`fail:` key). `MAX_SEND_PER_TICK` caps network attempts; leftover channels defer to the next tick. Filters (`ignored_seller`, `ignored_keyword`, `ignored_listing`, `watch_notify_off`) and accounts with no enabled channel are marked `notified=true` and logged as `skipped`.

**Webhook delivery is SSRF-guarded and signed.** URLs must be `https://` and resolve only to public addresses unless `WEBHOOK_ALLOW_PRIVATE_IP=true`; credentials in the URL are rejected. Requests carry `X-Carousell-Event`, `X-Carousell-Delivery`, `X-Carousell-Timestamp` and (when a secret is set) `X-Carousell-Signature: sha256=HMAC_SHA256(secret, timestamp + "." + raw_body)`. 408/429/5xx and connect failures retry; other 4xx are permanent. A post-connect failure is treated as `assumed_sent` (never re-sent) to avoid duplicates.

**Notification logs are data.** `NotificationLogs` gets one row per send/assumed_sent/failure/skip with `owner_id`, `event_type`, listing URL/title, channel id/type/masked label, status, HTTP code, error detail and UTC timestamp. Secrets and raw webhook URLs are never written to logs. The web UI exposes the log only to admins; old rows are pruned in chunks after `LOG_RETENTION_DAYS` (default 30, `0` disables).

**The web console is stateless.** Login is OIDC authorization code + PKCE (S256) with a confidential client; discovery/token/userinfo are fetched server-side. Sessions and OIDC state are HMAC-signed cookies (`SESSION_SECRET`), `HttpOnly`, `SameSite=Lax`, `Secure` when `WEBUI_BASE_URL` is https. Pages render server-side with auto-escaped HTML, no JavaScript (`script-src 'none'` CSP), and every state-changing form carries a per-session CSRF token. Ownership is checked server-side on every read/write; a non-admin hitting another account's numeric id gets 404. `carousell-webui` treats `/data` read-only and only reads `/data/health.json`.

### Environment variables (web / notifications)

| Variable | Default | Used by | Purpose |
|---|---|---|---|
| `ADMIN_EMAIL` | — | monitor, web | admin Users row + legacy row migration; only this e-mail gets `role=admin` |
| `WEBUI_BASE_URL` | — | web | public base URL; OIDC redirect URI = `<base>/auth/callback` |
| `WEBUI_HOST` / `WEBUI_PORT` | `0.0.0.0` / `8080` | web | container listen address (host port is compose `WEBUI_PORT`, default 8788) |
| `SESSION_SECRET` | — | web | HMAC key for session + OIDC-state cookies (min 16 chars) |
| `SESSION_TTL_SECONDS` | `604800` | web | session lifetime |
| `OIDC_ISSUER` | — | web | provider issuer URL (discovery appended) |
| `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | — | web | confidential OIDC client credentials |
| `OIDC_SCOPES` | `openid email profile` | web | requested scopes |
| `WEBHOOK_TIMEOUT_SECONDS` | `10` | monitor, web | webhook timeout / test send |
| `WEBHOOK_MAX_RETRIES` | `2` | monitor, web | retryable webhook attempts |
| `WEBHOOK_ALLOW_PRIVATE_IP` | `false` | monitor, web | allow http + private/loopback webhook targets |
| `LOG_RETENTION_DAYS` | `30` | monitor | NotificationLogs retention (0 = keep) |

## 4. The compose file, block by block

### `docker-compose.allinone.yml`

```yaml
services:
  nocodb:
    image: nocodb/nocodb:2026.09.0     # pinned on purpose; the monitor targets this meta API
    volumes:
      - nocodb-data:/usr/app/data      # SQLite db + attachments
    ports:
      - "${NOCODB_PORT:-8080}:8080"    # only the web UI is published
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:8080/api/v1/health >/dev/null 2>&1 || exit 1"]

  carousell-monitor:
    build: .                           # built locally from this repo — no registry involved
    depends_on:
      nocodb:
        condition: service_healthy     # do not start before the database answers
    extra_hosts:
      - "api.telegram.org:149.154.166.110"
    volumes:
      - carousell-data:/data           # health.json, alert_state.json
    networks: [carousell]
```

| Key | Why |
|---|---|
| `build: .` | the image is built from this directory; nothing is pulled from a registry |
| `depends_on: service_healthy` | the monitor bootstraps the schema at startup, so NocoDB must be up first |
| `extra_hosts` | pins `api.telegram.org` to its IPv4. On a Docker network without IPv6, the embedded DNS can hand back an AAAA record and the send hangs with no error — the alert is lost silently. Refresh the IP with `dig +short api.telegram.org` if sends start timing out; delete the two lines if your host has working IPv6 |
| optional `carousell-webui` (`profiles: ["webui"]`) | same image, overrides `command: python -u /app/web.py`; depends on NocoDB, mounts `carousell-data:/data:ro`, publishes `${WEBUI_PORT:-8788}` on `127.0.0.1` only |
| named volumes | survive container recreation and `down`; no host-path/ACL problems |
| private network | only `nocodb` publishes a port, and the monitor resolves it as `http://nocodb:8080` — no IPs anywhere |

### `docker-compose.yml` (existing NocoDB)

The same monitor service, minus NocoDB, joining a network that already exists:

```yaml
    networks:
      - bridge_hoelee        # ← your existing network name

networks:
  bridge_hoelee:
    external: true           # created by the NocoDB stack, not by this one
```

Point `NOCODB_URL` at the existing container's name on that network (e.g. `http://nocodb:10380` if it listens on a non-default port).

The production variant also defines `carousell-webui` (same build, `command: python -u /app/web.py`, `/data` read-only, port `127.0.0.1:${WEBUI_PORT:-8788}:8080`). It starts by default with `docker compose up -d`; it exits with a clear configuration error if the OIDC/session/admin env vars are missing. Never run two copies of the monitor against the same base. The all-in-one variant gates the web UI behind `--profile webui` so a fresh install still works without an OIDC provider.

## 5. The Dockerfile

```dockerfile
FROM python:3.11-alpine
WORKDIR /app
COPY monitor.py web.py healthcheck.py /app/
RUN mkdir -p /data
VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=15s --start-period=120s --retries=3 \
  CMD python /app/healthcheck.py
CMD ["python", "-u", "/app/monitor.py"]
```

- **stdlib only** — no `pip install`, so the image is ~60 MB and builds in seconds.
- **Code is baked in** — shipping a change means rebuilding (`docker compose up -d --build`), not restarting.
- **Two entrypoints, one image** — the monitor runs the Dockerfile `CMD` and `HEALTHCHECK` (`healthcheck.py`); the web container overrides both (`web.py` and an HTTP probe on `/healthz`).
- **`python -u`** — unbuffered output so logs appear immediately.
- **`start-period=120s`** — the first tick includes the schema bootstrap; give it room before Docker starts reporting health.

## 6. Extraction details (why it is fragile)

Carousell server-renders the search results into a `<script type="application/json">` blob; the monitor parses the largest one and reads `SearchListing.listingCards[]`. Each card carries `listingID`, `title`, `thumbnailURL`, `seller.username`, the condition as a paragraph, and timestamps under `aboveFold` (`time_created`, or `active_bump` for bumped listings).

Consequences worth knowing before you patch it:

- **HTTP 200 does not mean success.** Under soft rate limiting Carousell returns 200 with `listingCards: null`. That is a retryable condition, not an empty result set — the code raises a named error for it.
- **No `application/json` blob at all** means a challenge/blocked page. Same treatment.
- **Ad cards exist** (`listingID = 0`) and are skipped rather than archived.
- **Thumbnail URLs carry a `_progressive_thumbnail` suffix** that is stripped to get the full-size image.

## 7. Scaling and limits

One monitoring process polls everything. That is comfortable for tens of searches at 5-minute intervals across a handful of accounts; a SQLite-backed NocoDB serialises writes, so if you add many accounts raise `check_interval_minutes` rather than lowering `TICK_SECONDS`, and keep `FETCH_GAP_SECONDS ≥ 1` — the point of the gap is that your traffic never looks like a burst. The web console is a separate threaded stdlib server sized for a small team; it shares the same NocoDB base and does not run its own scheduler.
