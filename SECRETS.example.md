# SECRETS.example.md — credential template

Copy to `SECRETS.md` (gitignored) or keep the values in your own secret store.
**Never commit real credentials** — the tracked repo carries only this template.

| Var | Value / source |
|---|---|
| `NOCODB_URL` | `http://nocodb:8080` (all-in-one) or your existing NocoDB URL |
| `NOCODB_BASE_ID` | NocoDB → open the base → copy the id from the URL |
| `NOCODB_TOKEN` | NocoDB → Account Settings → Tokens → Create token (`nc_pat_…`) |
| `TELEGRAM_BOT_TOKEN` | @BotFather → `/newbot` → token |
| `TELEGRAM_CHAT_ID` | @userinfobot, or `getUpdates` for a group |
| `NC_AUTH_JWT_SECRET` | `openssl rand -hex 32` (all-in-one stack only) |
| `ADMIN_EMAIL` | e-mail claim of the admin OIDC account (web console + legacy-row migration) |
| `SESSION_SECRET` | `openssl rand -hex 32` (web console cookie signing; rotating it logs everyone out) |
| `OIDC_ISSUER` | provider issuer URL, e.g. `https://auth.example.com/application/o/carousell-monitor/` |
| `OIDC_CLIENT_ID` | OIDC application client id |
| `OIDC_CLIENT_SECRET` | OIDC application client secret (confidential client) |
| `WEBUI_BASE_URL` | public HTTPS origin of the web console (no trailing slash) |
| `WEBHOOK_ALLOW_PRIVATE_IP` | `false` by default; set `true` only for trusted LAN webhook targets |

## Where the values are used

| Store | Used by | Committed? |
|---|---|---|
| `.env` (repo root) | `docker compose` local runs | no (gitignored) |
| Portainer stack environment / stack file | Portainer deploys | no (lives on the Portainer host) |
| `SECRETS.md` | human inventory | no (gitignored) |

If a token ever leaks, regenerate it: NocoDB → Account Settings → Tokens
(revoke + create), Telegram → @BotFather → `/revoke`.
