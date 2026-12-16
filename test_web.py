"""End-to-end tests for web.py: OIDC login, isolation, admin view-as, CRUD, logs."""
import base64
import hashlib
import http.cookiejar
import http.server
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="cm_web_")
FAILURES = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


os.environ.update({
    "NOCODB_URL": "http://nocodb.test:10380",
    "NOCODB_TOKEN": "nc_pat_test",
    "NOCODB_BASE_ID": "basetest",
    "TELEGRAM_BOT_TOKEN": "1:test",
    "TELEGRAM_CHAT_ID": "123",
    "ADMIN_EMAIL": "admin@example.com",
    "DATA_DIR": TMP,
    "SESSION_SECRET": "test-session-secret-0123456789abcdef",
    "WEBUI_BASE_URL": "http://127.0.0.1:9",
    "OIDC_ISSUER": "http://127.0.0.1:9",
    "OIDC_CLIENT_ID": "client1",
    "OIDC_CLIENT_SECRET": "secret1",
    "WEBHOOK_ALLOW_PRIVATE_IP": "true",
})
sys.path.insert(0, HERE)
import monitor as mon
import web


class FakeDB:
    def __init__(self, tables=None):
        self.tables = {k: [dict(r) for r in v] for k, v in (tables or {}).items()}
        self.calls = []
        self.next_id = 90000

    @staticmethod
    def parse(path):
        qs = path.split("?", 1)[1] if "?" in path else ""
        out = {}
        for part in qs.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k] = v
        return out

    @staticmethod
    def tid_of(path):
        if "/api/v2/tables/" not in path:
            return ""
        return path.split("/api/v2/tables/", 1)[1].split("/", 1)[0]

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        tid = self.tid_of(path)
        if not tid:
            return 200, {"list": [], "columns": []}
        rows = self.tables.setdefault(tid, [])
        if method == "GET":
            q = self.parse(path)
            page_rows = rows
            sort = q.get("sort", "")
            if sort.startswith("-"):
                field = sort[1:]
                page_rows = sorted(rows, key=lambda r: r.get(field) or 0, reverse=True)
            limit = int(q.get("limit", 1000))
            offset = int(q.get("offset", 0))
            page = page_rows[offset:offset + limit]
            if q.get("fields"):
                keep = q["fields"].split(",")
                page = [{k: v for k, v in r.items() if k in keep} for r in page]
            return 200, {"list": page, "pageInfo": {"totalRows": len(rows)}}
        if method == "POST":
            items = body if isinstance(body, list) else [body]
            made = []
            for item in items:
                row = dict(item)
                row["Id"] = self.next_id
                self.next_id += 1
                rows.append(row)
                made.append(row)
            return 200, made
        if method == "PATCH":
            items = body if isinstance(body, list) else [body]
            for item in items:
                for r in rows:
                    if r.get("Id") == item.get("Id"):
                        r.update({k: v for k, v in item.items() if k != "Id"})
            return 200, {"ok": True}
        if method == "DELETE":
            items = body if isinstance(body, list) else [body]
            ids = set()
            for it in items:
                ids.add(it.get("Id") if isinstance(it, dict) else it)
            self.tables[tid] = [r for r in rows if r.get("Id") not in ids]
            return 200, {"ok": True}
        return 200, {"ok": True}


TITLE_MAP = {
    "Settings": "S", "IgnoredSellers": "IS", "IgnoredKeywords": "IK",
    "Users": "U", "IgnoredListings": "IL",
    "NotificationChannels": "C", "NotificationLogs": "LOG",
}
db = FakeDB({
    "S": [], "IS": [], "IK": [], "IL": [], "C": [], "LOG": [],
    "U": [{"Id": 1, "email": "admin@example.com", "oidc_sub": "",
           "name": "Admin", "role": "admin", "active": True,
           "created_at": "2026-12-01 00:00:00", "last_login_at": ""}],
})
mon.nc = db
mon._find_table_id = lambda title: TITLE_MAP.get(title)
orig_validate = mon.validate_webhook_url
mon.validate_webhook_url = lambda url, allow_private=None: (
    (str(url).startswith("https://") and "bad" not in str(url)),
    "URL 必须以 https:// 开头")


