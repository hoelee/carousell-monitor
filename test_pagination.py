"""Regression tests for carousell-monitor (NocoDB paging, notifications, tick).

Run: python test_pagination.py   (exit 0 = pass)
"""
import importlib.util
import json as _json
import os
import subprocess
import sys
import tempfile
import time as _t
import urllib.request as _urllib_request

HERE = os.path.dirname(os.path.abspath(__file__))
FAILURES = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


def load_monitor(env=None):
    """Import monitor.py fresh with a stubbed environment."""
    saved = dict(os.environ)
    td = tempfile.mkdtemp(prefix="cm_test_")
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
        "HEALTH_PATH": os.path.join(td, "health.json"),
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


class FakeNC:
    """Fixed row list, honours limit/offset/fields; records calls."""

    def __init__(self, rows, fail_at_offset=None, page_cap=1000):
        self.rows = rows
        self.calls = []
        self.fail_at_offset = fail_at_offset
        self.page_cap = page_cap

    def parse(self, path):
        qs = path.split("?", 1)[1] if "?" in path else ""
        out = {}
        for part in qs.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k] = v
        return out

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        if method != "GET":
            return 200, {"ok": True}
        q = self.parse(path)
        limit = min(int(q.get("limit", 1000)), self.page_cap)
        offset = int(q.get("offset", 0))
        if self.fail_at_offset is not None and offset >= self.fail_at_offset:
            return 500, {"msg": "boom"}
        page = self.rows[offset:offset + limit]
        if q.get("fields"):
            keep = q["fields"].split(",")
            page = [{k: v for k, v in r.items() if k in keep} for r in page]
        return 200, {"list": page, "pageInfo": {"totalRows": len(self.rows)}}


class FakeDB:
    """Stateful NocoDB fake supporting GET/POST/PATCH/DELETE per table."""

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
            return 200, {"list": []}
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
                rid = item.get("Id")
                for r in rows:
                    if r.get("Id") == rid:
                        r.update({k: v for k, v in item.items() if k != "Id"})
            return 200, {"ok": True}
        if method == "DELETE":
            items = body if isinstance(body, list) else [body]
            ids = set()
            for it in items:
                if isinstance(it, dict):
                    ids.add(it.get("Id"))
                else:
                    ids.add(it)
            if path.rstrip("/").split("/")[-1] != "records":
                ids.add(int(path.rstrip("/").split("/")[-1]))
            self.tables[tid] = [r for r in rows if r.get("Id") not in ids]
            return 200, {"ok": True}
        return 200, {"ok": True}


def mkrows(n, notified=1, start_id=1, owner_id=1, watch_id=5):
    return [{"Id": i, "product_url": f"https://c/p/{i}/",
             "title": f"item {i}", "search_title": "Uniform",
             "search_url": "https://c/u", "notified": notified,
             "skip_notify": 0, "seller_name": f"s{i}", "price": "1.00",
             "owner_id": owner_id, "watch_id": watch_id}
            for i in range(start_id, start_id + n)]


def full_schema(prefix=""):
    def t(name):
        return (prefix + name) if prefix else name
    return {
        "listings": t("L"), "settings": t("S"), "ignored_sellers": t("IS"),
        "ignored_keywords": t("IK"), "kw_fk_col": "nc_x___Settings_id",
        "ignored_listings": t("IL"), "channels": t("C"), "logs": t("LOG"),
        "admin_id": 1,
    }


def base_tables(listing_rows):
    return {
        "L": listing_rows,
        "S": [{"Id": 5, "title": "Uniform", "url": "https://c/u",
               "enabled": 1, "notify": 1, "check_interval_minutes": 4,
               "last_checked_at": "2026-09-21 19:00:00", "owner_id": 1}],
        "IS": [{"Id": 1, "seller_name": "badguy", "owner_id": 1}],
        "IK": [{"Id": 1, "keyword": "dakimakura", "watch_id": 5}],
        "IL": [],
        "C": [{"Id": 10, "owner_id": 1, "channel_type": "telegram",
               "name": "TG", "enabled": 1, "chat_id": "123",
               "webhook_url": "", "webhook_secret": ""}],
        "LOG": [],
    }


def json_dumps_ok(t):
    return _json.dumps({"text": t})


