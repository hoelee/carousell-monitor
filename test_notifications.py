"""Tests for multi-account channels, webhook delivery, notification logs."""
import importlib.util
import json
import os
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
FAILURES = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


def load_monitor(env=None):
    saved = dict(os.environ)
    td = tempfile.mkdtemp(prefix="cm_notif_")
    os.environ.update({
        "NOCODB_URL": "http://nocodb.test:10380",
        "NOCODB_TOKEN": "nc_pat_test",
        "NOCODB_BASE_ID": "basetest",
        "TELEGRAM_BOT_TOKEN": "1:test",
        "TELEGRAM_CHAT_ID": "123",
        "ADMIN_EMAIL": "admin@example.com",
        "DATA_DIR": td,
        "SEND_INTERVAL_SECONDS": "0",
        "FETCH_GAP_SECONDS": "0",
        "MAX_SEND_PER_TICK": "100",
        "WEBHOOK_TIMEOUT_SECONDS": "2",
        "WEBHOOK_MAX_RETRIES": "1",
        "WEBHOOK_ALLOW_PRIVATE_IP": "true",
    })
    if env:
        os.environ.update(env)
    sys.modules.pop("monitor", None)
    spec = importlib.util.spec_from_file_location(
        "monitor", os.path.join(HERE, "monitor.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.environ.clear()
    os.environ.update(saved)
    return mod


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
            limit = int(q.get("limit", 1000))
            offset = int(q.get("offset", 0))
            page = rows[offset:offset + limit]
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
            ids = {it.get("Id") if isinstance(it, dict) else it for it in items}
            self.tables[tid] = [r for r in rows if r.get("Id") not in ids]
            return 200, {"ok": True}
        return 200, {"ok": True}


def listing(rid, owner, watch, title="Good phone", seller="alice", **kw):
    row = {
        "Id": rid, "owner_id": owner, "watch_id": watch,
        "title": title, "seller_name": seller,
        "product_url": f"https://www.carousell.com.my/p/{rid}/",
        "search_title": f"Watch {watch}",
        "search_url": f"https://www.carousell.com.my/search/{watch}",
        "notified": 0, "skip_notify": 0, "price": 10,
        "condition": "Used", "seller_url": "", "image_url": "",
        "listed_at": "", "first_seen_at": "2026-12-16 01:00:00",
    }
    row.update(kw)
    return row


def watch(wid, owner, notify=1):
    return {"Id": wid, "owner_id": owner, "title": f"Watch {wid}",
            "url": f"https://www.carousell.com.my/search/{wid}",
            "notify": notify, "enabled": 1, "check_interval_minutes": 5}


def schema(prefix=""):
    return {
        "listings": prefix + "L", "settings": prefix + "S",
        "ignored_sellers": prefix + "IS", "ignored_keywords": prefix + "IK",
        "ignored_listings": prefix + "IL", "channels": prefix + "C",
        "logs": prefix + "LOG", "kw_fk_col": "nc_x___Settings_id", "admin_id": 1,
    }


# --------------------------------------------------------------------------- #
print("\n[1] URL validation / SSRF guard")
mon = load_monitor()
check("https public accepted (example.com)",
      mon.validate_webhook_url("https://example.com/hook", allow_private=False)[0])
ok, reason = mon.validate_webhook_url("http://example.com/hook", allow_private=False)
check("http rejected by default", not ok and "https" in reason, reason)
ok, reason = mon.validate_webhook_url("https://127.0.0.1/hook", allow_private=False)
check("loopback https rejected by default", not ok, reason)
ok, reason = mon.validate_webhook_url("https://10.0.0.5/hook", allow_private=False)
check("private RFC1918 rejected by default", not ok, reason)
ok, reason = mon.validate_webhook_url("http://127.0.0.1:9/hook", allow_private=True)
check("http loopback allowed only with flag", ok, reason)
ok, reason = mon.validate_webhook_url("ftp://example.com/x")
check("ftp rejected", not ok)
ok, reason = mon.validate_webhook_url("https://user:pass@example.com/x", allow_private=True)
check("credentials in URL rejected", not ok)
ok, reason = mon.validate_webhook_url("", allow_private=True)
check("empty URL rejected", not ok)

# --------------------------------------------------------------------------- #
print("\n[2] webhook signing + real POST (local HTTP server)")
import http.server as hs


class HookHandler(hs.BaseHTTPRequestHandler):
    requests = []
    response_code = 200

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        HookHandler.requests.append({
            "path": self.path, "headers": dict(self.headers), "body": body})
        self.send_response(HookHandler.response_code)
        self.send_header("Content-Length", "0")
        self.end_headers()


mon = load_monitor()
mon.WEBHOOK_ALLOW_PRIVATE_IP = True
mon.WEBHOOK_MAX_RETRIES = 1
mon.WEBHOOK_TIMEOUT_SECONDS = 2
hook_srv = hs.ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
hook_port = hook_srv.server_address[1]
threading.Thread(target=hook_srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{hook_port}/hook"
body = json.dumps({"event": "channel.test", "delivery_id": "d-1"}).encode()
HookHandler.requests = []
st, code, detail = mon.send_webhook(url, "s3cret", "channel.test", body, "d-1")
check("2xx -> sent", st == "sent" and code == 200, f"{st}/{code}/{detail}")
req = HookHandler.requests[0]
check("POST method + path", req["path"] == "/hook")
check("event header", req["headers"].get("X-Carousell-Event") == "channel.test")
check("delivery header", req["headers"].get("X-Carousell-Delivery") == "d-1")
ts = req["headers"].get("X-Carousell-Timestamp")
sig = req["headers"].get("X-Carousell-Signature")
check("timestamp header present", bool(ts and ts.isdigit()))
check("signature correct HMAC", sig == mon.webhook_signature("s3cret", ts, body),
      f"sig={sig}")
check("signature changes with secret",
      mon.webhook_signature("other", ts, body) != sig)
check("body intact", req["body"] == body)

HookHandler.response_code = 500
HookHandler.requests = []
st, code, detail = mon.send_webhook(url, "", "listing.new", body, "d-2")
check("5xx retried then failed", st == "failed" and code == 500, f"{st}/{code}/{detail}")
check("retries happened (2 attempts)", len(HookHandler.requests) == 2,
      f"{len(HookHandler.requests)}")
check("no signature header without secret",
      "X-Carousell-Signature" not in HookHandler.requests[0]["headers"])

HookHandler.response_code = 400
HookHandler.requests = []
st, code, detail = mon.send_webhook(url, "", "listing.new", body, "d-3")
check("400 -> failed_permanent (no retry)", st == "failed_permanent" and code == 400,
      f"{st}/{code}")
check("only 1 attempt on 400", len(HookHandler.requests) == 1,
      f"{len(HookHandler.requests)}")

hook_srv.shutdown()
hook_srv.server_close()
st, code, detail = mon.send_webhook(url, "", "listing.new", body, "d-4")
check("connection refused -> failed", st == "failed" and code is None, f"{st}/{detail}")

# --------------------------------------------------------------------------- #
print("\n[3] dispatch_channel webhook payload shape")
hook_srv = hs.ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
hook_port = hook_srv.server_address[1]
threading.Thread(target=hook_srv.serve_forever, daemon=True).start()
mon = load_monitor()
mon.WEBHOOK_ALLOW_PRIVATE_IP = True
mon.WEBHOOK_MAX_RETRIES = 0
HookHandler.requests = []
HookHandler.response_code = 200
ch = {"Id": 11, "channel_type": "webhook",
      "webhook_url": f"http://127.0.0.1:{hook_port}/hook",
      "webhook_secret": "abc"}
rec = listing(501, 1, 5, title="Phone", seller="alice")
st, code, detail = mon.dispatch_channel(ch, rec)
check("dispatch sent", st == "sent", f"{st}/{detail}")
payload = json.loads(HookHandler.requests[0]["body"])
check("payload event listing.new", payload.get("event") == "listing.new")
check("payload listing fields",
      payload["listing"]["title"] == "Phone" and
      payload["listing"]["product_url"].endswith("/501/") and
      payload["listing"]["price"] == 10)
check("payload watch fields",
      payload["watch"]["id"] == 5 and payload["watch"]["title"] == "Watch 5")
check("payload has delivery_id", bool(payload.get("delivery_id")))
# channel.test payload
HookHandler.requests = []
st, code, detail = mon.send_channel_test(dict(ch))
check("channel test webhook sent", st == "sent")
p2 = json.loads(HookHandler.requests[0]["body"])
check("channel.test payload", p2.get("event") == "channel.test" and "message" in p2)
hook_srv.shutdown()
hook_srv.server_close()

# --------------------------------------------------------------------------- #
print("\n[4] per-account isolation + fan-out + filters + logs")
mon = load_monitor()
mon.SEND_INTERVAL_SECONDS = 0
tables = {
    "L": [
        listing(100, 1, 5, title="FOO phone", seller="alice"),
        listing(101, 1, 5, title="Bad item", seller="badguy"),
        listing(102, 1, 5, title="Multi channel item", seller="alice"),
        listing(103, 1, 8, title="Notify off item", seller="alice"),
        listing(201, 2, 6, title="FOO silenced by kw", seller="bob"),
        listing(202, 2, 6, title="Good item 2", seller="badguy"),
        listing(203, 2, 6, title="Ignored listing 2", seller="bob"),
        listing(300, 3, 7, title="No channels", seller="carol"),
    ],
    "S": [watch(5, 1), watch(6, 2), watch(7, 3), watch(8, 1, notify=0)],
    "IS": [{"Id": 1, "seller_name": "badguy", "owner_id": 1}],
    "IK": [{"Id": 1, "keyword": "foo", "watch_id": 6}],
    "IL": [{"Id": 1, "product_url": "https://www.carousell.com.my/p/203/",
            "owner_id": 2}],
    "C": [
        {"Id": 10, "owner_id": 1, "channel_type": "telegram", "name": "TG",
         "enabled": 1, "chat_id": "1234567", "webhook_url": "", "webhook_secret": ""},
        {"Id": 11, "owner_id": 1, "channel_type": "webhook", "name": "WH1",
         "enabled": 1, "chat_id": "", "webhook_url": "https://hook1.test/x",
         "webhook_secret": "s1"},
        {"Id": 13, "owner_id": 1, "channel_type": "webhook", "name": "Disabled",
         "enabled": 0, "chat_id": "", "webhook_url": "https://disabled.test/x",
         "webhook_secret": ""},
        {"Id": 12, "owner_id": 2, "channel_type": "webhook", "name": "WH2",
         "enabled": 1, "chat_id": "", "webhook_url": "https://hook2.test/y",
         "webhook_secret": ""},
        {"Id": 14, "owner_id": 3, "channel_type": "telegram", "name": "Off",
         "enabled": 0, "chat_id": "333", "webhook_url": "", "webhook_secret": ""},
    ],
    "LOG": [],
}
db = FakeDB(tables)
mon.nc = db
sent = []


def fake_dispatch(ch, rec):
    sent.append((ch["Id"], rec["Id"]))
    return "sent", 200, ""


mon.dispatch_channel = fake_dispatch
sch = schema()
stats = mon.send_pending_notifications(sch)
pairs = sorted(sent)
check("owner1 listing 100 sent to both channels (10,11)",
      (10, 100) in pairs and (11, 100) in pairs, f"{pairs}")
check("owner1 listing 102 sent to both channels",
      (10, 102) in pairs and (11, 102) in pairs)
check("owner2 listing 202 sent only to channel 12 (isolation)",
      (12, 202) in pairs)
check("owner1 keyword foo does not exist for owner1; owner2 keyword silences 201",
      not any(rid == 201 for _, rid in pairs), f"{pairs}")
check("owner1 ignored seller silences 101", not any(rid == 101 for _, rid in pairs))
check("owner2 ignored listing silences 203", not any(rid == 203 for _, rid in pairs))
check("disabled channel 13 never used", not any(cid == 13 for cid, _ in pairs))
check("owner2 ignored listing does not silence owner1 seller badguy listing 202",
      not any(cid == 14 for cid, _ in pairs))

by_id = {r["Id"]: r for r in db.tables["L"]}
check("all rows settled notified=true",
      all(by_id[i].get("notified") for i in by_id))
check("ignored seller marked skip_notify", by_id[101].get("skip_notify") is True)
check("ignored keyword marked skip_notify", by_id[201].get("skip_notify") is True)
check("ignored listing marked skip_notify", by_id[203].get("skip_notify") is True)
check("notify-off watch not marked skip_notify", not by_id[103].get("skip_notify"))
check("notify-off watch logged watch_notify_off",
      any(l.get("listing_url", "").endswith("/103/") and
          l.get("channel_label") == "watch_notify_off" for l in db.tables["LOG"]))
check("no-channel owner silenced",
      any(l.get("listing_url", "").endswith("/300/") and l.get("status") == "skipped"
          and l.get("channel_label") == "no_enabled_channel"
          for l in db.tables["LOG"]))
logs_for_100 = [l for l in db.tables["LOG"] if l.get("listing_url", "").endswith("/100/")]
check("one log per successful channel", len(logs_for_100) == 2, f"{len(logs_for_100)}")
check("log has owner_id 1", all(l.get("owner_id") == 1 for l in logs_for_100))
check("log has channel_label",
      {l.get("channel_label") for l in logs_for_100} >= {"telegram:***4567",
      "webhook:https://hook1.test"})
check("stats counts", stats["sent"] == 5, f"{stats}")
check("silenced count includes skip/no-channel", stats["silenced"] == 5, f"{stats}")
check("no duplicate dispatch", len(pairs) == 5, f"{pairs}")

# --------------------------------------------------------------------------- #
print("\n[5] partial failure: channel A once, retry only channel B, no duplicate A")
mon = load_monitor()
mon.SEND_INTERVAL_SECONDS = 0
db = FakeDB({
    "L": [listing(110, 1, 5)],
    "S": [watch(5, 1)],
    "IS": [], "IK": [], "IL": [],
    "C": [
        {"Id": 10, "owner_id": 1, "channel_type": "telegram", "name": "TG",
         "enabled": 1, "chat_id": "1234567", "webhook_url": "", "webhook_secret": ""},
        {"Id": 11, "owner_id": 1, "channel_type": "webhook", "name": "WH",
         "enabled": 1, "chat_id": "", "webhook_url": "https://hook.test/x",
         "webhook_secret": ""},
    ],
    "LOG": [],
})
mon.nc = db
calls = []
mode = {"11": "failed"}


def dispatch_partial(ch, rec):
    calls.append((ch["Id"], rec["Id"]))
    if ch["Id"] == 11 and mode["11"] == "failed":
        return "failed", 500, "HTTP 500"
    return "sent", 200, ""


mon.dispatch_channel = dispatch_partial
sch = schema()
st1 = mon.send_pending_notifications(sch)
check("first run tries both channels", calls == [(10, 110), (11, 110)], f"{calls}")
check("first run: sent=1 failed=1", st1["sent"] == 1 and st1["failed"] == 1, f"{st1}")
row = db.tables["L"][0]
check("row stays pending after partial failure", not row.get("notified"))
mon.SEND_RETRY_BACKOFF_SECONDS = 0
mode["11"] = "sent"
calls.clear()
st2 = mon.send_pending_notifications(sch)
check("second run retries only channel 11 (10 skipped by ledger)",
      calls == [(11, 110)], f"{calls}")
check("second run sent=1, row settled",
      st2["sent"] == 1 and db.tables["L"][0].get("notified"))
check("logs: 2 failed/sent from run1 + 1 sent run2",
      len(db.tables["LOG"]) == 3, f"{len(db.tables['LOG'])}")

# --------------------------------------------------------------------------- #
print("\n[6] permanent 4xx failure settles row without retry")
mon = load_monitor()
db = FakeDB({
    "L": [listing(120, 1, 5)],
    "S": [watch(5, 1)], "IS": [], "IK": [], "IL": [],
    "C": [{"Id": 11, "owner_id": 1, "channel_type": "webhook", "name": "WH",
           "enabled": 1, "chat_id": "", "webhook_url": "https://hook.test/x",
           "webhook_secret": ""}],
    "LOG": [],
})
mon.nc = db
calls = []
mon.dispatch_channel = lambda ch, rec: (calls.append(ch["Id"]),
                                        ("failed_permanent", 404, "HTTP 404"))[1]
st = mon.send_pending_notifications(schema())
check("permanent failure counted", st["failed"] == 1, f"{st}")
check("row marked notified (settled)", db.tables["L"][0].get("notified"))
check("one attempt only", calls == [11])
# add another pending row same channel; permanent key is per-record so still attempts
db.tables["L"].append(listing(121, 1, 5))
calls.clear()
mon.send_pending_notifications(schema())
check("new row still attempted despite prior permfail", calls == [11])

# --------------------------------------------------------------------------- #
print("\n[7] MAX_SEND_PER_TICK defers channel sends, then resumes without dupes")
mon = load_monitor()
mon.MAX_SEND_PER_TICK = 2
db = FakeDB({
    "L": [listing(130, 1, 5)],
    "S": [watch(5, 1)], "IS": [], "IK": [], "IL": [],
    "C": [
        {"Id": 10, "owner_id": 1, "channel_type": "telegram", "name": "A",
         "enabled": 1, "chat_id": "1", "webhook_url": "", "webhook_secret": ""},
        {"Id": 11, "owner_id": 1, "channel_type": "webhook", "name": "B",
         "enabled": 1, "chat_id": "", "webhook_url": "https://b.test/x",
         "webhook_secret": ""},
        {"Id": 12, "owner_id": 1, "channel_type": "webhook", "name": "C",
         "enabled": 1, "chat_id": "", "webhook_url": "https://c.test/x",
         "webhook_secret": ""},
    ],
    "LOG": [],
})
mon.nc = db
calls = []
mon.dispatch_channel = lambda ch, rec: (calls.append(ch["Id"]), ("sent", 200, ""))[1]
st = mon.send_pending_notifications(schema())
check("cap 2: only 2 channels attempted", len(calls) == 2, f"{calls}")
check("deferred=1", st["deferred"] == 1, f"{st}")
check("row stays pending", not db.tables["L"][0].get("notified"))
mon.MAX_SEND_PER_TICK = 100
calls.clear()
st2 = mon.send_pending_notifications(schema())
check("resume sends only the third channel", calls == [12], f"{calls}")
check("row settled after resume", db.tables["L"][0].get("notified"))
check("total sends 3 logs", len(db.tables["LOG"]) == 3, f"{len(db.tables['LOG'])}")

# --------------------------------------------------------------------------- #
print("\n[8] log retention cleanup deletes only old rows")
mon = load_monitor()
db = FakeDB({"LOG": [
    {"Id": 1, "sent_at": "2020-01-01 00:00:00"},
    {"Id": 2, "sent_at": "2021-01-01 00:00:00"},
    {"Id": 3, "sent_at": "2099-01-01 00:00:00"},
    {"Id": 4, "sent_at": ""},
]})
mon.nc = db
deleted = mon.cleanup_old_logs("LOG", retention_days=30)
check("deleted 2 old rows", deleted == 2, f"{deleted}")
remaining = sorted(r["Id"] for r in db.tables["LOG"])
check("new and blank rows kept", remaining == [3, 4], f"{remaining}")

# --------------------------------------------------------------------------- #
print("\n[9] run_tick passes owner_id to build_row, uses owner seen keys")


def tick_test():
    m = load_monitor()
    w = {"Id": 5, "owner_id": 2, "title": "W2",
         "url": "https://www.carousell.com.my/search/x",
         "enabled": 1, "notify": 1, "check_interval_minutes": 1,
         "last_checked_at": "2026-12-01 00:00:00"}
    m.load_watches = lambda tid: [w]
    m.update_checked = lambda *a: None
    m.fetch_listings = lambda url: [{
        "listing_id": 555, "title": "Thing", "price": "RM 1", "condition": "",
        "thumbnail": "http://i/t.jpg", "seller": "alice", "ts": None}]
    db = FakeDB({"L": [], "S": [w]})
    m.nc = db
    inserted = []
    m.insert_listings = lambda tid, rows: ((inserted.extend(rows), (len(rows), 0))[1])
    m.send_pending_notifications = lambda schema: {}
    ok, err, extra = m.run_tick(
        {"listings": "L", "settings": "S", "ignored_sellers": "IS",
         "ignored_keywords": "IK", "ignored_listings": "IL",
         "channels": "C", "logs": "LOG", "kw_fk_col": None, "admin_id": 1},
        set(), {})
    return ok, err, inserted, extra


ok, err, inserted, extra = tick_test()
check("tick ok", ok is True, err)
check("inserted row carries owner_id 2", len(inserted) == 1 and inserted[0]["owner_id"] == 2,
      f"{inserted}")
check("watch_id + notified false", inserted[0]["watch_id"] == 5 and
      inserted[0]["notified"] is False)
check("new_this_tick=1", extra.get("new_this_tick") == 1, f"{extra}")

# --------------------------------------------------------------------------- #
print("\n[10] webhook DNS pinning (no second hostname resolution)")
m10 = load_monitor()
m10.WEBHOOK_ALLOW_PRIVATE_IP = True
m10.WEBHOOK_MAX_RETRIES = 0
m10.WEBHOOK_TIMEOUT_SECONDS = 2
hsrv2 = hs.ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
hport2 = hsrv2.server_address[1]
threading.Thread(target=hsrv2.serve_forever, daemon=True).start()

orig_gai = m10.socket.getaddrinfo
gai_hosts = []


def fake_gai(host, port, *a, **kw):
    gai_hosts.append(str(host))
    if str(host) == "hook.test":
        # First lookup = public-looking local test IP; any later lookup of the
        # hostname would rebind to a different address and fail to connect.
        if gai_hosts.count("hook.test") == 1:
            return orig_gai("127.0.0.1", port, *a, **kw)
        return orig_gai("127.0.0.2", port, *a, **kw)
    return orig_gai(host, port, *a, **kw)


m10.socket.getaddrinfo = fake_gai
HookHandler.requests = []
HookHandler.response_code = 200
st, code, detail = m10.send_webhook(
    f"http://hook.test:{hport2}/pinned", "", "channel.test", body, "d-pin")
m10.socket.getaddrinfo = orig_gai
hsrv2.shutdown()
hsrv2.server_close()
check("pinned-IP webhook still delivered", st == "sent" and code == 200,
      f"{st}/{code}/{detail}")
check("hostname resolved exactly once (connection used pinned IP)",
      gai_hosts.count("hook.test") == 1, f"{gai_hosts}")
check("request Host header keeps original hostname",
      bool(HookHandler.requests) and
      HookHandler.requests[0]["headers"].get("Host", "").startswith("hook.test"),
      str(HookHandler.requests[0]["headers"].get("Host") if HookHandler.requests else ""))

# --------------------------------------------------------------------------- #
print("\n[11] migration/seed idempotency (admin claim, owner backfill, marker)")
m11 = load_monitor()
db11 = FakeDB({"U": [], "S": [{"Id": 1, "owner_id": 0}],
               "IS": [{"Id": 2, "owner_id": None}],
               "IL": [{"Id": 3, "owner_id": ""}], "C": [],
               "IK": [{"Id": 4, "watch_id": None, "nc_x___Settings_id": 7}]})
m11.nc = db11
schema11 = {"users": "U", "settings": "S", "ignored_sellers": "IS",
            "ignored_listings": "IL", "channels": "C", "ignored_keywords": "IK",
            "logs": "LOG", "kw_fk_col": "nc_x___Settings_id", "admin_id": 0}
a1 = m11.ensure_admin_user("U")
a2 = m11.ensure_admin_user("U")
check("ensure_admin_user seeds one admin idempotently",
      a1 and a2 and a1["Id"] == a2["Id"] and len(db11.tables["U"]) == 1 and
      a1.get("role") == "admin", f"{db11.tables['U']}")
aid = m11.migrate_legacy_owner(schema11)
schema11["admin_id"] = aid
check("legacy blank owner_id backfilled to admin",
      aid and all(db11.tables[t][0]["owner_id"] == aid for t in ("S", "IS", "IL")),
      f"{aid} / {[db11.tables[t][0] for t in ('S','IS','IL')]}")
m11.migrate_legacy_owner(schema11)
check("second migrate call is idempotent",
      len(db11.tables["U"]) == 1 and db11.tables["S"][0]["owner_id"] == aid)
n1 = m11._backfill_keyword_watch_ids("IK", "nc_x___Settings_id")
n2 = m11._backfill_keyword_watch_ids("IK", "nc_x___Settings_id")
check("keyword watch_id backfill once",
      n1 == 1 and n2 == 0 and db11.tables["IK"][0]["watch_id"] == 7,
      f"{n1}/{n2}/{db11.tables['IK'][0]}")
marker = m11._legacy_tg_marker_path()
check("marker starts absent", not os.path.exists(marker))
m11.seed_legacy_telegram_channel(schema11, True)
check("failed-seed retry path creates legacy telegram channel",
      len(db11.tables["C"]) == 1 and os.path.exists(marker),
      f"{db11.tables['C']} marker={os.path.exists(marker)}")
db11.tables["C"] = []
m11.seed_legacy_telegram_channel(schema11, True)
check("deleted legacy channel is not resurrected after marker",
      len(db11.tables["C"]) == 0 and os.path.exists(marker))

print("\n" + "=" * 62)
if FAILURES:
    print(f"FAILED ({len(FAILURES)}): " + "; ".join(FAILURES))
    sys.exit(1)
print("ALL TESTS PASSED")
