#!/usr/bin/env python3
"""Carousell new-listing monitor -> NocoDB archive + Telegram alerts.

Self-bootstrapping: on startup it ensures the NocoDB schema (Listings + Settings
tables) exists, then loops forever. Each tick it reads the watch list from the
Settings table, polls each enabled watch's Carousell search URL on its own
interval, dedupes by product_url (param-less listing URL), archives every listing
to NocoDB (title, numeric price, condition, image URL + thumbnail attachment,
seller, link, timestamps), and — after the first seed — alerts Telegram with
"<title>: N new listing(s)".

Secrets via env vars; operational knobs (enabled / notify / interval) live in the
NocoDB Settings table so they're adjustable from the UI without a redeploy.

Writes /data/health.json every tick; the Docker HEALTHCHECK flags the container
unhealthy on any failed extract / rate-limit / crash.

Stdlib only.
"""
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# --------------------------------------------------------------------------- #
# Config (env)
# --------------------------------------------------------------------------- #
NOCODB_URL = os.environ.get("NOCODB_URL", "http://nocodb:10380").rstrip("/")
NOCODB_TOKEN = os.environ.get("NOCODB_TOKEN", "")
NOCODB_BASE_ID = os.environ.get("NOCODB_BASE_ID", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
# Bridge between the legacy single-account data and the OIDC admin account:
# pre-existing watches/filters/Listings (blank owner_id) are assigned to this
# admin Users row at bootstrap. Set to the admin's OIDC e-mail (lowercase).
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
DATA_DIR = os.environ.get("DATA_DIR", "/data")
TICK_SECONDS = int(os.environ.get("TICK_SECONDS", "60"))
HEALTH_STALE_SECONDS = int(os.environ.get("HEALTH_STALE_SECONDS", "600"))
# 错误告警去抖：连续失败达到该次数才发 Telegram，恢复时发一条恢复通知。
# 目的：单个 watch 偶发 403/超时不会刷屏，但持续故障一定通知到人。
ERROR_ALERT_AFTER = int(os.environ.get("ERROR_ALERT_AFTER", "3"))
# 单个 watch 偶发失败（Carousell 软限流）不该把整轮判为故障：只有失败占比
# 达到该比例（默认全挂）才 ok=false。设为 1.0 = 全部失败才算故障；0.0 关闭。
FAILURE_RATIO_THRESHOLD = float(os.environ.get("FAILURE_RATIO_THRESHOLD", "1.0"))
DEFAULT_INTERVAL_MIN = int(os.environ.get("DEFAULT_INTERVAL_MIN", "5"))
# 同一 tick 内逐条抓取 watch URL 之间的最小间隔秒数（防瞬时并发打爆 Carousell）。
FETCH_GAP_SECONDS = float(os.environ.get("FETCH_GAP_SECONDS", "1"))

# 通知发送节流 / 超时预算。宿主机磁盘慢时必须显式限定，否则一个 tick 会被拖到
# 十几分钟，health.json 不更新 → HEALTHCHECK 判死并 SIGKILL → 发送中途被杀 → 重发。
MAX_SEND_PER_TICK = int(os.environ.get("MAX_SEND_PER_TICK", "15"))   # TG 单会话约 20 条/分钟
SEND_INTERVAL_SECONDS = float(os.environ.get("SEND_INTERVAL_SECONDS", "1.5"))
TG_CONNECT_TIMEOUT = float(os.environ.get("TG_CONNECT_TIMEOUT", "5"))
TG_READ_TIMEOUT = float(os.environ.get("TG_READ_TIMEOUT", "25"))
TG_UPLOAD_READ_TIMEOUT = float(os.environ.get("TG_UPLOAD_READ_TIMEOUT", "45"))
# NocoDB 写超时不能给 120s：MySQL innodb_lock_wait_timeout 默认 50s，等更久只会
# 拖长 tick。慢写靠账本兜底，下一 tick 自愈，不在原地重试。
NOCODB_WRITE_TIMEOUT = int(os.environ.get("NOCODB_WRITE_TIMEOUT", "60"))
NOCODB_READ_TIMEOUT = int(os.environ.get("NOCODB_READ_TIMEOUT", "20"))
# Webhook notification channels (per-account) and admin notification logs.
WEBHOOK_TIMEOUT_SECONDS = float(os.environ.get("WEBHOOK_TIMEOUT_SECONDS", "10"))
WEBHOOK_MAX_RETRIES = int(os.environ.get("WEBHOOK_MAX_RETRIES", "2"))
WEBHOOK_ALLOW_PRIVATE_IP = os.environ.get(
    "WEBHOOK_ALLOW_PRIVATE_IP", "").strip().lower() in ("1", "true", "yes", "on")
LOG_RETENTION_DAYS = int(os.environ.get("LOG_RETENTION_DAYS", "30"))
# Retryable channel failure backoff so a down webhook doesn't log every tick.
SEND_RETRY_BACKOFF_SECONDS = 300

# 幂等账本：Telegram 已经发过的商品记在这里，作为 notified 列之外的第二道保险。
# 只有「发之前就查账本」才能挡住 PATCH 超时导致的下一 tick 重发。
LEDGER_PATH = os.path.join(DATA_DIR, "sent_ledger.json")
LEDGER_TTL_SECONDS = 7 * 86400
LEDGER_MAX_ENTRIES = 4000

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

CONDITIONS = ["Brand new", "Like new", "Lightly used", "Well used", "Heavily used", "Used"]
# Carousell 不同类目对 condition 的写法不一：New ≈ Brand new；Used 是笼统二手。
CONDITION_MAP = {
    "brand new": "Brand new",
    "new": "Brand new",
    "like new": "Like new",
    "lightly used": "Lightly used",
    "well used": "Well used",
    "heavily used": "Heavily used",
    "used": "Used",
}
PRODUCT_URL_TMPL = "https://www.carousell.com.my/p/{listing_id}/"
SELLER_URL_TMPL = "https://www.carousell.com.my/u/{username}/"


def strip_thumbnail_suffix(url):
    """去掉 Carousell 缩略图后缀 _progressive_thumbnail，得到高清原图 URL。

    两种形态都去掉：
      1) ..._progressive_thumbnail.jpg  →  ...jpg
      2) ..._progressive_thumbnail       →  ...（无扩展名，仍是合法 JPEG）
    """
    if not url:
        return url
    return url.replace("_progressive_thumbnail", "")

# Column definitions: table title -> list of (title, uidt)
LISTINGS_COLS = [
    ("product_url", "URL"),
    ("title", "SingleLineText"),
    ("price", "Decimal"),
    ("condition", "SingleSelect"),   # options set via 2-pass below
    ("image_url", "URL"),
    ("image", "Attachment"),
    ("seller_name", "SingleLineText"),
    ("seller_url", "URL"),
    ("search_title", "SingleLineText"),
    ("search_url", "URL"),
    ("listed_at", "DateTime"),
    ("first_seen_at", "DateTime"),
    ("notified", "Checkbox"),
    ("skip_notify", "Checkbox"),
    ("owner_id", "Number"),
    ("watch_id", "Number"),
]
IGNORED_SELLERS_COLS = [
    ("seller_name", "SingleLineText"),
    ("owner_id", "Number"),
]
# 忽略关键词（per-watch）：keyword 单行一条；watch=Link 指向 Settings 记录；
# search_url=Lookup 自动带出被链接 watch 的 Settings.url。
# 大小写不敏感，命中该 watch 的「标题」即跳过通知（仍归档）。
IGNORED_KEYWORDS_COLS = [
    ("keyword", "SingleLineText"),
    ("watch_id", "Number"),
]
SETTINGS_COLS = [
    ("title", "SingleLineText"),
    ("url", "URL"),
    ("enabled", "Checkbox"),
    ("notify", "Checkbox"),
    ("check_interval_minutes", "Number"),
    ("last_checked_at", "DateTime"),
    ("owner_id", "Number"),
]
USERS_COLS = [
    ("email", "SingleLineText"),
    ("oidc_sub", "SingleLineText"),
    ("name", "SingleLineText"),
    ("role", "SingleLineText"),
    ("active", "Checkbox"),
    ("created_at", "DateTime"),
    ("last_login_at", "DateTime"),
]
IGNORED_LISTINGS_COLS = [
    ("owner_id", "Number"),
    ("product_url", "URL"),
    ("title", "SingleLineText"),
    ("reason", "SingleLineText"),
    ("created_at", "DateTime"),
]
NOTIFICATION_CHANNELS_COLS = [
    ("owner_id", "Number"),
    ("channel_type", "SingleLineText"),
    ("name", "SingleLineText"),
    ("enabled", "Checkbox"),
    ("chat_id", "SingleLineText"),
    ("webhook_url", "SingleLineText"),
    ("webhook_secret", "SingleLineText"),
    ("created_at", "DateTime"),
    ("updated_at", "DateTime"),
]
NOTIFICATION_LOGS_COLS = [
    ("owner_id", "Number"),
    ("event_type", "SingleLineText"),
    ("listing_url", "SingleLineText"),
    ("listing_title", "SingleLineText"),
    ("watch_id", "Number"),
    ("channel_id", "Number"),
    ("channel_type", "SingleLineText"),
    ("channel_label", "SingleLineText"),
    ("status", "SingleLineText"),
    ("http_status", "Number"),
    ("error_detail", "LongText"),
    ("sent_at", "DateTime"),
]


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def _http(method, url, body=None, headers=None, timeout=30, retries=2):
    """HTTP 请求。对 Telegram 边缘偶发的 400 做重试。

    Telegram 的 api.telegram.org 边缘前置（nginx）会偶发对完全合法的请求返回
    400（同 IP、同 token、同 payload 的裸 socket 请求同时却是 200）。命中时
    通知会静默丢失。这里对 400/5xx 做有限重试，间隔递增；仍失败则抛出。
    """
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", errors="ignore")
                return r.status, raw
        except urllib.error.HTTPError as e:
            last = e
            # 4xx 里只有 400/408/429 值得重试；其余（如 404/403）立即失败
            if e.code not in (400, 408, 429) and e.code < 500:
                raise
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    if last is not None:
        raise last
    raise RuntimeError("_http: no attempt made")


def _download_image(url, timeout=20):
    """下载图片到内存 bytes；失败返回 None。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception:
        return None


def _send_photo_multipart(chat_id, image_bytes, filename, caption):
    """用 multipart/form-data 上传本地图片字节发 sendPhoto。

    逐字段拼装字节（不用 join，避免破坏二进制图片数据）。
    """
    boundary = "----carousellmonitor" + str(int(time.time() * 1000)) + "boundary"
    CRLF = b"\r\n"

    def field(name, value):
        p = ("--" + boundary).encode("utf-8") + CRLF
        p += ("Content-Disposition: form-data; name=\"" + name + "\"").encode("utf-8") + CRLF
        p += CRLF
        p += value.encode("utf-8") + CRLF
        return p

    def file_field(name, filename, data, content_type):
        p = ("--" + boundary).encode("utf-8") + CRLF
        p += ("Content-Disposition: form-data; name=\"" + name +
              "\"; filename=\"" + filename + "\"").encode("utf-8") + CRLF
        p += ("Content-Type: " + content_type).encode("utf-8") + CRLF
        p += CRLF
        p += data + CRLF
        return p

    body = b""
    body += field("chat_id", str(chat_id))
    body += field("caption", caption)
    body += file_field("photo", filename, image_bytes, "image/jpeg")
    body += ("--" + boundary + "--").encode("utf-8") + CRLF

    # 走 _tg_call 而不是 urllib：只有它能区分「连接阶段就失败」和「已发出但响应丢了」。
    return _tg_call("sendPhoto", body,
                    "multipart/form-data; boundary=" + boundary,
                    read_timeout=TG_UPLOAD_READ_TIMEOUT)


def _json(status_raw):
    status, raw = status_raw
    return status, (json.loads(raw) if raw else None)


def nc(method, path, body=None, timeout=None, retries=None):
    """NocoDB 调用。读快写慢，两者用不同的超时预算。"""
    if timeout is None:
        timeout = NOCODB_READ_TIMEOUT if method == "GET" else NOCODB_WRITE_TIMEOUT
    if retries is None:
        retries = 1 if method == "GET" else 0
    return _json(_http(method, f"{NOCODB_URL}{path}", body=body,
                       headers={"xc-token": NOCODB_TOKEN},
                       timeout=timeout, retries=retries))


def nc_list_all(tid, fields=None, extra_query=""):
    """分页拉取一张表的全部记录。

    NocoDB 的 records API 单次最多返回 1000 行，超出部分只存在于后续 page。
    只拉第一页会让新记录（Id 递增、落在尾部）永远读不到 —— 归档照常写库，
    但通知静默失效。这里用 offset 逐页循环，直到某一页不足 limit 行为止。

    返回 (status, rows)；任何一页失败都返回该页的 (status, None)。
    fields: 逗号分隔的列名，省带宽；None 表示全列。
    extra_query: 额外查询串（不带 ? 或 & 前缀），如 "sort=-CreatedAt"。
    """
    limit, offset, rows = 1000, 0, []
    while True:
        q = f"?limit={limit}&offset={offset}"
        if fields:
            q += f"&fields={fields}"
        if extra_query:
            q += f"&{extra_query}"
        st, j = nc("GET", f"/api/v2/tables/{tid}/records{q}")
        if st != 200:
            return st, None
        lst = j.get("list", [])
        rows.extend(lst)
        if len(lst) < limit:
            return 200, rows
        offset += limit


TG_SENT, TG_ASSUME_SENT, TG_UNSENT = "SENT", "ASSUME_SENT", "UNSENT"


def _tg_call(method, body, content_type, read_timeout=None):
    """POST 到 Bot API，并把「确定没发出」和「结果不明」严格分开。

    2026-11 事故：宿主机磁盘 stall 时 urllib 把「TCP 握手失败」和「请求已发出、
    响应读超时」混成同一个 URLError；旧代码一律当失败，于是降级到下一个方案 →
    同一条商品被发两次（日志：`multipart sendPhoto failed: URLError`）。
    http.client 能把两段拆开：

      * connect() 阶段失败（DNS / 握手超时 / 连接被拒）→ Telegram 收到 0 字节
        → UNSENT，可以安全降级或下一 tick 重试；
      * connect() 成功之后的 send/getresponse 异常，以及 5xx 网关超时 → 请求极
        可能已被收下并投递 → ASSUME_SENT，**绝不能再发一次**（宁可极小概率漏发）；
      * 429 按 retry_after 有限等待；只有边缘 nginx 偶发的非 JSON 400 才重试。

    method 是 Telegram 的方法名（sendMessage / sendPhoto），不是 HTTP 动词。
    返回 (state, detail)。
    """
    if isinstance(body, str):
        body = body.encode("utf-8")     # Content-Length 必须是字节数；http.client 对 str 走 latin-1
    path = f"/bot{TELEGRAM_BOT_TOKEN}/{method}"
    read_timeout = read_timeout or TG_READ_TIMEOUT
    for attempt in range(3):
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=TG_CONNECT_TIMEOUT)
        try:
            conn.connect()
        except Exception as e:
            conn.close()
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            return TG_UNSENT, f"connect failed: {type(e).__name__}: {e}"
        try:
            conn.sock.settimeout(read_timeout)
            conn.request("POST", path, body=body, headers={
                "User-Agent": UA,
                "Content-Type": content_type,
                "Content-Length": str(len(body)),
            })
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="ignore")
            status = resp.status
        except Exception as e:
            sys.stderr.write(f"tg {method} ambiguous after connect (ASSUME_SENT): "
                             f"{type(e).__name__}: {e}\n")
            return TG_ASSUME_SENT, f"post-connect: {type(e).__name__}: {e}"
        finally:
            try:
                conn.close()
            except Exception:
                pass

        if status == 200:
            return TG_SENT, raw
        if status == 400 and not raw.lstrip().startswith("{") and attempt < 2:
            time.sleep(0.5 * (attempt + 1))
            continue
        if status == 429 and attempt < 2:
            try:
                wait_s = int(json.loads(raw).get("parameters", {}).get("retry_after", 5))
            except Exception:
                wait_s = 5
            if wait_s <= 15:
                time.sleep(wait_s)
                continue
            return TG_UNSENT, f"429 retry_after={wait_s}"
        if status >= 500:
            sys.stderr.write(f"tg {method} HTTP {status} (ASSUME_SENT)\n")
            return TG_ASSUME_SENT, f"HTTP {status}"
        return TG_UNSENT, f"HTTP {status}: {raw[:200]}"


def tg(method, payload):
    """兼容旧调用：返回 (status, raw)，ASSUME_SENT 记作 200。"""
    state, detail = _tg_call(method, json.dumps(payload).encode("utf-8"),
                            "application/json")
    if state == TG_UNSENT:
        m = re.match(r"HTTP (\d{3})", detail)
        return (int(m.group(1)) if m else 0), detail
    return 200, detail


# --------------------------------------------------------------------------- #
# Schema bootstrap (idempotent)
# --------------------------------------------------------------------------- #
def _ensure_table(title, cols):
    st, tables = nc("GET", f"/api/v2/meta/bases/{NOCODB_BASE_ID}/tables")
    if st != 200:
        raise RuntimeError(f"list tables failed: {tables}")
    tid = None
    for t in tables.get("list", []):
        if t.get("title") == title:
            tid = t["id"]
    if tid is None:
        # NocoDB requires >=1 column inline on create; seed with the first.
        st, out = nc("POST", f"/api/v2/meta/bases/{NOCODB_BASE_ID}/tables",
                     {"title": title, "table_name": title, "type": "table",
                      "columns": [{"title": cols[0][0], "uidt": cols[0][1]}]})
        if st != 200:
            raise RuntimeError(f"create table {title} failed: {out}")
        tid = out["id"]

    def _columns_by_title():
        st, meta = nc("GET", f"/api/v2/meta/tables/{tid}")
        return {c.get("title"): c for c in meta.get("columns", [])}

    existing = _columns_by_title()
    for (ctitle, uidt) in cols:
        if ctitle in existing:
            continue
        st, out = nc("POST", f"/api/v2/meta/tables/{tid}/columns",
                     {"title": ctitle, "uidt": uidt})
        if st != 200:
            raise RuntimeError(f"add column {ctitle} failed: {out}")

    # SingleSelect options. Re-read meta for authoritative column ids: POST
    # /columns returns the *table* object, not the column id.
    existing = _columns_by_title()
    for (ctitle, uidt) in cols:
        if uidt != "SingleSelect" or ctitle != "condition" or ctitle not in existing:
            continue
        col = existing[ctitle]
        opts = col.get("colOptions", {}).get("options") or []
        opt_titles = {str(o.get("title") or "").strip() for o in opts}
        if set(CONDITIONS).issubset(opt_titles):
            continue
        opt_list = [{"title": c, "order": i + 1, "color": None}
                    for i, c in enumerate(CONDITIONS)]
        st, out = nc("PATCH", f"/api/v2/meta/columns/{col['id']}",
                     {"colOptions": {"options": opt_list},
                      "dtxp": ",".join(CONDITIONS)})
        if st != 200:
            raise RuntimeError(f"patch SingleSelect {ctitle} failed: {out}")

    return tid


def _find_table_id(title):
    st, tables = nc("GET", f"/api/v2/meta/bases/{NOCODB_BASE_ID}/tables")
    if st != 200:
        raise RuntimeError(f"list tables failed: {tables}")
    for t in tables.get("list", []):
        if t.get("title") == title:
            return t["id"]
    return None


def ensure_admin_user(users_tid, admin_email=None):
    """Return the admin Users row, seeding it from ADMIN_EMAIL when missing.

    ADMIN_EMAIL bridges legacy single-tenant rows (blank owner_id) to the
    OIDC admin account. Idempotent; used by monitor bootstrap and web login.
    """
    email = (admin_email if admin_email is not None else ADMIN_EMAIL).strip().lower()
    if not email:
        return None
    st, rows = nc_list_all(users_tid)
    if st != 200:
        raise RuntimeError(f"load Users failed: HTTP {st}")
    for r in rows:
        if (r.get("email") or "").strip().lower() == email:
            patch = {}
            if (r.get("role") or "") != "admin":
                patch["role"] = "admin"
            if not r.get("active"):
                patch["active"] = True
            if patch:
                st2, out = nc("PATCH", f"/api/v2/tables/{users_tid}/records",
                              [{"Id": r["Id"], **patch}])
                if st2 != 200:
                    raise RuntimeError(f"update admin user failed: {out}")
                r = {**r, **patch}
            return r
    now = iso_now()
    row = {"email": email, "oidc_sub": "", "name": "Admin", "role": "admin",
           "active": True, "created_at": now}
    st, out = nc("POST", f"/api/v2/tables/{users_tid}/records", [row])
    if st != 200:
        raise RuntimeError(f"create admin user failed: {out}")
    # Re-read for the authoritative Id (independent of POST response shape).
    st, rows = nc_list_all(users_tid)
    if st != 200:
        raise RuntimeError(f"reload Users failed: HTTP {st}")
    for r in rows:
        if (r.get("email") or "").strip().lower() == email:
            return r
    raise RuntimeError("admin user missing after create")


def _backfill_blank(tid, field, value):
    """PATCH rows whose `field` is blank/0 to `value`. Returns rows changed."""
    st, rows = nc_list_all(tid, fields=f"Id,{field}")
    if st != 200:
        raise RuntimeError(f"backfill read {field} failed: HTTP {st}")
    patch_rows = [{"Id": r["Id"], field: value} for r in rows
                  if r.get(field) in (None, "", 0, "0")]
    if not patch_rows:
        return 0
    for i in range(0, len(patch_rows), 100):
        chunk = patch_rows[i:i + 100]
        st, out = nc("PATCH", f"/api/v2/tables/{tid}/records", chunk)
        if st != 200:
            raise RuntimeError(f"backfill {field} failed: {out}")
    return len(patch_rows)


def _backfill_keyword_watch_ids(kw_tid, kw_fk_col):
    """Copy legacy watch link ids into the explicit watch_id Number column."""
    if not kw_tid:
        return 0
    st, rows = nc_list_all(kw_tid)
    if st != 200:
        raise RuntimeError(f"backfill keywords read failed: HTTP {st}")
    patch_rows = []
    for r in rows:
        if r.get("watch_id") not in (None, "", 0, "0"):
            continue
        sid = r.get(kw_fk_col) if kw_fk_col else None
        if sid is None:
            watch = r.get("watch") or {}
            if isinstance(watch, list):
                watch = watch[0] if watch else {}
            sid = watch.get("Id") if isinstance(watch, dict) else None
        if sid is not None:
            patch_rows.append({"Id": r["Id"], "watch_id": sid})
    if not patch_rows:
        return 0
    for i in range(0, len(patch_rows), 100):
        chunk = patch_rows[i:i + 100]
        st, out = nc("PATCH", f"/api/v2/tables/{kw_tid}/records", chunk)
        if st != 200:
            raise RuntimeError(f"backfill keyword watch_id failed: {out}")
    return len(patch_rows)


def migrate_legacy_owner(schema):
    """Create/seed the admin Users row and assign legacy rows to it."""
    admin = ensure_admin_user(schema["users"])
    if not admin:
        return None
    admin_id = admin["Id"]
    for key in ("settings", "ignored_sellers", "ignored_listings"):
        tid = schema.get(key)
        if not tid:
            continue
        try:
            n = _backfill_blank(tid, "owner_id", admin_id)
            if n:
                sys.stderr.write(f"migrated legacy {key} rows -> owner_id={admin_id} ({n})\n")
        except Exception as e:
            sys.stderr.write(f"migration warning ({key}): {e}\n")
    return admin_id


def _legacy_tg_marker_path():
    return os.path.join(DATA_DIR, "legacy_tg_seeded")


def _write_marker(path):
    try:
        tmp = path + ".tmp." + str(os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(iso_now() + "\n")
        os.replace(tmp, path)
    except Exception as e:
        sys.stderr.write(f"write marker {path} failed: {e}\n")


def seed_legacy_telegram_channel(schema, channels_existed):
    """Create a Telegram channel for the legacy env chat id exactly once.

    A persistent marker (DATA_DIR/legacy_tg_seeded) is written only after the
    row exists. If the first insert fails after the table was created, the next
    start sees channels_existed=True but no marker and zero rows, and retries.
    Deleting the channel later does not resurrect it because the marker stays.
    """
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    marker = _legacy_tg_marker_path()
    if os.path.exists(marker):
        return
    rows = []
    if channels_existed:
        st, rows = nc_list_all(schema["channels"])
        if st != 200:
            sys.stderr.write(f"seed telegram channel skipped: list HTTP {st}\n")
            return
        if rows:
            # Table already has channels: either a previous seed succeeded or
            # the operator manages channels manually; never inject another row.
            for r in rows:
                if ((r.get("channel_type") or "").strip().lower() == "telegram"
                        and str(r.get("chat_id") or "").strip() == str(TELEGRAM_CHAT_ID).strip()
                        and int(r.get("owner_id") or 0) == int(schema.get("admin_id") or 0)):
                    _write_marker(marker)
                    return
            _write_marker(marker)
            return
        # Zero rows after a previous failed seed attempt: fall through and retry.
    now = iso_now()
    row = {"owner_id": schema.get("admin_id") or 0, "channel_type": "telegram",
           "name": "Telegram (默认)", "enabled": True,
           "chat_id": str(TELEGRAM_CHAT_ID), "webhook_url": "",
           "webhook_secret": "", "created_at": now, "updated_at": now}
    try:
        st, out = nc("POST", f"/api/v2/tables/{schema['channels']}/records", [row])
        if st != 200:
            sys.stderr.write(f"seed telegram channel failed: {out}\n")
        else:
            _write_marker(marker)
            sys.stderr.write("seeded legacy Telegram channel for admin\n")
    except Exception as e:
        sys.stderr.write(f"seed telegram channel failed: {e}\n")


def bootstrap():
    listings_tid = _ensure_table("Listings", LISTINGS_COLS)
    settings_tid = _ensure_table("Settings", SETTINGS_COLS)
    ignored_sellers_tid = _ensure_table("IgnoredSellers", IGNORED_SELLERS_COLS)
    ignored_keywords_tid = _ensure_table("IgnoredKeywords", IGNORED_KEYWORDS_COLS)
    kw_fk_col = _ensure_keyword_watch_link(ignored_keywords_tid, settings_tid)
    channels_existed = _find_table_id("NotificationChannels") is not None
    users_tid = _ensure_table("Users", USERS_COLS)
    ignored_listings_tid = _ensure_table("IgnoredListings", IGNORED_LISTINGS_COLS)
    channels_tid = _ensure_table("NotificationChannels", NOTIFICATION_CHANNELS_COLS)
    logs_tid = _ensure_table("NotificationLogs", NOTIFICATION_LOGS_COLS)
    schema = {
        "listings": listings_tid,
        "settings": settings_tid,
        "ignored_sellers": ignored_sellers_tid,
        "ignored_keywords": ignored_keywords_tid,
        "kw_fk_col": kw_fk_col,
        "users": users_tid,
        "ignored_listings": ignored_listings_tid,
        "channels": channels_tid,
        "logs": logs_tid,
        "admin_id": 0,
    }
    try:
        n = _backfill_keyword_watch_ids(ignored_keywords_tid, kw_fk_col)
        if n:
            sys.stderr.write(f"migrated legacy keywords -> watch_id ({n})\n")
    except Exception as e:
        sys.stderr.write(f"migration warning (keywords): {e}\n")
    admin_id = migrate_legacy_owner(schema)
    schema["admin_id"] = admin_id or 0
    seed_legacy_telegram_channel(schema, channels_existed)
    return schema

def _ensure_keyword_watch_link(kw_tid, settings_tid):
    """IgnoredKeywords.watch: LinkToAnotherRecord (bt) -> Settings。

    只维护 watch Link 列（UI 下拉选词条）。search_url 列已废弃：
    运行时经 watch 链接 + Settings.url 解析，无需冗余列。
    NocoDB 2026.08 的建列 API：uidt="LinkToAnotherRecord"，顶层
    parentId/childId/type；幂等，旧版遗留的 search_url（URL 或 Lookup 型）
    会被删除。
    """

    def _kw_meta():
        st, m = nc("GET", f"/api/v2/meta/tables/{kw_tid}")
        if st != 200:
            raise RuntimeError(f"read IgnoredKeywords meta failed: {m}")
        return m

    m = _kw_meta()
    cols = {c.get("title"): c for c in m.get("columns", [])}

    # 1. watch: LinkToAnotherRecord -> Settings
    link_col = None
    if "watch" in cols:
        if cols["watch"].get("uidt") != "LinkToAnotherRecord":
            nc("DELETE", f"/api/v2/meta/columns/{cols['watch']['id']}")
        else:
            link_col = cols["watch"]

    if link_col is None:
        st, out = nc("POST", f"/api/v2/meta/tables/{kw_tid}/columns",
                     {"title": "watch", "uidt": "LinkToAnotherRecord",
                      "parentId": settings_tid, "childId": kw_tid,
                      "type": "bt", "colOptions": {}})
        if st != 200:
            raise RuntimeError(f"create watch link failed: {out}")
        m = _kw_meta()
        cols = {c.get("title"): c for c in m.get("columns", [])}
        link_col = cols.get("watch")

    if link_col is None:
        raise RuntimeError("watch link column missing after create")

    # 2. drop legacy search_url column (URL type or Lookup) — no longer used
    if "search_url" in cols:
        nc("DELETE", f"/api/v2/meta/columns/{cols['search_url']['id']}")


    # 3. 找到物理外键列（如 nc_xxx___Settings_id），作为读取 watch 关联的稳定路径：
    # records API 里它返回纯数字 Id，而 watch 列返回对象，形状不保证。
    fk_col = None
    m2 = _kw_meta()
    for c in m2.get("columns", []):
        if c.get("uidt") == "ForeignKey" and c.get("title") != "Id":
            fk_col = c.get("title")
            break
    return fk_col

# --------------------------------------------------------------------------- #
# Carousell extraction
# --------------------------------------------------------------------------- #
def fetch_listings(search_url):
    st, html = _http("GET", search_url)
    if st != 200:
        raise RuntimeError(f"carousell fetch HTTP {st}")
    blobs = re.findall(r'<script type="application/json">(.*?)</script>',
                       html, re.S)
    if not blobs:
        raise RuntimeError("no application/json state found (blocked/ratelimited?)")
    state = json.loads(max(blobs, key=len))
    # listingCards 会在 Carousell 软限流/挑战页时是 null（HTTP 仍是 200）。
    # 不加判断会抛 TypeError: 'NoneType' object is not iterable，把整个 tick
    # 拖垮 → health ok:false → 容器 unhealthy。这里转成清晰的可重试错误。
    sl = state.get("SearchListing") or {}
    cards = sl.get("listingCards")
    if cards is None:
        err = sl.get("error")
        raise RuntimeError(
            f"listingCards null (soft-block/ratelimit? error={err!r})")
    out = []
    for c in cards:
        try:
            lid = int(c["listingID"])
            # 广告卡片：listingID=0（title 常为 ap_promo_*），跳过不归档
            if lid == 0:
                continue
            # 上架时间优先取 time_created；被顶置(bump)的商品只提供
            # active_bump 时间戳，fallback 到它。两者结构相同(timestampContent)。
            ts = None
            for comp in ("time_created", "active_bump"):
                for item in c.get("aboveFold", []):
                    if item.get("component") == comp:
                        tc = item.get("timestampContent") or {}
                        sec = tc.get("seconds") or {}
                        ts = sec.get("low")
                        break
                if ts:
                    break
            bf = c.get("belowFold", [])
            title = next((i["stringContent"] for i in bf
                          if i.get("component") == "header_1"), "")
            price_raw = next((i["stringContent"] for i in bf
                              if i.get("component") == "header_2"), "")
            paras = [i.get("stringContent", "").strip() for i in bf
                     if i.get("component") == "paragraph"]
            # 从所有 paragraph 里找第一个匹配的 condition 值（忽略 Size: 等噪声）
            cond = ""
            for p in paras:
                key = p.lower()
                if key in CONDITION_MAP:
                    cond = CONDITION_MAP[key]
                    break
            thumb = strip_thumbnail_suffix(c.get("thumbnailURL", ""))
            seller = (c.get("seller") or {}).get("username", "")
            out.append({
                "listing_id": lid,
                "title": title,
                "price": price_raw,
                "condition": cond,
                "thumbnail": thumb,
                "seller": seller,
                "ts": ts,
            })
        except (KeyError, TypeError, ValueError):
            continue
    return out


MAX_PRICE = 10_000_000  # NocoDB price 列是 Decimal(10,2)，上限 99,999,999.99；
# 超过 10M 的解析结果基本是 "RM123,456,789" 这类垃圾/钓鱼标价，直接丢弃。

def parse_price(s):
    if not s:
        return None
    t = re.sub(r"[^0-9.]", "", s)
    if not t:
        return None
    try:
        v = round(float(t), 2)
    except ValueError:
        return None
    if v < 0 or v > MAX_PRICE:
        return None
    return v


def mimetype_for(url):
    p = url.lower()
    if ".png" in p:
        return "image/png"
    if ".webp" in p:
        return "image/webp"
    if ".gif" in p:
        return "image/gif"
    return "image/jpeg"


def iso_now():
    # UTC: NocoDB parses naive datetimes as UTC.
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def iso_from_epoch(epoch):
    if not epoch:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))


# --------------------------------------------------------------------------- #
# NocoDB row IO
# --------------------------------------------------------------------------- #
def _owner_or_admin(value, admin_id):
    """Normalise a NocoDB Number owner_id; blank/0 means the legacy admin."""
    try:
        if value not in (None, "", 0, "0"):
            return int(value)
    except (TypeError, ValueError):
        pass
    return int(admin_id or 0)


def find_keyword_watch_fk(kw_tid):
    """Read-only lookup of the physical FK column backing IgnoredKeywords.watch."""
    st, m = nc("GET", f"/api/v2/meta/tables/{kw_tid}")
    if st != 200:
        return None
    for c in m.get("columns", []):
        if c.get("uidt") == "ForeignKey" and c.get("title") != "Id":
            return c.get("title")
    return None


def load_seen(listings_tid, admin_id=0):
    """Return {(owner_id, normalized_product_url)} across all accounts.

    Dedupe is per-account: two accounts watching the same search URL may each
    archive (and be notified about) the same product independently.
    """
    seen = set()
    st, rows = nc_list_all(listings_tid, fields="product_url,owner_id")
    if st != 200:
        raise RuntimeError(f"load seen failed: HTTP {st}")
    for r in rows:
        url = r.get("product_url")
        if url:
            owner = _owner_or_admin(r.get("owner_id"), admin_id)
            seen.add((owner, normalize_product_url(url)))
    return seen


def load_ignored_sellers(ignored_sellers_tid, admin_id=0):
    """Return {owner_id: {seller_name}} from IgnoredSellers (per-account)."""
    ignored = {}
    st, rows = nc_list_all(ignored_sellers_tid,
                           fields="seller_name,owner_id")
    if st != 200:
        raise RuntimeError(f"load ignored sellers failed: HTTP {st}")
    for r in rows:
        name = (r.get("seller_name") or "").strip()
        if name:
            owner = _owner_or_admin(r.get("owner_id"), admin_id)
            ignored.setdefault(owner, set()).add(name)
    return ignored


def load_ignored_listings(ignored_listings_tid, admin_id=0):
    """Return {owner_id: {normalized_product_url}} from IgnoredListings."""
    ignored = {}
    if not ignored_listings_tid:
        return ignored
    st, rows = nc_list_all(ignored_listings_tid,
                           fields="product_url,owner_id")
    if st != 200:
        raise RuntimeError(f"load ignored listings failed: HTTP {st}")
    for r in rows:
        url = normalize_product_url(r.get("product_url") or "")
        if url:
            owner = _owner_or_admin(r.get("owner_id"), admin_id)
            ignored.setdefault(owner, set()).add(url)
    return ignored


def load_channels(channels_tid, admin_id=0):
    """Return {owner_id: [enabled channel rows]} from NotificationChannels."""
    by_owner = {}
    if not channels_tid:
        return by_owner
    st, rows = nc_list_all(channels_tid)
    if st != 200:
        raise RuntimeError(f"load channels failed: HTTP {st}")
    for r in rows:
        if not r.get("enabled"):
            continue
        ctype = (r.get("channel_type") or "").strip().lower()
        if ctype == "telegram":
            if not str(r.get("chat_id") or "").strip():
                continue
        elif ctype == "webhook":
            if not str(r.get("webhook_url") or "").strip():
                continue
        else:
            continue
        owner = _owner_or_admin(r.get("owner_id"), admin_id)
        by_owner.setdefault(owner, []).append(r)
    return by_owner


def load_ignored_keywords(ignored_keywords_tid, settings_tid=None, kw_fk_col=None):
    """Return {str(watch_id): {lowercase keyword}} from IgnoredKeywords.

    Keywords belong to a watch (Settings row Id). New rows carry the explicit
    watch_id Number column; legacy rows fall back to the physical FK column
    found in table meta, then to the watch Link column object.
    Case-insensitive substring match against the listing title.
    """
    ignored = {}
    st, rows = nc_list_all(ignored_keywords_tid)
    if st != 200:
        raise RuntimeError(f"load ignored keywords failed: HTTP {st}")
    for r in rows:
        kw = (r.get("keyword") or "").strip().lower()
        if not kw:
            continue
        sid = r.get("watch_id")
        if sid in (None, "", 0, "0"):
            sid = r.get(kw_fk_col) if kw_fk_col else None
        if sid in (None, "", 0, "0"):
            watch = r.get("watch") or {}
            if isinstance(watch, list):
                watch = watch[0] if watch else {}
            sid = watch.get("Id") if isinstance(watch, dict) else None
        if sid in (None, "", 0, "0"):
            continue
        ignored.setdefault(str(sid), set()).add(kw)
    return ignored

def title_matches_keyword(title, ignored_keywords):
    """标题命中任一忽略关键词（大小写不敏感的子串匹配）则返回 True。"""
    if not title or not ignored_keywords:
        return False
    t = title.lower()
    return any(kw in t for kw in ignored_keywords)


def load_watches(settings_tid):
    st, rows = nc_list_all(settings_tid)
    if st != 200:
        raise RuntimeError(f"load watches failed: HTTP {st}")
    watches = []
    for r in rows:
        if r.get("enabled"):
            watches.append(r)
    return watches


def insert_listings(listings_tid, rows):
    """批量插入 listings；单条脏数据不能毒化整批。

    批量 POST 失败时降级为逐行写入：HTTP 400（例如 price 超出 NocoDB
    Decimal 列范围）只跳过并记录该行，其他行照常入库；非 400 的系统性
    错误（401/5xx）仍然抛出，让 health 反映真实故障。
    返回 (inserted, skipped)。
    """
    if not rows:
        return 0, 0
    st, out = nc("POST", f"/api/v2/tables/{listings_tid}/records", rows)
    if st == 200:
        return len(rows), 0
    sys.stderr.write(f"insert listings batch HTTP {st}: {str(out)[:200]}; retrying row by row\n")
    inserted = 0
    skipped = 0
    for row in rows:
        st1, out1 = nc("POST", f"/api/v2/tables/{listings_tid}/records", [row])
        if st1 == 200:
            inserted += 1
            continue
        if st1 == 400:
            skipped += 1
            sys.stderr.write(
                f"skip bad listing row ({row.get('product_url')}): HTTP 400 {str(out1)[:200]}\n")
            continue
        raise RuntimeError(f"insert listings failed: HTTP {st1} {out1}")
    return inserted, skipped


def update_checked(settings_tid, watch_ids):
    """批量写 last_checked_at。

    旧版每抓完一个 watch 就 PATCH 一次，一轮 21 个 watch = 21 次写事务；在
    RAID5 reshape 的慢盘上这正是 tick 被拖到分钟级的主因。合并成 1 次。
    """
    if not watch_ids:
        return True
    iso = iso_now()
    try:
        st, raw = nc("PATCH", f"/api/v2/tables/{settings_tid}/records",
                     [{"Id": i, "last_checked_at": iso} for i in watch_ids])
    except Exception as e:
        sys.stderr.write(f"update_checked failed (count={len(watch_ids)}): {e}\n")
        return False
    if st != 200:
        sys.stderr.write(f"update_checked HTTP {st}: {str(raw)[:200]}\n")
        return False
    return True


def build_row(l, watch, notified=False, owner_id=None):
    if owner_id is None:
        owner_id = watch.get("owner_id")
    row = {
        "product_url": PRODUCT_URL_TMPL.format(listing_id=l["listing_id"]),
        "title": l["title"],
        "image_url": l["thumbnail"],
        "image": json.dumps([{"path": l["thumbnail"],
                              "mimetype": mimetype_for(l["thumbnail"]),
                              "title": f"{l['listing_id']}.jpg"}]),
        "seller_name": l["seller"],
        "seller_url": SELLER_URL_TMPL.format(username=l["seller"]),
        "search_title": watch.get("title", ""),
        "search_url": watch.get("url", ""),
        "first_seen_at": iso_now(),
        "notified": notified,
        "skip_notify": False,
        "owner_id": int(owner_id) if owner_id not in (None, "") else None,
        "watch_id": watch.get("Id"),
    }
    price = parse_price(l["price"])
    if price is not None:
        row["price"] = price
    if l["condition"]:
        row["condition"] = l["condition"]
    listed = iso_from_epoch(l["ts"])
    if listed:
        row["listed_at"] = listed
    return row


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def _tg_send(method, payload):
    """发一条消息。返回 True = 已投递或疑已投递（不可再发）。"""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    state, detail = _tg_call(method, json.dumps({"chat_id": TELEGRAM_CHAT_ID, **payload}).encode("utf-8"),
                             "application/json")
    if state == TG_UNSENT:
        sys.stderr.write(f"telegram {method} not sent: {detail}\n")
        return False
    return True


def send_telegram(text):
    _tg_send("sendMessage", {"text": text})


# --------------------------------------------------------------------------- #
# 通知幂等账本（防重复发送）
# --------------------------------------------------------------------------- #
_MEM_LEDGER = None


def normalize_product_url(url):
    """剥掉 query/fragment：同一个商品被两个 watch 抓到、或带追踪后缀时仍算同一条。"""
    if not url:
        return ""
    try:
        p = urllib.parse.urlsplit(str(url).strip())
        path = (p.path or "").rstrip("/")
        return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, "", ""))
    except Exception:
        return str(url).strip()


def ledger_keys(rec):
    keys = []
    rid = rec.get("Id")
    if rid is not None:
        keys.append(f"id:{rid}")
    clean = normalize_product_url(rec.get("product_url") or "")
    if clean:
        keys.append(f"url:{clean}")
    return keys


def channel_ledger_keys(rec, channel_id, owner_id):
    """Per-channel idempotency keys: one listing may fan out to N channels."""
    keys = []
    rid = rec.get("Id")
    if rid is not None:
        keys.append(f"ch:{channel_id}:id:{rid}")
    clean = normalize_product_url(rec.get("product_url") or "")
    if clean:
        keys.append(f"ch:{channel_id}:url:{owner_id}:{clean}")
    return keys


def channel_fail_key(rec, channel_id, owner_id):
    rid = rec.get("Id")
    return f"fail:ch:{channel_id}:owner:{owner_id}:id:{rid}"


def channel_perm_fail_key(rec, channel_id, owner_id):
    rid = rec.get("Id")
    return f"permfail:ch:{channel_id}:owner:{owner_id}:id:{rid}"


def is_channel_delivered(ledger, rec, channel, owner_id, admin_id):
    """True if this channel already got this listing (or a legacy TG send did)."""
    keys = channel_ledger_keys(rec, channel.get("Id"), owner_id)
    if any(k in ledger for k in keys):
        return True
    # Pre-channel ledger keys only apply to the legacy admin Telegram channel.
    legacy_tg = (owner_id == int(admin_id or 0)
                 and (channel.get("channel_type") or "").strip().lower() == "telegram"
                 and str(channel.get("chat_id") or "").strip() == str(TELEGRAM_CHAT_ID).strip())
    if legacy_tg:
        return any(k in ledger for k in ledger_keys(rec))
    return False


def load_ledger():
    """读账本：主文件坏了就用 .bak（宿主机满盘/掉电时会出现 0 字节）。"""
    global _MEM_LEDGER
    if _MEM_LEDGER is not None:
        return _MEM_LEDGER
    for path in (LEDGER_PATH, LEDGER_PATH + ".bak"):
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read().strip()
            if not raw:
                continue
            data = json.loads(raw)
            if isinstance(data, dict):
                _MEM_LEDGER = {str(k): float(v) for k, v in data.items()}
                return _MEM_LEDGER
        except FileNotFoundError:
            continue
        except Exception as e:
            sys.stderr.write(f"ledger load failed ({path}): {e}\n")
    _MEM_LEDGER = {}
    return _MEM_LEDGER


def save_ledger(ledger, protected=None, durable=False):
    """写账本。

    durable=False：每条发完就调一次，只进 Page Cache（毫秒级，防进程被杀）；
    durable=True：每轮 finally 调一次，做 .bak + fsync（防掉电）。宿主机 99% 满且
    RAID5 reshape 中，每条都 fsync 会把 I/O 抢死，所以只在轮末落盘。
    protected：本轮 NocoDB 里仍 notified=false 的 key，禁止被 TTL/容量淘汰 ——
               否则账本忘了它、数据库又没写回，下轮就是「诈尸重发」。
    """
    protected = protected or set()
    now = time.time()
    if durable:
        for k in [k for k, ts in ledger.items()
                  if now - ts > LEDGER_TTL_SECONDS and k not in protected]:
            ledger.pop(k, None)
        if len(ledger) > LEDGER_MAX_ENTRIES:
            removable = sorted(((k, ts) for k, ts in ledger.items() if k not in protected),
                               key=lambda x: x[1])
            for k, _ in removable[:len(ledger) - LEDGER_MAX_ENTRIES]:
                ledger.pop(k, None)
    tmp = f"{LEDGER_PATH}.tmp.{os.getpid()}"
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if durable and os.path.exists(LEDGER_PATH) and os.path.getsize(LEDGER_PATH) > 2:
            try:
                bak_tmp = LEDGER_PATH + ".bak.tmp"
                with open(LEDGER_PATH, "rb") as src, open(bak_tmp, "wb") as dst:
                    dst.write(src.read())
                    dst.flush()
                    os.fsync(dst.fileno())
                os.replace(bak_tmp, LEDGER_PATH + ".bak")
            except Exception as e:
                sys.stderr.write(f"ledger bak warning: {e}\n")
        with open(tmp, "wb") as f:
            f.write(json.dumps(ledger, ensure_ascii=False).encode("utf-8"))
            f.flush()
            if durable:
                os.fsync(f.fileno())
        os.replace(tmp, LEDGER_PATH)
    except Exception as e:
        sys.stderr.write(f"ledger save failed (durable={durable}): {e}\n")


def build_listing_caption(rec):
    title = rec.get("title") or "(no title)"
    price = rec.get("price") or ""
    condition = rec.get("condition") or ""
    seller = rec.get("seller_name") or ""
    product_url = rec.get("product_url") or ""
    caption_lines = [f"🛒 {title}"]
    if price:
        caption_lines.append(f"💰 {price}")
    if condition:
        caption_lines.append(f"📦 {condition}")
    if seller:
        caption_lines.append(f"👤 {seller}")
    if product_url:
        caption_lines.append(product_url)
    return "\n".join(caption_lines)


def _map_tg_state(state, detail):
    """Map _tg_call state to (status, http_status, detail) used by the log."""
    if state == TG_SENT:
        return "sent", 200, ""
    if state == TG_ASSUME_SENT:
        return "assumed_sent", 200, str(detail or "")[:300]
    m = re.match(r"HTTP (\d{3})", str(detail or ""))
    code = int(m.group(1)) if m else None
    if code is not None and 400 <= code < 500 and code not in (408, 429):
        return "failed_permanent", code, str(detail or "")[:300]
    return "failed", code, str(detail or "")[:300]


def send_telegram_listing_to(chat_id, rec):
    """Send a listing card to one Telegram chat. Returns (status, code, detail)."""
    chat_id = str(chat_id or "").strip()
    if not chat_id:
        return "failed_permanent", None, "chat_id 为空"
    caption = build_listing_caption(rec)
    thumb = rec.get("image_url") or ""
    if thumb:
        img_bytes = _download_image(thumb)
        if img_bytes:
            state, detail = _send_photo_multipart(chat_id, img_bytes,
                                                  "listing.jpg", caption)
            if state != TG_UNSENT:
                return _map_tg_state(state, detail)
            sys.stderr.write(f"multipart sendPhoto not sent ({detail}); fallback to URL\n")
        state, detail = _tg_call("sendPhoto", json.dumps(
            {"chat_id": chat_id, "photo": thumb, "caption": caption}
        ).encode("utf-8"), "application/json")
        if state != TG_UNSENT:
            return _map_tg_state(state, detail)
        sys.stderr.write(f"sendPhoto(url) not sent ({detail}); fallback to text\n")
    state, detail = _tg_call("sendMessage", json.dumps(
        {"chat_id": chat_id, "text": caption}).encode("utf-8"), "application/json")
    return _map_tg_state(state, detail)


def send_listing_from_record(rec):
    """Backwards-compatible wrapper: send to the legacy env chat id."""
    status, _, _ = send_telegram_listing_to(TELEGRAM_CHAT_ID, rec)
    return status in ("sent", "assumed_sent")


def mask_chat_id(chat_id):
    s = str(chat_id or "").strip()
    if len(s) <= 4:
        return "***"
    return "***" + s[-4:]


def mask_webhook_url(url):
    try:
        p = urllib.parse.urlsplit(str(url or "").strip())
        if not p.scheme or not p.hostname:
            return "invalid"
        host = p.hostname
        if p.port:
            host += f":{p.port}"
        return f"{p.scheme}://{host}"
    except Exception:
        return "invalid"


def channel_label(channel):
    if not channel:
        return ""
    ctype = (channel.get("channel_type") or "").strip().lower()
    if ctype == "telegram":
        return "telegram:" + mask_chat_id(channel.get("chat_id"))
    if ctype == "webhook":
        return "webhook:" + mask_webhook_url(channel.get("webhook_url"))
    return ctype or "?"


def resolve_webhook_target(url, allow_private=None):
    """Validate a webhook URL and resolve ONE pinned IP. Returns (ok, reason, target).

    Resolving here and connecting to target["ip"] (instead of re-resolving the
    hostname in http.client) closes the DNS-rebinding TOCTOU window: an attacker
    controlling DNS cannot pass the public-IP check and then point the actual
    connection at loopback/RFC1918/metadata.
    """
    if allow_private is None:
        allow_private = WEBHOOK_ALLOW_PRIVATE_IP
    if not isinstance(url, str) or not url.strip():
        return False, "URL 不能为空", None
    try:
        u = urllib.parse.urlsplit(url.strip())
    except Exception:
        return False, "URL 无效", None
    if u.scheme not in ("http", "https"):
        return False, "只允许 http/https URL", None
    if not u.hostname:
        return False, "URL 缺少主机名", None
    if u.username or u.password:
        return False, "URL 不能包含用户名或密码", None
    if u.scheme == "http" and not allow_private:
        return False, "默认只允许 https://（如需 http 请设置 WEBHOOK_ALLOW_PRIVATE_IP=true）", None
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return False, "端口无效", None
    if port <= 0 or port > 65535:
        return False, "端口无效", None
    try:
        infos = socket.getaddrinfo(u.hostname, port, type=socket.SOCK_STREAM)
    except Exception:
        return False, "域名无法解析", None
    if not infos:
        return False, "域名无法解析", None
    chosen = None
    for info in infos:
        raw_ip = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if not allow_private and (
                ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
            return False, "URL 指向内网或保留地址，已拒绝", None
        if chosen is None:
            chosen = raw_ip
    if chosen is None:
        return False, "域名无法解析", None
    return True, "", {"scheme": u.scheme, "hostname": u.hostname,
                      "port": port, "ip": chosen}


def validate_webhook_url(url, allow_private=None):
    """SSRF guard for user-supplied webhook URLs. Returns (ok, reason)."""
    ok, reason, _target = resolve_webhook_target(url, allow_private)
    return ok, reason


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects to a pre-validated IP (Host stays hostname)."""

    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port),
                                             self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to an IP but still verifying the real hostname."""

    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port),
                                        self.timeout, self.source_address)
        # SNI + certificate hostname verification use the URL hostname, not the IP.
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def webhook_signature(secret, timestamp, raw_body):
    """HMAC-SHA256 over f"{timestamp}." + raw_body (hex, sha256= prefixed)."""
    msg = str(timestamp).encode("utf-8") + b"." + raw_body
    return "sha256=" + hmac.new(str(secret).encode("utf-8"), msg,
                                hashlib.sha256).hexdigest()


def _webhook_post_once(url, body, headers, connect_timeout, read_timeout,
                       pinned_ip=None):
    """One POST. Returns (kind, status, detail).

    kind = connect_failed (safe to retry) | ambiguous (MAYBE delivered) |
           response (status is authoritative).
    pinned_ip: IP already validated+resolved by resolve_webhook_target(); used
    verbatim for the TCP connection so DNS is never consulted a second time.
    """
    p = urllib.parse.urlsplit(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    if not pinned_ip:
        ok, reason, target = resolve_webhook_target(url)
        if not ok:
            return "connect_failed", None, reason
        pinned_ip = target["ip"]
    if p.scheme == "https":
        conn = _PinnedHTTPSConnection(p.hostname, port, pinned_ip,
                                      timeout=connect_timeout)
    else:
        conn = _PinnedHTTPConnection(p.hostname, port, pinned_ip,
                                     timeout=connect_timeout)
    try:
        conn.connect()
    except Exception as e:
        try:
            conn.close()
        except Exception:
            pass
        return "connect_failed", None, f"{type(e).__name__}: {e}"
    try:
        conn.sock.settimeout(read_timeout)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        try:
            resp.read(512)
        except Exception:
            pass
        return "response", status, ""
    except Exception as e:
        return "ambiguous", None, f"{type(e).__name__}: {e}"
    finally:
        try:
            conn.close()
        except Exception:
            pass


def send_webhook(url, secret, event, body_bytes, delivery_id):
    """POST a signed webhook. Returns (status, http_status, detail)."""
    ok, reason, target = resolve_webhook_target(url)
    if not ok:
        return "failed_permanent", None, reason
    pinned_ip = target["ip"]
    ts = str(int(time.time()))
    headers = {
        "User-Agent": UA,
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body_bytes)),
        "X-Carousell-Event": str(event),
        "X-Carousell-Delivery": str(delivery_id),
        "X-Carousell-Timestamp": ts,
    }
    if secret:
        headers["X-Carousell-Signature"] = webhook_signature(secret, ts, body_bytes)
    connect_timeout = min(5.0, WEBHOOK_TIMEOUT_SECONDS)
    last_status, last_detail = None, ""
    for attempt in range(WEBHOOK_MAX_RETRIES + 1):
        kind, status, detail = _webhook_post_once(
            url.strip(), body_bytes, headers, connect_timeout,
            WEBHOOK_TIMEOUT_SECONDS, pinned_ip=pinned_ip)
        if kind == "ambiguous":
            sys.stderr.write(f"webhook ambiguous after connect (ASSUME_SENT): {detail}\n")
            return "assumed_sent", None, detail[:300]
        if kind == "connect_failed":
            last_status, last_detail = None, detail[:300]
            if attempt < WEBHOOK_MAX_RETRIES:
                time.sleep(min(5.0, 0.5 * (attempt + 1)))
                continue
            return "failed", None, last_detail
        # got an HTTP response
        if 200 <= status < 300:
            return "sent", status, ""
        if status in (408, 429) or status >= 500:
            last_status, last_detail = status, f"HTTP {status}"
            if attempt < WEBHOOK_MAX_RETRIES:
                time.sleep(min(5.0, 0.5 * (attempt + 1)))
                continue
            return "failed", status, last_detail
        return "failed_permanent", status, f"HTTP {status}"
    return "failed", last_status, last_detail


def build_webhook_payload(rec, delivery_id, event="listing.new"):
    price = rec.get("price")
    try:
        if price not in (None, ""):
            price = float(price)
            if price.is_integer():
                price = int(price)
    except (TypeError, ValueError):
        pass
    return {
        "event": event,
        "timestamp": iso_now(),
        "delivery_id": delivery_id,
        "watch": {
            "id": rec.get("watch_id"),
            "title": rec.get("search_title") or "",
            "url": rec.get("search_url") or "",
        },
        "listing": {
            "product_url": rec.get("product_url") or "",
            "title": rec.get("title") or "",
            "price": price,
            "condition": rec.get("condition") or "",
            "seller_name": rec.get("seller_name") or "",
            "seller_url": rec.get("seller_url") or "",
            "image_url": rec.get("image_url") or "",
            "listed_at": rec.get("listed_at") or "",
            "first_seen_at": rec.get("first_seen_at") or "",
        },
    }


def dispatch_channel(channel, rec):
    """Send one listing via one channel row. Returns (status, code, detail)."""
    ctype = (channel.get("channel_type") or "").strip().lower()
    if ctype == "telegram":
        return send_telegram_listing_to(channel.get("chat_id"), rec)
    if ctype == "webhook":
        url = (channel.get("webhook_url") or "").strip()
        secret = channel.get("webhook_secret") or ""
        delivery_id = str(uuid.uuid4())
        payload = build_webhook_payload(rec, delivery_id, "listing.new")
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return send_webhook(url, secret, "listing.new", body, delivery_id)
    return "failed_permanent", None, f"未知渠道类型: {ctype}"


def send_channel_test(channel):
    """Send a test notification for a channel row (used by the web UI)."""
    ctype = (channel.get("channel_type") or "").strip().lower()
    if ctype == "telegram":
        chat_id = str(channel.get("chat_id") or "").strip()
        if not chat_id:
            return "failed_permanent", None, "chat_id 为空"
        state, detail = _tg_call("sendMessage", json.dumps({
            "chat_id": chat_id,
            "text": "✅ carousell-monitor 测试通知：渠道配置正常",
        }).encode("utf-8"), "application/json")
        return _map_tg_state(state, detail)
    if ctype == "webhook":
        url = (channel.get("webhook_url") or "").strip()
        delivery_id = str(uuid.uuid4())
        payload = {"event": "channel.test", "timestamp": iso_now(),
                   "delivery_id": delivery_id,
                   "message": "carousell-monitor 测试通知：渠道配置正常"}
        body = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        return send_webhook(url, channel.get("webhook_secret") or "",
                            "channel.test", body, delivery_id)
    return "failed_permanent", None, f"未知渠道类型: {ctype}"


def patch_listings(listings_tid, rows):
    """批量 PATCH Listings：N 条通知只产生 1 次写事务（慢盘上这是数量级的差别）。"""
    if not rows:
        return True
    try:
        st, raw = nc("PATCH", f"/api/v2/tables/{listings_tid}/records", rows)
    except Exception as e:
        sys.stderr.write(f"patch_listings failed (count={len(rows)}): {e}\n")
        return False
    if st != 200:
        sys.stderr.write(f"patch_listings HTTP {st} (count={len(rows)}): {str(raw)[:200]}\n")
        return False
    return True


def mark_notified(listings_tid, rec_ids):
    """兼容旧调用：把一组 Id 置 notified=true（内部走批量 PATCH）。"""
    patch_listings(listings_tid, [{"Id": rid, "notified": True} for rid in rec_ids])


def _log_row(owner_id, rec, channel, status, http_status=None,
             error_detail="", event_type="listing.new", label=None):
    row = {
        "owner_id": owner_id,
        "event_type": event_type,
        "listing_url": (rec.get("product_url") or "")[:500],
        "listing_title": (rec.get("title") or "")[:255],
        "channel_type": (channel.get("channel_type") or "") if channel else "",
        "channel_label": (label if label is not None
                          else channel_label(channel)),
        "status": status,
        "error_detail": (error_detail or "")[:500],
        "sent_at": iso_now(),
    }
    if rec.get("watch_id") not in (None, ""):
        row["watch_id"] = rec.get("watch_id")
    if channel and channel.get("Id") not in (None, ""):
        row["channel_id"] = channel.get("Id")
    if http_status is not None:
        try:
            row["http_status"] = int(http_status)
        except (TypeError, ValueError):
            pass
    return row


def insert_notification_logs(logs_tid, rows):
    """Best-effort batched insert into NotificationLogs; never raises."""
    if not logs_tid or not rows:
        return True
    try:
        for i in range(0, len(rows), 50):
            chunk = rows[i:i + 50]
            st, out = nc("POST", f"/api/v2/tables/{logs_tid}/records", chunk)
            if st != 200:
                sys.stderr.write(f"notification log insert HTTP {st}: {str(out)[:200]}\n")
                return False
    except Exception as e:
        sys.stderr.write(f"notification log insert failed: {e}\n")
        return False
    return True


def delete_records(tid, ids):
    """Delete records via NocoDB v2 bulk endpoint; fallback to per-record path."""
    if not ids:
        return True
    try:
        st, out = nc("DELETE", f"/api/v2/tables/{tid}/records",
                     [{"Id": i} for i in ids])
        if st in (200, 204):
            return True
        if st >= 500:
            sys.stderr.write(f"delete_records HTTP {st}: {str(out)[:200]}\n")
            return False
    except Exception as e:
        sys.stderr.write(f"delete_records bulk failed: {e}\n")
    # Fallback for NocoDB variants that expect /records/{id}
    ok = True
    for rid in ids:
        try:
            st, out = nc("DELETE", f"/api/v2/tables/{tid}/records/{rid}")
            if st not in (200, 204):
                sys.stderr.write(f"delete record {rid} HTTP {st}\n")
                ok = False
        except Exception as e:
            sys.stderr.write(f"delete record {rid} failed: {e}\n")
            ok = False
    return ok


def cleanup_old_logs(logs_tid, retention_days=None):
    """Delete NotificationLogs older than LOG_RETENTION_DAYS (best effort)."""
    days = LOG_RETENTION_DAYS if retention_days is None else retention_days
    if not logs_tid or days <= 0:
        return 0
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                           time.gmtime(time.time() - days * 86400))
    try:
        st, rows = nc_list_all(logs_tid, fields="Id,sent_at")
    except Exception as e:
        sys.stderr.write(f"log cleanup read failed: {e}\n")
        return 0
    if st != 200:
        sys.stderr.write(f"log cleanup read HTTP {st}\n")
        return 0
    old_ids = [r.get("Id") for r in rows
               if r.get("Id") is not None
               and str(r.get("sent_at") or "")[:19] < cutoff
               and r.get("sent_at")]
    if not old_ids:
        return 0
    deleted = 0
    for i in range(0, len(old_ids), 100):
        chunk = old_ids[i:i + 100]
        if delete_records(logs_tid, chunk):
            deleted += len(chunk)
    return deleted


def send_pending_notifications(schema):
    """Send pending listings to every enabled channel of the owning account.

    Idempotency:
      1. per-channel ledger keys (ch:<id>:...) — a listing already delivered to
         channel A is never resent there, even if channel B failed and the row
         stays notified=false;
      2. channel dispatch returns sent / assumed_sent / failed /
         failed_permanent. Success is recorded in the ledger immediately;
         permanent 4xx config errors settle the channel without blind retries;
         retryable failures stay pending with a 5-minute log backoff;
      3. MAX_SEND_PER_TICK caps network attempts per tick; remaining channels
         are deferred to the next tick.

    Filters (ignored seller / keyword / listing, watch notify off) and accounts
    with no enabled channel are silenced (notified=true) and logged as skipped.
    """
    stats = {"sent": 0, "healed": 0, "silenced": 0, "deferred": 0,
             "patch_ok": True, "failed": 0}
    listings_tid = schema["listings"]
    settings_tid = schema["settings"]
    admin_id = int(schema.get("admin_id") or 0)

    st, wrows = nc_list_all(settings_tid, fields="Id,title,url,notify,owner_id")
    if st != 200:
        stats["patch_ok"] = False
        return stats
    watch_by_id = {}
    watch_by_owner_url = {}
    notify_by_title = {}
    for w in wrows:
        wid = w.get("Id")
        owner = _owner_or_admin(w.get("owner_id"), admin_id)
        entry = {"Id": wid, "owner_id": owner,
                 "title": w.get("title") or "",
                 "url": (w.get("url") or "").strip(),
                 "notify": bool(w.get("notify"))}
        if wid not in (None, ""):
            watch_by_id[str(wid)] = entry
        if entry["url"]:
            watch_by_owner_url[(owner, normalize_product_url(entry["url"]))] = entry
        notify_by_title[entry["title"]] = entry["notify"]

    ignored_sellers = load_ignored_sellers(schema["ignored_sellers"], admin_id)
    ignored_listings = load_ignored_listings(schema.get("ignored_listings"), admin_id)
    ignored_kw_by_watch = load_ignored_keywords(
        schema["ignored_keywords"], settings_tid, schema.get("kw_fk_col"))
    channels_by_owner = load_channels(schema.get("channels"), admin_id)
    logs_tid = schema.get("logs")

    st, rows = nc_list_all(
        listings_tid,
        fields="Id,title,price,condition,seller_name,seller_url,product_url,"
               "image_url,search_title,search_url,notified,skip_notify,"
               "owner_id,watch_id,listed_at,first_seen_at")
    if st != 200:
        stats["patch_ok"] = False
        return stats
    pending = [r for r in rows if not r.get("notified")]
    if not pending:
        return stats

    ledger = load_ledger()
    # Ledger keys of rows still pending in NocoDB must never be TTL-evicted.
    protected = set()
    for r in pending:
        owner = _owner_or_admin(r.get("owner_id"), admin_id)
        protected.update(ledger_keys(r))
        for ch in channels_by_owner.get(owner, []):
            protected.update(channel_ledger_keys(r, ch.get("Id"), owner))
            protected.add(channel_fail_key(r, ch.get("Id"), owner))
            protected.add(channel_perm_fail_key(r, ch.get("Id"), owner))

    send_attempts = 0
    batch = []
    log_rows = []

    def flush(force=False):
        if not batch or (not stats["patch_ok"] and not force):
            return
        if patch_listings(listings_tid, batch):
            del batch[:]
        else:
            stats["patch_ok"] = False

    def flush_logs():
        if not log_rows:
            return
        chunk = log_rows[:]
        del log_rows[:]
        insert_notification_logs(logs_tid, chunk)

    try:
        for rec in pending:
            rid = rec.get("Id")
            owner = _owner_or_admin(rec.get("owner_id"), admin_id)
            wid = rec.get("watch_id")
            watch = watch_by_id.get(str(wid)) if wid not in (None, "", 0, "0") else None
            if watch is None:
                watch = watch_by_owner_url.get(
                    (owner, normalize_product_url(rec.get("search_url") or "")))
            notify_on = watch["notify"] if watch else notify_by_title.get(
                rec.get("search_title") or "", True)
            channels = channels_by_owner.get(owner, [])

            seller = (rec.get("seller_name") or "").strip()
            title = (rec.get("title") or "").strip()
            kw_for_watch = ignored_kw_by_watch.get(
                str(watch["Id"]) if watch else str(wid or ""), set())
            norm_url = normalize_product_url(rec.get("product_url") or "")
            skip_reason = None
            mark_skip_flag = False
            if seller and seller in ignored_sellers.get(owner, set()):
                skip_reason, mark_skip_flag = "ignored_seller", True
            elif title_matches_keyword(title, kw_for_watch):
                skip_reason, mark_skip_flag = "ignored_keyword", True
            elif norm_url and norm_url in ignored_listings.get(owner, set()):
                skip_reason, mark_skip_flag = "ignored_listing", True
            elif not notify_on:
                skip_reason = "watch_notify_off"
            if skip_reason:
                b = {"Id": rid, "notified": True}
                if mark_skip_flag:
                    b["skip_notify"] = True
                batch.append(b)
                stats["silenced"] += 1
                log_rows.append(_log_row(owner, rec, None, "skipped",
                                         label=skip_reason))
                if len(batch) >= 25:
                    flush()
                if len(log_rows) >= 100:
                    flush_logs()
                continue

            if not channels:
                batch.append({"Id": rid, "notified": True})
                stats["silenced"] += 1
                log_rows.append(_log_row(owner, rec, None, "skipped",
                                         label="no_enabled_channel"))
                if len(batch) >= 25:
                    flush()
                if len(log_rows) >= 100:
                    flush_logs()
                continue

            delivered_ids = []
            all_settled = True
            deferred_this = False
            had_work = False
            perm_failed_any = False
            for ch in channels:
                cid = ch.get("Id")
                ctype = (ch.get("channel_type") or "").strip().lower()
                if is_channel_delivered(ledger, rec, ch, owner, admin_id):
                    delivered_ids.append(cid)
                    continue
                pf = channel_perm_fail_key(rec, cid, owner)
                if pf in ledger:
                    perm_failed_any = True
                    continue
                fk = channel_fail_key(rec, cid, owner)
                ft = ledger.get(fk)
                if ft and (time.time() - ft) < SEND_RETRY_BACKOFF_SECONDS:
                    all_settled = False
                    continue
                if send_attempts >= MAX_SEND_PER_TICK:
                    deferred_this = True
                    all_settled = False
                    break
                send_attempts += 1
                had_work = True
                try:
                    status, code, detail = dispatch_channel(ch, rec)
                except Exception as e:
                    status, code, detail = "failed", None, f"{type(e).__name__}: {e}"
                now_ts = time.time()
                if status in ("sent", "assumed_sent"):
                    for k in channel_ledger_keys(rec, cid, owner):
                        ledger[k] = now_ts
                    ledger.pop(fk, None)
                    delivered_ids.append(cid)
                    stats["sent"] += 1
                    log_rows.append(_log_row(owner, rec, ch, status, code, detail))
                    try:
                        save_ledger(ledger, protected)
                    except Exception as e:
                        sys.stderr.write(f"ledger snapshot failed: {e}\n")
                elif status == "failed_permanent":
                    ledger.pop(fk, None)
                    ledger[pf] = now_ts
                    perm_failed_any = True
                    stats["failed"] += 1
                    log_rows.append(_log_row(owner, rec, ch, "failed", code, detail))
                    try:
                        save_ledger(ledger, protected)
                    except Exception as e:
                        sys.stderr.write(f"ledger snapshot failed: {e}\n")
                else:
                    ledger[fk] = now_ts
                    all_settled = False
                    stats["failed"] += 1
                    log_rows.append(_log_row(owner, rec, ch, "failed", code, detail))
                    try:
                        save_ledger(ledger, protected)
                    except Exception as e:
                        sys.stderr.write(f"ledger snapshot failed: {e}\n")
                if ctype == "telegram":
                    time.sleep(SEND_INTERVAL_SECONDS)

            if deferred_this:
                stats["deferred"] += 1
                continue
            if all_settled:
                batch.append({"Id": rid, "notified": True})
                if not had_work and not perm_failed_any:
                    stats["healed"] += 1
                if len(batch) >= 25:
                    flush()
            if len(log_rows) >= 100:
                flush_logs()
    finally:
        try:
            save_ledger(ledger, protected, durable=True)
        except Exception as e:
            sys.stderr.write(f"ledger durable save failed: {e}\n")
        flush(force=True)
        flush_logs()

    return stats


# --------------------------------------------------------------------------- #
# Health
# --------------------------------------------------------------------------- #
def write_health(ok, error, extra=None):
    os.makedirs(DATA_DIR, exist_ok=True)
    h = {"last_run_epoch": int(time.time()), "ok": ok, "error": error or ""}
    if extra:
        h.update(extra)
    tmp = os.path.join(DATA_DIR, "health.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(h, f)
    os.replace(tmp, os.path.join(DATA_DIR, "health.json"))


# --------------------------------------------------------------------------- #
# Error alerting (Telegram)
# --------------------------------------------------------------------------- #
ALERT_STATE_PATH = os.path.join(DATA_DIR, "alert_state.json")


def _load_alert_state():
    try:
        with open(ALERT_STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"fail_streak": 0, "alerted": False}


def _save_alert_state(st):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = ALERT_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, ALERT_STATE_PATH)
    except Exception as e:
        sys.stderr.write(f"alert state write failed: {e}\n")


def alert_on_health(ok, err):
    """故障时发 Telegram 告警；恢复时发一条恢复通知。

    连续失败 ERROR_ALERT_AFTER 次才发（去抖），避免偶发单次失败刷屏；
    只在「进入故障」和「恢复」两个边沿各发一条，故障持续期间不重复发。
    告警本身失败绝不影响主循环（全部异常吞掉并写 stderr）。
    """
    try:
        st = _load_alert_state()
        if not ok:
            st["fail_streak"] = int(st.get("fail_streak", 0)) + 1
            if (st["fail_streak"] >= ERROR_ALERT_AFTER
                    and not st.get("alerted")):
                msg = (f"🚨 carousell-monitor 故障\n"
                       f"连续失败 {st['fail_streak']} 次\n"
                       f"错误: {err or '(none)'}\n"
                       f"容器将标记为 unhealthy")
                if tg("sendMessage", {"chat_id": TELEGRAM_CHAT_ID,
                                      "text": msg})[0] == 200:
                    st["alerted"] = True
                    st["last_error"] = err or ""
            _save_alert_state(st)
            return
        # ok == True
        if st.get("alerted"):
            msg = ("✅ carousell-monitor 已恢复\n"
                   f"故障持续 {st.get('fail_streak', 0)} 个 tick\n"
                   f"上次错误: {st.get('last_error') or '(none)'}")
            tg("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": msg})
        _save_alert_state({"fail_streak": 0, "alerted": False})
    except Exception as e:
        sys.stderr.write(f"alert_on_health failed: {e}\n")


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def run_tick(schema, seen, last_run):
    listings_tid = schema["listings"]
    settings_tid = schema["settings"]
    admin_id = int(schema.get("admin_id") or 0)
    failures = []
    new_total = 0
    skipped_rows = 0
    checked_ids = []
    watches = load_watches(settings_tid)
    now = time.time()

    for w in watches:
        wid = w.get("Id")
        owner = _owner_or_admin(w.get("owner_id"), admin_id)
        interval_min = w.get("check_interval_minutes") or DEFAULT_INTERVAL_MIN
        interval_sec = max(int(interval_min), 1) * 60
        if wid in last_run and (now - last_run[wid]) < interval_sec:
            continue

        try:
            listings = fetch_listings(w.get("url", ""))
        except Exception as e:
            failures.append(f"{w.get('title')}: {e}")
            # still advance so a hard-failing watch doesn't hammer every tick
            last_run[wid] = now
            time.sleep(FETCH_GAP_SECONDS)
            continue

        first_seed = not w.get("last_checked_at")
        fresh = []
        for l in listings:
            url = PRODUCT_URL_TMPL.format(listing_id=l["listing_id"])
            if (owner, normalize_product_url(url)) not in seen:
                fresh.append(l)

        # 首次 seed: 静默归档 (notified=True)；后续新商品: 待发 (notified=False)
        rows = [build_row(l, w, notified=first_seed, owner_id=owner)
                for l in fresh]
        if rows:
            _, skipped = insert_listings(listings_tid, rows)
            skipped_rows += skipped
            for l in fresh:
                url = PRODUCT_URL_TMPL.format(listing_id=l["listing_id"])
                seen.add((owner, normalize_product_url(url)))

        new_total += len(fresh)
        checked_ids.append(wid)
        last_run[wid] = now
        # 同一 tick 内逐条抓取 watch URL 之间的最小间隔（默认 1s，env FETCH_GAP_SECONDS 可调）
        time.sleep(FETCH_GAP_SECONDS)

    # 21 个 watch 的时间戳合并成 1 次批量 PATCH
    update_checked(settings_tid, checked_ids)

    # 归档完成后，统一发送待通知的记录（解耦：归档成功才通知）
    notif = send_pending_notifications(schema)

    # 只有失败占比达到阈值才算整轮故障；单个 watch 偶发软限流不报故障。
    # 阈值 1.0 = 全部 watch 失败才 ok=false（默认）；0.0 = 任何失败都算。
    n = len(watches)
    ratio = (len(failures) / n) if n else 0.0
    ok = ratio < FAILURE_RATIO_THRESHOLD if FAILURE_RATIO_THRESHOLD > 0 else True
    err = "; ".join(failures) if failures else ""
    if failures and ok:
        err = f"[partial {len(failures)}/{n}] " + err
    return ok, err, {
        "watch_count": n, "new_this_tick": new_total,
        "failed_watches": len(failures), "skipped_rows": skipped_rows,
        "sent": notif.get("sent", 0), "healed": notif.get("healed", 0),
        "silenced": notif.get("silenced", 0), "deferred": notif.get("deferred", 0),
        "failed_notifications": notif.get("failed", 0),
        "patch_ok": notif.get("patch_ok", True),
        "ledger_size": len(load_ledger())}


def main():
    if not NOCODB_TOKEN or not NOCODB_BASE_ID:
        missing = ", ".join(n for n, v in (("NOCODB_TOKEN", NOCODB_TOKEN),
                                          ("NOCODB_BASE_ID", NOCODB_BASE_ID))
                            if not v)
        sys.stderr.write(f"{missing} not set\n")
        write_health(False, f"{missing} not set")
        sys.exit(2)

    schema = bootstrap()
    seen = load_seen(schema["listings"], schema["admin_id"])
    last_run = {}
    last_log_cleanup = 0.0

    sys.stderr.write(
        f"ready: listings={schema['listings']} settings={schema['settings']} "
        f"ignored_sellers={schema['ignored_sellers']} "
        f"ignored_keywords={schema['ignored_keywords']} "
        f"users={schema['users']} channels={schema['channels']} "
        f"logs={schema['logs']} admin_id={schema['admin_id']} "
        f"seen={len(seen)}\n")

    while True:
        try:
            ok, err, extra = run_tick(schema, seen, last_run)
        except Exception as e:
            ok, err, extra = False, f"tick error: {e}", {}
        write_health(ok, err, extra)
        alert_on_health(ok, err)
        if time.time() - last_log_cleanup >= 6 * 3600:
            try:
                deleted = cleanup_old_logs(schema["logs"])
                if deleted:
                    sys.stderr.write(f"log cleanup deleted {deleted} rows\n")
            except Exception as e:
                sys.stderr.write(f"log cleanup failed: {e}\n")
            last_log_cleanup = time.time()
        time.sleep(TICK_SECONDS)

if __name__ == "__main__":
    main()