# --------------------------------------------------------------------------- #
print("\n[1] nc_list_all pages past the 1000-row cap")
mon = load_monitor()
rows = mkrows(1035)
fake = FakeNC(rows)
mon.nc = fake
st, got = mon.nc_list_all("t1")
check("status 200", st == 200)
check("all 1035 rows returned (not 1000)", len(got) == 1035, f"got {len(got)}")
check("requested offset=1000 on page 2",
      any("offset=1000" in p for _, p in fake.calls), f"{len(fake.calls)} calls")
check("last row Id is 1035 (tail reached)", got[-1]["Id"] == 1035)

# --------------------------------------------------------------------------- #
print("\n[2] THE BUG: pending rows on page 2 are now found and sent")
mon = load_monitor()
rows = mkrows(1000, notified=1) + mkrows(35, notified=0, start_id=1001)
db = FakeDB(base_tables(rows))
mon.nc = db
sent = []
mon.dispatch_channel = lambda ch, rec: (sent.append(rec["Id"]), ("sent", 200, ""))[1]
schema = full_schema()
stats = mon.send_pending_notifications(schema)
check("all 35 tail records were sent", len(sent) == 35, f"sent {len(sent)}")
check("sent the tail ids (1001..1035)", sent[:1] == [1001] and sent[-1:] == [1035],
      f"first={sent[:1]} last={sent[-1:]}")
check("all pending rows marked notified", all(r.get("notified") for r in db.tables["L"]))
check("one notification log row per send", len(db.tables["LOG"]) == 35,
      f"logs={len(db.tables['LOG'])}")
check("stats.sent counts channel sends", stats["sent"] == 35, f"{stats}")
# Second call must not resend (rows notified + ledger)
sent2 = []
mon.dispatch_channel = lambda ch, rec: (sent2.append(rec["Id"]), ("sent", 200, ""))[1]
mon.send_pending_notifications(schema)
check("second run sends nothing", sent2 == [], f"{sent2}")

# --------------------------------------------------------------------------- #
print("\n[3] load_seen sees listings past row 1000, per-owner keys")
mon = load_monitor()
fake = FakeNC(mkrows(1035, owner_id=1))
mon.nc = fake
seen = mon.load_seen("L", 1)
check("seen has 1035 keys", len(seen) == 1035, f"got {len(seen)}")
check("includes newest normalized url", (1, "https://c/p/1035") in seen)
mon2 = load_monitor()
mon2.nc = FakeNC(mkrows(1, owner_id=1) + mkrows(1, start_id=2, owner_id=2))
seen2 = mon2.load_seen("L", 1)
check("same url under two owners kept separate", len(seen2) == 2, f"{seen2}")

# --------------------------------------------------------------------------- #
print("\n[4] a mid-paging failure is reported, not silently truncated")
mon = load_monitor()
mon.nc = FakeNC(mkrows(1035), fail_at_offset=1000)
st, got = mon.nc_list_all("t1")
check("non-200 status surfaced", st == 500, f"st={st}")
check("rows discarded on failure (no partial data)", got is None)

# --------------------------------------------------------------------------- #
print("\n[5] empty and sub-limit tables still work (no infinite loop)")
mon = load_monitor()
mon.nc = FakeNC([])
st, got = mon.nc_list_all("t1")
check("empty table -> 200 + []", st == 200 and got == [])
mon = load_monitor()
mon.nc = FakeNC(mkrows(7))
st, got = mon.nc_list_all("t1")
check("7-row table -> 7 rows", len(got) == 7)

# --------------------------------------------------------------------------- #
print("\n[6] exact multiple of the page size terminates")
mon = load_monitor()
fake = FakeNC(mkrows(2000))
mon.nc = fake
st, got = mon.nc_list_all("t1")
check("2000 rows -> 2000, loop terminated", len(got) == 2000, f"{len(fake.calls)} calls")

# --------------------------------------------------------------------------- #
print("\n[7] alert_on_health: debounce, single fire, recovery edge")


def fresh_monitor_with_state(tmpdir):
    m = load_monitor({"DATA_DIR": tmpdir, "ERROR_ALERT_AFTER": "3"})
    m.DATA_DIR = tmpdir
    m.ALERT_STATE_PATH = os.path.join(tmpdir, "alert_state.json")
    return m


def run_alerts(seq):
    sent = []
    with tempfile.TemporaryDirectory() as td:
        m = fresh_monitor_with_state(td)
        m.tg = lambda method, payload: (sent.append(payload.get("text", "")),
                                        200, {"ok": True})[1:]
        for ok, err in seq:
            m.alert_on_health(ok, err)
    return sent


