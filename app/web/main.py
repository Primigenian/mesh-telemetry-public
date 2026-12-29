"""Web app: login, tiles, node detail, admin. Never touches the radio."""
import json
import os
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app import crypto, db
from app.web import auth

HERE = Path(__file__).parent


def _coord(name: str) -> float | None:
    v = os.environ.get(name, "").strip()
    return float(v) if v else None


# Optional. Unset = no night shading on charts and no "you are here" marker on the admin map.
SITE_LAT, SITE_LON = _coord("SITE_LAT"), _coord("SITE_LON")
if SITE_LAT is None or SITE_LON is None:
    SITE_LAT = SITE_LON = None
# Node pages can be opened by guests, so they only get whole degrees: enough for sunset times
# (a few minutes out at most), useless for finding the site.
ROUGH_LAT = None if SITE_LAT is None else round(SITE_LAT)
ROUGH_LON = None if SITE_LON is None else round(SITE_LON)
SITE_TITLE = os.environ.get("SITE_TITLE", "Mesh Telemetry")
TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
MIN_INTERVAL, MAX_INTERVAL = 5, 1440
PK_RE = re.compile(r"^[0-9a-f]{64}$")
RANGES = {"6h": 6 * 3600, "24h": 86400, "3d": 3 * 86400, "7d": 7 * 86400, "all": None}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
env = Environment(loader=FileSystemLoader(HERE / "templates"),
                  autoescape=select_autoescape(["html"]))

CLOCK_WARN_S = 300  # flag clocks more than 5 minutes out


def clock_text(offset: int | None) -> tuple[str, bool]:
    """Human description of a node's clock offset, and whether it needs attention."""
    if offset is None:
        return "not checked yet", False
    a = abs(offset)
    if a <= 60:
        return "in sync", False
    if a > 30 * 86400:
        when = datetime.fromtimestamp(db.now() + offset, TZ).strftime("%d %b %Y")
        return f"wrong: thinks it's {when}", True
    if a < 3600:
        amt = f"{round(a / 60)} min"
    elif a < 2 * 86400:
        amt = f"{a / 3600:.1f} h"
    else:
        amt = f"{round(a / 86400)} days"
    return f"{amt} {'fast' if offset > 0 else 'slow'}", a > CLOCK_WARN_S


env.globals["clock_text"] = clock_text

db.init()


def conn():
    return db.connect()


# ------------------------------------------------------------------ helpers
@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    h = resp.headers
    if not request.url.path.startswith("/static/"):
        h["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: https://tile.openstreetmap.org; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "same-origin"
    h["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
    if not request.url.path.startswith("/static/"):
        h["Cache-Control"] = "no-store"
    if auth.COOKIE_SECURE:
        h["Strict-Transport-Security"] = "max-age=31536000"
    return resp


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def render(name: str, request: Request, sess=None, status=200, **ctx) -> HTMLResponse:
    tpl = env.get_template(name)
    html = tpl.render(request=request, sess=sess, title=SITE_TITLE, **ctx)
    return HTMLResponse(html, status_code=status)


def get_session(request: Request, c):
    return auth.load_session(c, request.cookies.get(auth.COOKIE_NAME))


def require(request: Request, c, admin=False):
    s = get_session(request, c)
    if s is None:
        raise HTTPException(401)
    if admin and not s.is_admin:
        raise HTTPException(403)
    return s


def check_csrf(sess, token: str | None):
    if not token or token != sess.csrf:
        raise HTTPException(403, "Bad form token - reload the page and try again")


def visible_pubkeys(c, sess) -> set[str] | None:
    """None = everything (admin)."""
    if sess.is_admin:
        return None
    rows = c.execute("SELECT pubkey FROM guest_code_nodes WHERE code_id=?", (sess.code_id,)).fetchall()
    return {r["pubkey"] for r in rows}


def can_view(c, sess, pk: str) -> bool:
    vis = visible_pubkeys(c, sess)
    return vis is None or pk in vis


GUEST_MIN_INTERVAL = 15       # managing guests can't poll more often than this (minutes)
GUEST_POLL_GAP = 15 * 60      # ... or press "Poll now" more than once per 15 minutes


def can_manage(c, sess, pk: str) -> bool:
    if sess.is_admin:
        return True
    r = c.execute("SELECT manage FROM guest_code_nodes WHERE code_id=? AND pubkey=?",
                  (sess.code_id, pk)).fetchone()
    return bool(r and r["manage"])


def who_is(c, sess) -> str:
    if sess.is_admin:
        return "Admin"
    g = c.execute("SELECT label FROM guest_codes WHERE id=?", (sess.code_id,)).fetchone()
    return f"Guest: {g['label']}" if g else "Guest"


def log_change(c, sess, pk: str, what: str):
    c.execute("INSERT INTO node_changes(pubkey,ts,who,what) VALUES(?,?,?,?)",
              (pk, db.now(), who_is(c, sess), what[:300]))


def back_to(url: str):
    return RedirectResponse(url, status_code=303)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 401:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "login required"}, status_code=401)
        return back_to("/login")
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    return render("error.html", request, status=exc.status_code, code=exc.status_code, detail=exc.detail)


# ------------------------------------------------------------------ login / logout
def set_cookie(resp, token: str, lifetime: int, remember: bool):
    resp.set_cookie(auth.COOKIE_NAME, token, max_age=lifetime if remember else None,
                    httponly=True, secure=auth.COOKIE_SECURE, samesite="lax", path="/")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    c = conn()
    if get_session(request, c):
        return back_to("/")
    return render("login.html", request, admin_ready=auth.admin_configured(c))


