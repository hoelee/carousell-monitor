# Web console + OIDC + multiple accounts

`web.py` is an optional, stdlib-only web console with the same NocoDB base as
`monitor.py`. It adds:

- **OIDC login** (authorization code + PKCE) — e.g. authentik, Keycloak, Authelia.
- **Account isolation** — watches, filters, ignored products and notification
  channels are scoped to the logged-in account (`owner_id = Users.Id`).
- **Admin account** — the `ADMIN_EMAIL` account keeps all pre-existing settings
  and can view any other active account in read-only "view as" mode.
- **Notification channels** — multiple per account: Telegram (global bot token
  + per-channel chat id) and signed webhooks.
- **Admin-only notification log** — every send, assumed-sent, failure and skip
  in `NotificationLogs`, paginated, with account e-mail and masked channel label.

The monitor remains outbound-only. Only this optional container accepts inbound
requests, and it binds to `127.0.0.1` for your reverse proxy.

---

## 1. How the pieces fit

```
Browser ──HTTPS──► reverse proxy ──► 127.0.0.1:8788 carousell-webui (web.py)
                                             │  OIDC discovery/token/userinfo
                                             ▼
                                     OIDC provider (authentik)
                                             │
                                             ▼
                                     NocoDB base (shared with monitor)
                                             ▲
                                             │
                                   carousell-monitor (monitor.py)
```

- `monitor.py` owns schema creation and migration (it runs once on startup).
  `web.py` only reads table ids and gives a 503 "数据库尚未初始化" page until the
  tables exist — start the monitor first.
- Both containers mount the same `carousell-data` volume; the web container
  mounts it **read-only** to render `/data/health.json` on the dashboard.
- Sessions and OIDC state are stateless HMAC-signed cookies. There is no web
  database and no server-side session store.
- The monitor and web console both need `NOCODB_URL`, `NOCODB_TOKEN`,
  `NOCODB_BASE_ID`, `TELEGRAM_BOT_TOKEN` and `ADMIN_EMAIL`. The web console
  additionally needs the `WEBUI_*`, `OIDC_*` and `SESSION_SECRET` variables.

---

## 2. Environment variables

See `.env.example` for the full commented list and the tables in `README.md` /
`docs/ARCHITECTURE.md`. The web console refuses to start (exit 2 with a clear
stderr line) when any of these is missing or too short:

| Variable | Notes |
|---|---|
| `ADMIN_EMAIL` | lowercase e-mail claim of the admin OIDC account |
| `WEBUI_BASE_URL` | public origin, no trailing slash, e.g. `https://carousell.example.com` |
| `SESSION_SECRET` | `openssl rand -hex 32`; rotating logs everyone out |
| `OIDC_ISSUER` | issuer URL; discovery is `<issuer>/.well-known/openid-configuration` |
| `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | confidential client credentials |
| `OIDC_SCOPES` | default `openid email profile`; `email` is required |
| `WEBUI_PORT` | host port on `127.0.0.1` (default 8788; container listens on 8080) |
| `SESSION_TTL_SECONDS` | default 604800 (7 days) |

Front-end/validation behaviour worth knowing:

- Add/delete watches, ignored sellers, ignored products, ignored keywords (per
  watch), notification channels, and "send test" all happen through HTML forms;
  there is no JavaScript (`script-src 'none'` CSP).
- A watch deletion also deletes that watch's ignored keywords.
- URLs are validated: watches must be `carousell.com.my` http(s) URLs; ignored
  products accept a product URL or numeric listing id and are stored as the
  canonical `https://www.carousell.com.my/p/<id>/`.
- All state-changing requests require the per-session CSRF token. Cross-account
  accesses by guessing numeric ids return **404** (not 403) to avoid leaking
  whether a record exists.

---

## 3. Create the OIDC application (authentik example)

Create an **OAuth2/OpenID Connect** provider + application:

| Field | Value |
|---|---|
| Application name | `Carousell Monitor` |
| Slug | `carousell-monitor` |
| Provider type | OAuth2/OpenID Connect |
| Client type | **Confidential** |
| Client ID / Secret | copy into `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` |
| Redirect URI | `https://<your-host>/auth/callback` (exactly matches `WEBUI_BASE_URL` + `/auth/callback`) |
| Scopes | `openid`, `email`, `profile` (default mapping is fine) |
| Signing key | provider default |
| Issuer | `https://auth.example.com/application/o/carousell-monitor/` → `OIDC_ISSUER` |

**Who may log in** is controlled by authentik's application policy bindings.
Bind the application to a group (or specific users): anyone who can reach the
application and completes OIDC login is auto-provisioned as a normal `user`
account on first login. Only the e-mail matching `ADMIN_EMAIL` gets `role=admin`
(and a matching existing row is promoted to admin). Users disabled in
`Users.active` are rejected at callback with 403 "该账号已被停用".

The console uses PKCE S256 + a server-side token exchange with HTTP Basic
client authentication. Discovery, token and userinfo calls are server-to-server
with short timeouts (10s/15s).

### Reverse proxy