s = run_alerts([(False, "HTTP 403")])
check("1 failure -> no alert (debounce)", len(s) == 0, f"sent {len(s)}")
s = run_alerts([(False, "HTTP 403")] * 3)
check("3 consecutive failures -> exactly 1 alert", len(s) == 1, f"sent {len(s)}")
check("alert names the error", "HTTP 403" in s[0] if s else False)
check("alert mentions unhealthy", "unhealthy" in s[0] if s else False)
s = run_alerts([(False, "HTTP 403")] * 10)
check("10 failures -> still only 1 alert", len(s) == 1, f"sent {len(s)}")
s = run_alerts([(False, "boom")] * 3 + [(True, "")])
check("failure then recovery -> 2 msgs (alert + recovery)", len(s) == 2, f"sent {len(s)}")
check("recovery message present", any("已恢复" in x for x in s))
s = run_alerts([(False, "x"), (True, "")])
check("sub-threshold blip then ok -> no messages", len(s) == 0, f"sent {len(s)}")
s = run_alerts([(False, "a")] * 3 + [(True, "")] + [(False, "b")] * 3)
check("two separate incidents -> 2 alerts + 1 recovery", len(s) == 3, f"sent {len(s)}")

# --------------------------------------------------------------------------- #
print("\n[8] healthcheck.py marks unhealthy when ok=false; healthy when ok=true+fresh")
with tempfile.TemporaryDirectory() as td:
    hp = os.path.join(td, "health.json")

    def run_hc(payload):
        with open(hp, "w") as f:
            _json.dump(payload, f)
        r = subprocess.run([sys.executable, os.path.join(HERE, "healthcheck.py")],
                           env={**os.environ, "DATA_DIR": td,
                                "HEALTH_STALE_SECONDS": "600"},
                           capture_output=True)
        return r.returncode

    now = int(_t.time())
    check("ok=true + fresh -> healthy (exit 0)",
          run_hc({"last_run_epoch": now, "ok": True, "error": ""}) == 0)
    check("ok=false -> unhealthy (exit 1)",
          run_hc({"last_run_epoch": now, "ok": False, "error": "tick error: x"}) == 1)
    check("ok=true but stale -> unhealthy (exit 1)",
          run_hc({"last_run_epoch": now - 9999, "ok": True, "error": ""}) == 1)

# --------------------------------------------------------------------------- #
print("\n[9] alert message text is Telegram-safe (no literal backslash escapes)")
with tempfile.TemporaryDirectory() as td:
    m = fresh_monitor_with_state(td)
    captured = []
    m.tg = lambda method, payload: (captured.append(payload.get("text", "")),
                                    200, {"ok": True})[1:]
    for _ in range(3):
        m.alert_on_health(False, "tick error: boom")
    txt = captured[0]
    check("no literal backslash-U escape in text", "\\U0001F6A8" not in txt,
          repr(txt[:40]))
    check("no literal backslash-u escape in text", "\\u2705" not in txt)
    check("contains a real emoji codepoint", any(ord(ch) > 0x2000 for ch in txt))
    check("text is valid JSON-encodable", isinstance(json_dumps_ok(txt), str))
    check("no stray control chars", all(ord(ch) >= 32 or ch == "\n" for ch in txt))

with tempfile.TemporaryDirectory() as td:
    m = fresh_monitor_with_state(td)
    payloads = []
    m.tg = lambda method, payload: (payloads.append(payload), 200, {"ok": True})[1:]
    for _ in range(3):
        m.alert_on_health(False, "boom")
    m.alert_on_health(True, "")
    check("rebuilds JSON cleanly for every alert payload",
          all(isinstance(_json.dumps(p), str) for p in payloads),
          f"{len(payloads)} payloads")
    check("chat_id kept as string", all(p["chat_id"] == "123" for p in payloads))

# --------------------------------------------------------------------------- #
print("\n[10] REAL functions run end-to-end against a fake NocoDB (catches typos)")
TIDS = {"L": "t_listings", "S": "t_settings", "IS": "t_sellers",
        "IK": "t_kw", "IL": "t_il", "C": "t_ch", "LOG": "t_log"}


def build_fake():
    tables = {
        TIDS["L"]: mkrows(1035),
        TIDS["S"]: base_tables([])["S"],
        TIDS["IS"]: base_tables([])["IS"],
        TIDS["IK"]: base_tables([])["IK"],
        TIDS["IL"]: [],
        TIDS["C"]: base_tables([])["C"],
        TIDS["LOG"]: [],
    }
    return FakeDB(tables)