def _login_fail(request, c, kind, msg):
    auth.record_failure(c, client_ip(request), kind)
    return render("login.html", request, status=401, admin_ready=auth.admin_configured(c),
                  **{f"{kind}_error": msg})


def clear_pending(resp):
    resp.delete_cookie(auth.PENDING_COOKIE, path="/", secure=auth.COOKIE_SECURE, httponly=True)


def _code_page(request, status=200, error=None):
    return render("login_code.html", request, status=status, error=error)


# Admin sign-in is two pages: username + password, then the authenticator code on its own.
# With no password box beside it, browsers and password managers treat the code as a code.
@app.post("/login/admin")
def login_admin(request: Request, username: str = Form(""), password: str = Form(""),
                remember: str = Form("")):
    c = conn()
    ip = client_ip(request)
    if auth.too_many_failures(c, ip):
        return render("login.html", request, status=429, admin_ready=auth.admin_configured(c),
                      admin_error="Too many attempts. Wait 15 minutes.")
    if not auth.check_password(c, username[:100], password[:200]):
        return _login_fail(request, c, "admin", "Username or password not right.")
    token = auth.start_pending(c, bool(remember))
    resp = back_to("/login/code")
    resp.set_cookie(auth.PENDING_COOKIE, token, max_age=auth.PENDING_LIFETIME, httponly=True,
                    secure=auth.COOKIE_SECURE, samesite="lax", path="/")
    return resp


@app.get("/login/code", response_class=HTMLResponse)
def login_code_page(request: Request):
    c = conn()
    if get_session(request, c):
        return back_to("/")
    if auth.load_pending(c, request.cookies.get(auth.PENDING_COOKIE)) is None:
        return back_to("/login")
    return _code_page(request)


@app.post("/login/code")
def login_code(request: Request, code: str = Form("")):
    c = conn()
    ip = client_ip(request)
    if auth.too_many_failures(c, ip):
        return _code_page(request, 429, "Too many attempts. Wait 15 minutes.")
    pending = auth.load_pending(c, request.cookies.get(auth.PENDING_COOKIE))
    if pending is None:                           # expired, used, or too many wrong codes
        resp = back_to("/login")
        clear_pending(resp)
        return resp
    if not auth.check_totp(c, code[:20]):
        auth.record_failure(c, ip, "admin")
        auth.fail_pending(c, pending)
        return _code_page(request, 401, "That code isn't right. Wait for the next one and try again.")
    if not auth.finish_pending(c, pending):       # someone already used this sign-in
        return back_to("/login")
    remember = bool(pending["remember"])
    token, life = auth.create_session(c, "admin", remember, ip, request.headers.get("user-agent", ""))
    resp = back_to("/")
    clear_pending(resp)
    set_cookie(resp, token, life, remember)
    return resp


@app.post("/login/guest")
def login_guest(request: Request, guest_code: str = Form(""), remember: str = Form("")):
    c = conn()
    ip = client_ip(request)
    if auth.too_many_failures(c, ip):
        return render("login.html", request, status=429, admin_ready=auth.admin_configured(c),
                      guest_error="Too many attempts. Wait 15 minutes.")
    code_id = auth.check_guest_code(c, guest_code[:40])
    if code_id is None:
        return _login_fail(request, c, "guest", "That code isn't valid.")
    token, life = auth.create_session(c, "guest", bool(remember), ip,
                                      request.headers.get("user-agent", ""), code_id=code_id)
    resp = back_to("/")
    set_cookie(resp, token, life, bool(remember))
    return resp


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    c = conn()
    s = get_session(request, c)
    if s:
        check_csrf(s, csrf)
        auth.delete_session(c, s.token_hash)
    resp = back_to("/login")
    resp.delete_cookie(auth.COOKIE_NAME, path="/", secure=auth.COOKIE_SECURE, httponly=True)
    return resp


# ------------------------------------------------------------------ pages
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    c = conn()
    s = get_session(request, c)
    if s is None:
        return back_to("/login")
    label = None
    if not s.is_admin:
        g = c.execute("SELECT label FROM guest_codes WHERE id=?", (s.code_id,)).fetchone()
        label = g["label"] if g else None
    return render("dashboard.html", request, s, guest_label=label)


