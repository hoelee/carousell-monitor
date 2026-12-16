#!/usr/bin/env python3
"""carousell-monitor web console (stdlib only).

OIDC login (authentik), per-account watches/filters/notification channels,
admin read-only "view as" and admin-only notification logs. Talks to the same
NocoDB base as monitor.py; monitor owns schema bootstrap/migration.
"""
import base64
import calendar
import hashlib
import hmac
import html
import http.server
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import monitor

# --------------------------------------------------------------------------- #
# Config (env)
# --------------------------------------------------------------------------- #
ADMIN_EMAIL = (os.environ.get("ADMIN_EMAIL", "").strip().lower()
               or monitor.ADMIN_EMAIL)
WEBUI_HOST = os.environ.get("WEBUI_HOST", "0.0.0.0")
WEBUI_PORT = int(os.environ.get("WEBUI_PORT", "8080"))
WEBUI_BASE_URL = os.environ.get("WEBUI_BASE_URL", "").strip().rstrip("/")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", str(7 * 86400)))
OIDC_ISSUER = os.environ.get("OIDC_ISSUER", "").strip().rstrip("/")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "").strip()
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_SCOPES = os.environ.get("OIDC_SCOPES", "openid email profile")
HEALTH_STALE_SECONDS = int(os.environ.get("HEALTH_STALE_SECONDS", "600"))
DATA_DIR = monitor.DATA_DIR
TELEGRAM_BOT_TOKEN = monitor.TELEGRAM_BOT_TOKEN
UA = "carousell-monitor-web/1.0"
SESSION_COOKIE = "cm_session"
OIDC_COOKIE_PREFIX = "cm_oidc_"
# Legacy name kept for callers/tests that import it; actual cookies are
# per-state (OIDC_COOKIE_PREFIX + state prefix) so parallel tabs do not clobber
# each other.
OIDC_COOKIE = OIDC_COOKIE_PREFIX

REQUIRED_TABLES = {
    "settings": "Settings",
    "ignored_sellers": "IgnoredSellers",
    "ignored_keywords": "IgnoredKeywords",
    "users": "Users",
    "ignored_listings": "IgnoredListings",
    "channels": "NotificationChannels",
    "logs": "NotificationLogs",
}


class WebError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def config_problems():
    problems = []
    for name, val in (
        ("OIDC_ISSUER", OIDC_ISSUER),
        ("OIDC_CLIENT_ID", OIDC_CLIENT_ID),
        ("OIDC_CLIENT_SECRET", OIDC_CLIENT_SECRET),
        ("WEBUI_BASE_URL", WEBUI_BASE_URL),
        ("SESSION_SECRET", SESSION_SECRET),
        ("ADMIN_EMAIL", ADMIN_EMAIL),
    ):
        if not val:
            problems.append(name)
    if SESSION_SECRET and len(SESSION_SECRET) < 16:
        problems.append("SESSION_SECRET(需至少16字符)")
    return problems


def cookie_secure():
    return WEBUI_BASE_URL.startswith("https://")