Point an HTTPS server block at `http://127.0.0.1:8788`, forward `Host` and
`X-Forwarded-Proto https`, and set `WEBUI_BASE_URL=https://<your-host>` so cookies
get the `Secure` flag. The app emits `Content-Security-Policy` with
`script-src 'none'`, `frame-ancestors 'none'`, `X-Frame-Options: DENY` and
`Cache-Control: no-store`; no extra proxy headers are required beyond the usual
proxy setup.

Example (nginx):

```nginx
server {
    listen 443 ssl;
    server_name carousell.example.com;
    # ... your certs ...
    location / {
        proxy_pass http://127.0.0.1:8788;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

---

## 4. First run / migration of existing settings

1. Set `ADMIN_EMAIL` to the e-mail claim your OIDC provider returns (lowercase).
2. Rebuild and start the monitor first. Its startup bootstrap:
   - creates `Users`, `IgnoredListings`, `NotificationChannels`, `NotificationLogs`
     if missing (existing `Listings` / `Settings` / `Ignored*` tables are untouched);
   - adds `owner_id` / `watch_id` columns if they are missing;
   - creates/updates the admin `Users` row for `ADMIN_EMAIL`;
   - backfills blank `owner_id` on `Settings`, `IgnoredSellers`,
     `IgnoredListings` to the admin's `Users.Id`, and legacy keyword watch ids
     into `IgnoredKeywords.watch_id`;
   - on the **first creation** of `NotificationChannels`, seeds one enabled
     Telegram channel for the legacy `TELEGRAM_CHAT_ID` under the admin
     account (so existing alerts keep working). If you delete that channel later
     it is not recreated.
3. Start the web console and open `https://<your-host>/login`.
4. Log in with the `ADMIN_EMAIL` account. It claims the seeded admin row; all
   pre-existing watches, filters and the seeded Telegram channel appear under it.
5. Other people log in with their own OIDC accounts. Their views start empty and
   are isolated from each other.

> If the monitor cannot run (e.g. missing `ADMIN_EMAIL`), the web console's
> dashboard will report the schema as unavailable (503) rather than creating
> tables itself. Keep `monitor.py` as the single schema owner.

Rollback: the pre-web-UI code is tagged `pre-webui-20261216` in git; redeploy
that commit if you need to go back. Existing tables are additive, so rolling
back the code leaves the new tables in place (they are simply ignored).

---

## 5. Accounts, admin view-as, isolation model

| Data | Owner key | Isolation notes |
|---|---|---|
| `Settings` (watches) | `owner_id` | only owner's rows are listed/editable |
| `IgnoredSellers` | `owner_id` | exact seller name match per owner |
| `IgnoredListings` | `owner_id` | canonical product URL per owner |
| `IgnoredKeywords` | via its watch (`watch_id` / Link) | keyword only applies to a watch the owner owns |
| `NotificationChannels` | `owner_id` | only owner's channels; webhook secret never displayed in list/logs |
| `Listings` | `owner_id` + `watch_id` | one listing per owner; two owners watching the same search each get their own alert |
| `NotificationLogs` | `owner_id` | admin-only page; account column resolved from `Users` |

**Admin (`ADMIN_EMAIL`):**

- Dashboard shows a "查看其他账号（只读）" list of other active accounts.
- Choosing one sets `view_as` in the signed session; every list page shows that
  account's data with a banner, forms are disabled, and every write request
  returns 403. The admin can still visit `/logs` while viewing-as, and clicks
  "退出查看" to return to their own account.
- Admins cannot use "view as" to mutate another account's data; they edit only
  their own rows.
- Only the admin sees the `/logs` navigation item; other roles get 403.

**Session security:**

- Cookies: `cm_session` (HMAC-signed JSON: uid, email, name, view_as, csrf, iat, exp),
  and a per-login `cm_oidc_<state-prefix>` cookie (signed OIDC state+nonce+PKCE
  verifier, 10 min, path `/auth`). The per-state name means parallel login tabs
  do not overwrite each other.
- `HttpOnly`, `SameSite=Lax`, and `Secure` automatically when `WEBUI_BASE_URL`
  starts with `https://`.
- OIDC callback consumes `state` once (server-side used set + cookie cleared),
  validates the ID token `nonce`, `aud`, `iss`, `exp` claims delivered over TLS
  by the token endpoint (payload claims are bound, not JWKS-signature-verified),
  and requires the ID token `sub` to match userinfo. `email_verified` is not
  enforced: authentik's built-in `email` scope mapping returns
  `email_verified=false` for every self-hosted user, so trust comes from
  IdP-managed accounts plus the stable `sub`; e-mail fallback to the seeded
  admin row only works while that row's `oidc_sub` is blank (an already-bound
  e-mail cannot be re-claimed).
- Logout is POST-only (`/auth/logout`, CSRF-protected); GET `/logout` returns 404.
  There is no refresh token; re-login goes through OIDC again.
- POST requests with an `Origin`/`Referer` header must match the scheme **and**
  host of `WEBUI_BASE_URL` (or the request `Host`); scheme mismatches are
  rejected too. Missing both headers is still allowed only when the CSRF token
  matches (some privacy modes strip both). Reverse proxies must forward the
  original `Host` and set `WEBUI_BASE_URL` to the public https URL.