mon = load_monitor()
db = build_fake()
mon.nc = db
schema = {"listings": TIDS["L"], "settings": TIDS["S"],
          "ignored_sellers": TIDS["IS"], "ignored_keywords": TIDS["IK"],
          "kw_fk_col": "nc_x___Settings_id", "ignored_listings": TIDS["IL"],
          "channels": TIDS["C"], "logs": TIDS["LOG"], "admin_id": 1}
try:
    loaded_seen = mon.load_seen(TIDS["L"], 1)
    check("load_seen executes", isinstance(loaded_seen, set) and
          (1, "https://c/p/1") in loaded_seen)
except Exception as e:
    check("load_seen executes", False, f"{type(e).__name__}: {e}")
try:
    w = mon.load_watches(TIDS["S"])
    check("load_watches executes + returns enabled", len(w) == 1 and w[0]["enabled"] == 1)
except Exception as e:
    check("load_watches executes", False, f"{type(e).__name__}: {e}")
try:
    s = mon.load_ignored_sellers(TIDS["IS"], 1)
    check("load_ignored_sellers executes", s == {1: {"badguy"}}, f"{s}")
except Exception as e:
    check("load_ignored_sellers executes", False, f"{type(e).__name__}: {e}")
try:
    k = mon.load_ignored_keywords(TIDS["IK"], TIDS["S"], "nc_x___Settings_id")
    check("load_ignored_keywords maps watch_id", k == {"5": {"dakimakura"}}, f"{k}")
except Exception as e:
    check("load_ignored_keywords executes", False, f"{type(e).__name__}: {e}")
try:
    ch = mon.load_channels(TIDS["C"], 1)
    check("load_channels executes", len(ch.get(1, [])) == 1, f"{ch}")
except Exception as e:
    check("load_channels executes", False, f"{type(e).__name__}: {e}")

mon2 = load_monitor()
db2 = build_fake()
mon2.nc = db2
try:
    mon2.send_pending_notifications(schema)
    check("send_pending_notifications executes cleanly", True)
except Exception as e:
    check("send_pending_notifications executes cleanly", False,
          f"{type(e).__name__}: {e}")

# backlog on page 2, end-to-end
mon3 = load_monitor()
tables3 = base_tables(mkrows(1000, notified=1) + mkrows(3, notified=0, start_id=1001))
db3 = FakeDB(tables3)
sent3 = []
mon3.nc = db3
mon3.dispatch_channel = lambda ch, rec: (sent3.append(rec["Id"]), ("sent", 200, ""))[1]
try:
    mon3.send_pending_notifications(full_schema())
    check("backlog on page 2 detected end-to-end", sent3 == [1001, 1002, 1003],
          f"sent={sent3}")
except Exception as e:
    check("backlog on page 2 detected end-to-end", False, f"{type(e).__name__}: {e}")

# --------------------------------------------------------------------------- #
print("\n[11] fetch_listings tolerates null listingCards (soft-block, HTTP 200)")
mon = load_monitor()


def html_with(cards_literal, error="null"):
    state = ('{"SearchListing":{"listingCards":%s,"error":%s},'
             '"RateLimit":{"timestamps":{}}}' % (cards_literal, error))
    return 200, '<html><script type="application/json">' + state + '</script></html>'


mon._http = lambda method, url, **kw: html_with("null")
try:
    mon.fetch_listings("https://x/search")
    check("null listingCards raises a clear error", False, "no exception")
except RuntimeError as e:
    check("null listingCards raises RuntimeError (not TypeError)", True, str(e)[:60])
except TypeError as e:
    check("null listingCards raises RuntimeError (not TypeError)", False,
          f"got TypeError: {e}")
except Exception as e:
    check("null listingCards raises a clear error", False, f"{type(e).__name__}: {e}")

mon2 = load_monitor()
mon2._http = lambda method, url, **kw: html_with("[]")
try:
    got = mon2.fetch_listings("https://x/search")
    check("empty listingCards -> [] (not an error)", got == [])
except Exception as e:
    check("empty listingCards -> [] (not an error)", False, f"{type(e).__name__}: {e}")