# --------------------------------------------------------------------------- #
# Signing / sessions / cookies
# --------------------------------------------------------------------------- #
def b64e(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64d(text):
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def sign_value(data_bytes, secret=None):
    key = (secret if secret is not None else SESSION_SECRET).encode("utf-8")
    sig = hmac.new(key, data_bytes, hashlib.sha256).hexdigest()
    return b64e(data_bytes) + "." + sig


def unsign_value(token, secret=None):
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    key = (secret if secret is not None else SESSION_SECRET).encode("utf-8")
    try:
        raw = b64d(body)
    except Exception:
        return None
    expected = hmac.new(key, raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return raw


def make_session(user, view_as=None, csrf=None, now=None):
    now = int(now if now is not None else time.time())
    payload = {
        "uid": int(user["Id"]),
        "email": user.get("email") or "",
        "name": user.get("name") or "",
        "view_as": int(view_as) if view_as else None,
        "csrf": csrf or secrets.token_urlsafe(24),
        "iat": now,
        "exp": now + SESSION_TTL_SECONDS,
    }
    return sign_value(json.dumps(payload, separators=(",", ":")).encode("utf-8"))


def read_session(token, now=None):
    raw = unsign_value(token)
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    now = int(now if now is not None else time.time())
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp <= now:
        return None
    if not payload.get("uid") or not payload.get("csrf"):
        return None
    return payload


def parse_cookies(header):
    out = {}
    for part in (header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def make_cookie(name, value, max_age, path="/", http_only=True,
                same_site="Lax", secure=None):
    parts = [f"{name}={value}", f"Path={path}", f"Max-Age={int(max_age)}",
             f"SameSite={same_site}"]
    if http_only:
        parts.append("HttpOnly")
    if cookie_secure() if secure is None else secure:
        parts.append("Secure")
    return "; ".join(parts)


def sign_oidc_state(data):
    return sign_value(json.dumps(data, separators=(",", ":")).encode("utf-8"))


def verify_oidc_state(token, now=None):
    raw = unsign_value(token)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    now = int(now if now is not None else time.time())
    if not isinstance(data, dict) or int(data.get("exp", 0)) <= now:
        return None
    return data


_OIDC_USED_LOCK = threading.Lock()
_OIDC_USED_STATES = {}


def oidc_cookie_name(state):
    return OIDC_COOKIE_PREFIX + ("".join(ch for ch in str(state) if ch.isalnum()))[:12]


def _prune_used_oidc_states(now):
    for k, exp in list(_OIDC_USED_STATES.items()):
        if exp <= now:
            _OIDC_USED_STATES.pop(k, None)
    # Hard cap: state cookies are short-lived; don't let memory grow unbounded.
    if len(_OIDC_USED_STATES) > 2000:
        for k in sorted(_OIDC_USED_STATES, key=_OIDC_USED_STATES.get)[:1000]:
            _OIDC_USED_STATES.pop(k, None)


def consume_oidc_state(state, exp, now=None):
    """Mark a state consumed once. Returns False if it was already used.

    The signed cm_oidc cookie is cleared on the response too; this server-side
    set additionally rejects a replayed callback URL with a copied cookie.
    """
    now = int(now if now is not None else time.time())
    with _OIDC_USED_LOCK:
        _prune_used_oidc_states(now)
        if state in _OIDC_USED_STATES:
            return False
        _OIDC_USED_STATES[state] = max(now + 1, int(exp or (now + 600)))
        return True


def parse_jwt_payload(token):
    """Decode a JWT payload WITHOUT signature verification.

    We only use this to bind the id_token claims (nonce, aud, iss, exp) to
    this login. The token arrives directly from the TLS-authenticated token
    endpoint of the configured issuer, same trust boundary as userinfo.
    """
    if not isinstance(token, str) or token.count(".") != 2:
        raise WebError(400, "OIDC 未返回有效的 ID token")
    try:
        payload = json.loads(b64d(token.split(".")[1]).decode("utf-8"))
    except Exception:
        raise WebError(400, "OIDC ID token 无法解析")
    if not isinstance(payload, dict):
        raise WebError(400, "OIDC ID token 无效")
    return payload


def validate_id_token_claims(id_token, nonce, disc, now=None):
    claims = parse_jwt_payload(id_token)
    now = int(now if now is not None else time.time())
    got_nonce = str(claims.get("nonce") or "")
    if not nonce or not got_nonce or not hmac.compare_digest(got_nonce, str(nonce)):
        raise WebError(400, "OIDC nonce 不匹配，请重新登录")
    aud = claims.get("aud")
    aud_list = aud if isinstance(aud, list) else [aud]
    if OIDC_CLIENT_ID not in aud_list:
        raise WebError(400, "OIDC ID token 受众不匹配")
    want_iss = str(disc.get("issuer") or OIDC_ISSUER or "").rstrip("/")
    got_iss = str(claims.get("iss") or "").rstrip("/")
    if not want_iss or got_iss != want_iss:
        raise WebError(400, "OIDC ID token 签发者不匹配")
    try:
        exp = int(claims.get("exp") or 0)
    except (TypeError, ValueError):
        exp = 0
    if exp <= now - 60:
        raise WebError(400, "OIDC ID token 已过期，请重新登录")
    return claims


# --------------------------------------------------------------------------- #
# OIDC (authorization code + PKCE; confidential server-side client)
# --------------------------------------------------------------------------- #
_OIDC_LOCK = threading.Lock()
_OIDC_DISCOVERY = None


def oidc_discover(force=False):
    global _OIDC_DISCOVERY
    if not OIDC_ISSUER:
        raise WebError(500, "OIDC_ISSUER 未配置")
    if not force and _OIDC_DISCOVERY is not None:
        return _OIDC_DISCOVERY
    with _OIDC_LOCK:
        if not force and _OIDC_DISCOVERY is not None:
            return _OIDC_DISCOVERY
        url = OIDC_ISSUER + "/.well-known/openid-configuration"
        req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
        except Exception as e:
            raise WebError(502, f"无法读取 OIDC discovery: {type(e).__name__}")
        for key in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
            if not data.get(key):
                raise WebError(502, f"OIDC discovery 缺少 {key}")
        _OIDC_DISCOVERY = data
        return data


def build_authorize_url(disc, state, nonce, code_challenge):
    params = {
        "client_id": OIDC_CLIENT_ID,
        "redirect_uri": WEBUI_BASE_URL + "/auth/callback",
        "response_type": "code",
        "scope": OIDC_SCOPES,
        "state": state,
        "nonce": nonce,
    }
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    endpoint = disc["authorization_endpoint"]
    sep = "&" if urllib.parse.urlsplit(endpoint).query else "?"
    return endpoint + sep + urllib.parse.urlencode(params)


def oidc_exchange_code(code, code_verifier=None):
    if not code:
        raise WebError(400, "缺少授权码")
    disc = oidc_discover()
    params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": WEBUI_BASE_URL + "/auth/callback",
    }
    if code_verifier:
        params["code_verifier"] = code_verifier
    body = urllib.parse.urlencode(params).encode("utf-8")
    basic = base64.b64encode(
        f"{OIDC_CLIENT_ID}:{OIDC_CLIENT_SECRET}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        disc["token_endpoint"], data=body, method="POST",
        headers={"Accept": "application/json",
                 "Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": "Basic " + basic,
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as e:
        raise WebError(502, f"OIDC 令牌交换失败 (HTTP {e.code})")
    except Exception as e:
        raise WebError(502, f"OIDC 令牌交换失败: {type(e).__name__}")
    if not isinstance(data, dict) or not data.get("access_token"):
        raise WebError(502, "OIDC 令牌响应缺少 access_token")
    return data


def oidc_fetch_userinfo(access_token):
    if not access_token:
        raise WebError(400, "缺少 access_token")
    disc = oidc_discover()
    req = urllib.request.Request(
        disc["userinfo_endpoint"],
        headers={"Accept": "application/json",
                 "Authorization": "Bearer " + access_token,
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as e:
        raise WebError(502, f"OIDC userinfo 失败 (HTTP {e.code})")
    except Exception as e:
        raise WebError(502, f"OIDC userinfo 失败: {type(e).__name__}")
    if not isinstance(data, dict):
        raise WebError(502, "OIDC userinfo 响应无效")
    return data


# --------------------------------------------------------------------------- #
# NocoDB data access
# --------------------------------------------------------------------------- #
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_CACHE = {"ts": 0.0, "schema": None}
_SCHEMA_LAST_ERROR = {"status": 503,
                      "message": "数据库尚未初始化，请等待 monitor 容器完成启动后重试"}


def resolve_schema(force=False):
    now = time.time()
    with _SCHEMA_LOCK:
        if (not force and _SCHEMA_CACHE["schema"]
                and now - _SCHEMA_CACHE["ts"] < 30):
            return _SCHEMA_CACHE["schema"]
        schema = {}
        try:
            for key, title in REQUIRED_TABLES.items():
                tid = monitor._find_table_id(title)
                if not tid:
                    _SCHEMA_LAST_ERROR.update(
                        status=503,
                        message="数据库尚未初始化，请等待 monitor 容器完成启动后重试")
                    return None
                schema[key] = tid
            schema["kw_fk_col"] = monitor.find_keyword_watch_fk(
                schema["ignored_keywords"])
        except Exception:
            _SCHEMA_LAST_ERROR.update(
                status=502, message="数据库暂时不可用，请稍后重试")
            return None
        _SCHEMA_CACHE.update(ts=now, schema=schema)
        return schema


def schema_unavailable_error():
    return WebError(_SCHEMA_LAST_ERROR["status"], _SCHEMA_LAST_ERROR["message"])


def invalidate_schema_cache():
    with _SCHEMA_LOCK:
        _SCHEMA_CACHE.update(ts=0.0, schema=None)


def list_rows(tid, fields=None):
    st, rows = monitor.nc_list_all(tid, fields=fields)
    if st != 200:
        raise WebError(502, f"读取数据库失败 (HTTP {st})")
    return rows


def nc_create(tid, row):
    try:
        st, out = monitor.nc("POST", f"/api/v2/tables/{tid}/records", [row])
    except Exception as e:
        raise WebError(502, f"写入数据库失败: {type(e).__name__}")
    if st != 200:
        raise WebError(502, f"写入数据库失败 (HTTP {st})")
    return out


def nc_patch(tid, record_id, fields):
    row = {"Id": record_id, **fields}
    try:
        st, out = monitor.nc("PATCH", f"/api/v2/tables/{tid}/records", [row])
    except Exception as e:
        raise WebError(502, f"更新数据库失败: {type(e).__name__}")
    if st != 200:
        raise WebError(502, f"更新数据库失败 (HTTP {st})")
    return out


def nc_delete(tid, record_ids):
    if not isinstance(record_ids, list):
        record_ids = [record_ids]
    if not record_ids:
        return
    ok = monitor.delete_records(tid, record_ids)
    if not ok:
        raise WebError(502, "删除数据库记录失败")


def nc_page(tid, limit=50, offset=0, sort="-Id"):
    path = (f"/api/v2/tables/{tid}/records?limit={int(limit)}"
            f"&offset={int(offset)}&sort={urllib.parse.quote(sort)}")
    try:
        st, j = monitor.nc("GET", path)
    except Exception as e:
        raise WebError(502, f"读取通知日志失败: {type(e).__name__}")
    if st != 200:
        raise WebError(502, f"读取通知日志失败 (HTTP {st})")
    rows = j.get("list", []) if isinstance(j, dict) else []
    total = None
    if isinstance(j, dict):
        total = (j.get("pageInfo") or {}).get("totalRows")
    return rows, total


def list_users(schema):
    return list_rows(schema["users"])


def is_active_user(row):
    return row.get("active") in (True, 1, "1", "true", "True")


def row_owner_id(row, default=0):
    try:
        if row.get("owner_id") not in (None, "", 0, "0"):
            return int(row.get("owner_id"))
    except (TypeError, ValueError):
        pass
    return default


def id_eq(a, b):
    if a == b:
        return True
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return False


def find_user_by_id(users, uid):
    for u in users:
        if id_eq(u.get("Id"), uid):
            return u
    return None


def upsert_oidc_user(schema, claims, now=None):
    """Create/update the Users row for an OIDC identity; returns the row.

    Matches by oidc_sub first, then e-mail (so the seeded ADMIN_EMAIL row is
    claimed on first admin login). Ownership is keyed by Users.Id, so an e-mail
    change does not orphan data. Inactive users are rejected.
    """
    now_iso = monitor.iso_now()
    email = (claims.get("email") or "").strip().lower()
    sub = str(claims.get("sub") or "").strip()
    name = (claims.get("name") or claims.get("preferred_username")
            or email).strip()
    if not sub:
        raise WebError(400, "OIDC 未返回 sub")
    if not email:
        raise WebError(400, "OIDC 未返回 email，无法识别账号")
    verified = claims.get("email_verified")
    if verified is False or (isinstance(verified, str) and verified.lower() == "false"):
        raise WebError(403, "OIDC 邮箱未验证，无法登录")
    rows = list_rows(schema["users"])
    match = None
    for r in rows:
        if sub and str(r.get("oidc_sub") or "") == sub:
            match = r
            break
    matched_by_email_seed = False
    if match is None:
        for r in rows:
            if (r.get("email") or "").strip().lower() == email:
                existing_sub = str(r.get("oidc_sub") or "").strip()
                if existing_sub and existing_sub != sub:
                    raise WebError(409, "该邮箱已绑定其他 OIDC 登录身份，请联系管理员")
                match = r
                matched_by_email_seed = not existing_sub
                break
    if match is not None:
        if not is_active_user(match):
            raise WebError(403, "该账号已被停用")
        patch = {}
        if str(match.get("oidc_sub") or "") != sub:
            patch["oidc_sub"] = sub
        if (match.get("email") or "").strip().lower() != email:
            patch["email"] = email
        if (match.get("name") or "") != name:
            patch["name"] = name
        # Promote the seeded ADMIN_EMAIL row only when claimed by e-mail for
        # the first time; never let an existing sub change e-mail to escalate.
        if (matched_by_email_seed and email == ADMIN_EMAIL
                and (match.get("role") or "") != "admin"):
            patch["role"] = "admin"
        patch["last_login_at"] = now_iso
        nc_patch(schema["users"], match["Id"], patch)
        return {**match, **patch}
    row = {
        "email": email,
        "oidc_sub": sub,
        "name": name,
        "role": "admin" if email == ADMIN_EMAIL else "user",
        "active": True,
        "created_at": now_iso,
        "last_login_at": now_iso,
    }
    nc_create(schema["users"], row)
    rows = list_rows(schema["users"])
    for r in rows:
        if str(r.get("oidc_sub") or "") == sub or (
                (r.get("email") or "").strip().lower() == email):
            return r
    raise WebError(502, "创建账号记录失败")


def load_context(handler, schema):
    """Resolve the signed-in user (and admin view-as target) for a request."""
    cookies = parse_cookies(handler.headers.get("Cookie", ""))
    sess = read_session(cookies.get(SESSION_COOKIE))
    if not sess:
        return None
    users = list_users(schema)
    user = find_user_by_id(users, sess.get("uid"))
    if not user or not is_active_user(user):
        return None
    role = (user.get("role") or "user").strip().lower()
    is_admin = role == "admin"
    view_as = None
    if is_admin and sess.get("view_as"):
        target = find_user_by_id(users, sess.get("view_as"))
        if (target and is_active_user(target)
                and target.get("Id") != user.get("Id")):
            view_as = target
    owner_id = view_as["Id"] if view_as else user["Id"]
    return {
        "user": user,
        "role": role,
        "is_admin": is_admin,
        "view_as": view_as,
        "owner_id": owner_id,
        "read_only": view_as is not None,
        "csrf": sess.get("csrf") or "",
        "sess": sess,
    }


# --------------------------------------------------------------------------- #
# HTML helpers
# --------------------------------------------------------------------------- #
def e(value):
    return html.escape("" if value is None else str(value), quote=True)


def fmt_epoch(epoch):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(epoch)))
    except Exception:
        return "-"


def fmt_utc_date(text):
    """NocoDB datetimes are naive UTC; convert to container local time."""
    if not text:
        return "-"
    s = str(text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S",
                                 time.localtime(calendar.timegm(time.strptime(s[:19], fmt))))
        except Exception:
            continue
    return s


def badge(status):
    s = str(status or "").strip().lower()
    cls = {"sent": "ok", "skipped": "muted", "failed": "bad"}.get(s, "warn")
    return f'<span class="badge {cls}">{e(status or "-")}</span>'


def checkbox_val(form, name):
    return form.get(name) in ("1", "on", "true", "True", "yes")


def parse_int(value, default=None, min_v=None, max_v=None):
    try:
        n = int(str(value).strip())
    except Exception:
        return default
    if min_v is not None and n < min_v:
        return default
    if max_v is not None and n > max_v:
        return default
    return n


CSS = r"""
:root{color-scheme:light dark;--bg:#f5f6f8;--card:#fff;--fg:#18202b;--muted:#5d6877;--line:#dde2e9;--accent:#2563eb;--accent-fg:#fff;--ok:#0f7b4f;--bad:#b42318;--warn:#8a5a00;--chip:#eef2f7}
@media (prefers-color-scheme:dark){:root{--bg:#0f141b;--card:#171e27;--fg:#e6ebf2;--muted:#9aa7b8;--line:#2a3442;--accent:#6ea0ff;--accent-fg:#08101d;--ok:#5ed39b;--bad:#ff8c82;--warn:#e6b450;--chip:#202a38}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}a.brand{color:inherit;text-decoration:none}
header.top{background:var(--card);border-bottom:1px solid var(--line);padding:10px 18px;display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center}
header.top .brand{font-weight:700;font-size:17px}
nav{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:center}
nav a{padding:4px 2px;color:var(--fg);font-size:14px}nav a:hover{color:var(--accent)}
.spacer{flex:1}
.who{color:var(--muted);font-size:13px}
main{max-width:1120px;margin:0 auto;padding:18px}
h1{font-size:22px;margin:4px 0 14px}h2{font-size:17px;margin:22px 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
.banner{border:1px solid var(--warn);background:color-mix(in srgb,var(--warn) 10%,var(--card));padding:10px 14px;border-radius:8px;margin-bottom:14px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.flash{padding:10px 14px;border-radius:8px;margin-bottom:14px;border:1px solid var(--line);background:var(--card)}
.flash.ok{border-color:var(--ok);color:var(--ok)}.flash.bad{border-color:var(--bad);color:var(--bad)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.stat{border:1px solid var(--line);border-radius:8px;padding:10px 12px;background:var(--chip)}
.stat .k{font-size:12px;color:var(--muted)}.stat .v{font-size:19px;font-weight:650;margin-top:2px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:8px 8px;border-bottom:1px solid var(--line);vertical-align:top;word-break:break-word}
th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
tr:last-child td{border-bottom:0}
.badge{display:inline-block;padding:1px 7px;border-radius:999px;font-size:12px;border:1px solid var(--line);background:var(--chip)}
.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.bad{color:var(--bad);border-color:var(--bad)}.badge.muted{color:var(--muted)}.badge.warn{color:var(--warn);border-color:var(--warn)}
input[type=text],input[type=url],input[type=password],input[type=number],select,textarea{width:100%;max-width:560px;padding:8px 10px;border:1px solid var(--line);border-radius:7px;background:var(--bg);color:var(--fg);font:inherit}
input[type=checkbox]{width:auto}
label{display:block;font-size:13px;color:var(--muted);margin:10px 0 4px}
.formrow{margin-bottom:6px}
.inline{display:inline}
.inline select,.inline input{width:auto;max-width:100%}
button,.btn{display:inline-block;border:1px solid var(--line);background:var(--chip);color:var(--fg);padding:7px 12px;border-radius:7px;font:inherit;cursor:pointer}
button.primary,.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
button.danger{color:var(--bad);border-color:var(--bad)}
button.small{padding:4px 8px;font-size:13px}
.actions{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.muted{color:var(--muted)}.small{font-size:13px}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}
.empty{color:var(--muted);padding:12px 0}
.pager{display:flex;gap:10px;align-items:center;margin-top:12px}
.loginbox{max-width:480px;margin:60px auto}
footer{padding:20px 18px;color:var(--muted);font-size:12px;text-align:center}
fieldset{border:0;padding:0;margin:0}fieldset:disabled{opacity:.8}.mt{margin-top:14px}
""".strip()


def nav_html(ctx):
    links = [("/", "仪表盘"), ("/watches", "监控链接"),
             ("/filters", "过滤规则"), ("/channels", "通知渠道")]
    if ctx and ctx["is_admin"]:
        links.append(("/logs", "通知日志"))
    nav = "".join(f'<a href="{href}">{e(label)}</a>' for href, label in links)
    who = ""
    if ctx:
        who = (f'<span class="who">{e(ctx["user"].get("email"))}'
               f'{" · 管理员" if ctx["is_admin"] else ""}</span>')
    return nav, who


def page_html(title, body, ctx=None, query=None):
    nav, who = nav_html(ctx)
    banner = ""
    if ctx and ctx.get("view_as"):
        target = ctx["view_as"]
        banner = (
            f'<div class="banner"><strong>管理员只读查看：</strong>'
            f'正在查看 {e(target.get("email"))}（{e(target.get("name"))}）的设定，'
            f'不能修改。<form method="post" action="/admin/view-as/exit" class="inline">'
            f'<input type="hidden" name="csrf" value="{e(ctx.get("csrf"))}">'
            f'<button class="small" type="submit">退出查看</button></form></div>')
    flash = ""
    if query:
        if query.get("msg"):
            flash += f'<div class="flash ok">{e(query["msg"])}</div>'
        if query.get("err"):
            flash += f'<div class="flash bad">{e(query["err"])}</div>'
    logout = ""
    if ctx:
        logout = (f'<form method="post" action="/auth/logout" class="inline">'
                  f'<input type="hidden" name="csrf" value="{e(ctx.get("csrf"))}">'
                  f'<button class="small" type="submit">退出登录</button></form>')
    top = ""
    if ctx:
        top = (f'<header class="top"><a class="brand" href="/">'
               f'Carousell Monitor</a><nav>{nav}</nav><span class="spacer"></span>'
               f'{who}{logout}</header>')
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)} · Carousell Monitor</title>'
            f'<link rel="stylesheet" href="/style.css"></head><body>{top}'
            f'<main>{banner}{flash}{body}</main>'
            f'<footer>carousell-monitor · 自托管监控控制台</footer></body></html>')


def login_html(problems=None, message=None):
    if problems:
        body = (
            '<div class="card loginbox"><h1>Carousell Monitor</h1>'
            '<p>Web 控制台尚未完成配置，请设置以下环境变量后重启容器：</p>'
            f'<p class="mono">{e(", ".join(problems))}</p>'
            '<p class="muted small">配置完成前无法登录。OIDC 应用需把回调地址设置为 '
            f'<span class="mono">{e(WEBUI_BASE_URL)}/auth/callback</span>。</p></div>')
    else:
        msg = f'<div class="flash bad">{e(message)}</div>' if message else ""
        body = (
            '<div class="card loginbox"><h1>Carousell Monitor</h1>'
            f'{msg}'
            '<p>使用 OIDC 账号登录。每个账号的监控链接、过滤规则和通知渠道互相隔离。</p>'
            '<p><a class="btn primary" href="/auth/login">使用 OIDC 登录</a></p>'
            '<p class="muted small">首次登录会自动创建账号；管理员账号可查看其他账号的设定和通知日志。</p></div>')
    return page_html("登录", body, None)


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #
def read_health():
    path = os.path.join(DATA_DIR, "health.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def render_dashboard(ctx, schema):
    owner = ctx["owner_id"]
    settings = list_rows(schema["settings"])
    owned = [w for w in settings if row_owner_id(w) == owner]
    health = read_health()
    now = int(time.time())
    if not health:
        status_badge = '<span class="badge warn">无数据</span>'
        last_run = "-"
        err = ""
        extra = {}
    else:
        epoch = health.get("last_run_epoch")
        stale = bool(epoch) and (now - int(epoch) > HEALTH_STALE_SECONDS)
        err = health.get("error") or ""
        if health.get("ok") and not stale:
            status_badge = '<span class="badge ok">正常</span>'
        elif stale and health.get("ok"):
            status_badge = '<span class="badge warn">运行超时</span>'
        else:
            status_badge = '<span class="badge bad">异常</span>'
        last_run = fmt_epoch(epoch) if epoch else "-"
        extra = health
    cards = [
        ("监控状态", status_badge),
        ("最近运行（本地时间）", e(last_run)),
        ("我的监控链接", e(len(owned))),
        ("启用中", e(sum(1 for w in owned if w.get("enabled")))),
        ("本轮新商品", e(extra.get("new_this_tick", "-"))),
        ("本轮已发送", e(extra.get("sent", "-"))),
        ("本轮失败", e(extra.get("failed_notifications", extra.get("failed_watches", "-")))),
        ("等待发送", e(extra.get("deferred", "-"))),
    ]
    stats = "".join(
        f'<div class="stat"><div class="k">{k}</div><div class="v">{v}</div></div>'
        for k, v in cards)
    err_html = ""
    if err:
        err_html = f'<div class="flash bad">最近错误：{e(err)}</div>'
    rows_html = ""
    if owned:
        trs = []
        for w in sorted(owned, key=lambda x: (x.get("Id") or 0), reverse=True):
            wid = w.get("Id")
            trs.append(
                f'<tr><td><a href="/watches/{e(wid)}">{e(w.get("title"))}</a></td>'
                f'<td class="mono small"><a href="{e(w.get("url"))}" target="_blank" rel="noopener noreferrer">{e(w.get("url"))}</a></td>'
                f'<td>{"开" if w.get("enabled") else "关"}</td>'
                f'<td>{"开" if w.get("notify") else "关"}</td>'
                f'<td class="small">{e(fmt_utc_date(w.get("last_checked_at")))}</td></tr>')
        rows_html = ('<table><thead><tr><th>名称</th><th>链接</th><th>监控</th>'
                     '<th>通知</th><th>上次检查（本地）</th></tr></thead><tbody>'
                     + "".join(trs) + "</tbody></table>")
    else:
        rows_html = ('<div class="empty">还没有监控链接。'
                     '<a href="/watches">去添加一个</a>。</div>')
    admin_html = ""
    if ctx["is_admin"] and not ctx.get("view_as"):
        users = list_users(schema)
        others = [u for u in users if u.get("Id") != ctx["user"].get("Id")
                  and is_active_user(u)]
        if others:
            buttons = "".join(
                f'<form method="post" action="/admin/view-as" class="inline">'
                f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
                f'<input type="hidden" name="account" value="{e(u.get("Id"))}">'
                f'<button class="small" type="submit">{e(u.get("email"))}</button></form> '
                for u in others)
            admin_html = (
                '<div class="card"><h2>管理员：查看其他账号（只读）</h2>'
                f'<div class="actions">{buttons}</div>'
                '<p class="muted small">查看模式下所有修改操作被禁用；通知日志在顶部「通知日志」。</p></div>')
        else:
            admin_html = ('<div class="card"><h2>管理员：查看其他账号（只读）</h2>'
                          '<p class="muted small">目前没有其他账号。其他用户首次通过 OIDC 登录后会自动出现在这里。</p></div>')
    body = (f'<h1>仪表盘</h1>{err_html}'
            f'<div class="card"><div class="grid">{stats}</div></div>'
            f'<div class="card"><h2>我的监控链接</h2>{rows_html}</div>'
            f'{admin_html}')
    return body


def render_watch_form(ctx, watch, is_new):
    ro = ctx["read_only"]
    disabled = " disabled" if ro else ""
    wid = watch.get("Id") if watch else None
    title = watch.get("title") if watch else ""
    url = watch.get("url") if watch else ""
    interval = (watch.get("check_interval_minutes") if watch else None) or 5
    enabled = bool(watch.get("enabled")) if watch else True
    notify = bool(watch.get("notify")) if watch else True
    action = "/watches" if is_new else f"/watches/{e(wid)}"
    heading = "添加监控链接" if is_new else "编辑监控链接"
    submit = "" if ro else '<p><button class="primary" type="submit">保存</button></p>'
    extra = ""
    if not is_new and watch:
        extra = (f'<p class="muted small">上次检查：{e(fmt_utc_date(watch.get("last_checked_at")))}</p>')
        if not ro:
            extra += (f'<form method="post" action="/watches/{e(wid)}/delete" class="inline">'
                      f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
                      f'<button class="danger small" type="submit">删除监控链接</button></form>'
                      '<span class="muted small">（同时删除该链接的忽略关键词）</span>')
    body = (f'<h1>{e(heading)}</h1><div class="card"><form method="post" action="{action}">'
            f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
            f'<fieldset{disabled}>'
            f'<label>名称</label><input type="text" name="title" value="{e(title)}" maxlength="120" required>'
            f'<label>Carousell 搜索链接</label>'
            f'<input type="url" name="url" value="{e(url)}" maxlength="500" required placeholder="https://www.carousell.com.my/search/...">'
            f'<label>检查间隔（分钟）</label><input type="number" name="interval" min="1" max="1440" value="{e(interval)}">'
            '<p><label class="inline"><input type="checkbox" name="enabled" value="1" '
            f'{"checked" if enabled else ""}> 启用监控</label></p>'
            '<p><label class="inline"><input type="checkbox" name="notify" value="1" '
            f'{"checked" if notify else ""}> 发送通知（关闭则只归档不通知）</label></p>'
            f'{submit}</fieldset></form>'
            f'<div class="mt">{extra}</div>'
            '<p><a href="/watches">← 返回监控链接</a></p></div>')
    return body


def render_watches_page(ctx, schema):
    owner = ctx["owner_id"]
    rows = [w for w in list_rows(schema["settings"]) if row_owner_id(w) == owner]
    trs = []
    for w in sorted(rows, key=lambda x: (x.get("Id") or 0), reverse=True):
        wid = w.get("Id")
        trs.append(
            f'<tr><td><a href="/watches/{e(wid)}">{e(w.get("title"))}</a></td>'
            f'<td class="mono small"><a href="{e(w.get("url"))}" target="_blank" rel="noopener noreferrer">{e(w.get("url"))}</a></td>'
            f'<td>{e(w.get("check_interval_minutes") or monitor.DEFAULT_INTERVAL_MIN)} 分钟</td>'
            f'<td>{"开" if w.get("enabled") else "关"}</td>'
            f'<td>{"开" if w.get("notify") else "关"}</td>'
            f'<td class="small">{e(fmt_utc_date(w.get("last_checked_at")))}</td></tr>')
    table = ('<table><thead><tr><th>名称</th><th>链接</th><th>间隔</th><th>监控</th>'
             '<th>通知</th><th>上次检查（本地）</th></tr></thead><tbody>'
             + "".join(trs) + '</tbody></table>') if trs else '<div class="empty">还没有监控链接。</div>'
    add = ""
    if not ctx["read_only"]:
        add = (f'<div class="card"><h2>添加监控链接</h2>'
               f'<form method="post" action="/watches">'
               f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
               '<label>名称</label><input type="text" name="title" maxlength="120" required>'
               '<label>Carousell 搜索链接</label>'
               '<input type="url" name="url" maxlength="500" required placeholder="https://www.carousell.com.my/search/...">'
               '<label>检查间隔（分钟）</label><input type="number" name="interval" min="1" max="1440" value="5">'
               '<p><label class="inline"><input type="checkbox" name="enabled" value="1" checked> 启用监控</label></p>'
               '<p><label class="inline"><input type="checkbox" name="notify" value="1" checked> 发送通知</label></p>'
               '<p><button class="primary" type="submit">添加</button></p></form></div>')
    body = f'<h1>监控链接</h1><div class="card">{table}</div>{add}'
    return body


def keyword_watch_id(row, kw_fk_col):
    sid = row.get("watch_id")
    if sid in (None, "", 0, "0") and kw_fk_col:
        sid = row.get(kw_fk_col)
    if sid in (None, "", 0, "0"):
        watch = row.get("watch") or {}
        if isinstance(watch, list):
            watch = watch[0] if watch else {}
        sid = watch.get("Id") if isinstance(watch, dict) else None
    return sid


def render_filters_page(ctx, schema):
    owner = ctx["owner_id"]
    ro = ctx["read_only"]
    settings = list_rows(schema["settings"])
    owned_watches = [w for w in settings if row_owner_id(w) == owner]
    watch_title = {w.get("Id"): w.get("title") for w in owned_watches}
    sellers = [r for r in list_rows(schema["ignored_sellers"]) if row_owner_id(r) == owner]
    listings = [r for r in list_rows(schema["ignored_listings"]) if row_owner_id(r) == owner]
    kw_rows_all = list_rows(schema["ignored_keywords"])
    keywords = []
    for r in kw_rows_all:
        sid = keyword_watch_id(r, schema.get("kw_fk_col"))
        if sid in watch_title:
            keywords.append((sid, r))

    def del_form(action, label="删除"):
        if ro:
            return ""
        return (f'<form method="post" action="{action}" class="inline">'
                f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
                f'<button class="danger small" type="submit">{label}</button></form>')

    sel_html = "".join(f'<tr><td>{e(s.get("seller_name"))}</td><td>'
                       f'{del_form("/filters/sellers/" + str(s.get("Id")) + "/delete")}</td></tr>'
                       for s in sellers)
    sellers_table = ('<table><thead><tr><th>卖家用户名</th><th></th></tr></thead><tbody>'
                     + sel_html + '</tbody></table>') if sel_html else '<div class="empty">暂无忽略的卖家。</div>'
    sellers_add = "" if ro else (
        '<form method="post" action="/filters/sellers" class="actions">'
        f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
        '<input type="text" name="seller_name" maxlength="120" placeholder="卖家用户名（精确匹配）" required>'
        '<button class="primary" type="submit">添加</button></form>')
    listing_html = "".join(
        f'<tr><td class="mono small">{e(l.get("product_url"))}</td>'
        f'<td class="small">{e(l.get("title") or "")}</td>'
        f'<td>{del_form("/filters/listings/" + str(l.get("Id")) + "/delete")}</td></tr>'
        for l in listings)
    listings_table = ('<table><thead><tr><th>商品链接</th><th>备注</th><th></th></tr></thead><tbody>'
                      + listing_html + '</tbody></table>') if listing_html else '<div class="empty">暂无忽略的商品。</div>'
    listings_add = "" if ro else (
        '<form method="post" action="/filters/listings" class="actions">'
        f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
        '<input type="text" name="product_url" maxlength="500" placeholder="商品链接或商品 ID" required>'
        '<input type="text" name="label" maxlength="120" placeholder="备注（可选）">'
        '<button class="primary" type="submit">添加</button></form>')
    kw_html = "".join(
        f'<tr><td class="small">{e(watch_title.get(sid) or sid)}</td>'
        f'<td>{e(r.get("keyword"))}</td>'
        f'<td>{del_form("/filters/keywords/" + str(r.get("Id")) + "/delete")}</td></tr>'
        for sid, r in keywords)
    keywords_table = ('<table><thead><tr><th>监控链接</th><th>关键词</th><th></th></tr></thead><tbody>'
                      + kw_html + '</tbody></table>') if kw_html else '<div class="empty">暂无忽略关键词。</div>'
    keywords_add = ""
    if not ro:
        if owned_watches:
            opts = "".join(f'<option value="{e(w.get("Id"))}">{e(w.get("title"))}</option>'
                           for w in owned_watches)
            keywords_add = (
                '<form method="post" action="/filters/keywords" class="actions">'
                f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
                f'<select name="watch_id">{opts}</select>'
                '<input type="text" name="keyword" maxlength="100" placeholder="标题包含此关键词则不通知" required>'
                '<button class="primary" type="submit">添加</button></form>')
        else:
            keywords_add = '<div class="empty">先添加监控链接，再设置忽略关键词。</div>'
    body = (
        '<h1>过滤规则</h1>'
        '<p class="muted small">被过滤的商品仍会归档到数据库，但不会发送通知。</p>'
        f'<div class="card"><h2>忽略的卖家</h2>{sellers_table}{sellers_add}</div>'
        f'<div class="card"><h2>忽略的商品</h2><p class="muted small">按商品链接（不限来源）完全屏蔽通知。</p>{listings_table}{listings_add}</div>'
        f'<div class="card"><h2>忽略的关键词（按监控链接）</h2><p class="muted small">标题包含任一关键词即跳过通知（大小写不敏感）。</p>{keywords_table}{keywords_add}</div>')
    return body


def channel_type_label(ctype):
    return {"telegram": "Telegram", "webhook": "Webhook"}.get(str(ctype or "").lower(), str(ctype or ""))


def render_channels_page(ctx, schema):
    owner = ctx["owner_id"]
    ro = ctx["read_only"]
    rows = [c for c in list_rows(schema["channels"]) if row_owner_id(c) == owner]
    trs = []
    for c in sorted(rows, key=lambda x: (x.get("Id") or 0), reverse=True):
        cid = c.get("Id")
        ctype = (c.get("channel_type") or "").lower()
        target = monitor.mask_chat_id(c.get("chat_id")) if ctype == "telegram" else monitor.mask_webhook_url(c.get("webhook_url"))
        has_secret = "已配置" if (ctype == "webhook" and c.get("webhook_secret")) else "—"
        actions = f'<a class="btn small" href="/channels/{e(cid)}">{"查看" if ro else "编辑"}</a>'
        if not ro:
            actions += (
                f' <form method="post" action="/channels/{e(cid)}/test" class="inline">'
                f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
                f'<button class="small" type="submit">发送测试</button></form>'
                f' <form method="post" action="/channels/{e(cid)}/delete" class="inline">'
                f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
                f'<button class="danger small" type="submit">删除</button></form>')
        trs.append(
            f'<tr><td>{e(channel_type_label(ctype))}</td><td>{e(c.get("name"))}</td>'
            f'<td class="mono small">{e(target)}</td><td>{e(has_secret)}</td>'
            f'<td>{"开" if c.get("enabled") else "关"}</td><td class="actions">{actions}</td></tr>')
    table = ('<table><thead><tr><th>类型</th><th>名称</th><th>目标</th><th>密钥</th><th>启用</th><th>操作</th></tr></thead><tbody>'
             + "".join(trs) + '</tbody></table>') if trs else '<div class="empty">还没有通知渠道。</div>'
    add = ""
    if not ro:
        add = (f'<div class="card"><h2>添加通知渠道</h2>'
               f'<form method="post" action="/channels">'
               f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
               '<label>类型</label><select name="channel_type">'
               '<option value="telegram">Telegram（使用全局 Bot Token，仅需填 chat id）</option>'
               '<option value="webhook">Webhook（JSON + HMAC-SHA256 签名）</option></select>'
               '<label>名称</label><input type="text" name="name" maxlength="120" required placeholder="例如：主人 Telegram / 我的 Webhook">'
               '<label>Telegram chat id（仅 Telegram）</label><input type="text" name="chat_id" maxlength="80" placeholder="例如 5648309582">'
               '<label>Webhook URL（仅 Webhook，需 https）</label><input type="url" name="webhook_url" maxlength="500" placeholder="https://example.com/hook">'
               '<label>Webhook 密钥（可选，HMAC-SHA256 签名用）</label><input type="text" name="webhook_secret" maxlength="200" autocomplete="off">'
               '<p><label class="inline"><input type="checkbox" name="enabled" value="1" checked> 启用</label></p>'
               '<p><button class="primary" type="submit">添加</button></p></form></div>')
    body = (
        '<h1>通知渠道</h1>'
        '<p class="muted small">每个商品会发送到当前账号所有启用的渠道。Telegram 使用全局 Bot Token；'
        'Webhook 为 POST JSON，带 <span class="mono">X-Carousell-Signature: sha256=HMAC(secret, timestamp + &quot;.&quot; + body)</span>、'
        '<span class="mono">X-Carousell-Timestamp</span>、<span class="mono">X-Carousell-Event</span>、'
        '<span class="mono">X-Carousell-Delivery</span> 头。</p>'
        f'<div class="card">{table}</div>{add}')
    return body


def render_channel_form(ctx, channel, is_new):
    ro = ctx["read_only"]
    disabled = " disabled" if ro else ""
    cid = channel.get("Id") if channel else None
    ctype = (channel.get("channel_type") or "telegram").lower() if channel else "telegram"
    action = "/channels" if is_new else f"/channels/{e(cid)}"
    heading = "添加通知渠道" if is_new else "编辑通知渠道"
    name = channel.get("name") if channel else ""
    chat_id = channel.get("chat_id") if channel else ""
    webhook_url = channel.get("webhook_url") if channel else ""
    has_secret = bool(channel and channel.get("webhook_secret"))
    enabled = bool(channel.get("enabled")) if channel else True
    submit = "" if ro else '<p><button class="primary" type="submit">保存</button></p>'
    delete = ""
    if not is_new and not ro:
        delete = (f'<form method="post" action="/channels/{e(cid)}/delete" class="inline">'
                  f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
                  f'<button class="danger small" type="submit">删除渠道</button></form>')
    if is_new:
        fields = (
            '<label>类型</label><select name="channel_type">'
            '<option value="telegram">Telegram</option>'
            '<option value="webhook">Webhook</option></select>'
            '<label>名称</label><input type="text" name="name" maxlength="120" required>'
            '<label>Telegram chat id</label><input type="text" name="chat_id" maxlength="80">'
            '<label>Webhook URL</label><input type="url" name="webhook_url" maxlength="500">'
            '<label>Webhook 密钥（可选）</label><input type="text" name="webhook_secret" maxlength="200" autocomplete="off">')
    else:
        if ctype == "telegram":
            fields = (f'<p class="muted small">类型：Telegram</p>'
                      '<label>名称</label><input type="text" name="name" maxlength="120" required '
                      f'value="{e(name)}">'
                      '<label>Telegram chat id</label><input type="text" name="chat_id" maxlength="80" '
                      f'value="{e(chat_id)}">')
        else:
            secret_placeholder = "留空保持不变（已配置）" if has_secret else "未设置（留空则不签名）"
            fields = (f'<p class="muted small">类型：Webhook</p>'
                      '<label>名称</label><input type="text" name="name" maxlength="120" required '
                      f'value="{e(name)}">'
                      '<label>Webhook URL</label><input type="url" name="webhook_url" maxlength="500" '
                      f'value="{e(webhook_url)}">'
                      f'<label>Webhook 密钥</label><input type="text" name="webhook_secret" maxlength="200" '
                      f'autocomplete="off" placeholder="{e(secret_placeholder)}">'
                      '<p><label class="inline"><input type="checkbox" name="clear_secret" value="1"> 清除已有密钥</label></p>')
    body = (
        f'<h1>{e(heading)}</h1><div class="card"><form method="post" action="{action}">'
        f'<input type="hidden" name="csrf" value="{e(ctx["csrf"])}">'
        f'<fieldset{disabled}>{fields}'
        '<p><label class="inline"><input type="checkbox" name="enabled" value="1" '
        f'{"checked" if enabled else ""}> 启用</label></p>'
        f'{submit}</fieldset></form>'
        f'<div class="mt">{delete}</div>'
        '<p><a href="/channels">← 返回通知渠道</a></p></div>')
    return body


def render_logs_page(ctx, schema, page, query=None):
    query = query or {}
    page_size = 50
    status_f = (query.get("status") or "").strip()
    ctype_f = (query.get("channel_type") or "").strip()
    owner_f = parse_int(query.get("owner"), None) or 0
    q_f = (query.get("q") or "").strip().lower()

    all_rows = list_rows(schema["logs"])
    rows = []
    for r in all_rows:
        if status_f and (r.get("status") or "") != status_f:
            continue
        if ctype_f and (r.get("channel_type") or "") != ctype_f:
            continue
        if owner_f and int(r.get("owner_id") or 0) != owner_f:
            continue
        if q_f:
            hay = " ".join(str(r.get(k) or "") for k in (
                "listing_title", "listing_url", "channel_label",
                "error_detail", "event_type")).lower()
            if q_f not in hay:
                continue
        rows.append(r)
    rows.sort(key=lambda r: int(r.get("Id") or 0), reverse=True)
    total = len(rows)
    offset = (page - 1) * page_size
    rows = rows[offset:offset + page_size]
    users = {u.get("Id"): u.get("email") for u in list_users(schema)}

    def qs_url(**overrides):
        params = {}
        if status_f:
            params["status"] = status_f
        if ctype_f:
            params["channel_type"] = ctype_f
        if owner_f:
            params["owner"] = owner_f
        if q_f:
            params["q"] = q_f
        params.update(overrides)
        if "page" in params and int(params["page"] or 1) <= 1:
            params.pop("page")
        return "/logs?" + urllib.parse.urlencode(params) if params else "/logs"

    opts_status = ['<option value="">全部状态</option>']
    for val, label in (("sent", "sent 已发送"), ("assumed_sent", "assumed_sent 疑似成功"),
                       ("failed", "failed 失败"), ("skipped", "skipped 跳过")):
        sel = " selected" if status_f == val else ""
        opts_status.append(f'<option value="{val}"{sel}>{label}</option>')
    opts_ctype = ['<option value="">全部渠道</option>']
    for val, label in (("telegram", "telegram"), ("webhook", "webhook")):
        sel = " selected" if ctype_f == val else ""
        opts_ctype.append(f'<option value="{val}"{sel}>{label}</option>')
    opts_owner = ['<option value="">全部账号</option>']
    for u in sorted(list_users(schema), key=lambda x: (x.get("email") or "").lower()):
        uid = u.get("Id")
        if not uid:
            continue
        sel = " selected" if owner_f == int(uid) else ""
        opts_owner.append(f'<option value="{uid}"{sel}>{e(u.get("email") or uid)}</option>')
    filter_form = (
        '<form method="get" action="/logs" class="filters">'
        f'<select name="status">{"".join(opts_status)}</select> '
        f'<select name="channel_type">{"".join(opts_ctype)}</select> '
        f'<select name="owner">{"".join(opts_owner)}</select> '
        f'<input type="text" name="q" value="{e(q_f)}" placeholder="搜索商品/渠道/错误"> '
        '<button class="btn small" type="submit">筛选</button> '
        '<a class="btn small secondary" href="/logs">重置</a></form>')

    trs = []
    for r in rows:
        url = r.get("listing_url") or ""
        title = r.get("listing_title") or ""
        if url.startswith("http://") or url.startswith("https://"):
            listing = (f'<a href="{e(url)}" target="_blank" rel="noopener noreferrer">'
                       f'{e(title or url)}</a>')
        else:
            listing = e(title or url or "-")
        err = r.get("error_detail") or ""
        trs.append(
            f'<tr><td class="small">{e(fmt_utc_date(r.get("sent_at")))}</td>'
            f'<td class="small">{e(users.get(r.get("owner_id"), str(r.get("owner_id") or "-")))}</td>'
            f'<td class="small">{e(r.get("event_type") or "")}</td>'
            f'<td class="small">{listing}</td>'
            f'<td class="small">{e(r.get("channel_type") or "")}<br><span class="mono">{e(r.get("channel_label") or "")}</span></td>'
            f'<td>{badge(r.get("status"))}</td>'
            f'<td class="small">{e(r.get("http_status") or "")}</td>'
            f'<td class="small">{e(err)}</td></tr>')
    table = ('<table><thead><tr><th>时间（本地）</th><th>账号</th><th>事件</th>'
             '<th>商品</th><th>渠道</th><th>状态</th><th>HTTP</th><th>错误</th></tr></thead><tbody>'
             + "".join(trs) + '</tbody></table>') if trs else '<div class="empty">暂无通知日志。</div>'
    pager = '<div class="pager">'
    if page > 1:
        pager += f'<a class="btn small" href="{e(qs_url(page=page - 1))}">上一页</a>'
    if offset + len(rows) < total:
        pager += f'<a class="btn small" href="{e(qs_url(page=page + 1))}">下一页</a>'
    pager += f'<span class="muted small">第 {page} 页 · 共 {total} 条</span></div>'
    body = (
        '<h1>通知日志（管理员）</h1>'
        '<p class="muted small">所有账号的通知发送记录：仅管理员可见。包含成功、疑似成功、失败和跳过（过滤/无渠道）。'
        '日志默认保留 30 天（LOG_RETENTION_DAYS）。</p>'
        f'<div class="card">{filter_form}{table}{pager}</div>')
    return body


# --------------------------------------------------------------------------- #
# Validation / ownership helpers
# --------------------------------------------------------------------------- #
def validate_watch_url(url):
    if not url:
        return False, "请填写 Carousell 搜索链接"
    try:
        p = urllib.parse.urlsplit(url.strip())
    except Exception:
        return False, "链接格式无效"
    if p.scheme not in ("http", "https"):
        return False, "链接必须以 http:// 或 https:// 开头"
    host = (p.hostname or "").lower()
    if not (host == "carousell.com.my" or host.endswith(".carousell.com.my")):
        return False, "只支持 carousell.com.my 的链接"
    if not p.path or p.path == "/":
        return False, "链接需要是搜索结果或分类页面"
    return True, ""


def parse_product_url_input(raw):
    """Accept a product URL or numeric listing id -> canonical product URL."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return monitor.PRODUCT_URL_TMPL.format(listing_id=text)
    m = re.search(r"/p/(\d+)", text)
    if not m:
        return None
    try:
        p = urllib.parse.urlsplit(text)
        host = (p.hostname or "").lower()
    except Exception:
        return None
    if not (host == "carousell.com.my" or host.endswith(".carousell.com.my")):
        return None
    return monitor.PRODUCT_URL_TMPL.format(listing_id=m.group(1))


def get_owned_record(schema, key, rid, ctx):
    for r in list_rows(schema[key]):
        if id_eq(r.get("Id"), rid) and row_owner_id(r) == ctx["owner_id"]:
            return r
    raise WebError(404, "记录不存在")


def test_log_row(owner_id, channel, status, http_status, detail):
    row = {
        "owner_id": owner_id,
        "event_type": "channel.test",
        "listing_url": "",
        "listing_title": "通道测试",
        "channel_id": channel.get("Id"),
        "channel_type": (channel.get("channel_type") or "").lower(),
        "channel_label": monitor.channel_label(channel),
        "status": status,
        "error_detail": (detail or "")[:500],
        "sent_at": monitor.iso_now(),
    }
    if http_status is not None:
        try:
            row["http_status"] = int(http_status)
        except (TypeError, ValueError):
            pass
    return row


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "carousell-monitor-web"
    sys_version = ""

    def log_message(self, fmt, *args):
        try:
            path = urllib.parse.urlsplit(self.path).path
            sys.stderr.write("web %s %s\n" % (self.command, path))
        except Exception:
            pass

    def _security_headers(self):
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; img-src 'self' data:; "
            "script-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
            "form-action 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")

    def _respond(self, status, body="", content_type="text/html; charset=utf-8",
                 cookies=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self._security_headers()
        for c in (cookies or []):
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _redirect(self, location, msg=None, err=None, status=303, cookies=None):
        if msg or err:
            sep = "&" if "?" in location else "?"
            params = {}
            if msg:
                params["msg"] = msg
            if err:
                params["err"] = err
            location = location + sep + urllib.parse.urlencode(params)
        if isinstance(location, str):
            location = location.encode("utf-8")
        # percent-encode non-ASCII location
        try:
            location = urllib.parse.quote(location.decode("utf-8"), safe=":/?&=%+#,;@[]!$'()*~")
        except Exception:
            pass
        self.send_response(status)
        self.send_header("Location", location)
        self._security_headers()
        for c in (cookies or []):
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _error_page(self, status, message):
        body = (f'<div class="card"><h1>{e(status)} — 出错了</h1>'
                f'<p>{e(message)}</p><p><a href="/">返回首页</a></p></div>')
        self._respond(status, page_html("错误", body, None))

    def _query(self):
        q = urllib.parse.urlsplit(self.path).query
        parsed = urllib.parse.parse_qs(q, keep_blank_values=True)
        return {k: v[-1] if v else "" for k, v in parsed.items()}

    def _read_form(self):
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise WebError(400, "Content-Length 无效")
        if length > 1024 * 1024:
            raise WebError(413, "请求体过大")
        raw = self.rfile.read(length) if length > 0 else b""
        ctype = (self.headers.get("Content-Type") or "").lower()
        if raw and "application/x-www-form-urlencoded" not in ctype:
            raise WebError(400, "不支持的请求格式")
        parsed = urllib.parse.parse_qs(raw.decode("utf-8", errors="replace"),
                                       keep_blank_values=True)
        return {k: (v[-1] if v else "") for k, v in parsed.items()}

    def _auth_or_redirect(self, schema):
        ctx = load_context(self, schema)
        if not ctx:
            cookie = parse_cookies(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
            cookies = [make_cookie(SESSION_COOKIE, "", 0)] if cookie else []
            self._redirect("/login", status=302, cookies=cookies)
            return None
        return ctx

    def _check_csrf(self, ctx, form):
        got = str(form.get("csrf") or "")
        want = str(ctx.get("csrf") or "")
        if not got or not want or not hmac.compare_digest(got, want):
            raise WebError(400, "表单已过期，请刷新页面后重试")

    def _require_writable(self, ctx):
        if ctx.get("read_only"):
            raise WebError(403, "管理员查看模式下为只读，不能修改")

    def _require_admin(self, ctx):
        if not ctx.get("is_admin"):
            raise WebError(403, "仅管理员可访问")

    # ---- GET ----
    def do_GET(self):
        try:
            self._handle_get()
        except WebError as ex:
            self._error_page(ex.status, ex.message)
        except Exception:
            import traceback
            traceback.print_exc()
            self._error_page(500, "服务器内部错误")

    def _handle_get(self):
        path = urllib.parse.urlsplit(self.path).path
        query = self._query()

        if path == "/healthz":
            self._respond(200, "ok", "text/plain; charset=utf-8")
            return
        if path == "/style.css":
            self._respond(200, CSS, "text/css; charset=utf-8")
            return
        if path == "/login":
            problems = config_problems()
            if not problems:
                schema = resolve_schema()
                if schema and load_context(self, schema):
                    self._redirect("/", status=302)
                    return
            self._respond(200 if not problems else 503,
                          login_html(problems if problems else None))
            return
        if path == "/auth/login":
            self._auth_login()
            return
        if path == "/auth/callback":
            self._auth_callback(query)
            return

        schema = resolve_schema()
        if not schema:
            raise schema_unavailable_error()
        ctx = self._auth_or_redirect(schema)
        if ctx is None:
            return

        if path in ("/", "/dashboard"):
            body = render_dashboard(ctx, schema)
            self._respond(200, page_html("仪表盘", body, ctx, query))
            return
        if path == "/watches":
            body = render_watches_page(ctx, schema)
            self._respond(200, page_html("监控链接", body, ctx, query))
            return
        m = re.match(r"^/watches/(\d+)$", path)
        if m:
            row = get_owned_record(schema, "settings", int(m.group(1)), ctx)
            body = render_watch_form(ctx, row, is_new=False)
            self._respond(200, page_html("编辑监控链接", body, ctx, query))
            return
        if path == "/filters":
            body = render_filters_page(ctx, schema)
            self._respond(200, page_html("过滤规则", body, ctx, query))
            return
        if path == "/channels":
            body = render_channels_page(ctx, schema)
            self._respond(200, page_html("通知渠道", body, ctx, query))
            return
        m = re.match(r"^/channels/(\d+)$", path)
        if m:
            row = get_owned_record(schema, "channels", int(m.group(1)), ctx)
            body = render_channel_form(ctx, row, is_new=False)
            self._respond(200, page_html("编辑通知渠道", body, ctx, query))
            return
        if path in ("/logs", "/admin/logs"):
            self._require_admin(ctx)
            page = parse_int(query.get("page"), 1, min_v=1) or 1
            body = render_logs_page(ctx, schema, page, query)
            self._respond(200, page_html("通知日志", body, ctx, query))
            return
        raise WebError(404, "页面不存在")

    def _auth_login(self):
        problems = config_problems()
        if problems:
            self._respond(500, login_html(problems))
            return
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = b64e(hashlib.sha256(verifier.encode("utf-8")).digest())
        try:
            disc = oidc_discover()
        except WebError as ex:
            self._respond(ex.status, login_html(message=ex.message))
            return
        url = build_authorize_url(disc, state, nonce, challenge)
        data = {"state": state, "nonce": nonce, "verifier": verifier,
                "exp": int(time.time()) + 600}
        # Per-state cookie name lets parallel login tabs coexist; cookie is
        # cleared on callback and state is also consumed server-side.
        cookie = make_cookie(oidc_cookie_name(state), sign_oidc_state(data), 600,
                             path="/auth", http_only=True, same_site="Lax")
        self._redirect(url, status=302, cookies=[cookie])

    def _auth_callback(self, query):
        err = query.get("error")
        if err:
            self._respond(400, login_html(message=f"OIDC 登录被拒绝或失败：{err}"))
            return
        code = query.get("code") or ""
        state = query.get("state") or ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", state):
            self._respond(400, login_html(message="登录会话已过期或 state 不匹配，请重新登录"))
            return
        cookie_name = oidc_cookie_name(state)
        cookies = parse_cookies(self.headers.get("Cookie", ""))
        saved = verify_oidc_state(cookies.get(cookie_name) or "")
        if not saved or not hmac.compare_digest(str(saved.get("state") or ""), state):
            self._respond(400, login_html(message="登录会话已过期或 state 不匹配，请重新登录"))
            return
        clear_cookie = make_cookie(cookie_name, "", 0, path="/auth")
        if not consume_oidc_state(state, saved.get("exp")):
            self._respond(400, login_html(message="登录会话已使用或已过期，请重新登录"),
                          cookies=[clear_cookie])
            return
        try:
            disc = oidc_discover()
            token = oidc_exchange_code(code, saved.get("verifier"))
            id_claims = validate_id_token_claims(
                token.get("id_token"), saved.get("nonce"), disc)
            claims = oidc_fetch_userinfo(token.get("access_token"))
            id_sub = str(id_claims.get("sub") or "")
            info_sub = str(claims.get("sub") or "")
            if id_sub and info_sub and id_sub != info_sub:
                raise WebError(400, "OIDC 身份信息不一致，请重新登录")
            schema = resolve_schema()
            if not schema:
                raise schema_unavailable_error()
            user = upsert_oidc_user(schema, claims)
        except WebError as ex:
            self._respond(ex.status, login_html(message=ex.message),
                          cookies=[clear_cookie])
            return
        sess_cookie = make_cookie(SESSION_COOKIE, make_session(user),
                                  SESSION_TTL_SECONDS, path="/")
        self._redirect("/", msg="登录成功", status=302,
                       cookies=[sess_cookie, clear_cookie])

    # ---- POST ----
    def do_POST(self):
        try:
            self._handle_post()
        except WebError as ex:
            self._error_page(ex.status, ex.message)
        except Exception:
            import traceback
            traceback.print_exc()
            self._error_page(500, "服务器内部错误")

    def _check_same_origin(self):
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if not origin:
            # CSRF token is still mandatory on every POST; some privacy modes
            # strip both Origin and Referer, so don't break them outright.
            return
        try:
            got = urllib.parse.urlsplit(origin)
        except Exception:
            raise WebError(403, "跨站请求被拒绝")
        got_scheme = (got.scheme or "").lower()
        got_netloc = (got.netloc or "").lower()
        base = urllib.parse.urlsplit(WEBUI_BASE_URL)
        base_scheme = (base.scheme or "").lower()
        if not got_scheme or not got_netloc:
            raise WebError(403, "跨站请求被拒绝")
        if base_scheme and got_scheme != base_scheme:
            raise WebError(403, "跨站请求被拒绝")
        allowed = set()
        base_netloc = (base.netloc or "").lower()
        if base_netloc:
            allowed.add(base_netloc)
        host = (self.headers.get("Host") or "").strip().lower()
        if host:
            allowed.add(host)
        if got_netloc not in allowed:
            raise WebError(403, "跨站请求被拒绝")

    def _handle_post(self):
        self._check_same_origin()
        path = urllib.parse.urlsplit(self.path).path
        form = self._read_form()
        schema = resolve_schema()
        if not schema:
            raise schema_unavailable_error()
        ctx = self._auth_or_redirect(schema)
        if ctx is None:
            return
        self._check_csrf(ctx, form)

        if path == "/auth/logout":
            self._redirect("/login", status=302,
                           cookies=[make_cookie(SESSION_COOKIE, "", 0)])
            return

        if path == "/admin/view-as":
            self._require_admin(ctx)
            target_id = parse_int(form.get("account"))
            users = list_users(schema)
            target = find_user_by_id(users, target_id) if target_id else None
            if (not target or not is_active_user(target)
                    or target.get("Id") == ctx["user"].get("Id")):
                self._redirect("/", err="目标账号不存在或不可查看")
                return
            token = make_session(ctx["user"], view_as=target["Id"], csrf=ctx["csrf"])
            cookie = make_cookie(SESSION_COOKIE, token, SESSION_TTL_SECONDS, path="/")
            self._redirect("/", msg=f"正在查看 {target.get('email')} 的设定（只读）",
                           cookies=[cookie])
            return
        if path == "/admin/view-as/exit":
            self._require_admin(ctx)
            token = make_session(ctx["user"], view_as=None, csrf=ctx["csrf"])
            cookie = make_cookie(SESSION_COOKIE, token, SESSION_TTL_SECONDS, path="/")
            self._redirect("/", msg="已退出查看模式", cookies=[cookie])
            return

        # everything below is a data mutation
        self._require_writable(ctx)
        owner = ctx["owner_id"]

        if path == "/watches":
            self._create_watch(schema, ctx, form, owner)
            return
        m = re.match(r"^/watches/(\d+)$", path)
        if m:
            self._update_watch(schema, ctx, form, int(m.group(1)))
            return
        m = re.match(r"^/watches/(\d+)/delete$", path)
        if m:
            self._delete_watch(schema, ctx, int(m.group(1)))
            return
        if path == "/filters/sellers":
            name = (form.get("seller_name") or "").strip()
            if not name:
                self._redirect("/filters", err="卖家用户名不能为空")
                return
            existing = [r for r in list_rows(schema["ignored_sellers"])
                        if row_owner_id(r) == owner]
            if any((r.get("seller_name") or "").strip().lower() == name.lower()
                   for r in existing):
                self._redirect("/filters", err="该卖家已在忽略列表中")
                return
            nc_create(schema["ignored_sellers"],
                      {"seller_name": name, "owner_id": owner})
            self._redirect("/filters", msg="已添加忽略卖家")
            return
        m = re.match(r"^/filters/sellers/(\d+)/delete$", path)
        if m:
            row = get_owned_record(schema, "ignored_sellers", int(m.group(1)), ctx)
            nc_delete(schema["ignored_sellers"], [row["Id"]])
            self._redirect("/filters", msg="已删除忽略卖家")
            return
        if path == "/filters/listings":
            canonical = parse_product_url_input(form.get("product_url"))
            if not canonical:
                self._redirect("/filters", err="请输入 Carousell 商品链接或数字商品 ID")
                return
            existing = [r for r in list_rows(schema["ignored_listings"])
                        if row_owner_id(r) == owner]
            if any(monitor.normalize_product_url(r.get("product_url")) ==
                   monitor.normalize_product_url(canonical) for r in existing):
                self._redirect("/filters", err="该商品已在忽略列表中")
                return
            nc_create(schema["ignored_listings"], {
                "owner_id": owner, "product_url": canonical,
                "title": (form.get("label") or "").strip()[:120],
                "reason": "manual", "created_at": monitor.iso_now()})
            self._redirect("/filters", msg="已添加忽略商品")
            return
        m = re.match(r"^/filters/listings/(\d+)/delete$", path)
        if m:
            row = get_owned_record(schema, "ignored_listings", int(m.group(1)), ctx)
            nc_delete(schema["ignored_listings"], [row["Id"]])
            self._redirect("/filters", msg="已删除忽略商品")
            return
        if path == "/filters/keywords":
            wid = parse_int(form.get("watch_id"))
            kw = (form.get("keyword") or "").strip()
            if not wid or not kw:
                self._redirect("/filters", err="请选择监控链接并填写关键词")
                return
            get_owned_record(schema, "settings", wid, ctx)
            if len(kw) > 100:
                self._redirect("/filters", err="关键词过长")
                return
            fk = schema.get("kw_fk_col")
            existing = list_rows(schema["ignored_keywords"])
            for r in existing:
                if keyword_watch_id(r, fk) == wid and (r.get("keyword") or "").strip().lower() == kw.lower():
                    self._redirect("/filters", err="该关键词已存在")
                    return
            nc_create(schema["ignored_keywords"], {"keyword": kw, "watch_id": wid})
            self._redirect("/filters", msg="已添加忽略关键词")
            return
        m = re.match(r"^/filters/keywords/(\d+)/delete$", path)
        if m:
            rid = int(m.group(1))
            row = None
            for r in list_rows(schema["ignored_keywords"]):
                if id_eq(r.get("Id"), rid):
                    row = r
                    break
            if not row:
                raise WebError(404, "记录不存在")
            sid = keyword_watch_id(row, schema.get("kw_fk_col"))
            owned_watch_ids = {w.get("Id") for w in list_rows(schema["settings"])
                               if row_owner_id(w) == owner}
            if sid not in owned_watch_ids:
                raise WebError(404, "记录不存在")
            nc_delete(schema["ignored_keywords"], [rid])
            self._redirect("/filters", msg="已删除忽略关键词")
            return
        if path == "/channels":
            self._create_channel(schema, ctx, form, owner)
            return
        m = re.match(r"^/channels/(\d+)$", path)
        if m:
            self._update_channel(schema, ctx, form, int(m.group(1)))
            return
        m = re.match(r"^/channels/(\d+)/delete$", path)
        if m:
            row = get_owned_record(schema, "channels", int(m.group(1)), ctx)
            nc_delete(schema["channels"], [row["Id"]])
            self._redirect("/channels", msg="已删除通知渠道")
            return
        m = re.match(r"^/channels/(\d+)/test$", path)
        if m:
            row = get_owned_record(schema, "channels", int(m.group(1)), ctx)
            status, code, detail = monitor.send_channel_test(row)
            try:
                monitor.insert_notification_logs(
                    schema["logs"],
                    [test_log_row(owner, row, status, code, detail)])
            except Exception as ex:
                sys.stderr.write(f"test log insert failed: {ex}\n")
            if status in ("sent", "assumed_sent"):
                self._redirect("/channels", msg="测试通知已发送")
            else:
                self._redirect("/channels",
                               err=f"测试失败（{status}）：{detail or code or ''}"[:200])
            return
        raise WebError(404, "页面不存在")

    def _create_watch(self, schema, ctx, form, owner):
        title = (form.get("title") or "").strip()[:120]
        url = (form.get("url") or "").strip()
        ok, reason = validate_watch_url(url)
        if not title:
            self._redirect("/watches", err="名称不能为空")
            return
        if not ok:
            self._redirect("/watches", err=reason)
            return
        interval = parse_int(form.get("interval"), 5, min_v=1, max_v=1440) or 5
        nc_create(schema["settings"], {
            "title": title, "url": url,
            "enabled": checkbox_val(form, "enabled"),
            "notify": checkbox_val(form, "notify"),
            "check_interval_minutes": interval,
            "owner_id": owner})
        self._redirect("/watches", msg="已添加监控链接")

    def _update_watch(self, schema, ctx, form, rid):
        row = get_owned_record(schema, "settings", rid, ctx)
        title = (form.get("title") or "").strip()[:120]
        url = (form.get("url") or "").strip()
        ok, reason = validate_watch_url(url)
        if not title:
            self._redirect(f"/watches/{rid}", err="名称不能为空")
            return
        if not ok:
            self._redirect(f"/watches/{rid}", err=reason)
            return
        interval = parse_int(form.get("interval"), 5, min_v=1, max_v=1440) or 5
        nc_patch(schema["settings"], row["Id"], {
            "title": title, "url": url,
            "enabled": checkbox_val(form, "enabled"),
            "notify": checkbox_val(form, "notify"),
            "check_interval_minutes": interval})
        self._redirect(f"/watches/{rid}", msg="已保存")

    def _delete_watch(self, schema, ctx, rid):
        row = get_owned_record(schema, "settings", rid, ctx)
        fk = schema.get("kw_fk_col")
        kw_ids = [r["Id"] for r in list_rows(schema["ignored_keywords"])
                  if id_eq(keyword_watch_id(r, fk), rid)]
        if kw_ids:
            nc_delete(schema["ignored_keywords"], kw_ids)
        nc_delete(schema["settings"], [row["Id"]])
        self._redirect("/watches", msg="已删除监控链接")

    def _create_channel(self, schema, ctx, form, owner):
        ctype = (form.get("channel_type") or "").strip().lower()
        name = (form.get("name") or "").strip()[:120]
        if ctype not in ("telegram", "webhook"):
            self._redirect("/channels", err="未知通知渠道类型")
            return
        if not name:
            self._redirect("/channels", err="名称不能为空")
            return
        row = {"owner_id": owner, "channel_type": ctype, "name": name,
               "enabled": checkbox_val(form, "enabled"),
               "chat_id": "", "webhook_url": "", "webhook_secret": "",
               "created_at": monitor.iso_now(), "updated_at": monitor.iso_now()}
        if ctype == "telegram":
            chat_id = (form.get("chat_id") or "").strip()
            if not chat_id:
                self._redirect("/channels", err="Telegram chat id 不能为空")
                return
            row["chat_id"] = chat_id
        else:
            url = (form.get("webhook_url") or "").strip()
            ok, reason = monitor.validate_webhook_url(url)
            if not ok:
                self._redirect("/channels", err=f"Webhook URL 无效：{reason}")
                return
            row["webhook_url"] = url
            secret = (form.get("webhook_secret") or "").strip()
            if len(secret) > 200:
                self._redirect("/channels", err="Webhook 密钥过长")
                return
            row["webhook_secret"] = secret
        nc_create(schema["channels"], row)
        self._redirect("/channels", msg="已添加通知渠道")

    def _update_channel(self, schema, ctx, form, rid):
        row = get_owned_record(schema, "channels", rid, ctx)
        ctype = (row.get("channel_type") or "").strip().lower()
        patch = {"updated_at": monitor.iso_now()}
        name = (form.get("name") or "").strip()[:120]
        if not name:
            self._redirect(f"/channels/{rid}", err="名称不能为空")
            return
        patch["name"] = name
        patch["enabled"] = checkbox_val(form, "enabled")
        if ctype == "telegram":
            chat_id = (form.get("chat_id") or "").strip()
            if not chat_id:
                self._redirect(f"/channels/{rid}", err="Telegram chat id 不能为空")
                return
            patch["chat_id"] = chat_id
        elif ctype == "webhook":
            url = (form.get("webhook_url") or "").strip()
            ok, reason = monitor.validate_webhook_url(url)
            if not ok:
                self._redirect(f"/channels/{rid}", err=f"Webhook URL 无效：{reason}")
                return
            patch["webhook_url"] = url
            if checkbox_val(form, "clear_secret"):
                patch["webhook_secret"] = ""
            else:
                secret = (form.get("webhook_secret") or "").strip()
                if secret:
                    if len(secret) > 200:
                        self._redirect(f"/channels/{rid}", err="Webhook 密钥过长")
                        return
                    patch["webhook_secret"] = secret
        else:
            self._redirect(f"/channels/{rid}", err="未知渠道类型")
            return
        nc_patch(schema["channels"], row["Id"], patch)
        self._redirect(f"/channels/{rid}", msg="已保存")


# --------------------------------------------------------------------------- #
# Server entrypoint
# --------------------------------------------------------------------------- #
def main():
    problems = config_problems()
    if problems:
        sys.stderr.write("web config error, missing/invalid: " + ", ".join(problems) + "\n")
        sys.exit(2)
    server = http.server.ThreadingHTTPServer((WEBUI_HOST, WEBUI_PORT), Handler)
    server.daemon_threads = True
    sys.stderr.write(
        f"carousell-monitor web ready on http://{WEBUI_HOST}:{WEBUI_PORT} "
        f"base={WEBUI_BASE_URL} admin={ADMIN_EMAIL}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