@app.get("/node/{pk}", response_class=HTMLResponse)
def node_page(request: Request, pk: str):
    c = conn()
    s = get_session(request, c)
    if s is None:
        return back_to("/login")
    pk = pk.lower()
    if not PK_RE.match(pk) or not can_view(c, s, pk):
        raise HTTPException(404, "Node not found")
    n = c.execute("SELECT * FROM nodes WHERE pubkey=?", (pk,)).fetchone()
    if n is None:
        raise HTTPException(404, "Node not found")
    q = "SELECT * FROM notes WHERE pubkey=?" + ("" if s.is_admin else " AND public=1") + " ORDER BY ts DESC"
    notes = c.execute(q, (pk,)).fetchall()
    manage = can_manage(c, s, pk)
    repeaters, changes = [], []
    routing = routing_info(c, n)
    if manage:
        repeaters = c.execute("SELECT pubkey, COALESCE(alias,name,substr(pubkey,1,8)) AS nm FROM nodes "
                              "WHERE type IN (2,3) AND pubkey!=? ORDER BY nm", (pk,)).fetchall()
        changes = c.execute("SELECT * FROM node_changes WHERE pubkey=? ORDER BY ts DESC LIMIT 15",
                            (pk,)).fetchall()
    collector = json.loads(db.get_setting(c, "collector") or "{}")
    static = routing["mode"] == "static"
    poll_wait = 0
    if manage and not s.is_admin and n["last_manual_poll"]:
        poll_wait = max(0, n["last_manual_poll"] + GUEST_POLL_GAP - db.now())
    return render("node.html", request, s, node=n, notes=notes, types=db.NODE_TYPES,
                  lat=ROUGH_LAT, lon=ROUGH_LON, routing=routing, repeaters=repeaters, manage=manage,
                  changes=changes, poll_wait=poll_wait, min_iv=GUEST_MIN_INTERVAL if not s.is_admin else MIN_INTERVAL,
                  max_iv=MAX_INTERVAL, hash_size=collector.get("path_hash_size") or 1,
                  static_sel=hop_selectors(n["static_path"] if static else None, repeaters),
                  backup_sel=hop_selectors(n["static_path2"] if static else None, repeaters))


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, add: str = "", made: int = 0):
    c = conn()
    s = get_session(request, c)
    if s is None:
        return back_to("/login")
    if not s.is_admin:
        raise HTTPException(403)
    return render_admin(request, c, s, add=add, made=made)


def render_admin(request, c, s, **extra):
    collector = json.loads(db.get_setting(c, "collector") or "{}")
    stale = (not collector) or db.now() - collector.get("ts", 0) > 60
    radios = c.execute("SELECT * FROM radios ORDER BY ok DESC, path").fetchall()
    monitored = c.execute("SELECT * FROM nodes WHERE monitored=1 ORDER BY COALESCE(alias,name)").fetchall()
    addable = c.execute(
        "SELECT pubkey,name,type,last_heard,last_snr FROM nodes WHERE monitored=0 "
        "ORDER BY (type IN (2,3,4)) DESC, last_heard DESC LIMIT 300").fetchall()
    codes = []
    for g in c.execute("SELECT g.*, (SELECT COUNT(*) FROM sessions x WHERE x.code_id=g.id AND x.expires>?) "
                       "AS devices FROM guest_codes g WHERE revoked=0 ORDER BY created DESC",
                       (db.now(),)).fetchall():
        d = dict(g)
        d["code"] = crypto.decrypt(g["code_enc"]) if g["code_enc"] else None
        codes.append(d)
    code_nodes = {}
    for r in c.execute("SELECT g.code_id, g.manage, n.pubkey, COALESCE(n.alias,n.name,substr(n.pubkey,1,8)) AS nm "
                       "FROM guest_code_nodes g JOIN nodes n ON n.pubkey=g.pubkey").fetchall():
        code_nodes.setdefault(r["code_id"], []).append(r)
    sessions = c.execute("SELECT s.*, g.label FROM sessions s LEFT JOIN guest_codes g ON g.id=s.code_id "
                         "WHERE s.expires>? ORDER BY s.last_seen DESC", (db.now(),)).fetchall()
    cmds = c.execute("SELECT * FROM commands ORDER BY id DESC LIMIT 5").fetchall()
    return render("admin.html", request, s, collector=collector, stale=stale, radios=radios,
                  active_radio=db.get_setting(c, "active_radio"), monitored=monitored,
                  addable=addable, codes=codes, code_nodes=code_nodes, sessions=sessions,
                  cmds=cmds, types=db.NODE_TYPES, min_iv=MIN_INTERVAL, max_iv=MAX_INTERVAL,
                  now=db.now(), **extra)



# ------------------------------------------------------------------ routes / paths
HEX_RE = re.compile(r"^[0-9a-f]*$")


def resolve_hops(c, path_hex: str | None, size: int | None, cache: dict) -> list[dict]:
    """Split a path into hops and match each hop's key prefix to a known node name."""
    if path_hex is None or not size:
        return []
    out = []
    for i in range(0, len(path_hex), 2 * size):
        h = path_hex[i:i + 2 * size]
        if h not in cache:
            rows = c.execute("SELECT pubkey, COALESCE(alias,name) AS nm, type FROM nodes WHERE pubkey LIKE ?",
                             (h + "%",)).fetchall()
            rpt = [r for r in rows if r["type"] in (2, 3)] or rows
            if len(rpt) == 1:
                cache[h] = {"hex": h, "name": rpt[0]["nm"] or h, "pubkey": rpt[0]["pubkey"]}
            elif rpt:
                cache[h] = {"hex": h, "name": " / ".join((r["nm"] or "?") for r in rpt[:3]) + "?",
                            "ambiguous": True}
            else:
                cache[h] = {"hex": h, "name": None}
        out.append(cache[h])
    return out


def route_label(route, hops) -> str:
    if route is None:
        return "—"
    names = [h["name"] or h["hex"] for h in hops]
    if route == "flood":
        return "Flood" + (": " + " → ".join(names) if names else "")
    word = {"static": "Static", "backup": "Backup"}.get(route, "Direct")
    if not names:
        return word + ": straight to node (no repeaters)"
    return word + ": " + " → ".join(names)