---

## 6. Multiple notification channels + webhook spec

Each account can add any number of channels in `/channels`:

### Telegram

Uses the global `TELEGRAM_BOT_TOKEN` (env) and the channel row's `chat_id`.
Each listing produces one photo message (same copy as before). Multiple
Telegram channels per account are allowed (different chat/group ids).

### Webhook

- `POST` to the configured URL, `Content-Type: application/json; charset=utf-8`.
- Headers:
  - `X-Carousell-Event`: `listing.new` or `channel.test`
  - `X-Carousell-Delivery`: UUID per delivery attempt (payload also has `delivery_id`)
  - `X-Carousell-Timestamp`: Unix seconds
  - `X-Carousell-Signature`: `sha256=HMAC_SHA256(secret, timestamp + "." + raw_body)` —
    omitted if no secret is configured
- `listing.new` payload shape:

```json
{
  "event": "listing.new",
  "timestamp": "2026-12-16 03:00:00",
  "delivery_id": "uuid",
  "watch": {"id": 5, "title": "Search name", "url": "https://www.carousell.com.my/search/..."},
  "listing": {
    "product_url": "https://www.carousell.com.my/p/123/",
    "title": "...", "price": 85, "condition": "...",
    "seller_name": "...", "seller_url": "...",
    "image_url": "...", "listed_at": "...", "first_seen_at": "..."
  }
}
```

- Verification example (Python, stdlib):

```python
import hashlib, hmac
expected = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
# compare with X-Carousell-Signature using hmac.compare_digest
```

- Delivery semantics:
  - 2xx → `sent`; 408/429/5xx and connect failures retry up to
    `WEBHOOK_MAX_RETRIES` with linear backoff, then `failed` (row stays pending
    for the next tick, with a short per-channel log backoff);
  - other 4xx → `failed_permanent` (logged, channel settled for that listing,
    no blind retry);
  - once the TCP connection succeeds but the request/response fails, the send is
    treated as `assumed_sent` and **never retried** (at-most-once) to avoid
    duplicate alerts — the same policy as Telegram;
  - redirects are not followed automatically.
- SSRF guard (`WEBHOOK_ALLOW_PRIVATE_IP=false` by default): only `https://`,
  public IP resolution, no username/password in URL. Set
  `WEBHOOK_ALLOW_PRIVATE_IP=true` only for trusted LAN targets (this also
  allows `http://`). The resolved IP is pinned for the actual TCP connection
  (Host header and TLS SNI/certificate verification still use the URL
  hostname), closing the DNS-rebinding TOCTOU window between validation and
  connect. Redirects are not followed. Re-verify `X-Carousell-Timestamp`
  against your clock and dedupe `X-Carousell-Delivery` on the receiver side.
- "发送测试" in the UI sends `channel.test` and records a `NotificationLogs`
  row; it does not consume the listing queue.

### Where the logs live

`NotificationLogs` columns: `owner_id`, `event_type`, `listing_url`,
`listing_title`, `watch_id`, `channel_id`, `channel_type`, `channel_label`,
`status`, `http_status`, `error_detail`, `sent_at` (UTC). `channel_label` is
masked (`telegram:***4567`, `webhook:https://host`); secrets and full webhook
paths are not stored. Skipped rows have `channel_type` empty and
`channel_label` set to the skip reason (`ignored_seller`, `ignored_keyword`,
`ignored_listing`, `watch_notify_off`, `no_enabled_channel`). The monitor prunes
rows older than `LOG_RETENTION_DAYS` in chunks every ~6 hours. The web page
shows 50 rows per page, newest first, and is admin-only. Filters: `status`, `channel_type`, `owner` (Users.Id) and `q` (matches listing title/url, channel label, error, event), all combinable and preserved across pages. The page is served at `/logs` (alias `/admin/logs`).

---

## 7. Deploying / operating

All-in-one stack (web UI optional profile):

```bash
docker compose -f docker-compose.allinone.yml up -d --build
docker compose -f docker-compose.allinone.yml --profile webui up -d --build
```

Production (`docker-compose.yml`, existing NocoDB):

```bash
docker compose up -d --build
docker compose logs --tail 50 carousell-monitor carousell-webui
```

The web container health check probes `GET /healthz` on port 8080 internally.
Common startup failure: `web config error, missing/invalid: ...` in
`docker compose logs carousell-webui` — fill the listed env vars and recreate.

Quick self-checks:

```bash
curl -fsS http://127.0.0.1:8788/healthz          # ok
curl -fsS http://127.0.0.1:8788/login | head      # login page
docker exec carousell-monitor cat /data/health.json
```

Backups: `nocodb-data` now also holds `Users`, `NotificationChannels`,
`NotificationLogs`, `IgnoredListings`; back it up as before. `.env` / stack env
holds OIDC client secret and `SESSION_SECRET` — keep it out of git and screenshots.

Tests:

```bash
python test_pagination.py
python test_notifications.py
python test_web.py
```