mon3 = load_monitor()
card = ('[{"listingID":123,"aboveFold":[],"belowFold":'
        '[{"component":"header_1","stringContent":"Widget"},'
        '{"component":"header_2","stringContent":"RM 10"}],'
        '"seller":{"username":"someone"},"thumbnailURL":"http://i/x.jpg"}]')
mon3._http = lambda method, url, **kw: html_with(card)
try:
    got = mon3.fetch_listings("https://x/search")
    check("a real card still parses", len(got) == 1 and got[0]["listing_id"] == 123,
          f"{got}")
except Exception as e:
    check("a real card still parses", False, f"{type(e).__name__}: {e}")

# --------------------------------------------------------------------------- #
print("\n[12] FAILURE_RATIO_THRESHOLD: one flaky watch must not fail the tick")


def tick_with(fail_count, total, threshold):
    m = load_monitor({"FAILURE_RATIO_THRESHOLD": str(threshold)})
    watches = [{"Id": i, "title": f"w{i}", "url": f"https://x/{i}",
                "enabled": 1, "notify": 1, "check_interval_minutes": 1,
                "owner_id": 1} for i in range(total)]
    m.load_watches = lambda tid: watches
    m.update_checked = lambda *a, **k: None

    def fake_fetch(url):
        idx = int(url.rsplit("/", 1)[1])
        if idx < fail_count:
            raise RuntimeError("soft-block")
        return []

    m.fetch_listings = fake_fetch
    m.send_pending_notifications = lambda *a, **k: {}
    schema = {"listings": "L", "settings": "S", "ignored_sellers": "IS",
              "ignored_keywords": "IK", "ignored_listings": "IL",
              "channels": "C", "logs": "LOG", "kw_fk_col": None, "admin_id": 1}
    return m.run_tick(schema, set(), {})


ok, err, extra = tick_with(fail_count=1, total=7, threshold=1.0)
check("1 of 7 failing -> ok=True (partial, threshold 1.0)", ok is True, f"err={err[:40]!r}")
check("partial error is still reported in message", err.startswith("[partial 1/7]"), err[:30])
ok, err, extra = tick_with(fail_count=7, total=7, threshold=1.0)
check("7 of 7 failing -> ok=False", ok is False)
check("failed_watches surfaced in health extra", extra.get("failed_watches") == 7, f"{extra}")
ok, err, extra = tick_with(fail_count=3, total=7, threshold=0.5)
check("3 of 7 failing w/ threshold 0.5 -> ok=True", ok is True)
ok, err, extra = tick_with(fail_count=4, total=7, threshold=0.5)
check("4 of 7 failing w/ threshold 0.5 -> ok=False", ok is False)
ok, err, extra = tick_with(fail_count=0, total=7, threshold=1.0)
check("0 failing -> ok=True, no error", ok is True and err == "")
ok, err, extra = tick_with(fail_count=2, total=7, threshold=0.0)
check("threshold 0 disables the check -> ok=True", ok is True)

# --------------------------------------------------------------------------- #
_orig_urlopen_global = _urllib_request.urlopen
print("\n[13] _http retries the flaky 400 from Telegram's edge")
import urllib.error as _urlerr


class SeqOpener:
    def __init__(self, fails, code=400):
        self.fails = fails
        self.code = code
        self.n = 0

    def __call__(self, req, timeout=None):
        self.n += 1
        if self.n <= self.fails:
            raise _urlerr.HTTPError(req.full_url, self.code, "Bad Request", {}, None)

        class R:
            status = 200

            def read(self):
                return b'{"ok":true}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R()


mon = load_monitor()
orig_urlopen = mon.urllib.request.urlopen
mon.urllib.request.urlopen = SeqOpener(fails=1)
mon.time.sleep = lambda s: None
try:
    st, raw = mon._http("POST", "https://api.telegram.org/x", body={"a": 1})
    check("1 transient 400 -> retried to 200", st == 200)
except Exception as e:
    check("1 transient 400 -> retried to 200", False, f"{type(e).__name__}: {e}")

op = SeqOpener(fails=2)
mon.urllib.request.urlopen = op
try:
    st, raw = mon._http("POST", "https://api.telegram.org/x", body={"a": 1})
    check("2 transient 400s -> retried to 200", st == 200, f"attempts={op.n}")
except Exception as e:
    check("2 transient 400s -> retried to 200", False, f"{type(e).__name__}: {e}")

op = SeqOpener(fails=99)
mon.urllib.request.urlopen = op
try:
    mon._http("POST", "https://api.telegram.org/x", body={"a": 1})
    check("persistent 400 -> raises after bounded retries", False, "no exception")