# --------------------------------------------------------------------------- #
# Fake OIDC provider (authorization code + PKCE)
# --------------------------------------------------------------------------- #
class OIDCHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urllib.parse.urlsplit(self.path)
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        if p.path == "/.well-known/openid-configuration":
            self._send_json(200, {
                "issuer": base,
                "authorization_endpoint": base + "/authorize",
                "token_endpoint": base + "/token",
                "userinfo_endpoint": base + "/userinfo",
            })
            return
        if p.path == "/authorize":
            q = {k: v[-1] for k, v in urllib.parse.parse_qs(p.query).items()}
            if q.get("client_id") != "client1":
                self._send_json(400, {"error": "invalid_client"})
                return
            email = self.server.next_email
            code = secrets.token_urlsafe(16)
            self.server.codes[code] = {
                "email": email, "challenge": q.get("code_challenge", ""),
                "redirect_uri": q.get("redirect_uri", ""), "nonce": q.get("nonce"),
            }
            loc = q["redirect_uri"] + "?" + urllib.parse.urlencode(
                {"code": code, "state": q.get("state", "")})
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p.path == "/userinfo":
            auth = self.headers.get("Authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else ""
            email = self.server.tokens.get(token)
            if not email:
                self._send_json(401, {"error": "invalid_token"})
                return
            self._send_json(200, {
                "sub": "sub-" + email, "email": email,
                "email_verified": True,
                "name": {"admin@example.com": "Admin User",
                         "user1@example.com": "User One",
                         "user2@example.com": "User Two"}.get(email, email),
            })
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        p = urllib.parse.urlsplit(self.path)
        if p.path != "/token":
            self._send_json(404, {"error": "not_found"})
            return
        auth = self.headers.get("Authorization", "")
        good = "Basic " + base64.b64encode(b"client1:secret1").decode()
        if auth != good:
            self._send_json(401, {"error": "invalid_client"})
            return
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8")
        form = {k: v[-1] for k, v in urllib.parse.parse_qs(raw).items()}
        info = self.server.codes.pop(form.get("code", ""), None)
        if not info or form.get("grant_type") != "authorization_code":
            self._send_json(400, {"error": "invalid_grant"})
            return
        if form.get("redirect_uri") != info["redirect_uri"]:
            self._send_json(400, {"error": "invalid_redirect"})
            return
        verifier = form.get("code_verifier", "")
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if info["challenge"] and challenge != info["challenge"]:
            self._send_json(400, {"error": "invalid_pkce"})
            return
        token = secrets.token_urlsafe(20)
        self.server.tokens[token] = info["email"]
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        now = int(time.time())
        nonce = "wrong-nonce" if getattr(self.server, "bad_nonce", False) else info["nonce"]
        claims = {"iss": base, "aud": "client1", "sub": "sub-" + info["email"],
                  "nonce": nonce, "iat": now, "exp": now + 300,
                  "email": info["email"]}
        def _b64j(obj):
            return base64.urlsafe_b64encode(
                json.dumps(obj, separators=(",", ":")).encode("utf-8")
            ).rstrip(b"=").decode("ascii")
        id_token = _b64j({"alg": "none", "typ": "JWT"}) + "." + _b64j(claims) + ".sig"
        self._send_json(200, {"access_token": token, "token_type": "Bearer",
                              "expires_in": 3600, "id_token": id_token})


oidc_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OIDCHandler)
oidc_srv.daemon_threads = True
oidc_srv.next_email = "admin@example.com"
oidc_srv.codes = {}
oidc_srv.tokens = {}
oidc_srv.bad_nonce = False
oidc_port = oidc_srv.server_address[1]
threading.Thread(target=oidc_srv.serve_forever, daemon=True).start()

web_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
web_server.daemon_threads = True
web_port = web_server.server_address[1]
base = f"http://127.0.0.1:{web_port}"
threading.Thread(target=web_server.serve_forever, daemon=True).start()

web.WEBUI_BASE_URL = base
web.OIDC_ISSUER = f"http://127.0.0.1:{oidc_port}"
web.OIDC_CLIENT_ID = "client1"
web.OIDC_CLIENT_SECRET = "secret1"
web.SESSION_SECRET = "test-session-secret-0123456789abcdef"
web.ADMIN_EMAIL = "admin@example.com"
web._OIDC_DISCOVERY = None
web.invalidate_schema_cache()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Resp:
    def __init__(self, status, url, body, headers):
        self.status = status
        self.url = url
        self.body = body
        self.headers = headers


class Client:
    def __init__(self, base_url):
        self.base = base_url
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.raw = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), NoRedirect)

    def _do(self, method, path, data=None, follow=True, headers=None):
        h = {"User-Agent": "test"}
        if headers:
            h.update(headers)
        req = urllib.request.Request(self.base + path, data=data,
                                     method=method, headers=h)
        opener = self.opener if follow else self.raw
        try:
            with opener.open(req, timeout=20) as r:
                return Resp(r.status, r.geturl(),
                            r.read().decode("utf-8", errors="replace"), dict(r.headers))
        except urllib.error.HTTPError as e:
            return Resp(e.code, e.geturl(),
                        e.read().decode("utf-8", errors="replace"), dict(e.headers))

    def get(self, path, follow=True, headers=None):
        return self._do("GET", path, None, follow, headers)

    def post(self, path, fields, follow=True, headers=None):
        data = urllib.parse.urlencode(fields).encode("utf-8")
        h = {"Content-Type": "application/x-www-form-urlencoded"}
        if headers:
            h.update(headers)
        return self._do("POST", path, data, follow, h)