def route_stats(c, pk: str, since: int) -> list[dict]:
    """Per distinct path: attempts, successes, share of successful polls, avg SNR, last used."""
    rows = c.execute(
        "SELECT COALESCE(path_hex,'~') AS p, hash_size AS sz, COUNT(*) AS tries, SUM(ok) AS ok, "
        "MAX(CASE WHEN ok=1 THEN ts END) AS last_ok, MAX(ts) AS last_try, "
        "GROUP_CONCAT(DISTINCT route) AS routes "
        "FROM polls WHERE pubkey=? AND ts>=? AND source='poll' AND route IS NOT NULL "
        "GROUP BY COALESCE(path_hex,'~'), hash_size", (pk, since)).fetchall()
    snr = {(r["p"], r["sz"]): r for r in c.execute(
        "SELECT COALESCE(path_hex,'~') AS p, hash_size AS sz, AVG(snr_pc) AS a, AVG(snr_rpt) AS b "
        "FROM readings WHERE pubkey=? AND ts>=? AND route IS NOT NULL "
        "GROUP BY COALESCE(path_hex,'~'), hash_size", (pk, since)).fetchall()}
    total_ok = sum(r["ok"] or 0 for r in rows) or 1
    cache, out = {}, []
    for r in rows:
        path = None if r["p"] == "~" else r["p"]
        hops = resolve_hops(c, path, r["sz"], cache)
        routes = set((r["routes"] or "").split(","))
        kind = ("static" if "static" in routes else "backup" if "backup" in routes else
                "flood" if path is None or routes == {"flood"} else "direct")
        s2 = snr.get((r["p"], r["sz"]))
        out.append({
            "path": path, "size": r["sz"], "hops": hops, "hop_count": len(hops) if path is not None else None,
            "label": ("Flood, no reply" if path is None else
                      route_label(kind if kind in ("static", "backup") else "direct", hops)),
            "kind": kind, "tries": r["tries"], "ok": r["ok"] or 0,
            "success": round(100 * (r["ok"] or 0) / r["tries"]) if r["tries"] else 0,
            "share": round(100 * (r["ok"] or 0) / total_ok),
            "snr_pc": round(s2["a"], 1) if s2 and s2["a"] is not None else None,
            "snr_rpt": round(s2["b"], 1) if s2 and s2["b"] is not None else None,
            "last": r["last_ok"] or r["last_try"],
        })
    out.sort(key=lambda x: (-x["ok"], -x["tries"]))
    return out