except _urlerr.HTTPError:
    check("persistent 400 -> raises after bounded retries", True, f"attempts={op.n}")

op = SeqOpener(fails=99, code=404)
mon.urllib.request.urlopen = op
try:
    mon._http("GET", "https://api.telegram.org/x")
    check("404 is not retried", False, "no exception")
except _urlerr.HTTPError:
    check("404 is not retried (fails fast)", op.n == 1, f"attempts={op.n}")
mon.urllib.request.urlopen = orig_urlopen
_urllib_request.urlopen = orig_urlopen

# --------------------------------------------------------------------------- #
print("\n[14] tg() must use HTTP POST, not the Telegram method name as the verb")
mon = load_monitor()
sent = []


class FakeResp:
    def __init__(self, status, raw):
        self.status = status
        self._raw = raw

    def read(self):
        return self._raw


class FakeConn:
    def __init__(self, host, timeout=None):
        self.host = host
        self.sock = self

    def settimeout(self, t):
        pass

    def connect(self):
        pass

    def request(self, method, path, body=None, headers=None):
        sent.append((method, path, body, headers))

    def getresponse(self):
        return FakeResp(200, b'{"ok":true,"result":{"message_id":1}}')

    def close(self):
        pass


orig_conn = mon.http.client.HTTPSConnection
mon.http.client.HTTPSConnection = FakeConn
mon.time.sleep = lambda s: None
try:
    r = mon.tg("sendMessage", {"chat_id": "1", "text": "hi"})
    check("tg returns 200 for SENT", r[0] == 200, f"{r}")
    check("exactly one request made", len(sent) == 1, f"{len(sent)}")
    if sent:
        verb, path, body, headers = sent[0]
        check("HTTP verb is POST (not 'sendMessage')", verb == "POST", f"verb={verb}")
        check("URL path targets the telegram method", path.endswith("/sendMessage"), path[-24:])
        check("body was attached", isinstance(body, bytes) and b"hi" in body)
        check("Content-Length matches body bytes",
              headers.get("Content-Length") == str(len(body)), f"{headers}")
    bad = mon.http.client.HTTPSConnection
    check("FakeConn assertion sanity", bad is FakeConn)
finally:
    mon.http.client.HTTPSConnection = orig_conn
    _urllib_request.urlopen = _orig_urlopen_global

print("\n-- insert_listings / parse_price: one dirty row must not poison the feed --")
mon4 = load_monitor()
_calls4 = []


def _nc_dirty(method, path, body=None, **kw):
    _calls4.append((method, path, body))
    if isinstance(body, list) and len(body) > 1:
        return 400, {"error": "ERR_DATABASE_OP_FAILED",
                     "message": "Number is out of range for column 'price'."}
    if isinstance(body, list) and body and (body[0].get("price") or 0) > 10_000_000:
        return 400, {"error": "ERR_DATABASE_OP_FAILED",
                     "message": "Number is out of range for column 'price'."}
    return 200, {"list": body}


mon4.nc = _nc_dirty
_ins, _skip = mon4.insert_listings("tbl", [
    {"product_url": "u1", "price": 1.0},
    {"product_url": "u2", "price": 123456789.0},
    {"product_url": "u3", "price": 2.0},
])
check("batch 400 falls back to per-row writes", len(_calls4) == 4, f"calls={len(_calls4)}")
check("good rows still inserted", _ins == 2, f"inserted={_ins}")
check("dirty row skipped instead of raising", _skip == 1, f"skipped={_skip}")


def _nc_401(method, path, body=None, **kw):
    return 401, {"error": "ERR_AUTHENTICATION_REQUIRED"}


mon4.nc = _nc_401
_raised = False
try:
    mon4.insert_listings("tbl", [{"product_url": "u1"}, {"product_url": "u2"}])
except RuntimeError:
    _raised = True
check("non-400 systemic error still raises", _raised)
check("parse_price drops junk RM123,456,789", mon4.parse_price("RM123,456,789") is None)
check("parse_price keeps RM18", mon4.parse_price("RM18") == 18.0)
check("parse_price keeps RM1,250.50", mon4.parse_price("RM1,250.50") == 1250.5)

print("\n" + "=" * 62)
if FAILURES:
    print(f"FAILED ({len(FAILURES)}): " + "; ".join(FAILURES))
    sys.exit(1)
print("ALL TESTS PASSED")