def csrf_of(body):
    m = re.search(r'name="csrf" value="([^"]+)"', body)
    return m.group(1) if m else ""


def login(client, email):
    oidc_srv.next_email = email
    return client.get("/auth/login")


def user_row(email):
    for r in db.tables["U"]:
        if (r.get("email") or "").lower() == email:
            return r
    return None


def write_health(payload):
    with open(os.path.join(TMP, "health.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f)


# --------------------------------------------------------------------------- #
print("\n[1] anonymous access: healthz, login page, protected redirect")
anon = Client(base)
r = anon.get("/healthz")
check("healthz 200 ok", r.status == 200 and r.body == "ok", f"{r.status}/{r.body!r}")
r = anon.get("/style.css")
check("style.css 200 + CSP header",
      r.status == 200 and "script-src 'none'" in r.headers.get("Content-Security-Policy", ""),
      r.headers.get("Content-Security-Policy", "")[:60])
r = anon.get("/watches")
check("anonymous /watches redirected to login page",
      r.status == 200 and "使用 OIDC 登录" in r.body)
r = anon.get("/login")
check("login page renders OIDC button", r.status == 200 and "使用 OIDC 登录" in r.body)
r = anon.get("/auth/callback?code=x&state=bogus")
check("callback with bogus state rejected 400",
      r.status == 400 and "state" in r.body)

print("\n[1b] OIDC nonce + state replay + session/cookie hardening")
badc = Client(base)
oidc_srv.bad_nonce = True
r = badc.get("/auth/login")
oidc_srv.bad_nonce = False
check("id_token nonce mismatch rejected 400",
      r.status == 400 and "nonce" in r.body, f"{r.status}")
# concurrent replay of the same state: exactly one winner
_wins = []
_wl = threading.Lock()
def _race(st):
    ok = web.consume_oidc_state(st, int(time.time()) + 600)
    with _wl:
        _wins.append(bool(ok))
_ths = [threading.Thread(target=_race, args=("race-state-1",)) for _ in range(12)]
for _t in _ths: _t.start()
for _t in _ths: _t.join()
check("concurrent consume_oidc_state allows exactly one use", sum(_wins) == 1, str(_wins))
check("expired session rejected",
      web.read_session(web.make_session({"Id": 1, "email": "x@example.com"},
                                        now=time.time() - web.SESSION_TTL_SECONDS - 10)) is None)
c_hdr = web.make_cookie("cm_session", "x", 60)
check("session cookie attributes HttpOnly/SameSite",
      "HttpOnly" in c_hdr and "SameSite=Lax" in c_hdr and "Secure" not in c_hdr, c_hdr)
old_base = web.WEBUI_BASE_URL
web.WEBUI_BASE_URL = "https://webui.example.test"
c_secure = web.make_cookie("cm_session", "x", 60)
web.WEBUI_BASE_URL = old_base
check("cookie Secure when base URL is https", "Secure" in c_secure, c_secure)
unique_state = "state-" + secrets.token_urlsafe(12)
check("OIDC state single-use consumed once",
      web.consume_oidc_state(unique_state, int(time.time()) + 60) is True and
      web.consume_oidc_state(unique_state, int(time.time()) + 60) is False)
now_i = int(time.time())
jwt_expired = (web.b64e(b'{"alg":"none"}') + "." +
               web.b64e(json.dumps({"iss": web.OIDC_ISSUER, "aud": "client1",
                                    "nonce": "n1", "exp": now_i - 3600}).encode()) + ".sig")
try:
    web.validate_id_token_claims(jwt_expired, "n1", {"issuer": web.OIDC_ISSUER})
    expired_ok = False
except web.WebError:
    expired_ok = True
check("expired id_token claims rejected", expired_ok)
# email takeover: an existing row bound to another sub cannot be claimed by e-mail
db.tables["U"].append({"Id": 500, "email": "victim@example.com",
                       "oidc_sub": "sub-original-victim", "name": "Victim",
                       "role": "user", "active": True,
                       "created_at": "2026-12-01 00:00:00", "last_login_at": ""})
victim_takeover = False
try:
    web.upsert_oidc_user(web.resolve_schema(),
                         {"sub": "sub-attacker", "email": "victim@example.com",
                          "email_verified": True, "name": "Attacker"})
except web.WebError as ex:
    victim_takeover = ex.status == 409
check("email fallback refuses overwriting a bound oidc_sub", victim_takeover)
check("victim row unchanged", [x for x in db.tables["U"] if x["Id"] == 500][0]["oidc_sub"] == "sub-original-victim")

print("\n[2] admin OIDC login (first login claims admin row)")
admin = Client(base)
write_health({"last_run_epoch": int(time.time()), "ok": True, "error": ""})
r = login(admin, "admin@example.com")
check("admin login succeeds to dashboard", r.status == 200 and "admin@example.com" in r.body,
      f"status={r.status}")
check("dashboard shows healthy", "正常" in r.body)
check("dashboard shows admin label", "管理员" in r.body)
arow = user_row("admin@example.com")
check("admin row matched existing Id 1", arow and arow["Id"] == 1)
check("admin oidc_sub linked", arow and arow["oidc_sub"] == "sub-admin@example.com", f"{arow}")
check("admin role stays admin", arow and arow["role"] == "admin")
r = admin.get("/logs")
check("admin can open /logs", r.status == 200 and "通知日志" in r.body)
write_health({"last_run_epoch": int(time.time()), "ok": False,
              "error": "tick error: boom"})
r = admin.get("/")
check("dashboard shows unhealthy + error", "异常" in r.body and "tick error: boom" in r.body)
write_health({"last_run_epoch": int(time.time()), "ok": True, "error": ""})

print("\n[3] second account auto-provisioned; non-admin denied /logs")
u1 = Client(base)
r = login(u1, "user1@example.com")
check("user1 login succeeds", r.status == 200 and "user1@example.com" in r.body)
row1 = user_row("user1@example.com")
check("user1 row created role user", row1 and row1["role"] == "user" and row1["active"])
r = u1.get("/logs")
check("user1 /logs -> 403", r.status == 403 and "仅管理员" in r.body, f"{r.status}")

u2 = Client(base)
r = login(u2, "user2@example.com")
check("user2 login succeeds", r.status == 200 and "user2@example.com" in r.body)
row2 = user_row("user2@example.com")
check("user2 row role user", row2 and row2["role"] == "user")

print("\n[4] CSRF + watch CRUD + URL validation + isolation")
r = u1.get("/watches")
csrf1 = csrf_of(r.body)
check("csrf token present in forms", bool(csrf1))
n_before = len(db.tables["S"])
r = u1.post("/watches", {"title": "NoCsrf",
                         "url": "https://www.carousell.com.my/search/x"})
check("POST without csrf -> 400", r.status == 400 and len(db.tables["S"]) == n_before,
      f"{r.status}")
r = u1.post("/watches", {"csrf": "wrong", "title": "BadCsrf",
                         "url": "https://www.carousell.com.my/search/x"})
check("POST wrong csrf -> 400", r.status == 400 and len(db.tables["S"]) == n_before)
r = u1.post("/watches", {"csrf": csrf1, "title": "EvilOrigin",
                         "url": "https://www.carousell.com.my/search/x",
                         "interval": "5", "enabled": "1", "notify": "1"},
            headers={"Origin": "https://evil.example"})
check("cross-origin POST rejected 403", r.status == 403 and
      len(db.tables["S"]) == n_before, f"{r.status}")
r = u1.post("/watches", {"csrf": csrf1, "title": "EvilScheme",
                         "url": "https://www.carousell.com.my/search/x",
                         "interval": "5", "enabled": "1", "notify": "1"},
            headers={"Origin": "https://" + urllib.parse.urlsplit(base).netloc})
check("cross-scheme Origin rejected 403", r.status == 403 and
      len(db.tables["S"]) == n_before, f"{r.status}")
r = u1.get("/logout")
check("GET /logout not allowed (CSRF-safe logout)", r.status == 404, f"{r.status}")
r = u1.post("/watches", {"csrf": csrf1, "title": "Evil",
                         "url": "https://evil.example.com/search/x",
                         "interval": "5", "enabled": "1", "notify": "1"})
check("non-carousell URL rejected", "只支持 carousell.com.my" in r.body and
      len(db.tables["S"]) == n_before, f"rows={len(db.tables['S'])}")
r = u1.post("/watches", {"csrf": csrf1, "title": "U1 Watch",
                         "url": "https://www.carousell.com.my/search/u1",
                         "interval": "7", "enabled": "1", "notify": "1"})
check("user1 creates watch", r.status == 200 and "U1 Watch" in r.body)
w1 = [x for x in db.tables["S"] if x.get("title") == "U1 Watch"][0]
check("watch owner_id + interval persisted",
      w1.get("owner_id") == row1["Id"] and w1.get("check_interval_minutes") == 7 and
      w1.get("enabled") is True and w1.get("notify") is True, f"{w1}")
r = u1.post("/watches", {"csrf": csrf1, "title": "U1 Filter Watch",
                         "url": "https://www.carousell.com.my/search/u1f",
                         "interval": "5", "enabled": "1", "notify": "1"})
w1b = [x for x in db.tables["S"] if x.get("title") == "U1 Filter Watch"][0]
r = u1.post("/watches", {"csrf": csrf1, "title": "<script>alert(1)</script>",
                         "url": "https://www.carousell.com.my/search/xss",
                         "interval": "5", "enabled": "1", "notify": "0"})
check("XSS title escaped in page",
      "<script>alert(1)</script>" not in r.body and "&lt;script&gt;" in r.body)
xss_row = [x for x in db.tables["S"] if "alert(1)" in str(x.get("title"))][0]
# delete the xss watch to keep pages clean
u1.post(f"/watches/{xss_row['Id']}/delete", {"csrf": csrf1})

r = admin.get("/watches")
csrf_admin = csrf_of(r.body)
r = admin.post("/watches", {"csrf": csrf_admin, "title": "Admin Watch",
                            "url": "https://www.carousell.com.my/search/admin",
                            "interval": "10", "enabled": "1", "notify": "1"})
admin_w = [x for x in db.tables["S"] if x.get("title") == "Admin Watch"][0]
check("admin watch owner_id=1", admin_w.get("owner_id") == 1)

r = u1.get("/watches")
check("user1 list isolated (no Admin Watch)", "U1 Watch" in r.body and "Admin Watch" not in r.body)
r = admin.get("/watches")
check("admin list isolated (no U1 Watch)", "Admin Watch" in r.body and "U1 Watch" not in r.body)
r = u1.get(f"/watches/{admin_w['Id']}")
check("user1 GET admin watch -> 404", r.status == 404)
r = u1.post(f"/watches/{admin_w['Id']}/delete", {"csrf": csrf1})
check("user1 delete admin watch -> 404 and record remains",
      r.status == 404 and any(x["Id"] == admin_w["Id"] for x in db.tables["S"]))
# edit own watch
r = u1.post(f"/watches/{w1['Id']}", {"csrf": csrf1, "title": "U1 Watch Edited",
                                      "url": "https://www.carousell.com.my/search/u1",
                                      "interval": "9", "enabled": "1"})
check("edit watch saves + notify unchecked -> False",
      "U1 Watch Edited" in r.body and
      [x for x in db.tables["S"] if x["Id"] == w1["Id"]][0].get("notify") is False)
# restore notify true
u1.post(f"/watches/{w1['Id']}", {"csrf": csrf1, "title": "U1 Watch",
                                  "url": "https://www.carousell.com.my/search/u1",
                                  "interval": "7", "enabled": "1", "notify": "1"})

print("\n[5] filters isolation: sellers / listings / keywords")
r = u1.post("/filters/sellers", {"csrf": csrf1, "seller_name": "u1bad"})
check("user1 adds seller", "u1bad" in r.body)
s1 = [x for x in db.tables["IS"] if x.get("seller_name") == "u1bad"][0]
r = u2.get("/filters")
csrf2 = csrf_of(r.body)
r = u2.post("/filters/sellers", {"csrf": csrf2, "seller_name": "u2bad"})
s2 = [x for x in db.tables["IS"] if x.get("seller_name") == "u2bad"][0]
r = u1.get("/filters")
check("user1 sees u1bad not u2bad", "u1bad" in r.body and "u2bad" not in r.body)
r = u2.get("/filters")
check("user2 sees u2bad not u1bad", "u2bad" in r.body and "u1bad" not in r.body)
r = admin.get("/filters")
check("admin own filters empty (isolation on read)", "u1bad" not in r.body and "u2bad" not in r.body)
r = u2.post(f"/filters/sellers/{s1['Id']}/delete", {"csrf": csrf2})
check("user2 cannot delete user1 seller (404, remains)",
      r.status == 404 and any(x["Id"] == s1["Id"] for x in db.tables["IS"]))
r = u1.post("/filters/sellers", {"csrf": csrf1, "seller_name": "u1bad"})
check("duplicate seller rejected", "已在忽略列表" in r.body)
# ignored listings
r = u1.post("/filters/listings", {"csrf": csrf1, "product_url": "12345",
                                   "label": "my note"})
check("ignored listing added via id", "https://www.carousell.com.my/p/12345/" in r.body)
l1 = [x for x in db.tables["IL"] if x.get("owner_id") == row1["Id"]][0]
check("ignored listing owner + canonical", l1.get("product_url") ==
      "https://www.carousell.com.my/p/12345/" and l1.get("owner_id") == row1["Id"])
r = u1.post("/filters/listings", {"csrf": csrf1, "product_url": "12345"})
check("duplicate ignored listing rejected", "已在忽略列表" in r.body)
r = u1.post("/filters/listings", {"csrf": csrf1, "product_url": "not a url"})
check("invalid ignored listing rejected", "请输入 Carousell 商品链接" in r.body)
# keywords per watch
r = u1.post("/filters/keywords", {"csrf": csrf1, "watch_id": str(w1["Id"]),
                                   "keyword": "Dakimakura"})
check("keyword added", "Dakimakura" in r.body)
k1 = [x for x in db.tables["IK"] if x.get("keyword") == "Dakimakura"][0]
check("keyword stores watch_id + no owner_id", k1.get("watch_id") == w1["Id"] and
      "owner_id" not in k1)
r = u1.post("/filters/keywords", {"csrf": csrf1, "watch_id": str(w1["Id"]),
                                   "keyword": "dakimakura"})
check("duplicate keyword (case-insensitive) rejected", "该关键词已存在" in r.body)
# u2 cannot attach keyword to user1's watch
r = u2.post("/filters/keywords", {"csrf": csrf2, "watch_id": str(w1["Id"]),
                                   "keyword": "hijack"})
check("user2 cannot add keyword to user1 watch (404)", r.status == 404)
# u2 own watch then keyword list only shows own
r = u2.post("/watches", {"csrf": csrf2, "title": "U2 Watch",
                         "url": "https://www.carousell.com.my/search/u2",
                         "interval": "5", "enabled": "1", "notify": "1"})
w2 = [x for x in db.tables["S"] if x.get("title") == "U2 Watch"][0]
r = u2.get("/filters")
check("user2 keyword list does not show user1 keyword", "Dakimakura" not in r.body)
r = u2.post(f"/filters/keywords/{k1['Id']}/delete", {"csrf": csrf2})
check("user2 cannot delete user1 keyword (404, remains)",
      r.status == 404 and any(x["Id"] == k1["Id"] for x in db.tables["IK"]))
# user1 deletes own seller/listing/keyword at the end (keep keyword for later assertions? delete seller duplicate)
r = u1.post(f"/filters/listings/{l1['Id']}/delete", {"csrf": csrf1})
check("user1 deletes own ignored listing",
      not any(x["Id"] == l1["Id"] for x in db.tables["IL"]))

print("\n[6] notification channels: webhook + telegram, masking, test, isolation")
r = u1.post("/channels", {"csrf": csrf1, "channel_type": "webhook",
                          "name": "U1 Hook",
                          "webhook_url": "https://hooks.example.com/u1",
                          "webhook_secret": "supersecret123", "enabled": "1"})
check("webhook channel created", "U1 Hook" in r.body)
ch1 = [x for x in db.tables["C"] if x.get("name") == "U1 Hook"][0]
check("channel owner + secret stored",
      ch1.get("owner_id") == row1["Id"] and ch1.get("channel_type") == "webhook" and
      ch1.get("webhook_secret") == "supersecret123")
r = u1.get("/channels")
check("channels page masks URL + never shows secret",
      "hooks.example.com" in r.body and "supersecret123" not in r.body and
      "https://hooks.example.com/u1" not in r.body)
r = u1.get(f"/channels/{ch1['Id']}")
check("edit form hides existing secret (placeholder only)",
      "supersecret123" not in r.body and "已配置" in r.body and
      "https://hooks.example.com/u1" in r.body)
r = u1.post("/channels", {"csrf": csrf1, "channel_type": "webhook",
                          "name": "Bad Hook", "webhook_url": "http://bad.example.com/x",
                          "enabled": "1"})
check("non-https webhook rejected (validation called)",
      "Webhook URL 无效" in r.body and not any(x.get("name") == "Bad Hook" for x in db.tables["C"]))
r = u1.post("/channels", {"csrf": csrf1, "channel_type": "telegram",
                          "name": "U1 TG", "chat_id": "9876543210", "enabled": "1"})
check("telegram channel created", "U1 TG" in r.body)
ch2 = [x for x in db.tables["C"] if x.get("name") == "U1 TG"][0]
r = u1.get("/channels")
check("telegram chat id masked in list",
      "9876543210" not in r.body and "***3210" in r.body)
# edit webhook: blank secret keeps old secret
r = u1.post(f"/channels/{ch1['Id']}", {"csrf": csrf1, "name": "U1 Hook Renamed",
                                       "webhook_url": "https://hooks.example.com/u1",
                                       "webhook_secret": "", "enabled": "1"})
check("edit webhook blank secret preserves secret",
      "U1 Hook Renamed" in r.body and
      [x for x in db.tables["C"] if x["Id"] == ch1["Id"]][0].get("webhook_secret") == "supersecret123")
r = u2.get(f"/channels/{ch1['Id']}")
check("user2 GET user1 channel -> 404", r.status == 404)
r = u2.post(f"/channels/{ch1['Id']}/test", {"csrf": csrf2})
check("user2 test user1 channel -> 404", r.status == 404)
r = u2.post(f"/channels/{ch1['Id']}/delete", {"csrf": csrf2})
check("user2 delete user1 channel -> 404 (remains)",
      r.status == 404 and any(x["Id"] == ch1["Id"] for x in db.tables["C"]))
# test send + admin log
orig_test = mon.send_channel_test
mon.send_channel_test = lambda ch: ("sent", 204, "")
r = u1.post(f"/channels/{ch2['Id']}/test", {"csrf": csrf1})
mon.send_channel_test = orig_test
check("channel test reports success", "测试通知已发送" in r.body)
test_logs = [l for l in db.tables["LOG"] if l.get("event_type") == "channel.test"]
check("channel test logged (owner/channel/status/http)",
      len(test_logs) == 1 and test_logs[0].get("owner_id") == row1["Id"] and
      test_logs[0].get("channel_id") == ch2["Id"] and test_logs[0].get("status") == "sent" and
      test_logs[0].get("http_status") == 204, f"{test_logs}")
r = admin.get("/logs")
check("admin log page shows test entry + account email",
      "channel.test" in r.body and "user1@example.com" in r.body and "U1 TG" not in r.body)
check("secrets never appear in logs table",
      "supersecret123" not in json.dumps(db.tables["LOG"]) and
      "9876543210" not in json.dumps(db.tables["LOG"]))
# extra log rows for filter checks
db.tables["LOG"].append({
    "Id": 95002, "owner_id": row2["Id"], "event_type": "listing.new",
    "listing_url": "https://www.carousell.com.my/p/777/",
    "listing_title": "FAILED-MARKER", "watch_id": w2["Id"],
    "channel_id": 0, "channel_type": "webhook", "channel_label": "webhook:https://bad.example",
    "status": "failed", "http_status": 500, "error_detail": "HTTP 500",
    "sent_at": "2026-12-16 02:00:00"})
db.tables["LOG"].append({
    "Id": 95001, "owner_id": row2["Id"], "event_type": "listing.new",
    "listing_url": "https://www.carousell.com.my/p/778/",
    "listing_title": "SKIPPED-MARKER", "watch_id": w2["Id"],
    "channel_id": 0, "channel_type": "", "channel_label": "ignored_seller",
    "status": "skipped", "http_status": 0, "error_detail": "",
    "sent_at": "2026-12-16 02:01:00"})
r = admin.get("/logs?status=skipped")
check("log filter status=skipped", "SKIPPED-MARKER" in r.body and
      "FAILED-MARKER" not in r.body and "channel.test" not in r.body)
r = admin.get("/logs?channel_type=webhook")
check("log filter channel_type=webhook", "FAILED-MARKER" in r.body and
      "SKIPPED-MARKER" not in r.body)
r = admin.get("/logs?owner=" + str(row2["Id"]))
check("log filter owner", "FAILED-MARKER" in r.body and "SKIPPED-MARKER" in r.body and
      f'<option value="{row2["Id"]}" selected>' in r.body and "user2@example.com" in r.body)
r = admin.get("/logs?q=skipped-marker")
check("log filter q case-insensitive", "SKIPPED-MARKER" in r.body and
      "FAILED-MARKER" not in r.body)
r = admin.get("/logs?q=no-such-thing")
check("log filter empty state", "暂无通知日志" in r.body)
r = admin.get("/admin/logs")
check("alias /admin/logs works for admin", r.status == 200 and "通知日志" in r.body)
# [6b] pagination: 50 rows/page, filters kept across pages
for i in range(52):
    db.tables["LOG"].append({
        "Id": 96000 + i, "owner_id": row2["Id"], "event_type": "listing.new",
        "listing_url": f"https://www.carousell.com.my/p/{9000 + i}/",
        "listing_title": f"PAGE-MARKER-{i:02d}", "watch_id": w2["Id"],
        "channel_id": 0, "channel_type": "webhook", "channel_label": "webhook:pager",
        "status": "failed", "http_status": 500, "error_detail": "pager",
        "sent_at": "2026-12-16 03:00:00"})
r = admin.get("/logs?status=failed")
check("logs page 1 shows newest 50, hides oldest",
      "PAGE-MARKER-51" in r.body and "PAGE-MARKER-00" not in r.body and
      "page=2" in r.body and "status=failed" in r.body, f"len={len(r.body)}")
r = admin.get("/logs?status=failed&page=2")
check("logs page 2 shows oldest and keeps filter",
      "PAGE-MARKER-00" in r.body and "PAGE-MARKER-51" not in r.body and
      "status=failed" in r.body and "第 2 页" in r.body, f"len={len(r.body)}")
r = admin.get("/logs?page=notanint")
check("bad page param falls back to page 1", r.status == 200 and "PAGE-MARKER-51" in r.body)

print("\n[7] admin view-as: read-only other account, exit, non-admin denied")
r = admin.post("/admin/view-as", {"csrf": csrf_admin, "account": str(row1["Id"])})
check("admin view-as lands on target dashboard read-only",
      r.status == 200 and "管理员只读查看" in r.body and "user1@example.com" in r.body and
      "U1 Watch" in r.body, f"status={r.status}")
r = admin.get("/watches")
check("view-as lists target watches only",
      "U1 Watch" in r.body and "Admin Watch" not in r.body)
r = admin.get("/channels")
check("view-as channel list has no add form",
      "添加通知渠道" not in r.body and "U1 Hook Renamed" in r.body)
n_s = len(db.tables["S"])
r = admin.post("/watches", {"csrf": csrf_admin, "title": "Should Fail",
                            "url": "https://www.carousell.com.my/search/z",
                            "interval": "5", "enabled": "1", "notify": "1"})
check("view-as POST mutation -> 403", r.status == 403 and len(db.tables["S"]) == n_s,
      f"{r.status}")
r = admin.post(f"/channels/{ch2['Id']}/test", {"csrf": csrf_admin})
check("view-as channel test -> 403", r.status == 403)
r = admin.get("/logs")
check("admin can still read /logs while view-as", r.status == 200 and "通知日志" in r.body)
r = admin.post("/admin/view-as/exit", {"csrf": csrf_admin})
check("exit view-as returns own dashboard", r.status == 200 and
      "管理员只读查看" not in r.body and "Admin Watch" in r.body)
r = u1.post("/admin/view-as", {"csrf": csrf1, "account": str(row2["Id"])})
check("non-admin cannot view-as (403)", r.status == 403)
# admin edit/delete own watch
r = admin.get(f"/watches/{admin_w['Id']}")
check("admin can open own watch edit", r.status == 200 and "编辑监控链接" in r.body)
r = admin.post(f"/watches/{admin_w['Id']}/delete", {"csrf": csrf_admin})
check("admin deletes own watch", "Admin Watch" not in r.body and
      not any(x["Id"] == admin_w["Id"] for x in db.tables["S"]))
# u1 deletes own keyword + watch cascades keyword
r = u1.post(f"/filters/keywords/{k1['Id']}/delete", {"csrf": csrf1})
check("user1 deletes own keyword", not any(x["Id"] == k1["Id"] for x in db.tables["IK"]))
u1.post("/filters/keywords", {"csrf": csrf1, "watch_id": str(w1b["Id"]),
                               "keyword": "cascade-me"})
k2 = [x for x in db.tables["IK"] if x.get("keyword") == "cascade-me"][0]
r = u1.post(f"/watches/{w1b['Id']}/delete", {"csrf": csrf1})
check("delete watch cascades its keywords",
      not any(x["Id"] == k2["Id"] for x in db.tables["IK"]))

print("\n[8] logout")
r = u1.post("/auth/logout", {"csrf": csrf1})
check("logout lands on login page", r.status == 200 and "使用 OIDC 登录" in r.body)
r = u1.get("/watches")
check("after logout /watches requires login", "使用 OIDC 登录" in r.body and
      "U1 Watch" not in r.body)

print("\n[9] disabled account rejected at OIDC callback")
row2["active"] = False
u2b = Client(base)
r = login(u2b, "user2@example.com")
check("inactive account -> 403 停用", r.status == 403 and "已被停用" in r.body,
      f"{r.status}")
row2["active"] = True

print("\n[10] ID/owner tampering via direct IDs")
for path in ("/filters/sellers/" + str(s1["Id"]) + "/delete",
             "/watches/" + str(w1["Id"]) + "/delete"):
    pass
u2 = Client(base)
r = login(u2, "user2@example.com")
csrf2b = csrf_of(u2.get("/filters").body)
r = u2.post(f"/filters/sellers/{s1['Id']}/delete", {"csrf": csrf2b})
check("user2 still cannot delete user1 seller", r.status == 404 and
      any(x["Id"] == s1["Id"] for x in db.tables["IS"]))
r = u2.get(f"/watches/{w1['Id']}")
check("user2 still cannot GET user1 watch", r.status == 404)
r = u2.get(f"/channels/{ch1['Id']}/edit")
check("unknown route 404", r.status == 404)

print("\n" + "=" * 62)
if FAILURES:
    print(f"FAILED ({len(FAILURES)}): " + "; ".join(FAILURES))
    sys.exit(1)
print("ALL TESTS PASSED")