def _static_hops(c, csv: str | None, cache: dict) -> list[dict]:
    hops = []
    for h in (csv or "").split(","):
        if h:
            hops.extend(resolve_hops(c, h, len(h) // 2, cache))
    return hops


def routing_info(c, n) -> dict:
    mode = n["route_mode"] or "auto"
    cache = {}
    hops = _static_hops(c, n["static_path"], cache) if mode == "static" else []
    has_backup = mode == "static" and n["static_path2"] is not None
    backup = _static_hops(c, n["static_path2"], cache) if has_backup else []
    label = {"auto": "Auto: learns a path, floods if it fails", "flood": "Always flood",
             "static": "Static path" + (" + backup" if has_backup else "")}.get(mode, mode)
    return {"mode": mode, "hops": hops, "has_backup": has_backup, "backup": backup, "label": label}


def hop_selectors(csv: str | None, repeaters, slots: int = 4) -> list[dict]:
    cur = [h for h in (csv or "").split(",") if h]
    out = []
    for i in range(max(slots, len(cur))):
        v = cur[i] if i < len(cur) else ""
        m = [r["pubkey"] for r in repeaters if v and r["pubkey"].startswith(v)]
        out.append({"value": v, "match": m[0] if len(m) == 1 else None})
    return out

# ------------------------------------------------------------------ JSON API (read)
def last_sensor_values(c, pk):
    rows = c.execute(
        "SELECT kind, channel, value, MAX(ts) AS ts FROM sensors WHERE pubkey=? AND ts>? "
        "GROUP BY kind, channel", (pk, db.now() - 2 * 86400)).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/tiles")
def api_tiles(request: Request):
    c = conn()
    s = require(request, c)
    vis = visible_pubkeys(c, s)
    if vis is None:
        rows = c.execute("SELECT * FROM nodes WHERE monitored=1").fetchall()
    else:
        marks = ",".join("?" * len(vis)) or "''"
        rows = c.execute(f"SELECT * FROM nodes WHERE pubkey IN ({marks})", tuple(vis)).fetchall()
    since = db.now() - 86400
    tiles = []
    for n in rows:
        pk = n["pubkey"]
        last = c.execute("SELECT ts,bat_v,snr_pc,snr_rpt,uptime_s FROM readings WHERE pubkey=? "
                         "ORDER BY ts DESC LIMIT 1", (pk,)).fetchone()
        spark = c.execute("SELECT ts,bat_v FROM readings WHERE pubkey=? AND ts>? AND bat_v IS NOT NULL "
                          "ORDER BY ts", (pk, since)).fetchall()
        last_poll = c.execute("SELECT ok, final FROM polls WHERE pubkey=? ORDER BY ts DESC LIMIT 1",
                              (pk,)).fetchone()
        tile = {
            "pubkey": pk, "name": n["alias"] or n["name"] or pk[:8], "type": db.NODE_TYPES.get(n["type"] or 0),
            "state": n["state"] if n["monitored"] else "not monitored",
            "paused_reason": n["paused_reason"], "last_heard": n["last_heard"],
            "last_success": n["last_success_at"],
            "last": dict(last) if last else None,
            "missed_last": bool(last_poll and not last_poll["ok"]),
            "retrying": (n["attempt"] or 0) > 0,
            "sensors": last_sensor_values(c, pk),
            "route_mode": n["route_mode"] or "auto",
            "manage": (not s.is_admin) and can_manage(c, s, pk),
            "clock_warn": clock_text(n["clock_offset_s"])[1] and (n["clock_checked_at"] or 0) > db.now() - 7 * 86400,
            "spark": [[r["ts"], r["bat_v"]] for r in spark],
        }
        if s.is_admin:
            tile.update(interval=n["poll_interval"], last_error=n["last_error"],
                        heard_again=bool(n["heard_again"]))
        tiles.append(tile)
    tiles.sort(key=lambda t: (t["state"] != "active", t["name"].lower()))
    out = {"tiles": tiles, "now": db.now()}
    if s.is_admin:
        days = 7
        nearby = c.execute(
            "SELECT pubkey,name,type,last_heard,last_snr,last_rssi,last_path_len FROM nodes "
            "WHERE monitored=0 AND last_heard>? ORDER BY last_heard DESC LIMIT 200",
            (db.now() - days * 86400,)).fetchall()
        out["nearby"] = [dict(r, type=db.NODE_TYPES.get(r["type"] or 0)) for r in nearby]
        out["collector"] = json.loads(db.get_setting(c, "collector") or "{}")
    return out


@app.get("/api/node/{pk}")
def api_node(request: Request, pk: str, range: str = "24h"):
    c = conn()
    s = require(request, c)
    pk = pk.lower()
    if not PK_RE.match(pk) or not can_view(c, s, pk):
        raise HTTPException(404, "not found")
    span = RANGES.get(range, 86400)
    since = 0 if span is None else db.now() - span
    rd = c.execute(
        "SELECT ts,bat_v,uptime_s,snr_pc,rssi_pc,snr_rpt,rssi_rpt,noise_floor,nb_recv,nb_sent,"
        "airtime_s,rx_airtime_s,tx_queue,recv_errors,route,path_hex FROM readings WHERE pubkey=? AND ts>=? ORDER BY ts",
        (pk, since)).fetchall()
    cols = rd[0].keys() if rd else []
    sensors = {}
    for r in c.execute("SELECT ts,kind,channel,value FROM sensors WHERE pubkey=? AND ts>=? "
                       "AND value IS NOT NULL ORDER BY ts", (pk, since)).fetchall():
        sensors.setdefault(f"{r['kind']}|{r['channel']}", []).append([r["ts"], r["value"]])
    counts = c.execute("SELECT SUM(ok) AS ok, SUM(final) AS missed FROM polls WHERE pubkey=? AND ts>=?",
                       (pk, since)).fetchone()
    recent = c.execute("SELECT ts,attempt,ok,final,error,route,path_hex,hash_size FROM polls "
                       "WHERE pubkey=? AND source='poll' ORDER BY ts DESC LIMIT 25", (pk,)).fetchall()
    cache = {}
    recent = [dict(r, route_label=route_label(r["route"], resolve_hops(c, r["path_hex"], r["hash_size"], cache)))
              for r in recent]
    adverts = c.execute("SELECT ts,snr,rssi,path_len FROM adverts WHERE pubkey=? AND ts>=? ORDER BY ts",
                        (pk, since)).fetchall()
    n = c.execute("SELECT * FROM nodes WHERE pubkey=?", (pk,)).fetchone()
    node = {"name": n["alias"] or n["name"], "type": db.NODE_TYPES.get(n["type"] or 0),
            "state": n["state"], "monitored": bool(n["monitored"]), "paused_reason": n["paused_reason"],
            "last_heard": n["last_heard"], "interval": n["poll_interval"]}
    return {
        "node": node,
        "columns": list(cols),
        "rows": [list(r) for r in rd],
        "sensors": sensors,
        "adverts": [list(r) for r in adverts],
        "readings": counts["ok"] or 0, "missed": counts["missed"] or 0,
        "polls": [{k: v for k, v in r.items() if k not in ("path_hex", "hash_size")} for r in recent],
        "routing": routing_info(c, n),
        "routes": route_stats(c, pk, since),
        "now": db.now(),
    }


# ------------------------------------------------------------------ admin actions
def _admin(request, csrf):
    c = conn()
    s = require(request, c, admin=True)
    check_csrf(s, csrf)
    return c, s


def _manager(request, csrf, pk):
    """Admin, or a guest whose code may manage this node."""
    c = conn()
    s = require(request, c)
    check_csrf(s, csrf)
    pk = pk.lower()
    if not PK_RE.match(pk) or not can_manage(c, s, pk):
        raise HTTPException(403)
    return c, s, pk


def _interval(v, sess=None) -> int:
    try:
        v = int(v)
    except (TypeError, ValueError):
        v = 30
    low = MIN_INTERVAL if sess is None or sess.is_admin else GUEST_MIN_INTERVAL
    return max(low, min(MAX_INTERVAL, v))


@app.post("/admin/monitor")
def admin_monitor(request: Request, csrf: str = Form(""), pubkey: str = Form(""),
                  node_secret: str = Form(""), interval: int = Form(30), alias: str = Form("")):
    c, s = _admin(request, csrf)
    pk = pubkey.strip().lower()
    if not PK_RE.match(pk):
        raise HTTPException(400, "Public key must be 64 hex characters")
    ts = db.now()
    c.execute("INSERT OR IGNORE INTO nodes(pubkey,type,first_heard) VALUES(?,2,?)", (pk, ts))
    c.execute(
        "UPDATE nodes SET monitored=1, monitored_since=?, state='active', paused_reason=NULL, "
        "paused_at=NULL, heard_again=0, attempt=0, poll_interval=?, password_enc=?, last_login_at=NULL, "
        "alias=COALESCE(NULLIF(?,''),alias), next_poll_at=? WHERE pubkey=?",
        (ts, _interval(interval), crypto.encrypt(node_secret[:64]), alias.strip()[:40], ts, pk))
    return back_to("/admin#monitored")


@app.post("/admin/node/{pk}/update")
def admin_node_update(request: Request, pk: str, csrf: str = Form(""), interval: int = Form(30),
                      alias: str = Form(""), node_secret: str = Form(""), change_secret: str = Form(""),
                      next: str = Form("")):
    c, s, pk = _manager(request, csrf, pk)
    old = c.execute("SELECT poll_interval, alias FROM nodes WHERE pubkey=?", (pk,)).fetchone()
    iv, al = _interval(interval, s), alias.strip()[:40] or None
    c.execute("UPDATE nodes SET poll_interval=?, alias=? WHERE pubkey=?", (iv, al, pk))
    if old and old["poll_interval"] != iv:
        log_change(c, s, pk, f"Poll interval {old['poll_interval']} → {iv} min")
    if old and (old["alias"] or None) != al:
        log_change(c, s, pk, f"Tile name → {al or '(advertised name)'}")
    if change_secret:
        c.execute("UPDATE nodes SET password_enc=?, last_login_at=NULL WHERE pubkey=?",
                  (crypto.encrypt(node_secret[:64]), pk))
        log_change(c, s, pk, "Repeater access key changed")
    return back_to(f"/node/{pk}#manage" if next == "node" or not s.is_admin else "/admin#monitored")


def _hops_from(values) -> list[str]:
    hops = []
    for h in values:
        h = (h or "").strip().lower()
        if not h:
            continue
        if not HEX_RE.match(h) or len(h) < 2 or len(h) > 64:
            raise HTTPException(400, "Each hop must be a repeater or a hex key prefix")
        hops.append(h)
    if len(hops) > 8:
        raise HTTPException(400, "At most 8 hops")
    return hops


def _path_text(c, hops: list[str]) -> str:
    if not hops:
        return "straight to node"
    cache = {}
    return " → ".join((resolve_hops(c, h, len(h) // 2, cache) or [{"name": h}])[0]["name"] or h for h in hops)


@app.post("/admin/node/{pk}/route")
async def admin_node_route(request: Request, pk: str):
    form = await request.form()
    c, s, pk = _manager(request, form.get("csrf"), pk)
    n = c.execute("SELECT route_mode, static_path, static_path2 FROM nodes WHERE pubkey=?", (pk,)).fetchone()
    if n is None:
        raise HTTPException(404)
    mode = form.get("mode", "static")
    if mode not in ("auto", "flood", "static"):
        raise HTTPException(400, "Unknown routing mode")
    if not s.is_admin and mode != "static":
        raise HTTPException(403, "Guests can only set static paths")
    primary, backup = n["static_path"], n["static_path2"]
    if form.get("use_path") is not None:          # "Use this path" / "Use as backup" from the stats table
        path = (form.get("use_path") or "").lower()
        size = int(form.get("size") or 1)
        if not HEX_RE.match(path) or len(path) % (2 * size) or len(path) > 2 * size * 16:
            raise HTTPException(400, "Bad path")
        hops = [path[i:i + 2 * size] for i in range(0, len(path), 2 * size)]
        if form.get("target") == "backup":
            backup = ",".join(hops)
            if n["route_mode"] != "static" or primary is None:
                raise HTTPException(400, "Set a primary static path first")
            what = f"Backup path → {_path_text(c, hops)}"
        else:
            primary = ",".join(hops)
            if n["route_mode"] != "static":
                backup = None
            what = f"Static path → {_path_text(c, hops)}"
        mode = "static"
    elif mode == "static":
        p_hops = _hops_from(form.getlist("hop"))
        primary = ",".join(p_hops)
        b_hops = _hops_from(form.getlist("hop2"))
        backup = ",".join(b_hops) if form.get("use_backup") else None
        what = f"Static path → {_path_text(c, p_hops)}" + (
            f"; backup → {_path_text(c, b_hops)}" if backup is not None else "; no backup")
    else:
        primary = backup = None
        what = {"auto": "Routing → Auto", "flood": "Routing → Always flood"}[mode]
    c.execute("UPDATE nodes SET route_mode=?, static_path=?, static_path2=?, route_dirty=1, attempt=0 "
              "WHERE pubkey=?", (mode, primary if mode == "static" else None,
                                 backup if mode == "static" else None, pk))
    log_change(c, s, pk, what)
    return back_to(f"/node/{pk}#routing")


@app.post("/admin/node/{pk}/do/{action}")
def admin_node_action(request: Request, pk: str, action: str, csrf: str = Form(""), next: str = Form("")):
    if action == "poll-now":
        c, s, pk = _manager(request, csrf, pk)
    else:
        c, s = _admin(request, csrf)
        pk = pk.lower()
    ts = db.now()
    if action == "poll-now" and not s.is_admin:
        last = c.execute("SELECT last_manual_poll FROM nodes WHERE pubkey=?", (pk,)).fetchone()
        if last and last["last_manual_poll"] and ts - last["last_manual_poll"] < GUEST_POLL_GAP:
            raise HTTPException(429, "Poll now can be used once every 15 minutes")
        c.execute("UPDATE nodes SET last_manual_poll=? WHERE pubkey=?", (ts, pk))
        log_change(c, s, pk, "Poll now")
    if action == "resume":
        c.execute("UPDATE nodes SET state='active', paused_reason=NULL, paused_at=NULL, heard_again=0, "
                  "monitored_since=?, attempt=0, next_poll_at=? WHERE pubkey=?", (ts, ts, pk))
    elif action == "poll-now":
        c.execute("UPDATE nodes SET attempt=0, next_poll_at=? WHERE pubkey=? AND state='active'", (ts, pk))
    elif action == "fw-check":
        c.execute("UPDATE nodes SET fw_checked_at=NULL WHERE pubkey=?", (pk,))
    elif action == "unmonitor":
        c.execute("UPDATE nodes SET monitored=0, attempt=0, next_poll_at=NULL WHERE pubkey=?", (pk,))
    else:
        raise HTTPException(404)
    return back_to(f"/node/{pk}" if next == "node" or not s.is_admin else "/admin#monitored")


@app.post("/admin/node/{pk}/note")
def admin_note(request: Request, pk: str, csrf: str = Form(""), text: str = Form(""),
               public: str = Form("")):
    c, s, pk = _manager(request, csrf, pk)
    if text.strip():
        # A managing guest's notes are always visible to the node's guests (and admin).
        c.execute("INSERT INTO notes(pubkey,ts,text,public,code_id) VALUES(?,?,?,?,?)",
                  (pk, db.now(), text.strip()[:2000], 1 if not s.is_admin else int(bool(public)),
                   None if s.is_admin else s.code_id))
    return back_to(f"/node/{pk}#notes")


@app.post("/admin/note/{note_id}/delete")
def admin_note_delete(request: Request, note_id: int, csrf: str = Form("")):
    c = conn()
    s = require(request, c)
    check_csrf(s, csrf)
    r = c.execute("SELECT pubkey, code_id FROM notes WHERE id=?", (note_id,)).fetchone()
    if r is None:
        return back_to("/")
    # Admin can delete any note; a managing guest only notes written with their own code.
    if not s.is_admin and not (r["code_id"] == s.code_id and can_manage(c, s, r["pubkey"])):
        raise HTTPException(403)
    c.execute("DELETE FROM notes WHERE id=?", (note_id,))
    return back_to(f"/node/{r['pubkey']}#notes")


def _set_code_nodes(c, code_id, pubkeys, manage=()):
    """Which nodes a code can see, and which of those it may manage (manage implies see)."""
    manage = {m.lower() for m in manage if PK_RE.match(m.lower())}
    see = {p.lower() for p in pubkeys if PK_RE.match(p.lower())} | manage
    c.execute("DELETE FROM guest_code_nodes WHERE code_id=?", (code_id,))
    for pk in see:
        c.execute("INSERT INTO guest_code_nodes(code_id,pubkey,manage) VALUES(?,?,?)",
                  (code_id, pk, int(pk in manage)))


@app.post("/admin/guest")
async def admin_guest_create(request: Request):
    form = await request.form()
    c, s = _admin(request, form.get("csrf"))
    label = (form.get("label") or "").strip()[:60] or "Guest"
    code = crypto.new_guest_code()
    cur = c.execute("INSERT INTO guest_codes(label,code_hash,code_enc,created) VALUES(?,?,?,?)",
                    (label, crypto.keyed_hash(code), crypto.encrypt(code), db.now()))
    _set_code_nodes(c, cur.lastrowid, form.getlist("nodes"), form.getlist("manage"))
    return back_to(f"/admin?made={cur.lastrowid}#code-{cur.lastrowid}")


@app.post("/admin/guest/{code_id}/nodes")
async def admin_guest_nodes(request: Request, code_id: int):
    form = await request.form()
    c, s = _admin(request, form.get("csrf"))
    _set_code_nodes(c, code_id, form.getlist("nodes"), form.getlist("manage"))
    return back_to("/admin#guests")


@app.post("/admin/guest/{code_id}/regenerate")
def admin_guest_regen(request: Request, code_id: int, csrf: str = Form("")):
    c, s = _admin(request, csrf)
    g = c.execute("SELECT label FROM guest_codes WHERE id=? AND revoked=0", (code_id,)).fetchone()
    if g is None:
        raise HTTPException(404)
    code = crypto.new_guest_code()
    c.execute("UPDATE guest_codes SET code_hash=?, code_enc=? WHERE id=?",
              (crypto.keyed_hash(code), crypto.encrypt(code), code_id))
    c.execute("DELETE FROM sessions WHERE code_id=?", (code_id,))
    return back_to(f"/admin?made={code_id}#code-{code_id}")


@app.post("/admin/guest/{code_id}/revoke")
def admin_guest_revoke(request: Request, code_id: int, csrf: str = Form("")):
    c, s = _admin(request, csrf)
    c.execute("UPDATE guest_codes SET revoked=1 WHERE id=?", (code_id,))
    c.execute("DELETE FROM sessions WHERE code_id=?", (code_id,))
    return back_to("/admin#guests")


@app.post("/admin/session/{th}/revoke")
def admin_session_revoke(request: Request, th: str, csrf: str = Form("")):
    c, s = _admin(request, csrf)
    auth.delete_session(c, th)
    return back_to("/admin#sessions" if th != s.token_hash else "/login")


@app.post("/admin/radio/{action}")
def admin_radio(request: Request, action: str, csrf: str = Form(""), path: str = Form("")):
    c, s = _admin(request, csrf)
    if action == "scan":
        db.queue_command(c, "scan_radios")
    elif action == "reconnect":
        db.queue_command(c, "reconnect")
    elif action == "sync":
        db.queue_command(c, "sync_contacts")
    elif action == "select":
        ok = c.execute("SELECT 1 FROM radios WHERE path=? AND ok=1", (path,)).fetchone()
        if not ok:
            raise HTTPException(400, "Unknown radio - scan first")
        db.queue_command(c, "select_radio", path=path)
    else:
        raise HTTPException(404)
    return back_to("/admin#radio")


# ------------------------------------------------------------------ network map (admin only)
MAP_RANGES = {"2d": 2, "7d": 7, "30d": 30, "all": None}


@app.get("/map", response_class=HTMLResponse)
def map_page(request: Request):
    c = conn()
    s = get_session(request, c)
    if s is None:
        return back_to("/login")
    if not s.is_admin:
        raise HTTPException(403)
    return render("map.html", request, s, lat=SITE_LAT, lon=SITE_LON)


def resolve_key(c, key: str, cache: dict) -> dict:
    """Map a hop code / key prefix to a node. Unique match -> that node; else an '?code' placeholder."""
    if key in cache:
        return cache[key]
    rows = c.execute("SELECT pubkey, COALESCE(alias,name) AS nm, type, lat, lon FROM nodes WHERE pubkey LIKE ?",
                     (key + "%",)).fetchall()
    if len(key) <= 6:  # hop codes are repeaters (or rooms) almost always
        rows = [r for r in rows if r["type"] in (2, 3)] or rows
    if len(rows) == 1:
        r = rows[0]
        out = {"id": r["pubkey"], "name": r["nm"] or r["pubkey"][:8], "type": db.NODE_TYPES.get(r["type"] or 0),
               "lat": r["lat"], "lon": r["lon"]}
    else:
        out = {"id": "?" + key, "name": f"Code {key}", "type": "unknown", "lat": None, "lon": None,
               "candidates": list(dict.fromkeys((r["nm"] or r["pubkey"][:8]) for r in rows))[:5]}
    cache[key] = out
    return out


@app.get("/api/map")
def api_map(request: Request, range: str = "7d"):
    c = conn()
    require(request, c, admin=True)
    days = MAP_RANGES.get(range, 7)
    since = "0000" if days is None else datetime.fromtimestamp(db.now() - (days - 1) * 86400, TZ).strftime("%Y-%m-%d")
    rows = c.execute(
        "SELECT a, b, SUM(n) AS n, MIN(first_ts) AS first, MAX(last_ts) AS last, SUM(snr_sum) AS ss, "
        "SUM(snr_n) AS sn, SUM(rssi_sum) AS rs FROM links_daily WHERE day>=? GROUP BY a, b", (since,)).fetchall()
    collector = json.loads(db.get_setting(c, "collector") or "{}")
    cache = {"me": {"id": "me", "name": collector.get("radio_name") or "This radio", "type": "me",
                    "lat": SITE_LAT, "lon": SITE_LON}}
    nodes, edges = {}, {}
    for r in rows:
        na, nb = resolve_key(c, r["a"], cache), resolve_key(c, r["b"], cache)
        if na["id"] == nb["id"]:
            continue
        nodes[na["id"]], nodes[nb["id"]] = na, nb
        k = tuple(sorted((na["id"], nb["id"])))
        e = edges.setdefault(k, {"a": k[0], "b": k[1], "n": 0, "ab": 0, "ba": 0, "first": r["first"],
                                 "last": r["last"], "snr_sum": 0.0, "snr_n": 0, "rssi_sum": 0.0,
                                 "codes": set()})
        e["n"] += r["n"]
        e["ab" if na["id"] == k[0] else "ba"] += r["n"]
        e["first"] = min(e["first"] or r["first"], r["first"] or e["first"])
        e["last"] = max(e["last"] or 0, r["last"] or 0)
        e["snr_sum"] += r["ss"] or 0
        e["snr_n"] += r["sn"] or 0
        e["rssi_sum"] += r["rs"] or 0
        e["codes"].update(x for x in (r["a"], r["b"]) if x != "me")
    out_edges = []
    for e in edges.values():
        e["snr"] = round(e["snr_sum"] / e["snr_n"], 1) if e["snr_n"] else None
        e["rssi"] = round(e["rssi_sum"] / e["snr_n"]) if e["snr_n"] else None
        e["ambiguous"] = e["a"].startswith("?") or e["b"].startswith("?")
        e["codes"] = sorted(e["codes"])
        for k in ("snr_sum", "snr_n", "rssi_sum"):
            e.pop(k)
        out_edges.append(e)
    degree = {}
    for e in out_edges:
        degree[e["a"]] = degree.get(e["a"], 0) + e["n"]
        degree[e["b"]] = degree.get(e["b"], 0) + e["n"]
    for nid, nd in nodes.items():
        nd["packets"] = degree.get(nid, 0)
    return {"nodes": list(nodes.values()), "edges": out_edges, "now": db.now(),
            "heard_1h": collector.get("heard_1h"), "range": range}


@app.get("/healthz")
def healthz():
    return {"ok": True}
