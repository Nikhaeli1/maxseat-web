from fastapi import FastAPI, Request, Form, WebSocket, WebSocketDisconnect, UploadFile, File
import httpx, os, shutil, base64, time, hashlib
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
import reports as report_engine
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from typing import List
import json, datetime, secrets, uuid, asyncio, smtplib, ssl, hmac, re
import html as _html
from urllib.parse import urlparse, quote
from markupsafe import Markup
from email.message import EmailMessage

from database import (
    init_db,
    db_save_user, db_delete_user, db_load_users,
    db_save_puv,  db_delete_puv,  db_load_puvs,
    db_append_audit,    db_load_audit_logs,
    db_append_citation, db_load_citations,
    db_append_complaint, db_load_complaints, db_update_complaint,
    db_save_avatar, db_load_avatar, db_delete_avatar,
    db_save_report_photo, db_load_report_photo, db_delete_report_photo,
    db_add_records, db_update_record, db_get_record, db_load_records, db_prune_records,
    TokenStore, DB_KIND, DB_URL_SOURCE, DB_ENV_NAMES, db_live_snapshot,
)
import database as _database

BASE_DIR  = os.path.dirname(os.path.abspath(__file__))
ON_VERCEL = bool(os.environ.get("VERCEL"))

# How browsers get live updates:
#   "poll" — pages ask /api/live every few seconds (Vercel: no WebSockets there)
#   "ws"   — pages keep a WebSocket open to /ws (local runs / servers that support it)
LIVE_MODE = os.environ.get("LIVE_MODE") or ("poll" if ON_VERCEL else "ws")

# Shared key the Pi sends in the X-Device-Key header when posting sensor readings.
# If it isn't set, /api/sensor accepts readings from anyone (fine for local testing only).
SENSOR_API_KEY = os.environ.get("SENSOR_API_KEY", "")

# Mobile app login tokens — stored in the database so every server accepts them
mobile_tokens    = TokenStore("enforcer")    # enforcer Bearer tokens
passenger_tokens = TokenStore("passenger")   # passenger Bearer tokens

# In-memory complaint store
complaints_db: list = []

# ══════════════════════════════════════════════
# NOTIFICATION CONFIG — fill these in
# ══════════════════════════════════════════════
GMAIL_ADDRESS      = os.environ.get("GMAIL_ADDRESS", "").strip()   # set in Vercel, not here (public repo)
GMAIL_SENDER_NAME  = "MaxSeat Alert System"
# ── Gmail (sends to ANY email, free) ───────────────────────────────────────
# Resend's free test mode only delivers to your own address. To email every new
# user, set these in Vercel: GMAIL_ADDRESS = the sending Gmail account, and
# GMAIL_APP_PASSWORD = a 16-letter App Password from that account
# (Google Account → Security → 2-Step Verification → App passwords).
# When GMAIL_APP_PASSWORD is set, Gmail is used instead of Resend.
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")

# ── Resend (HTTP email API — works on Vercel) ──────────────────────────────
# Sign up free at https://resend.com → API Keys → Create Key
# Then set this as an environment variable in Vercel: RESEND_API_KEY=re_xxxx
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")

# ── Google Apps Script mailer (recommended on Vercel, free, any recipient) ──
# Gmail blocks SMTP logins coming from Vercel's servers, so the site instead calls
# a small script in your own Google account over normal HTTPS, and the script
# sends the email from your Gmail (up to 100 recipients a day on a free account).
# Set in Vercel: GOOGLE_SCRIPT_URL = the web app URL ending in /exec, and
# GOOGLE_SCRIPT_SECRET = the same secret written in the script.
# The script itself is in tools/maxseat-mailer.gs. When set, it is used first.
GOOGLE_SCRIPT_URL    = os.environ.get("GOOGLE_SCRIPT_URL", "").strip()
GOOGLE_SCRIPT_SECRET = os.environ.get("GOOGLE_SCRIPT_SECRET", "").strip()

# ══════════════════════════════════════════════

app = FastAPI(title="MaxSeat Alert System")

class ServerBusy(Exception):
    """The database didn't answer. Say "try again" instead of "you're signed out"."""

@app.exception_handler(ServerBusy)
async def _server_busy(request: Request, exc: ServerBusy):
    return JSONResponse({"success": False, "error": "The server is busy. Please try again in a moment."}, status_code=503)

# --- MIDDLEWARE ---
# Login cookies are signed with this key, so it must never be a value that is public on GitHub.
# Best: set SESSION_SECRET in Vercel. Without it, a key is made from the database address
# (a secret setting that every server shares), so logins still work on every server.
def _session_secret() -> str:
    key = os.environ.get("SESSION_SECRET", "").strip()
    if key:
        return key
    if DB_URL_SOURCE and _database.DATABASE_URL:
        return hashlib.sha256(("maxseat-session:" + _database.DATABASE_URL).encode()).hexdigest()
    if ON_VERCEL:
        print("[CONFIG] WARNING: no SESSION_SECRET and no database; logins will not survive between servers.")
        return secrets.token_hex(32)
    return "maxseat-local-dev-only"
SESSION_SECRET = _session_secret()
# Stay logged in for 30 days. The cookie is renewed on every visit, so active users stay in.
SESSION_DAYS = 30
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, max_age=SESSION_DAYS * 86400,
                   https_only=ON_VERCEL, same_site="lax")

# Vercel sits in front of the app as a proxy; trust its X-Forwarded-Proto so links
# built with url_for() use https:// (avoids "mixed content" blocks in the browser).
if ON_VERCEL:
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")

# --- STATIC & TEMPLATES ---
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
templates.env.globals["LIVE_MODE"] = LIVE_MODE
templates.env.globals["DB_KIND"]   = DB_KIND   # "temporary" = no database connected on Vercel
# Which deploy is running, shown in the admin "no database" warning to help fix it
VERCEL_ENV    = os.environ.get("VERCEL_ENV", "")
DEPLOY_BRANCH = os.environ.get("VERCEL_GIT_COMMIT_REF", "")
DEPLOY_COMMIT = os.environ.get("VERCEL_GIT_COMMIT_SHA", "")[:7]
templates.env.globals.update(DB_ENV_NAMES=DB_ENV_NAMES, VERCEL_ENV=VERCEL_ENV, DEPLOY_BRANCH=DEPLOY_BRANCH, DEPLOY_COMMIT=DEPLOY_COMMIT)

# Cache-buster for our own scripts (?v=...): changes whenever the files change, so browsers
# load the new live-update code right after a deploy instead of an old cached copy.
def _asset_version() -> str:
    h = hashlib.sha1()
    for name in ("ws-client.js", "maxseat-map.js", "peek.js"):
        try:
            with open(os.path.join(BASE_DIR, "static", "js", name), "rb") as f:
                h.update(f.read())
        except OSError:
            pass
    return h.hexdigest()[:10]
templates.env.globals["ASSET_V"] = _asset_version()
# CARTO map background key (https://carto.com/basemaps/apikey). Optional: without it the
# maps use free OpenStreetMap tiles. It is sent to browsers, like any map tile key.
templates.env.globals["CARTO_KEY"] = os.environ.get("CARTO_API_KEY", "").strip()
# {{ value|js }} gives a safe JavaScript value for inline handlers like onclick="f({{ x|js }})".
# (Plain '{{ x }}' inside onclick can be broken out of with a quote.)
templates.env.filters["js"] = lambda v: Markup(_html.escape(json.dumps(v), quote=True))

def list_name(u: dict) -> str:
    """Name as shown in account lists: "Dela Cruz, Juan" when first and last name are known."""
    first, last = (u.get("first_name") or "").strip(), (u.get("last_name") or "").strip()
    if first and last:
        return f"{last}, {first}"
    return u.get("full_name") or ""

templates.env.filters["list_name"] = list_name
ROLE_LABELS = {"admin": "Administrator", "ltfrb": "LTFRB", "enforcer": "Enforcer",
               "cooperative": "Cooperative", "driver": "Driver", "passenger": "Passenger"}
templates.env.globals["ROLE_LABELS"] = ROLE_LABELS

# Cabin temperature that counts as very warm (one value for the whole site, set in reports.py)
HOT_C = report_engine.HOT_C
templates.env.globals["HOT_C"] = HOT_C

# Activity log codes in plain words (the code itself stays in the log and shows on hover)
EVENT_WORDS = {
    "SESSION_INITIATED": "Signed in on the website", "MOBILE_LOGIN": "Signed in on the mobile app",
    "PASSENGER_LOGIN": "Passenger signed in", "PASSENGER_REGISTERED": "Passenger signed up",
    "PASSWORD_CHANGED": "Changed their password", "PASSWORD_RESET": "Reset a password",
    "USER_CREATED": "Created an account", "USER_DELETED": "Deleted an account", "ACCOUNT_VIEWED": "Opened an account",
    "PROFILE_UPDATED": "Updated their profile", "AVATAR_UPDATED": "Changed their profile picture",
    "PUV_REMOVED": "Removed a vehicle", "CAPACITY_UPDATED": "Changed a passenger limit",
    "DRIVER_UPDATED": "Changed a vehicle's driver", "ENFORCER_DETAILS_SAVED": "Finished enforcer setup",
    "INTERCEPTION_LOGGED": "Logged an interception", "REPORT_DOWNLOADED": "Downloaded a report", "MOBILE_INTERCEPT": "Logged an interception (app)",
    "PASSENGER_COMPLAINT": "Passenger sent a report", "CONFIRM_SENT": "Sent a confirmation code",
    "CONFIRMED": "Confirmed their contact details", "SHIFT": "Changed shift status",
    "PASSENGER_REPORT_OPEN": "Reopened a passenger report", "PASSENGER_REPORT_REVIEWED": "Marked a passenger report under review",
    "PASSENGER_REPORT_RESOLVED": "Resolved a passenger report", "REPORT_ACTION": "Filed a warning, ticket or hold on a passenger report",
    "VEHICLE_ADDED": "Added a vehicle", "CAPACITY_REQUEST": "Sent a seating setup to the LTFRB",
    "SEAT_APPROVED": "Approved a seating setup", "SEAT_REJECTED": "Turned down a seating setup",
    "DISPATCH_ISSUED": "Sent a dispatch order", "DISPATCH_CANCELLED": "Cancelled a dispatch order",
    "ORG_SUSPENDED": "Suspended an organization",
    "ORG_RESTORED": "Restored an organization",
}

def event_text(event) -> str:
    """'PUV_REMOVED: ABC 123' -> 'Removed a vehicle: ABC 123'. Unknown codes come back unchanged."""
    event = str(event or "")
    code, sep, rest = event.partition(":")
    head = code.split(" (")[0].strip()
    words = EVENT_WORDS.get(head)
    if not words:
        return event
    extra = code[len(head):].strip()          # e.g. "(mobile)"
    return words + (f" {extra}" if extra else "") + (f":{rest}" if sep else "")

templates.env.filters["event_text"] = event_text
templates.env.filters["when_text"] = report_engine.fmt_when    # '2026-12-13T14:32:05' -> 'Dec 13, 2026 2:32 PM'

# --- WEBSOCKET MANAGER ---
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, data: dict):
        # Iterate over a copy: other tasks may connect/disconnect while we await sends
        message = json.dumps(data)
        for connection in list(self.active_connections):
            try:
                await connection.send_text(message)
            except Exception:
                self.disconnect(connection)

manager = ConnectionManager()

# --- GLOBAL IN-MEMORY DATABASE ---
# Populated from the database at startup (see @app.on_event("startup") below).
# The default admin account is seeded only when the DB has no users yet.
_DEFAULT_ADMIN_PW = "admin@2026001"   # public in the README, so it must be changed on first use
_DEFAULT_ADMIN = {
    "password": _DEFAULT_ADMIN_PW, "role": "admin", "email": "admin@maxseat.ph",
    "must_change_password": True, "full_name": "System Administrator",
    "department": "Central Command Authority", "clearance": "Level 5 - Global"
}

users: dict        = {}
puv_database: list = []
audit_logs: list   = []
citations_db: list = []

# --- DATABASE SYNC ---
# On Vercel each request may run on a different, short-lived server, and servers don't share
# memory. So the database is the source of truth: the lists above are refreshed from it at the
# start of every request, and every change is written straight back with db_save_*/db_append_*.
_ready = False

def _ensure_ready():
    """Create tables and seed the default admin once per server (replaces the old startup event,
    which serverless platforms don't reliably run)."""
    global _ready
    if _ready:
        return
    init_db()
    # strict=True: if the database can't be read we must NOT treat it as empty —
    # that used to re-create the admin account (resetting its password).
    existing = db_load_users(strict=True)
    if not existing:
        # First run: seed the default admin account
        seed = _DEFAULT_ADMIN.copy()
        seed["password"] = hash_password(seed["password"])
        db_save_user("admin", seed)
    else:
        # One-time upgrade: older accounts were saved with the password in plain text
        for uname, rec in existing.items():
            pw = rec.get("password")
            if isinstance(pw, str) and pw and not pw.startswith(_PW_PREFIX):
                rec["password"] = hash_password(pw)
                db_save_user(uname, rec)
    _ready = True

def reload_puvs():
    try:
        puv_database[:] = db_load_puvs(strict=True)
    except Exception as e:
        print(f"[DB] vehicle reload skipped, keeping current data: {e}")

def reload_from_db():
    """Refresh the in-memory copies in place (other modules hold references to these objects).
    If the database can't be read right now, keep what we have instead of wiping it."""
    try:
        fresh_users      = db_load_users(strict=True)
        fresh_puvs       = db_load_puvs(strict=True)
        fresh_citations  = db_load_citations(strict=True)
        fresh_complaints = db_load_complaints(strict=True)
    except Exception as e:
        print(f"[DB] reload skipped, keeping current data: {e}")
        return
    users.clear()
    users.update(fresh_users)
    puv_database[:]  = fresh_puvs
    citations_db[:]  = fresh_citations
    complaints_db[:] = fresh_complaints

# Endpoints that are called often and only need vehicle data
# (/api/live loads its own snapshot in one go, so it skips the reload here)
_LIGHT_PATHS = ("/api/sensor", "/api/driver/status", "/api/health")
_SELF_LOADING = ("/api/live",)

# Apps that log in with a Bearer token (phone app, Pi). They don't use the login cookie,
# so the same-site check below doesn't apply to them.
_TOKEN_PATHS = ("/api/sensor", "/api/mobile/", "/api/passenger/")

def _same_site_ok(request: Request) -> bool:
    """Block forms or scripts on OTHER websites from making changes with a user's login cookie."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    if request.url.path.startswith(_TOKEN_PATHS):
        return True
    # The confirm calls serve both: web (login cookie, checked below) and the app (Bearer token,
    # which a browser never adds by itself, so it can't be misused from another site)
    if request.url.path.startswith("/api/confirm/") and request.headers.get("authorization", "").startswith("Bearer "):
        return True
    origin = request.headers.get("origin")
    if not origin:
        return True                      # not sent by a browser form or script on another site
    return urlparse(origin).netloc.lower() == request.headers.get("host", "").lower()

@app.middleware("http")
async def sync_with_database(request: Request, call_next):
    path = request.url.path
    if not _same_site_ok(request):
        return JSONResponse({"success": False, "error": "Blocked: request came from another website."}, status_code=403)
    if not path.startswith("/static") and path not in ("/favicon.ico", "/robots.txt"):
        _ensure_ready()
        if path in _SELF_LOADING:
            pass
        elif path in _LIGHT_PATHS:
            reload_puvs()
        else:
            reload_from_db()
            request.state.users_fresh = True
    response = await call_next(request)
    # Browser safety settings on every answer
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if response.headers.get("content-type", "").startswith("text/html"):
        # Pages hold private data: don't keep copies, so Back after logging out shows nothing.
        # (While logged in, Back simply loads the page again.)
        response.headers["Cache-Control"] = "no-store"
    return response

# --- PASSWORDS ---
# Saved as a salted PBKDF2-SHA256 hash, never as the password itself.
_PW_PREFIX = "pbkdf2_sha256$"
_PW_ROUNDS = 200_000

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PW_ROUNDS)
    return f"{_PW_PREFIX}{_PW_ROUNDS}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"

def verify_password(stored, given) -> bool:
    if not isinstance(stored, str) or not isinstance(given, str) or not stored:
        return False
    if stored.startswith(_PW_PREFIX):
        try:
            rounds, salt, digest = stored[len(_PW_PREFIX):].split("$")
            test = hashlib.pbkdf2_hmac("sha256", given.encode(), base64.b64decode(salt), int(rounds))
            return hmac.compare_digest(test, base64.b64decode(digest))
        except (ValueError, TypeError):
            return False
    return hmac.compare_digest(stored.encode(), given.encode())   # old plain-text record

def set_password(username: str, new_password: str, must_change: bool = False):
    """Save a new password and sign out every other place this account is logged in."""
    u = users[username]
    u["password"]             = hash_password(new_password)
    u["must_change_password"] = must_change
    u["session_ver"]          = int(u.get("session_ver", 0)) + 1
    db_save_user(username, u)

# --- LOGIN LIMITS ---
# After 8 wrong passwords in 15 minutes, that account can't log in for 15 minutes.
# Kept in the database so every server sees the same count.
_login_fails = TokenStore("loginfail")
_FAIL_LIMIT, _FAIL_WINDOW = 8, 15 * 60

def _fail_key(kind: str, username: str) -> str:
    # One count per account, shared by the website and both phone apps
    return "fail:" + hashlib.sha256(f"acct:{str(username).strip().lower()}".encode()).hexdigest()[:40]

def login_locked(kind: str, username: str) -> bool:
    rec = _login_fails.get(_fail_key(kind, username)) or {}
    return rec.get("n", 0) >= _FAIL_LIMIT and time.time() - rec.get("t", 0) < _FAIL_WINDOW

def note_login_fail(kind: str, username: str):
    key = _fail_key(kind, username)
    rec = _login_fails.get(key) or {}
    if time.time() - rec.get("t", 0) > _FAIL_WINDOW:
        rec = {"n": 0, "t": time.time()}
    rec["n"] = rec.get("n", 0) + 1
    try:
        _login_fails[key] = rec
    except Exception:
        pass

def clear_login_fails(kind: str, username: str):
    _login_fails.pop(_fail_key(kind, username), None)

LOCKED_MSG = "Too many wrong passwords. Please wait 15 minutes and try again."

def check_password_login(kind: str, username: str, password: str, role: str):
    """Returns (user, error). Upgrades an old plain-text password to a hash on success."""
    if login_locked(kind, username):
        return None, LOCKED_MSG
    user = users.get(username)
    if not user or user.get("role") != role or not verify_password(user.get("password"), password):
        note_login_fail(kind, username)
        return None, None
    clear_login_fails(kind, username)
    blocked = access_block(username, user)
    if blocked:
        return None, blocked              # right password, but the admin has switched this access off
    if not str(user.get("password", "")).startswith(_PW_PREFIX):
        user["password"] = hash_password(password)
        db_save_user(username, user)
    return user, None

# --- WHO MAY SIGN IN: the system admin can suspend a cooperative (Users & accounts page) ---
def account_org(username: str, user: dict) -> str:
    """The cooperative account an account belongs to: itself for a cooperative,
    the cooperative that added (or now uses) a driver. Empty for everyone else."""
    role = user.get("role")
    if role == "cooperative":
        return username
    if role == "driver":
        if user.get("coop_owner"):
            return user["coop_owner"]
        puv = find_driver_puv(username)
        return (puv or {}).get("coop_owner") or ""
    return ""

def access_block(username: str, user: dict) -> str:
    """Why this account may not sign in right now (empty when it may): its cooperative is suspended."""
    org = account_org(username, user)
    if org and users.get(org, {}).get("access_suspended"):
        why = (users[org].get("access_change") or {}).get("reason")
        return ("Your cooperative's access is suspended right now" + (f" ({why})" if why else "")
                + ". Please contact the system admin.")
    return ""

# --- TEXT FROM USERS ---
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
def clean_text(value, max_len: int = 120) -> str:
    """Plain, trimmed, length-limited text (no control characters, never a dict or list)."""
    if value is None or isinstance(value, (dict, list)):
        return ""
    return _CTRL.sub("", str(value)).strip()[:max_len]

# --- HELPERS ---
def _session_ok(request: Request) -> bool:
    """The login cookie is only good while the account still exists with the same role and
    its password hasn't been changed or reset since (that signs out old logins)."""
    sess = request.session
    if not sess.get("logged_in"):
        return False
    if not getattr(request.state, "users_fresh", False):
        return True                      # accounts weren't re-read on this quick request
    u = users.get(sess.get("username"))
    if not u or u.get("role") != sess.get("role") or int(u.get("session_ver", 0)) != int(sess.get("ver", 0)) \
            or access_block(sess.get("username"), u):
        sess.clear()
        return False
    return True

def is_logged_in(request: Request):
    return _session_ok(request)

def get_role(request: Request):
    return request.session.get("role") if _session_ok(request) else None

def start_session(request: Request, username: str, user: dict):
    request.session.clear()              # new cookie contents on every login
    request.session['logged_in'] = True
    request.session['username']  = username
    request.session['role']      = user.get("role")
    request.session['ver']       = int(user.get("session_ver", 0))

def requires_password_change(request: Request):
    return request.session.get("pending_password_change", False)

def flash(request: Request, message: str):
    request.session["_flash"] = message

def get_flash(request: Request):
    msg = request.session.pop("_flash", None)
    return [msg] if msg else []

def get_coop_puvs(username: str):
    """Return only PUVs belonging to a cooperative.
    Vehicles are tagged with coop_owner when added via /api/coop/add_vehicle.
    Falls back to company-name matching for legacy vehicles.
    """
    udata = users.get(username, {})
    org   = udata.get('organization', '').strip().lower()

    result = []
    for p in puv_database:
        # Primary: vehicle was added by this coop
        if p.get('coop_owner') == username:
            result.append(p)
            continue
        # Secondary: older vehicles with no owner, matched by company name
        if p.get('coop_owner'):
            continue
        company = p.get('company', '').strip().lower()
        if org and company and (org in company or company in org):
            result.append(p)
    return result

def _puv_for_role(request: Request, puv_id):
    """The vehicle with this id, if the logged-in user may change it: admins any vehicle,
    a cooperative only its own. Everyone else gets None."""
    pid  = _as_int(puv_id, None)
    role = get_role(request)
    if role == 'admin':
        pool = puv_database
    elif role == 'cooperative':
        pool = get_coop_puvs(request.session.get('username'))
    else:
        return None
    return next((p for p in pool if p.get('id') == pid), None)

CDO_CENTER = (8.4822, 124.6472)   # where a vehicle is shown until its GPS reports a position

def _valid_coords(lat, lng):
    """(lat, lng) as floats, or None for missing/garbage values and 0,0 (a GPS with no fix)."""
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    if abs(lat) < 0.001 and abs(lng) < 0.001:
        return None
    return lat, lng

def _has_gps(p: dict) -> bool:
    """True once the vehicle has a real GPS position (not just the CDO placeholder)."""
    coords = _valid_coords(p.get('lat'), p.get('lng'))
    if not coords:
        return False
    if p.get('gps_at'):
        return True
    # Older records have no gps_at: count them as tracked unless they still sit on the placeholder
    return not (abs(coords[0] - CDO_CENTER[0]) < 1e-6 and abs(coords[1] - CDO_CENTER[1]) < 1e-6)

def pax_limit(p) -> int:
    """Most riders a vehicle may carry: seated capacity plus the standing allowance."""
    if not p:
        return 0
    return max(0, _as_int(p.get("capacity"), 0)) + max(0, _as_int(p.get("standing_capacity"), 0))

templates.env.globals["pax_limit"] = pax_limit

def _normalize_puv(p: dict):
    """Guard against missing/null sensor values so templates never compare None with numbers."""
    p['passengers'] = p.get('passengers') or 0
    p['capacity']   = p.get('capacity') or 0
    p['standing_capacity'] = p.get('standing_capacity') or 0
    p['limit']      = pax_limit(p)          # the passenger limit: seated + standing
    p['temp']       = p.get('temp') or 0
    p.setdefault('status', 'Active')
    coords = _valid_coords(p.get('lat'), p.get('lng'))
    p['lat'], p['lng'] = coords if coords else CDO_CENTER   # maps never get null/text coordinates
    p['has_gps'] = _has_gps(p)

def compute_puv_stats():
    for p in puv_database:
        _normalize_puv(p)
        p['is_violator']    = p['passengers'] > p['limit']
        p['is_overheating'] = p.get('temp', 0) >= HOT_C
        p['load_percentage'] = int((p['passengers'] / p['limit']) * 100) if p['limit'] > 0 else 0
    return {
        "total_units":       len(puv_database),
        "active_violations": len([p for p in puv_database if p['is_violator']]),
        "thermal_warnings":  len([p for p in puv_database if p.get('is_overheating')]),
        "moving_units":      len([p for p in puv_database if p['status'] == 'Active']),
    }

def compute_puv_stats_for(puvs: list):
    for p in puvs:
        _normalize_puv(p)
        p['is_violator']    = p['passengers'] > p['limit']
        p['is_overheating'] = p.get('temp', 0) >= HOT_C
        p['load_percentage'] = int((p['passengers'] / p['limit']) * 100) if p['limit'] > 0 else 0
    return {
        "total_units":       len(puvs),
        "active_violations": len([p for p in puvs if p['is_violator']]),
        "thermal_warnings":  len([p for p in puvs if p.get('is_overheating')]),
        "moving_units":      len([p for p in puvs if p['status'] == 'Active']),
    }

def ago_text(ts) -> str:
    """Seconds since a unix time, in plain words: "just now", "5 min ago", "3 h ago", "2 days ago"."""
    try:
        s = max(0, int(time.time()) - int(ts))
    except (TypeError, ValueError):
        return ""
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    d = s // 86400
    return f"{d} day{'s' if d != 1 else ''} ago"

def sensor_state(p: dict, now: int = None) -> dict:
    """Health of a vehicle's sensor box: online (sent data recently), offline, or never connected.
    Device health only: no location or passenger data."""
    now = now or int(time.time())
    ts = p.get("device_ts")
    if not ts:
        return {"state": "never", "label": "Not connected yet", "ago": ""}
    if now - int(ts) <= DEVICE_ONLINE_S:
        return {"state": "online", "label": "Online", "ago": ago_text(ts)}
    return {"state": "offline", "label": "Offline", "ago": ago_text(ts)}

def admin_overview() -> dict:
    """What the system admin's dashboard shows: accounts, vehicles, sensor boxes, recent activity."""
    now = int(time.time())
    roles = {r: 0 for r in ("ltfrb", "cooperative", "driver", "enforcer", "passenger", "admin")}
    unconfirmed = 0
    for u in users.values():
        r = u.get("role")
        if r in roles:
            roles[r] += 1
        if r in WEB_ROLES and r != "admin" and not mobile_is_confirmed(u):
            unconfirmed += 1
    sensors = []
    for p in puv_database:
        st = sensor_state(p, now)
        sensors.append({"plate": p.get("plate", ""), "company": p.get("company", ""), **st})
    order = {"offline": 0, "never": 1, "online": 2}
    sensors.sort(key=lambda x: (order[x["state"]], x["plate"]))
    count = lambda st: sum(1 for x in sensors if x["state"] == st)
    return {
        "roles": roles,
        "accounts_total": sum(roles.values()),
        "unconfirmed": unconfirmed,
        "vehicles_total": len(puv_database),
        "sensors": sensors,
        "sensors_online": count("online"),
        "sensors_offline": count("offline"),
        "sensors_never": count("never"),
        "audit_logs": audit_logs,
    }

def find_driver_puv(username: str):
    """Return the PUV assigned to this driver, or None if no vehicle is assigned yet."""
    if not username:
        return None
    return next((p for p in puv_database if p.get('username') == username), None)

def puv_live_payload(puv: dict) -> dict:
    """Single shape for every real-time update pushed to browsers over /ws."""
    passengers     = puv.get('passengers', 0) or 0
    limit          = pax_limit(puv)                     # seated + standing
    temp           = puv.get('temp', 0) or 0
    is_violator    = passengers > limit
    is_overheating = temp >= HOT_C
    return {
        "type":           "violation" if is_violator or is_overheating else "update",
        "puv_id":         puv.get('id'),
        "plate":          puv.get('plate', ''),
        "company":        puv.get('company', ''),
        "driver":         puv.get('driver', ''),
        "passengers":     passengers,
        "capacity":       limit,                            # the passenger limit (seated + standing)
        "limit":          limit,
        "seated":         puv.get('capacity', 0) or 0,
        "standing":       puv.get('standing_capacity', 0) or 0,
        "temp":           temp,
        "is_violator":    is_violator,
        "is_overheating": is_overheating,
        "lat":            (_valid_coords(puv.get('lat'), puv.get('lng')) or CDO_CENTER)[0],
        "lng":            (_valid_coords(puv.get('lat'), puv.get('lng')) or CDO_CENTER)[1],
        "has_gps":        _has_gps(puv),
        "loc_name":       puv.get('loc_name', ''),
        "speed":          puv.get('speed', ''),
        "last_update":    puv.get('last_update', ''),
        "humidity":       puv.get('humidity'),
        "device_ts":      puv.get('device_ts'),     # when the in-vehicle counter last reported (Unix time)
        "gps_at":         puv.get('gps_at'),        # time of the last GPS position, e.g. "4:09:33 AM"
        "gps_ts":         puv.get('gps_ts'),        # same, as Unix time (for "x min ago")
        "shift_start":    puv.get('shift_start'),   # when the current (or last) driver shift began (Unix time)
        "dispatch_at":    (puv.get('dispatch') or {}).get('at') if isinstance(puv.get('dispatch'), dict) else None,
    }

def _as_int(value, fallback):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return fallback

def _as_float(value, fallback):
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return fallback

async def notify_data_changed(scope: str, vehicle_id=None):
    """Tell every open page that fleet/citation data changed, so it refreshes itself
    (vehicle added/removed, driver reassigned, capacity changed, citation issued...)."""
    await manager.broadcast({"type": "data_changed", "scope": scope, "vehicle_id": vehicle_id})

def log_audit(actor: str, event: str, ip: str, category: str = "blue"):
    entry = {
        "timestamp": datetime.datetime.now(PH_TZ).strftime("%Y-%m-%d %H:%M:%S"),   # Philippine time (Vercel runs in UTC)
        "actor": actor, "event": event, "ip": ip, "category": category
    }
    audit_logs.insert(0, entry)
    db_append_audit(entry)

_CONFIRM_FREE_PAGES = ("login.html", "change_password.html", "confirm_mobile.html", "confirmed.html")

def TR(request: Request, name: str, context: dict = None):
    # Web accounts confirm their mobile number once (and again after changing it) before
    # any other page opens. Every page is drawn through here, so this one check covers them all.
    if name not in _CONFIRM_FREE_PAGES and CONFIRM_ON and is_logged_in(request) \
            and not requires_password_change(request):
        u = users.get(request.session.get("username"))
        if u and u.get("role") in WEB_ROLES and needs_confirm(u)["mobile"]:
            return RedirectResponse(url="/confirm-mobile", status_code=302)
    context = dict(context or {})
    context.setdefault("users_data", users)
    context.setdefault("new_reports", count_new_reports(request))
    return templates.TemplateResponse(request=request, name=name, context=context)

# ══════════════════════════════════════════════
# NOTIFICATION HELPERS
# ══════════════════════════════════════════════

def build_credentials_message(full_name: str, username: str, password: str, role: str) -> str:
    role_labels = {
        "admin":       "System Administrator",
        "ltfrb":       "LTFRB Administrator",
        "enforcer":    "Field Enforcer",
        "driver":      "Driver",
        "cooperative": "Cooperative Manager",
        "passenger":   "Passenger",
    }
    role_label = role_labels.get(role, role.capitalize())
    return (
        f"Good day, {full_name}!\n\n"
        f"You have been registered on the MaxSeat Alert System as a {role_label}.\n\n"
        f"Your login credentials:\n"
        f"  Username : {username}\n"
        f"  Password : {password}\n\n"
        + (f"Sign in on the MaxSeat mobile app (Enforcer).\n\n" if role == "enforcer" else
           f"Login at: https://maxseat-final.vercel.app/login\n"
           f"You can change your password anytime in Settings.\n\n") +
        f"NOTE: Do not share your credentials with anyone.\n"
        f"- MaxSeat Alert System"
    )

async def send_email(to_email: str, full_name: str, message: str,
                     subject: str = None, html: str = None) -> dict:
    """Send an email: through the Google Apps Script mailer when it is set up, else Gmail, else Resend.
    Without subject/html it sends the login-details email; the confirmation emails pass their own."""
    if not to_email:
        return {"success": False, "reason": "No email address provided."}
    if not GOOGLE_SCRIPT_URL and not RESEND_API_KEY and not GMAIL_APP_PASSWORD:
        return {"success": False, "reason": "Email not set up. Add GOOGLE_SCRIPT_URL and GOOGLE_SCRIPT_SECRET in the Vercel project environment variables."}

    safe_msg  = _html.escape(message)             # names and passwords are text, not HTML
    html_body = safe_msg.replace("\n\n", "</p><p>").replace("\n", "<br>")
    html = html or f"""
    <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
      <div style="background:#0f172a;padding:24px 32px;">
        <h2 style="color:#fff;margin:0;font-size:20px;">MaxSeat Alert System</h2>
        <p style="color:#94a3b8;margin:4px 0 0;font-size:13px;">Account Credentials</p>
      </div>
      <div style="padding:28px 32px;background:#fff;">
        <p style="color:#0f172a;">Good day, <strong>{_html.escape(full_name)}</strong>!</p>
        <p>{html_body}</p>
        <div style="background:#f1f5f9;border-radius:8px;padding:16px 20px;margin:20px 0;font-family:monospace;font-size:14px;">
          {safe_msg.split("credentials:")[1].split("Please")[0].strip().replace(chr(10),"<br>") if "credentials:" in safe_msg else ""}
        </div>
        <p style="color:#64748b;font-size:12px;">Do not share your credentials with anyone.</p>
      </div>
      <div style="background:#f8fafc;padding:16px 32px;border-top:1px solid #e2e8f0;">
        <p style="color:#94a3b8;font-size:11px;margin:0;">MaxSeat Alert System, CDO Region</p>
      </div>
    </div>"""

    subject = subject or "MaxSeat Alert: Your Account Credentials"

    if GOOGLE_SCRIPT_URL:
        try:
            # Apps Script answers a POST with a redirect to the result; following it as a GET is correct
            async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
                resp = await client.post(GOOGLE_SCRIPT_URL, json={
                    "secret":  GOOGLE_SCRIPT_SECRET,
                    "to":      to_email,
                    "subject": subject,
                    "text":    message,
                    "html":    html,
                    "name":    GMAIL_SENDER_NAME,
                })
            try:
                data = resp.json()
            except ValueError:
                print(f"[EMAIL] Apps Script gave a non-JSON reply {resp.status_code}: {resp.text[:300]}")
                return {"success": False, "reason": "The Google script did not answer properly. Check GOOGLE_SCRIPT_URL ends in /exec and the script is deployed with access set to Anyone."}
            if data.get("ok"):
                return {"success": True}
            return {"success": False, "reason": f"Google script: {data.get('error', 'unknown error')}"}
        except Exception as e:
            print(f"[EMAIL] Apps Script call failed for {to_email}: {e}")
            return {"success": False, "reason": f"Could not reach the Google script: {e}"}

    if GMAIL_APP_PASSWORD:
        msg = EmailMessage()
        msg["From"]    = f"{GMAIL_SENDER_NAME} <{GMAIL_ADDRESS}>"
        msg["To"]      = to_email
        msg["Subject"] = subject
        msg.set_content(message)
        msg.add_alternative(html, subtype="html")

        # Try Gmail's SSL port first, then its STARTTLS port. A fixed EHLO name is
        # used because the server's own host name can be one Gmail refuses.
        def _via_465():
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, local_hostname="maxseat-final.vercel.app",
                                  context=ssl.create_default_context(), timeout=10) as smtp:
                smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
                smtp.send_message(msg)

        def _via_587():
            with smtplib.SMTP("smtp.gmail.com", 587, local_hostname="maxseat-final.vercel.app", timeout=10) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
                smtp.send_message(msg)

        errors = []
        for port, attempt in ((465, _via_465), (587, _via_587)):
            try:
                await asyncio.to_thread(attempt)
                return {"success": True}
            except smtplib.SMTPAuthenticationError:
                return {"success": False, "reason": "Gmail rejected the login. Check GMAIL_ADDRESS, and that GMAIL_APP_PASSWORD is the 16-letter App Password, not the normal password."}
            except Exception as e:
                print(f"[EMAIL] Gmail port {port} failed for {to_email}: {type(e).__name__}: {e}")
                errors.append(f"port {port}: {e or type(e).__name__}")
        return {"success": False, "reason": "Gmail could not send it (" + "; ".join(errors) + ")"}

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {RESEND_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "from":    f"{GMAIL_SENDER_NAME} <onboarding@resend.dev>",
                    "to":      [to_email],
                    "subject": subject,
                    "text":    message,
                    "html":    html,
                }
            )
        if resp.status_code in (200, 201):
            return {"success": True}
        else:
            print(f"[EMAIL] Resend error {resp.status_code}: {resp.text}")
            return {"success": False, "reason": resp.text}
    except Exception as e:
        print(f"[EMAIL] Failed to send to {to_email}: {e}")
        return {"success": False, "reason": str(e)}

def build_credentials_sms(user_data: dict, username: str, password: str) -> str:
    """The login details as one short text. No links: Philippine telcos block texts with links."""
    role  = user_data.get("role", "")
    first = (user_data.get("first_name") or user_data.get("full_name") or "").split(" ")[0][:20]
    label = {"ltfrb": "LTFRB admin", "enforcer": "Enforcer", "driver": "Driver",
             "cooperative": "Cooperative"}.get(role, "MaxSeat")
    where = ("Sign in on the MaxSeat mobile app as Enforcer."
             if role == "enforcer" else
             "Sign in on the MaxSeat website. Change your password in Settings.")
    hi = f"Hi {first}! " if first else ""
    return (f"MaxSeat: {hi}Your {label} account is ready.\nUsername: {username}\nPassword: {password}\n"
            f"{where} Don't share this.")

async def notify_new_user(user_data: dict, username: str, password: str):
    """Send the new user their login details: by text to their mobile number (when texting is
    set up), and by email when they have one. Returns what happened for each."""
    full_name = user_data.get("full_name", username)
    role      = user_data.get("role", "")
    email     = user_data.get("email", "")
    message   = build_credentials_message(full_name, username, password, role)

    results = {}
    num = ph_mobile(user_data.get("mobile"))
    if num:
        if sms_ready():
            res = await send_sms(num, build_credentials_sms(user_data, username, password))
            results["sms"] = {**res, "sent_to": mask_mobile(num)}
        else:
            results["sms"] = {"success": False, "test": True, "sent_to": mask_mobile(num),
                              "reason": "Texting isn't set up yet, so nothing was texted."}
    if email:
        results["email"] = await send_email(email, full_name, message)
    return results

# --- ROOT ---
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if is_logged_in(request):
        if requires_password_change(request):
            return RedirectResponse(url="/change_password", status_code=302)
        return RedirectResponse(url="/dashboard", status_code=302)
    return RedirectResponse(url="/login", status_code=302)

# --- AUTHENTICATION ---
@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    # Going Back to the login page while still logged in just returns to the app
    if is_logged_in(request):
        if requires_password_change(request):
            return RedirectResponse(url="/change_password", status_code=302)
        return RedirectResponse(url="/dashboard", status_code=302)
    return TR(request, "login.html", {"messages": get_flash(request)})

@app.post("/login", response_class=HTMLResponse)
async def login_post(
    request: Request,
    role: str = Form(...),
    username: str = Form(...),
    password: str = Form(...)
):
    username = username.strip()
    if role == "passenger":
        flash(request, "Passengers use the MaxSeat phone app.")
        return RedirectResponse(url="/login", status_code=302)
    if role == "enforcer":
        flash(request, "Enforcer accounts sign in on the MaxSeat mobile app.")
        return RedirectResponse(url="/login", status_code=302)
    user, err = check_password_login("web", username, password, role)
    if user:
        start_session(request, username, user)
        log_audit(username, "SESSION_INITIATED", request.client.host if request.client else "unknown", "green")
        # The built-in admin password is public, so it has to be changed before going on
        if user.get('must_change_password', False) or (username == "admin" and password == _DEFAULT_ADMIN_PW):
            request.session['pending_password_change'] = True
            return RedirectResponse(url="/change_password", status_code=302)
        return RedirectResponse(url="/dashboard", status_code=302)
    flash(request, err or "Invalid credentials for the selected role.")
    return RedirectResponse(url="/login", status_code=302)

@app.get("/change_password", response_class=HTMLResponse)
async def change_password_get(request: Request):
    if not is_logged_in(request) or not requires_password_change(request):
        return RedirectResponse(url="/dashboard", status_code=302)
    return TR(request, "change_password.html", {"messages": get_flash(request)})

@app.post("/change_password", response_class=HTMLResponse)
async def change_password_post(
    request: Request,
    new_password: str = Form(...),
    confirm_password: str = Form(...)
):
    if not is_logged_in(request) or not requires_password_change(request):
        return RedirectResponse(url="/login", status_code=302)
    if new_password != confirm_password:
        flash(request, "Passwords do not match.")
        return RedirectResponse(url="/change_password", status_code=302)
    if len(new_password) < 6:
        flash(request, "Password must be at least 6 characters.")
        return RedirectResponse(url="/change_password", status_code=302)
    username = request.session.get('username')
    if new_password == _DEFAULT_ADMIN_PW or verify_password(users[username].get('password'), new_password):
        flash(request, "Please choose a new password, not the old one.")
        return RedirectResponse(url="/change_password", status_code=302)
    set_password(username, new_password)
    request.session['ver'] = users[username]['session_ver']    # keep THIS login, sign out the others
    request.session.pop('pending_password_change', None)
    log_audit(username, "PASSWORD_CHANGED", request.client.host if request.client else "unknown", "green")
    return RedirectResponse(url="/dashboard", status_code=302)

@app.get("/confirm-mobile", response_class=HTMLResponse)
async def confirm_mobile_page(request: Request):
    if not is_logged_in(request):          return RedirectResponse(url="/login", status_code=302)
    if requires_password_change(request):  return RedirectResponse(url="/change_password", status_code=302)
    username = request.session.get("username")
    user = users.get(username, {})
    if user.get("role") not in WEB_ROLES or not needs_confirm(user)["mobile"]:
        return RedirectResponse(url="/dashboard", status_code=302)
    return TR(request, "confirm_mobile.html", {"status": confirm_status(username),
                                               "full_name": user.get("full_name") or username})

@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=302)

# --- SETTINGS ---
# --- HOW TO USE: a plain-language guide for each admin type (System admin, LTFRB, cooperative) ---
HELP_GUIDES = {
    "admin": ("You look after the whole system: accounts, vehicles and records. Here is what each page is for and how to use it.", [
        {"title": "Dashboard", "icon": "fa-house", "href": "/dashboard",
         "what": "A quick look at the whole system: how many accounts and vehicles there are, which sensor boxes are working, and what happened lately.",
         "steps": ["Check the cards at the top for the number of accounts, vehicles and sensor boxes online.",
                   "Look at Sensor boxes to see which vehicles stopped sending data.",
                   "Read Recent activity for the newest sign-ins and changes."]},
        {"title": "Users & accounts", "icon": "fa-users-gear", "href": "/user_management",
         "what": "Every account in MaxSeat. You create LTFRB admin, cooperative and enforcer accounts here, and you can suspend a cooperative.",
         "steps": ["Press an account type (for example Cooperatives) to see its accounts. Use Search to find one fast.",
                   "Press a name to open it. From there you can view details, reset the password, or remove the account.",
                   "To add someone, press Create account, pick LTFRB admin, Cooperative or Enforcer, fill in the boxes, then press the green button.",
                   "LTFRB admins and cooperatives get their login by text. For an enforcer, give the ID and password in person; they finish setting up on the app.",
                   "To stop a cooperative and its drivers from signing in, open the cooperative and press Suspend access, then type the reason. Press Restore access to let them back in."]},
        {"title": "Activity log", "icon": "fa-file-invoice", "href": "/audit_logs",
         "what": "A list of every sign-in and every change made on the website and the app, newest first.",
         "steps": ["Scroll down to see older activity.",
                   "Each line shows when it happened, who did it, what they did, and from which device address."]},
        {"title": "Vehicles", "icon": "fa-bus", "href": "/fleet",
         "what": "Every vehicle, its passenger limit and LTFRB check, and its sensor box. The tabs show each vehicle's history.",
         "steps": ["The list shows the passenger limit, whether the LTFRB approved it, and if the sensor box is online.",
                   "Press Logs on a vehicle to see its history, or use the tabs: Status history, Passengers & temperature, GPS locations and Driver shifts.",
                   "On a history tab, pick a vehicle at the top right to see only that one.",
                   "Cooperatives add and edit their own vehicles. Use Remove only for a vehicle that is no longer in service."]},
        {"title": "Dispatch & enforcement", "icon": "fa-location-crosshairs", "href": "/admin/dispatch",
         "what": "The dispatch orders the LTFRB sent to field officers, and every warning, ticket and hold the officers filed. View only.",
         "steps": ["Dispatch orders shows each order, who it went to, and whether an officer responded or it was cancelled.",
                   "Press Enforcement actions to see the warnings, tickets and holds."]},
        {"title": "Global reports", "icon": "fa-chart-bar", "href": "/admin/reports",
         "what": "Reports on every operator and vehicle that you can download.",
         "steps": ["Step 1: pick the kind of report.", "Step 2: pick the dates.",
                   "Step 3: narrow it down if you need to, then check the preview.",
                   "Press Download PDF to print or share it, or Download CSV to open it in Excel or Google Sheets."]},
        {"title": "Settings", "icon": "fa-gear", "href": "/settings",
         "what": "Your own profile, how the website looks, and your password.",
         "steps": ["Update your name, email or mobile number, then save.", "To change your password, type the current one, then the new one twice."]},
    ]),
    "ltfrb": ("You watch for violations, send field officers, approve seating and make regulatory reports. Here is what each page is for and how to use it.", [
        {"title": "Dashboard", "icon": "fa-house", "href": "/dashboard",
         "what": "A live map of every vehicle, with the ones breaking a rule shown first.",
         "steps": ["Vehicles that are overloaded or very warm are listed first.", "Press a vehicle on the map to see its passenger count and temperature."]},
        {"title": "Active violations", "icon": "fa-triangle-exclamation", "href": "/intercepts",
         "what": "Vehicles breaking a rule right now, and whether an officer has been sent.",
         "steps": ["Find the vehicle in the list.", "Press Send officer to send a field officer (see Dispatch orders below).",
                   "Once an order is sent, the vehicle shows Order sent and who it went to."]},
        {"title": "Dispatch orders", "icon": "fa-location-crosshairs", "href": "/dispatch_orders",
         "what": "Where you send field officers to vehicles that break a rule, and follow up on the orders.",
         "steps": ["Under Needs an officer, press Send officer on the vehicle.",
                   "Pick an officer, or leave it on Any field officer on duty. You can add a note, like where the vehicle is heading. Press Send order.",
                   "The order shows under Open orders. The driver's screen also shows a notice.",
                   "When the officer files the interception on the app, the order closes by itself. Press Cancel order if it is no longer needed."]},
        {"title": "Field officers", "icon": "fa-user-shield", "href": "/field_officers",
         "what": "Where each field officer is right now, whether they are on duty, and the orders they have.",
         "steps": ["Officers who are On Duty share their location from the MaxSeat app about every 30 seconds.",
                   "Press an officer in the list to find them on the map. Vehicles that need an officer show on the map too.",
                   "Off Duty officers don't share their location."]},
        {"title": "Passenger reports", "icon": "fa-bullhorn", "href": "/passenger_reports",
         "what": "Complaints passengers sent from the mobile app, like overloading or a very warm cabin.",
         "steps": ["New reports are at the top.",
                   "Press Send officer to send a field officer to a report. Officers only see a report in the app after you send them.",
                   "What the vehicle's cooperative did, like reprimanding the driver, shows under the status.",
                   "When an officer resolves a report on the app, they take two photos: the plate number and the PUV. Press a photo to see it full size.",
                   "Press Mark reviewed once you have looked at a report.",
                   "Press Resolve when it has been handled, and write what was done. Press Reopen if it needs more work."]},
        {"title": "Violation records", "icon": "fa-database", "href": "/records",
         "what": "Every overloading and high temperature incident the sensors caught.", "steps": ["Scroll or search to find a vehicle's past incidents."]},
        {"title": "Enforcement actions", "icon": "fa-ticket", "href": "/citations",
         "what": "Every warning, ticket and hold that field officers filed on the app.", "steps": ["Each line shows the vehicle, what the officer did, the fine, and its status.",
                   "A ticket or hold for overloading is fined by the driver's offense: ₱20,000 (1st, 1-month license suspension), ₱50,000 (2nd, 3 months), ₱100,000 (3rd, 6 months), ₱200,000 (4th and later, license revoked).",
                   "Warnings and cabin temperature alone have no fine."]},
        {"title": "Seat approvals", "icon": "fa-chair", "href": "/ltfrb/seating",
         "what": "Cooperatives send each vehicle's seating setup here. A change is only used after you approve it.",
         "steps": ["Compare Approved now with Asking for on each request.", "Check that the numbers match what the vehicle's franchise allows.",
                   "Press Approve to use the new limit right away, or Turn down and type the reason. The cooperative sees your reason."]},
        {"title": "Regulatory reports", "icon": "fa-chart-bar", "href": "/reports",
         "what": "Reports on every operator and vehicle that you can download.",
         "steps": ["Step 1: pick the kind of report.", "Step 2: pick the dates.", "Step 3: narrow it down if you need to, then check the preview.",
                   "Press Download PDF to print or share it, or Download CSV to open it in Excel or Google Sheets."]},
        {"title": "Settings", "icon": "fa-gear", "href": "/settings",
         "what": "Your own profile, how the website looks, and your password.",
         "steps": ["Update your name, email or mobile number, then save.", "To change your password, type the current one, then the new one twice."]},
    ]),
    "cooperative": ("You manage your cooperative's vehicles and drivers. Here is what each page is for and how to use it.", [
        {"title": "Dashboard", "icon": "fa-house", "href": "/dashboard",
         "what": "A live map of your vehicles with their passenger count and cabin temperature.",
         "steps": ["Vehicles that are overloaded or very warm stand out.", "Press a vehicle to see its details."]},
        {"title": "Vehicles", "icon": "fa-bus", "href": "/coop/fleet",
         "what": "Your vehicles, their drivers, and their seating.",
         "steps": ["Press Add a vehicle, fill in its details and seating, then save. The LTFRB checks its seating.",
                   "Use Assign driver to shift to pick who drives each vehicle.",
                   "To change how many passengers a vehicle may carry, type the new seated and standing numbers under Seating configuration and press Submit to LTFRB. The vehicle keeps its current limit until the LTFRB approves.",
                   "If the LTFRB turned down a seating setup, the reason shows on the vehicle."]},
        {"title": "Drivers", "icon": "fa-id-card", "href": "/coop/drivers",
         "what": "Your drivers' accounts.",
         "steps": ["Press Add driver, fill in their name and mobile number, then press the green button. Their login is texted to them.",
                   "Press a driver to edit their details or remove them."]},
        {"title": "Violations & enforcement", "icon": "fa-triangle-exclamation", "href": "/coop/violations",
         "what": "Your vehicles that are breaking a rule now, and what field officers did about them.",
         "steps": ["Live Violations shows what is happening now.", "Enforcement Actions shows the warnings, tickets and holds given to your vehicles."]},
        {"title": "Passenger reports", "icon": "fa-bullhorn", "href": "/passenger_reports",
         "what": "Complaints passengers sent about your vehicles.",
         "steps": ["Read each report and talk to the driver if needed.",
                   "Press Record action to write what you did, like Reprimanded the driver. You can add a note.",
                   "The passenger sees it under Actions done in the app, and the LTFRB sees it too."]},
        {"title": "Records", "icon": "fa-database", "href": "/records",
         "what": "Every overloading and high temperature incident on your vehicles.", "steps": ["Scroll or search to find a vehicle's past incidents."]},
        {"title": "Reports", "icon": "fa-chart-bar", "href": "/coop/reports",
         "what": "Reports on your vehicles that you can download.",
         "steps": ["Pick the kind of report and the dates, check the preview, then press Download PDF or Download CSV."]},
        {"title": "Settings", "icon": "fa-gear", "href": "/settings",
         "what": "Your own profile, how the website looks, and your password.",
         "steps": ["Update your details, then save.", "To change your password, type the current one, then the new one twice."]},
    ]),
}

@app.get("/help", response_class=HTMLResponse)
async def help_page(request: Request):
    if not is_logged_in(request):          return RedirectResponse(url="/login", status_code=302)
    if requires_password_change(request):  return RedirectResponse(url="/change_password", status_code=302)
    role = get_role(request)
    if role not in HELP_GUIDES:            return RedirectResponse(url="/dashboard", status_code=302)
    intro, guide = HELP_GUIDES[role]
    return TR(request, "help.html", {"role": role, "intro": intro, "guide": guide})

@app.get("/settings", response_class=HTMLResponse)
async def settings(request: Request):
    if not is_logged_in(request):          return RedirectResponse(url="/login", status_code=302)
    if requires_password_change(request):  return RedirectResponse(url="/change_password", status_code=302)
    user_data = users.get(request.session.get('username'), {})
    return TR(request, "settings.html", {"role": get_role(request), "user_data": user_data, "messages": get_flash(request)})

@app.post("/update_settings")
async def update_settings_post(request: Request):
    if not is_logged_in(request): return RedirectResponse(url="/login", status_code=302)
    username = request.session.get('username')
    role     = get_role(request)
    form_data = await request.form()
    allowed = {'admin': ['email'], 'ltfrb': ['mobile', 'email'], 'enforcer': ['mobile', 'shift_status'], 'driver': ['mobile', 'emergency_contact'], 'cooperative': ['mobile', 'email', 'address']}
    for key, value in form_data.items():
        if key in allowed.get(role, []):
            users[username][key] = clean_text(value)
    db_save_user(username, users[username])
    flash(request, "Settings updated successfully.")
    return RedirectResponse(url="/settings", status_code=302)

# --- DASHBOARDS ---
@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    if not is_logged_in(request):         return RedirectResponse(url="/login", status_code=302)
    if requires_password_change(request): return RedirectResponse(url="/change_password", status_code=302)
    role  = get_role(request)
    stats = compute_puv_stats()
    if role == 'admin':
        # System admins look after accounts, vehicles and devices. Live tracking and reports
        # belong to the LTFRB and the cooperatives, so this page shows system health only.
        return TR(request, "admin/dashboard.html", dict(admin_overview(), role=role))
    elif role == 'ltfrb':
        sorted_puvs = sorted(puv_database, key=lambda x: (x['passengers'] / pax_limit(x)) if pax_limit(x) > 0 else 0, reverse=True)
        return TR(request, "enforcer/dashboard.html", {"puvs": sorted_puvs, "role": role, "stats": stats,
                                                       "recent_reports": visible_reports(request)[:4]})
    elif role == 'driver':
        # my_puv is None when the cooperative hasn't assigned this driver a vehicle yet;
        # the template shows a "no vehicle assigned" screen instead of crashing.
        my_puv = find_driver_puv(request.session.get('username'))
        if my_puv:
            _normalize_puv(my_puv)
        return TR(request, "driver/dashboard.html", {"puv": my_puv, "role": role,
                                                     "server_now": int(time.time()),
                                                     "device_online_s": DEVICE_ONLINE_S})
    elif role == 'cooperative':
        username   = request.session.get('username')
        udata      = users.get(username, {})
        coop_puvs  = get_coop_puvs(username)
        coop_stats = compute_puv_stats_for(coop_puvs)
        return TR(request, "cooperative/dashboard.html", {"puvs": coop_puvs, "role": role, "stats": coop_stats, "user_data": udata,
                                                          "recent_reports": visible_reports(request)[:4]})
    return RedirectResponse(url="/logout", status_code=302)

# ==========================================
# ADMIN ROUTES
# ==========================================
SEAT_LABELS = {"approved": ("Approved", "green"), "pending": ("Waiting for LTFRB", "yellow"), "rejected": ("Not approved", "red")}

@app.get("/fleet", response_class=HTMLResponse)
async def fleet(request: Request):
    """The admin's Vehicles tab: the vehicle list (with each one's seat setup and sensor box),
    plus its logs on the other views: status history, readings, GPS locations and driver shifts."""
    if get_role(request) != 'admin': return RedirectResponse(url="/dashboard", status_code=302)
    view = request.query_params.get("view", "")
    if view in FLEET_VIEWS:
        return FLEET_VIEWS[view](request)
    now = int(time.time())
    rows = []
    for p in puv_database:
        _normalize_puv(p)
        owner = users.get(p.get("coop_owner") or "", {})
        st = seat_state(p)
        pend = p.get("pending_capacity") if isinstance(p.get("pending_capacity"), dict) else None
        rows.append(dict(p, sensor=sensor_state(p, now),
                         owner_name=owner.get("organization") or owner.get("full_name") or "",
                         seat_label=SEAT_LABELS[st][0], seat_tone=SEAT_LABELS[st][1], seat_pending=pend,
                         seat_total=(p.get("capacity") or 0) + (p.get("standing_capacity") or 0)))
    return TR(request, "admin/fleet.html", {"role": "admin", "puvs": rows, "tabs": _log_tabs("", request)})

@app.get("/user_management", response_class=HTMLResponse)
async def user_management(request: Request):
    if get_role(request) != 'admin': return RedirectResponse(url="/dashboard", status_code=302)
    # A few extras for each account card: the driver's PUV, a co-op's fleet size,
    # whether the mobile number is confirmed, and when the account was made.
    extras = {}
    for uname, u in users.items():
        x = {"mobile_ok": mobile_is_confirmed(u), "joined": ""}
        try:
            x["joined"] = datetime.datetime.fromisoformat(str(u.get("created_at", ""))).strftime("%b %d, %Y").replace(" 0", " ")
        except ValueError:
            pass
        if u.get("role") == "driver":
            puv = find_driver_puv(uname)
            x["puv"] = puv.get("plate", "") if puv else ""
            org = account_org(uname, u)
            x["coop_suspended"] = bool(org and users.get(org, {}).get("access_suspended"))
        elif u.get("role") == "cooperative":
            x["fleet"] = len(get_coop_puvs(uname))
            x["suspended"] = bool(u.get("access_suspended"))
            x["suspend_reason"] = (u.get("access_change") or {}).get("reason", "")
        elif u.get("role") == "enforcer":
            x["setup_pending"] = any(enforcer_setup(u).values())
        extras[uname] = x
    return TR(request, "admin/user_management.html", {"role": "admin", "users_db": users, "extras": extras,
                                                      "messages": get_flash(request)})

# --- ACCOUNTS: one way to create them ---
# Who creates what:
#   admin        -> LTFRB admins, cooperatives and field enforcers (/user_management),
#                   and can see every account
#   cooperative  -> its own drivers   (/coop/drivers)
# The login details are texted to the new account's mobile number, and emailed too when there
# is an email. Email is optional for drivers and enforcers (many don't have one). The number
# the login was texted to counts as confirmed, so these accounts skip mobile confirmation.
ACCOUNT_ROLES = ("admin", "ltfrb", "enforcer", "driver", "cooperative")
ADMIN_CREATES = ("ltfrb", "cooperative", "enforcer")
EMAIL_OPTIONAL_ROLES = ("enforcer", "driver")
_ID_PREFIX    = {"admin": "2026", "enforcer": "2027", "driver": "2028", "cooperative": "2029", "ltfrb": "2031"}

def next_account_id(role: str) -> str:
    """Next free ID number for a role, e.g. 2027004. It is also the username."""
    prefix = _ID_PREFIX.get(role, "2030")
    taken  = [int(uid[4:]) for uid in users if uid.startswith(prefix) and uid[4:].isdigit()]
    return f"{prefix}{(max(taken) + 1) if taken else 1:03d}"

def random_password(length: int = 10) -> str:
    abc = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(abc) for _ in range(length))

async def create_account(request: Request, data: dict, role: str, created_by: str, extra: dict = None) -> JSONResponse:
    """Create an account. The password is the one typed in, or a random one when left empty.
    New accounts are NOT forced to change their password (they can change it in Settings)."""
    data     = {k: (clean_text(v, 200) if k != "password" else v) for k, v in data.items()} if isinstance(data, dict) else {}
    username = (data.get("username") or "").strip() or next_account_id(role)
    password = data.get("password") or ""
    generated = not password
    if generated:
        password = random_password()

    if role not in ACCOUNT_ROLES:
        return JSONResponse({"success": False, "error": "Unknown role."})
    if not isinstance(password, str):
        return JSONResponse({"success": False, "error": "Password must be text."})
    if not re.fullmatch(r"[A-Za-z0-9._@-]{3,40}", username or ""):
        return JSONResponse({"success": False, "error": "Username can only use letters, numbers, dot, dash, underscore or @."})
    if username in users:
        return JSONResponse({"success": False, "error": "That ID or username is already taken. Please try again."})
    if len(password) < 6:
        return JSONResponse({"success": False, "error": "Password must be at least 6 characters."})

    # Name: first and last name boxes (older forms send only full_name)
    first_name = data.get("first_name", "").strip()
    last_name  = data.get("last_name", "").strip()
    full_name  = data.get("full_name", "").strip() or f"{first_name} {last_name}".strip()
    if not full_name and role != "enforcer":          # enforcers type their own name on the app
        return JSONResponse({"success": False, "error": "First name and last name are required."})

    # Mobile number (the login is texted here) and email (optional for drivers and enforcers)
    if role == "enforcer" and not (data.get("mobile") or "").strip():
        data["mobile"] = ""                           # they add and confirm it on the app
    elif role != "admin":
        num = ph_mobile(data.get("mobile"))
        if not num:
            return JSONResponse({"success": False, "error": "Enter a Philippine mobile number, like 0917 123 4567. "
                                                            "We text the login details to it."})
        data["mobile"] = local_mobile(num)
    if role == "enforcer" and not (data.get("email") or "").strip():
        data["email"] = ""
        email = (data.get("email") or "").strip()
        if email:
            if not clean_email(email):
                return JSONResponse({"success": False, "error": "That email doesn't look right. Check it, or leave it empty."
                                     if role in EMAIL_OPTIONAL_ROLES else "That email doesn't look right. Please check it."})
            data["email"] = clean_email(email)
        elif role not in EMAIL_OPTIONAL_ROLES:
            return JSONResponse({"success": False, "error": "Email is required for this account."})

    # Base record — shared by every role
    record = {
        "password":             hash_password(password),
        "role":                 role,
        "full_name":            full_name,
        "must_change_password": False,
        "created_by":           created_by,
        "created_at":           ph_now_iso(),
    }
    if first_name and last_name:
        record["first_name"] = first_name
        record["last_name"]  = last_name

    # Role-specific fields
    if role == "admin":
        record["email"]      = data.get("email", "")
        record["department"] = data.get("department", "")
        record["clearance"]  = "Level 1"

    elif role == "ltfrb":
        record["email"]    = data.get("email", "")
        record["mobile"]   = data.get("mobile", "")
        record["office"]   = data.get("office", "")
        record["position"] = data.get("position", "")

    elif role == "enforcer":
        record["email"]        = data.get("email", "")
        record["badge"]        = data.get("badge", "")
        record["precinct"]     = data.get("precinct", "")
        record["mobile"]       = data.get("mobile", "")
        record["agency"]       = data.get("agency") if data.get("agency") in AGENCIES else ""
        record["shift_status"] = "On Duty"
        # The password is a default one: the app asks for a new one at first sign-in
        record["must_change_password"] = True

    elif role == "driver":
        record["license"]           = data.get("license", "")
        record["operator"]          = data.get("operator", "")
        record["mobile"]            = data.get("mobile", "")
        record["email"]             = data.get("email", "")
        record["emergency_contact"] = data.get("emergency_contact", "")
        record["plate"]             = ""  # assigned later

    elif role == "cooperative":
        record["email"]        = data.get("email", "")
        record["organization"] = data.get("organization", "")
        record["position"]     = data.get("position", "")
        record["mobile"]       = data.get("mobile", "")
        record["address"]      = data.get("address", "")

    if extra:
        record.update(extra)

    # No mobile confirmation for accounts made here: the login is texted to this number
    if ph_mobile(record.get("mobile")):
        record["mobile_confirmed"] = ph_mobile(record.get("mobile"))

    users[username] = record
    db_save_user(username, record)
    log_audit(created_by, f"USER_CREATED: {username} ({role.upper()})",
              request.client.host if request.client else "unknown", "blue")
    # Text (and email, if there is one) the login details to the new user
    notify_results = await notify_new_user(record, username, password)
    return JSONResponse({"success": True, "username": username,
                         "password": password if generated else None,
                         "notifications": notify_results})


@app.post("/api/create_user")
async def create_user(request: Request):
    if get_role(request) != 'admin':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    data = await request.json()
    role = (data or {}).get("role", "") if isinstance(data, dict) else ""
    if role not in ADMIN_CREATES:
        return JSONResponse({"success": False, "error": "Create LTFRB admin, cooperative and enforcer accounts here. "
                                                        "Cooperatives add their own drivers."},
                            status_code=403)
    return await create_account(request, data, role, request.session.get('username', 'admin'))

@app.post("/api/delete_puv")
async def delete_puv(request: Request):
    if get_role(request) not in ['admin', 'cooperative']:
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    data   = await request.json()
    puv_id = data.get("puv_id")
    puv    = _puv_for_role(request, puv_id)
    if not puv:
        return JSONResponse({"success": False, "error": "Vehicle not found."})
    puv_database.remove(puv)
    db_delete_puv(puv['id'])
    log_audit(request.session.get('username', 'admin'), f"PUV_REMOVED: {puv['plate']}", request.client.host if request.client else "unknown", "red")
    await notify_data_changed("fleet", puv['id'])
    return JSONResponse({"success": True, "plate": puv['plate']})

@app.post("/api/delete_user")
async def delete_user(request: Request):
    if get_role(request) != 'admin':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    data     = await request.json()
    username = data.get("username", "")
    if username == request.session.get('username'):
        return JSONResponse({"success": False, "error": "You cannot delete your own account."})
    if username in users:
        del users[username]
        db_delete_user(username)
        # A deleted driver no longer drives anything: free their vehicle so the name doesn't linger
        freed = False
        for p in puv_database:
            if p.get("username") == username:
                p["username"], p["driver"] = "", "Unassigned"
                db_save_puv(p["id"], p)
                freed = True
        log_audit(request.session.get('username', 'admin'), f"USER_DELETED: {username}",
                  request.client.host if request.client else "unknown", "red")
        if freed:
            await notify_data_changed("fleet")
        return JSONResponse({"success": True})
    return JSONResponse({"success": False, "error": "User not found."})

# --- ADMIN: view account details / reset password ---
_ROLE_FIELDS = {
    "admin":       [("email", "Email"), ("department", "Department"), ("clearance", "Clearance")],
    "ltfrb":       [("email", "Email"), ("mobile", "Mobile"), ("office", "Office"), ("position", "Position")],
    "enforcer":    [("email", "Email"), ("mobile", "Mobile"), ("badge", "Badge no."), ("precinct", "Precinct"), ("shift_status", "Shift status")],
    "driver":      [("mobile", "Mobile"), ("license", "License no."), ("operator", "Operator"), ("emergency_contact", "Emergency contact")],
    "cooperative": [("email", "Email"), ("mobile", "Mobile"), ("organization", "Organization"), ("position", "Position"), ("address", "Address")],
    "passenger":   [("email", "Email"), ("mobile", "Mobile")],
}

@app.get("/api/admin/user/{username}")
async def admin_user_details(username: str, request: Request):
    if get_role(request) != 'admin':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    u = users.get(username)
    if not u:
        return JSONResponse({"success": False, "error": "User not found."}, status_code=404)
    role    = u.get("role", "")
    details = [{"label": label, "value": u.get(key, "")} for key, label in _ROLE_FIELDS.get(role, []) if u.get(key)]
    vehicle = None
    if role == "driver":
        puv = find_driver_puv(username)
        if puv:
            vehicle = f"{puv.get('plate', '')} ({puv.get('company', '')})"
    elif role == "cooperative":
        coop_puvs = get_coop_puvs(username)
        vehicle   = f"{len(coop_puvs)} vehicle{'s' if len(coop_puvs) != 1 else ''}" + (
            ": " + ", ".join(p.get('plate', '') for p in coop_puvs[:6]) if coop_puvs else "")
    log_audit(request.session.get('username', 'admin'), f"ACCOUNT_VIEWED: {username}",
              request.client.host if request.client else "unknown", "blue")
    return JSONResponse({
        "success":          True,
        "username":         username,
        "full_name":        u.get("full_name", ""),
        "first_name":       u.get("first_name", ""),
        "last_name":        u.get("last_name", ""),
        "list_name":        list_name(u),
        "created_by":       u.get("created_by", ""),
        "role":             role,
        "password_pending": bool(u.get("must_change_password", False)),
        "details":          details,
        "vehicle":          vehicle,
    })

@app.post("/api/admin/reset_password")
async def admin_reset_password(request: Request):
    if get_role(request) != 'admin':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    data     = await request.json()
    username = data.get("username", "")
    if username not in users:
        return JSONResponse({"success": False, "error": "User not found."})
    if username == request.session.get('username'):
        return JSONResponse({"success": False, "error": "Use Settings to change your own password."})
    # Readable temporary password; the user must change it on next login
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
    temp_pw  = "".join(secrets.choice(alphabet) for _ in range(10))
    set_password(username, temp_pw, must_change=True)     # also signs them out everywhere
    log_audit(request.session.get('username', 'admin'), f"PASSWORD_RESET: {username}",
              request.client.host if request.client else "unknown", "red")
    return JSONResponse({"success": True, "username": username, "password": temp_pw})

@app.get("/configure_seating")
async def configure_seating(request: Request):
    """Old Passenger limits page: seating is changed on Vehicles now."""
    if get_role(request) != 'cooperative': return RedirectResponse(url="/dashboard", status_code=302)
    return RedirectResponse(url="/coop/fleet", status_code=302)

@app.post("/api/update_capacity")
async def update_capacity(request: Request):
    """Older pages called this to change a limit straight away. A cooperative's change now goes
    to the LTFRB for approval, like every seating change."""
    return await coop_request_capacity(request)

@app.get("/audit_logs", response_class=HTMLResponse)
async def audit_logs_page(request: Request):
    if get_role(request) != 'admin': return RedirectResponse(url="/dashboard", status_code=302)
    audit_logs[:] = db_load_audit_logs()
    return TR(request, "admin/audit_logs.html", {"role": "admin", "logs": audit_logs})

# ==========================================
# SYSTEM ADMIN: monitoring and records (view only, per the use case)
# ==========================================
def ts_text(ts, seconds: bool = False) -> str:
    """Unix time -> 'Today, 2:32 PM', 'Yesterday, 2:32 PM' or 'Dec 10, 2026, 2:32 PM' (Philippine time)."""
    try:
        d = datetime.datetime.fromtimestamp(float(ts), PH_TZ)
    except (TypeError, ValueError, OSError):
        return ""
    clock = d.strftime("%I:%M:%S %p" if seconds else "%I:%M %p").lstrip("0")
    days = (datetime.datetime.now(PH_TZ).date() - d.date()).days
    day = "Today" if days == 0 else "Yesterday" if days == 1 else d.strftime("%b %d, %Y").replace(" 0", " ")
    return f"{day}, {clock}"

def dur_text(seconds) -> str:
    s = max(0, int(seconds or 0))
    if s < 60:
        return "under a minute"
    h, m = s // 3600, (s % 3600) // 60
    return f"{h} h {m} min" if h else f"{m} min"

templates.env.filters["ts_text"] = ts_text

def C(t="", sub="", tone="", icon="", strong=False, mono=False, title="", photos=None):
    """One table cell for admin/view.html. tone: green, red, yellow, gray, blue (shows a badge).
    photos: [{"id", "label"}] shows proof photo thumbnails that open full size."""
    return {"t": "" if t is None else str(t), "sub": sub or "", "tone": tone, "icon": icon,
            "strong": strong, "mono": mono, "title": title, "photos": photos or []}

def _veh_cell(p_or_plate, company=""):
    if isinstance(p_or_plate, dict):
        return C(p_or_plate.get("plate", ""), p_or_plate.get("company", ""), strong=True)
    return C(p_or_plate or "Removed vehicle", company, strong=True)

def _admin_view(request, *, title, subtitle, sections, cards=None, tabs=None, note="", live_key="", plate_filter=False):
    plates = sorted(p.get("plate", "") for p in puv_database if p.get("plate")) if plate_filter else []
    return TR(request, "admin/view.html", {"role": "admin", "title": title, "subtitle": subtitle, "sections": sections,
                                          "cards": cards or [], "tabs": tabs or [], "note": note, "live_key": live_key,
                                          "plates": plates, "plate": request.query_params.get("plate", "")})

def _picked_puv(request):
    plate = clean_text(request.query_params.get("plate", ""), 20).upper()
    return next((p for p in puv_database if str(p.get("plate", "")).upper() == plate), None) if plate else None

def _log_tabs(active: str, request) -> list:
    """The views of the Vehicles tab. The picked vehicle carries over between the log views."""
    plate = request.query_params.get("plate", "")
    q = f"&plate={quote(plate)}" if plate else ""
    tabs = [("", "All vehicles", "fa-bus"), ("status", "Status history", "fa-wave-square"),
            ("readings", "Passengers & temperature", "fa-gauge"), ("gnss", "GPS locations", "fa-satellite"),
            ("shifts", "Driver shifts", "fa-user-clock")]
    return [{"label": l, "icon": i, "href": f"/fleet?view={k}{q}" if k else "/fleet", "active": k == active} for k, l, i in tabs]

def _enf_tabs(active: str) -> list:
    return [{"label": "Dispatch orders", "icon": "fa-location-crosshairs", "href": "/admin/dispatch", "active": active == "dispatch"},
            {"label": "Enforcement actions", "icon": "fa-gavel", "href": "/admin/enforcement", "active": active == "enforcement"}]

STATUS_EVENTS = {
    "online":         ("Sensor box turned on", "green", "fa-plug-circle-check"),
    "offline":        ("Sensor box stopped sending", "gray", "fa-plug-circle-xmark"),
    "overload_start": ("Overloaded", "red", "fa-triangle-exclamation"),
    "overload_end":   ("Back within the limit", "green", "fa-circle-check"),
    "heat_start":     ("Very warm", "yellow", "fa-temperature-high"),
    "heat_end":       ("Temperature normal again", "green", "fa-temperature-low"),
}

@app.get("/admin/logs")
@app.get("/admin/logs/{view}")
@app.get("/admin/seating")
async def old_vehicle_log_links(request: Request, view: str = ""):
    # Vehicle logs and seat setups are part of the Vehicles tab now
    q = f"?view={quote(view)}" if view in ("status", "readings", "gnss", "shifts") else ""
    return RedirectResponse(url="/fleet" + q, status_code=302)

def admin_status_logs(request: Request):
    pick, vehicles = _picked_puv(request), {str(p["id"]): p for p in puv_database}
    recs = db_load_records("status", ref=pick["id"] if pick else None, limit=400)
    rows = []
    for r in recs:
        label, tone, icon = STATUS_EVENTS.get(r.get("event"), (r.get("event", ""), "gray", "fa-circle"))
        if r.get("event", "").startswith("overload"):
            detail = f"{r.get('passengers', 0)} passengers, limit {r.get('capacity', 0)}"
        elif r.get("event", "").startswith("heat"):
            detail = f"Cabin {r.get('temp', 0)}°C (limit {HOT_C:g}°C)"
        else:
            detail = f"Driver: {r.get('driver_name') or 'Unassigned'}"
        p = vehicles.get(str(r.get("ref")))
        rows.append([C(ts_text(r["ts"])), _veh_cell(p) if p else _veh_cell(r.get("plate")), C(label, tone=tone, icon=icon), C(detail)])
    now = int(time.time())
    states = [sensor_state(p, now)["state"] for p in puv_database]
    day = sum(1 for r in recs if r["ts"] >= time.time() - 86400)
    cards = [{"label": "Sensor boxes online", "value": states.count("online"), "sub": f"of {len(states)} vehicles", "tone": "green"},
             {"label": "Offline", "value": states.count("offline"), "sub": "stopped sending data", "tone": "gray"},
             {"label": "Never connected", "value": states.count("never"), "sub": "no reading yet", "tone": "yellow"},
             {"label": "Events, last 24 h", "value": day, "sub": pick["plate"] if pick else "all vehicles", "tone": "blue"}]
    return _admin_view(request, title="Vehicle status history", subtitle="Vehicle status logs: when each vehicle's sensor box turned on or off, and when the vehicle was overloaded or very warm.",
                       tabs=_log_tabs("status", request), cards=cards, plate_filter=True, live_key="status",
                       sections=[{"columns": ["When", "Vehicle", "What happened", "Details"], "rows": rows,
                                  "empty": "No status changes saved yet. They appear once sensor boxes send readings."}],
                       note="Newest first. Pick a vehicle at the top right to see only that one. Shows up to 400 events; anything older than 60 days is cleared.")

def admin_sensor_readings(request: Request):
    pick, now = _picked_puv(request), int(time.time())
    latest = []
    for p in sorted(puv_database, key=lambda x: x.get("plate", "")):
        if pick and p is not pick:
            continue
        _normalize_puv(p)
        st = sensor_state(p, now)
        over = p["passengers"] > pax_limit(p)
        latest.append([_veh_cell(p),
                       C(f"{p['passengers']} / {pax_limit(p)}", "over the limit" if over else "", tone="red" if over else ""),
                       C(f"{p.get('temp', 0)}°C" if p.get("device_ts") else "—", tone="yellow" if p.get("temp", 0) >= HOT_C else ""),
                       C(f"{round(p['humidity'])}%" if isinstance(p.get("humidity"), (int, float)) else "—"),
                       C(st["label"], st["ago"], tone={"online": "green", "offline": "gray", "never": "yellow"}[st["state"]]),
                       C(ts_text(p["device_ts"], True) if p.get("device_ts") else "No reading yet")])
    hist = []
    for r in db_load_records("reading", ref=pick["id"] if pick else None, limit=300):
        over = (r.get("passengers") or 0) > (r.get("capacity") or 0)
        hist.append([C(ts_text(r["ts"], True)), _veh_cell(r.get("plate")),
                     C(f"{r.get('passengers', 0)} / {r.get('capacity', 0)}", tone="red" if over else ""),
                     C(f"{r.get('temp', 0)}°C", tone="yellow" if (r.get("temp") or 0) >= HOT_C else ""),
                     C(f"{round(r['humidity'])}%" if isinstance(r.get("humidity"), (int, float)) else "—"),
                     C(r.get("driver_name") or "Unassigned")])
    return _admin_view(request, title="Passenger and temperature readings", subtitle="Sensor readings: the passenger count, cabin temperature and humidity each vehicle's sensor box sends.",
                       tabs=_log_tabs("readings", request), plate_filter=True, live_key="readings",
                       sections=[{"title": "Latest reading", "columns": ["Vehicle", "Passengers", "Temperature", "Humidity", "Sensor box", "Last reading"],
                                  "rows": latest, "empty": "No vehicles yet."},
                                 {"title": "Earlier readings", "columns": ["When", "Vehicle", "Passengers", "Temperature", "Humidity", "Driver"],
                                  "rows": hist, "empty": "No readings saved yet."}],
                       note="A reading is saved each time the count or temperature changes, and at least once a minute while the sensor box is on. "
                            f"Highlighted passengers mean more than the limit; highlighted temperature means {HOT_C:g}°C or hotter.")

def admin_gnss_readings(request: Request):
    pick = _picked_puv(request)
    latest = []
    for p in sorted(puv_database, key=lambda x: x.get("plate", "")):
        if pick and p is not pick:
            continue
        _normalize_puv(p)
        has = p.get("has_gps") and p.get("gps_ts")
        latest.append([_veh_cell(p),
                       C(f"{float(p['lat']):.5f}, {float(p['lng']):.5f}" if has else "No GPS fix yet", mono=bool(has)),
                       C(p.get("loc_name") if has else "—"),
                       C(p.get("speed") or "—" if has else "—"),
                       C(ts_text(p["gps_ts"], True) if has else "—", ago_text(p["gps_ts"]) if has else "")])
    hist = []
    for r in db_load_records("gnss", ref=pick["id"] if pick else None, limit=300):
        try:
            coords = f"{float(r.get('lat')):.5f}, {float(r.get('lng')):.5f}"
        except (TypeError, ValueError):
            coords = "—"
        hist.append([C(ts_text(r["ts"], True)), _veh_cell(r.get("plate")), C(coords, mono=True),
                     C(r.get("loc_name") or "—"), C(r.get("speed") or "—")])
    return _admin_view(request, title="GPS locations", subtitle="GNSS readings: where each vehicle's sensor box says it is.",
                       tabs=_log_tabs("gnss", request), plate_filter=True, live_key="gnss",
                       sections=[{"title": "Latest position", "columns": ["Vehicle", "Coordinates", "Place", "Speed", "GPS fix"],
                                  "rows": latest, "empty": "No vehicles yet."},
                                 {"title": "Earlier locations", "columns": ["When", "Vehicle", "Coordinates", "Place", "Speed"],
                                  "rows": hist, "empty": "No GPS positions saved yet."}],
                       note="A location is saved each time the vehicle moves, and at least once a minute while the GPS works. "
                            "When the GPS has no signal, nothing is saved.")

def driver_shifts(days: int = 30, pick=None) -> list:
    """Shifts from the status logs: from 'sensor box online' until it went offline.
    The newest shift of a vehicle that is still online is ongoing."""
    recs = db_load_records("status", ref=pick["id"] if pick else None, since=time.time() - days * 86400,
                           limit=5000, oldest_first=True)
    vehicles, now = {str(p["id"]): p for p in puv_database}, time.time()
    open_by_vehicle, shifts = {}, []
    for r in recs:
        ref = str(r.get("ref"))
        if r.get("event") == "online":
            if ref in open_by_vehicle:                     # a start with no end saved: close it at this start
                open_by_vehicle[ref]["end"] = r["ts"]
            sh = {"ref": ref, "plate": r.get("plate"), "driver": r.get("driver", ""), "driver_name": r.get("driver_name") or "Unassigned",
                  "start": r["ts"], "end": None}
            shifts.append(sh)
            open_by_vehicle[ref] = sh
        elif r.get("event") == "offline" and ref in open_by_vehicle:
            open_by_vehicle.pop(ref)["end"] = r["ts"]
    for ref, sh in open_by_vehicle.items():
        p = vehicles.get(ref) or {}
        last = p.get("device_ts") or sh["start"]
        if now - last <= DEVICE_ONLINE_S:
            sh["ongoing"], sh["end"] = True, now
        else:
            sh["end"] = last
    for sh in shifts:
        p = vehicles.get(sh["ref"]) or {}
        sh["company"] = p.get("company", "")
        sh["length"] = max(0, (sh["end"] or sh["start"]) - sh["start"])
    shifts.sort(key=lambda x: x["start"], reverse=True)
    return shifts

def admin_driver_shifts(request: Request):
    pick = _picked_puv(request)
    shifts = driver_shifts(30, pick)
    rows = [[C(sh["driver_name"], strong=True), _veh_cell(sh["plate"], sh["company"]), C(ts_text(sh["start"])),
             C("—" if sh.get("ongoing") else ts_text(sh["end"])), C(dur_text(sh["length"])),
             C("On shift now", tone="green", icon="fa-circle-play") if sh.get("ongoing") else C("Ended", tone="gray")]
            for sh in shifts]
    week = [sh for sh in shifts if sh["start"] >= time.time() - 7 * 86400]
    cards = [{"label": "On shift now", "value": sum(1 for sh in shifts if sh.get("ongoing")), "sub": "sensor box running", "tone": "green"},
             {"label": "Shifts, last 7 days", "value": len(week), "sub": pick["plate"] if pick else "all vehicles", "tone": "blue"},
             {"label": "Hours, last 7 days", "value": round(sum(sh["length"] for sh in week) / 3600, 1), "sub": "time on the road", "tone": "blue"}]
    return _admin_view(request, title="Driver shifts", subtitle="When each driver was on the road, from the sensor box in their vehicle.",
                       tabs=_log_tabs("shifts", request), cards=cards, plate_filter=True, live_key="shifts",
                       sections=[{"columns": ["Driver", "Vehicle", "Started", "Ended", "Length", "Status"], "rows": rows,
                                  "empty": "No shifts yet. A shift starts when a vehicle's sensor box comes on."}],
                       note="A shift starts when the vehicle's sensor box turns on and ends when it stops sending readings "
                            f"for {DEVICE_ONLINE_S / 60:g} minutes. The driver is whoever is assigned to the vehicle when the shift starts. Shows the last 30 days.")

FLEET_VIEWS = {"status": admin_status_logs, "readings": admin_sensor_readings,
               "gnss": admin_gnss_readings, "shifts": admin_driver_shifts}

@app.get("/admin/dispatch", response_class=HTMLResponse)
async def admin_dispatch_orders(request: Request):
    if get_role(request) != 'admin': return RedirectResponse(url="/dashboard", status_code=302)
    recs = [dispatch_view(r) for r in db_load_records("dispatch", limit=300)]
    why = {"OVERLOAD": "Overloaded", "THERMAL": "Very warm"}
    rows = [[C(r["issued_text"]), _veh_cell(r.get("plate"), r.get("company", "")),
             C(", ".join(why.get(v, v) for v in r.get("violations") or []) or "Sent by the LTFRB",
               f"{r.get('passengers', 0)}/{r.get('capacity', 0)} passengers · {r.get('temp', 0)}°C"),
             C(r.get("officer_name", ""), r.get("note", "")), C(r.get("issued_by_name") or r.get("issued_by", "")),
             C(r["status_label"], tone=r["tone"]),
             C(r["closed_text"] or "—", (f"Citation {r['citation']}" if r.get("citation") else (f"by {r['closed_by_name']}" if r.get("closed_by") else "")))]
            for r in recs]
    count = lambda st: sum(1 for r in recs if r.get("status") == st)
    cards = [{"label": "Open", "value": count("open"), "sub": "waiting for an officer", "tone": "red"},
             {"label": "Officer responded", "value": count("handled"), "sub": "interception filed", "tone": "green"},
             {"label": "Cancelled", "value": count("cancelled"), "sub": "by the LTFRB", "tone": "gray"}]
    return _admin_view(request, title="Dispatch orders", subtitle="Orders the LTFRB sent to field officers, and what happened to them.",
                       tabs=_enf_tabs("dispatch"), cards=cards, live_key="dispatch",
                       sections=[{"columns": ["Sent", "Vehicle", "Why", "Sent to", "Sent by", "Status", "Closed"], "rows": rows,
                                  "empty": "The LTFRB hasn't sent any dispatch orders yet."}],
                       note="An order closes when a field officer files an interception for that vehicle on the app, or when the LTFRB cancels it.")

@app.get("/admin/enforcement", response_class=HTMLResponse)
async def admin_enforcement_actions(request: Request):
    if get_role(request) != 'admin': return RedirectResponse(url="/dashboard", status_code=302)
    why = {"OVERLOAD": "Overloaded", "THERMAL": "Very warm"}
    tone = {"warning": "gray", "ticket": "yellow", "apprehend": "red"}
    rows, counts = [], {k: 0 for k in ACTION_LABELS}
    for c in reversed(citations_db):
        r = _record_row(c, "")
        counts[r["action"]] = counts.get(r["action"], 0) + 1
        rows.append([C(report_engine.fmt_when(r["at"]) if r["at"] else r["date"]), C(r["serial"], mono=True),
                     _veh_cell(r["plate"], r["company"]), C(r["action_label"], tone=tone.get(r["action"], "gray")),
                     C(", ".join(why.get(v, v) for v in r["violations"]) or "—"),
                     C(r["officer_name"], r["agency"]), C(r["fine"] or "—", r["penalty"]),
                     C(r["status"].title(), tone="green" if r["status"] in ("PAID", "RESOLVED") else "yellow"),
                     C("" if r["photos"] else "—", photos=r["photos"]),
                     C("App" if c.get("source") == "mobile" else "Website")])
    cards = [{"label": "All actions", "value": len(rows), "sub": "by field officers", "tone": "blue"},
             {"label": "Citation tickets", "value": counts.get("ticket", 0), "sub": "₱20,000 and up, by offense", "tone": "yellow"},
             {"label": "Hold / flag", "value": counts.get("apprehend", 0), "sub": "vehicle held", "tone": "red"},
             {"label": "Warnings", "value": counts.get("warning", 0), "sub": "no fine", "tone": "gray"}]
    return _admin_view(request, title="Enforcement actions", subtitle="Every warning, ticket and hold field officers filed.",
                       tabs=_enf_tabs("enforcement"), cards=cards, live_key="enforcement",
                       sections=[{"columns": ["When", "Serial", "Vehicle", "Action", "Violation", "Officer", "Fine", "Status", "Photos", "Filed on"],
                                  "rows": rows, "empty": "No enforcement actions yet."}])

# --- SYSTEM ADMIN: Manage Organizational Access: suspend or restore a cooperative (button on Users & accounts) ---
@app.post("/api/admin/organizations")
async def admin_set_org_access(request: Request):
    if get_role(request) != 'admin':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    uname = data.get("username", "")
    u = users.get(uname)
    if not u or u.get("role") != "cooperative":
        return JSONResponse({"success": False, "error": "Cooperative not found."}, status_code=404)
    suspend = bool(data.get("suspend"))
    reason = clean_text(data.get("reason", ""), 300)
    if suspend and not reason:
        return JSONResponse({"success": False, "error": "Please give a reason. The cooperative sees it when they try to sign in."})
    me = request.session.get("username", "admin")
    u["access_suspended"] = suspend
    u["access_change"] = {"at": ph_now_iso(), "by": me, "reason": reason if suspend else "", "suspended": suspend}
    db_save_user(uname, u)
    name = u.get("organization") or u.get("full_name") or uname
    log_audit(me, f"{'ORG_SUSPENDED' if suspend else 'ORG_RESTORED'}: {name}", request.client.host if request.client else "unknown",
              "red" if suspend else "green")
    return JSONResponse({"success": True, "suspended": suspend})

@app.get("/records", response_class=HTMLResponse)
async def records(request: Request):
    role = get_role(request)
    if role not in ['ltfrb', 'cooperative']: return RedirectResponse(url="/dashboard", status_code=302)
    if role == 'cooperative':
        username  = request.session.get('username')
        puvs      = get_coop_puvs(username)
        stats     = compute_puv_stats_for(puvs)
    else:
        puvs  = puv_database
        stats = compute_puv_stats()
    return TR(request, "records.html", {"role": role, "puvs": puvs, "stats": stats})

@app.get("/admin_reports", response_class=HTMLResponse)
async def admin_reports(request: Request):
    # Reports moved to the LTFRB and cooperative accounts; old bookmarks land on the dashboard.
    return RedirectResponse(url="/dashboard", status_code=302)

# ==========================================
# ENFORCER ROUTES
# ==========================================
@app.get("/intercepts", response_class=HTMLResponse)
async def intercepts(request: Request):
    if not is_logged_in(request): return RedirectResponse(url="/login", status_code=302)
    if get_role(request) not in ('ltfrb', 'cooperative'): return RedirectResponse(url="/dashboard", status_code=302)
    violators = [p for p in puv_database if p['passengers'] > pax_limit(p) or p.get('temp', 0) >= HOT_C]
    stats     = compute_puv_stats()
    return TR(request, "intercepts.html", {"role": get_role(request), "puvs": violators, "stats": stats,
                                           "officers": field_officers()})

@app.get("/citations", response_class=HTMLResponse)
async def citations(request: Request):
    if get_role(request) != 'ltfrb': return RedirectResponse(url="/dashboard", status_code=302)
    return TR(request, "enforcer/citations.html", {"role": "ltfrb", "citations": list(reversed(citations_db))})   # newest first

# ==========================================
# REPORTS: LTFRB regulatory reports, cooperative reports, and the system admin's global reports
# ==========================================
REPORT_ROLES = ("ltfrb", "cooperative", "admin")

def report_scope(request: Request) -> dict:
    """Everything a report may use, already limited to this account: the LTFRB sees every
    operator, a cooperative only its own vehicles and what happened to them."""
    role     = get_role(request)
    username = request.session.get("username", "")
    if role == "cooperative":
        puvs   = get_coop_puvs(username)
        plates = {(p.get("plate") or "").upper() for p in puvs}
        cits   = [c for c in citations_db if (c.get("plate") or "").upper() in plates]
        reps   = [c for c in complaints_db if (c.get("plate") or "").upper() in plates]
        u      = users.get(username, {})
        org    = u.get("organization") or u.get("full_name") or username
    else:
        puvs, cits, reps, org = puv_database, citations_db, complaints_db, "All operators"
    now_ts = int(time.time())
    rows = []
    for p in puvs:
        _normalize_puv(p)
        rows.append(dict(p, sensor=sensor_state(p, now_ts)))
    names = {k: {"full_name": v.get("full_name", ""), "role": v.get("role", "")} for k, v in users.items()
             if v.get("role") in ("enforcer", "ltfrb")}      # officer names only
    return {"role": role, "org": org, "puvs": rows, "citations": list(cits), "complaints": list(reps),
            "users": names, "now": datetime.datetime.now(PH_TZ).replace(tzinfo=None)}

def _report_params(request: Request) -> dict:
    keys = ("range", "from", "to", "plate", "company", "cit_status", "action", "pr_status", "pr_type", "show", "min_incidents")
    return {k: clean_text(request.query_params.get(k, ""), 80) for k in keys}

def _reports_page(request: Request, role: str):
    scope = report_scope(request)
    kinds = report_engine.reports_for(role)
    plates = sorted({p.get("plate", "") for p in scope["puvs"] if p.get("plate")})
    companies = sorted({p.get("company", "") for p in scope["puvs"] if p.get("company")}) if role in ("ltfrb", "admin") else []
    today = scope["now"].date()
    return TR(request, "reports.html", {
        "role": role, "kinds": kinds, "plates": plates, "companies": companies,
        "choices": report_engine.FILTER_CHOICES, "org": scope["org"],
        "today": today.isoformat(), "month_ago": (today - datetime.timedelta(days=29)).isoformat(),
        "start_kind": request.query_params.get("type", "summary"),
    })

@app.get("/reports", response_class=HTMLResponse)
async def ltfrb_reports(request: Request):
    if get_role(request) != 'ltfrb': return RedirectResponse(url="/dashboard", status_code=302)
    return _reports_page(request, "ltfrb")

@app.get("/admin/reports", response_class=HTMLResponse)
async def admin_global_reports(request: Request):
    if get_role(request) != 'admin': return RedirectResponse(url="/dashboard", status_code=302)
    return _reports_page(request, "admin")

@app.get("/api/reports")
async def api_reports(request: Request):
    """The report as data, for the page's preview."""
    if get_role(request) not in REPORT_ROLES:
        return JSONResponse({"error": "Unauthorized"}, status_code=403)
    kind = clean_text(request.query_params.get("type", "summary"), 30)
    try:
        return JSONResponse(report_engine.build_report(kind, report_scope(request), _report_params(request)))
    except Exception as e:
        print(f"[reports] {kind} failed: {e}")
        return JSONResponse({"error": "That report couldn't be made right now. Please try again."}, status_code=500)

@app.get("/reports/download")
async def download_report(request: Request):
    """The same report as a PDF or CSV file."""
    if get_role(request) not in REPORT_ROLES:
        return RedirectResponse(url="/dashboard", status_code=302)
    kind = clean_text(request.query_params.get("type", "summary"), 30)
    fmt  = "csv" if request.query_params.get("format") == "csv" else "pdf"
    rep  = report_engine.build_report(kind, report_scope(request), _report_params(request))
    stem = re.sub(r"[^A-Za-z0-9]+", "-", f"MaxSeat {rep['title']} {rep['period']}").strip("-")[:120]
    try:
        body = report_engine.render_csv(rep) if fmt == "csv" else report_engine.render_pdf(rep)
    except Exception as e:
        print(f"[reports] {fmt} export of {kind} failed: {e}")
        return HTMLResponse("<p>Sorry, the file couldn't be made right now. Please go back and try again.</p>", status_code=500)
    log_audit(request.session.get("username", ""), f"REPORT_DOWNLOADED: {rep['title']} ({fmt.upper()})",
              request.client.host if request.client else "unknown", "blue")
    media = "text/csv; charset=utf-8" if fmt == "csv" else "application/pdf"
    return Response(content=body, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{stem}.{fmt}"', "Cache-Control": "no-store"})

# --- LTFRB: Issue Dispatch Order to Field Officer ---
# An order is saved as a record (kind "dispatch"). While it's open the vehicle also carries it
# (puv["dispatch"]), so the driver's screen and the officers' app see it without another lookup.
# It closes when a field officer files an interception for that plate, or when the LTFRB cancels it.
def field_officers() -> list:
    """Enforcer accounts an order can go to, on duty first."""
    order = {"On Duty": 0, "On Break": 1, "Off Duty": 2}
    rows = [{"username": k, "name": list_name(v) or v.get("full_name") or f"ID {k}",
             "agency": v.get("agency", ""), "shift": v.get("shift_status") or "On Duty"}
            for k, v in users.items() if v.get("role") == "enforcer"]
    return sorted(rows, key=lambda r: (order.get(r["shift"], 3), r["name"].lower()))

# --- Field officers' locations (shared by the enforcer app while On Duty) ---
# Kept in their own store, one entry per officer, so frequent updates never rewrite the account.
_officer_loc    = TokenStore("officerloc")      # username -> {"lat","lng","acc","ts","at","bg"}
OFFICER_FRESH_S = 180                           # older than this shows as "last seen", not live

def report_dispatch(c: dict):
    """The LTFRB's officer order on a passenger report, or None."""
    d = (c or {}).get("dispatch")
    return d if isinstance(d, dict) and d.get("at") else None

def report_for_officer(c: dict, username: str) -> bool:
    """An enforcer sees a passenger report only after the LTFRB sent them (or any officer) to it."""
    d = report_dispatch(c)
    return bool(d) and (not d.get("officer") or d.get("officer") == username)

def officers_overview():
    """Every field officer for the LTFRB's Field officers page: duty, last known place, current orders.
    Returns (officers, orders that went to any officer on duty)."""
    now = time.time()
    locs = dict(_officer_loc.items())
    orders = {}
    for p in puv_database:
        d = open_dispatch(p)
        if d:
            orders.setdefault(d.get("officer") or "*", []).append(
                {"kind": "vehicle", "label": f"Vehicle {p.get('plate', '')}", "at": report_engine.fmt_when(d.get("at")), "note": d.get("note", "")})
    for c in complaints_db:
        d = report_dispatch(c)
        if d and c.get("status", "open") != "resolved":
            orders.setdefault(d.get("officer") or "*", []).append(
                {"kind": "report", "label": f"Report {c.get('serial', '')} · {c.get('plate', '')}", "at": report_engine.fmt_when(d.get("at")), "note": d.get("note", "")})
    rows = []
    for o in field_officers():
        u = users.get(o["username"], {})
        loc = locs.get(o["username"]) if o["shift"] != "Off Duty" else None
        loc = loc if isinstance(loc, dict) and _valid_coords(loc.get("lat"), loc.get("lng")) else None
        rows.append({**o, "badge": u.get("badge", ""), "station": u.get("precinct", ""),
                     "lat": loc["lat"] if loc else None, "lng": loc["lng"] if loc else None,
                     "acc": loc.get("acc") if loc else None, "background": bool(loc and loc.get("bg")),
                     "seen": ago_text(loc["ts"]) if loc else "", "seen_at": report_engine.fmt_when(loc.get("at")) if loc else "",
                     "live": bool(loc) and o["shift"] == "On Duty" and now - loc["ts"] <= OFFICER_FRESH_S,
                     "orders": orders.get(o["username"], [])})
    return rows, orders.get("*", [])

def open_dispatch(puv: dict):
    d = puv.get("dispatch")
    return d if isinstance(d, dict) and d.get("id") else None

def dispatch_view(rec: dict) -> dict:
    """A dispatch record ready for a page."""
    st = rec.get("status", "open")
    return dict(rec, status_label={"open": "Open", "handled": "Officer responded", "cancelled": "Cancelled"}.get(st, st),
                tone={"open": "red", "handled": "green", "cancelled": "gray"}.get(st, "gray"),
                issued_text=report_engine.fmt_when(rec.get("issued_at")),
                closed_by_name=(list_name(users.get(rec.get("closed_by") or "", {})) or rec.get("closed_by", "")) if rec.get("closed_by") else "",
                closed_text=report_engine.fmt_when(rec.get("closed_at")) if rec.get("closed_at") else "")

def close_dispatch(puv: dict, status: str, by: str, citation: str = "") -> bool:
    """Close the vehicle's open order (status handled or cancelled). Returns True if there was one."""
    d = open_dispatch(puv)
    if not d:
        return False
    rec = db_get_record(d["id"]) or {}
    if rec and rec.get("status") == "open":
        rec.update(status=status, closed_at=ph_now_iso(), closed_by=by, citation=citation)
        db_update_record(d["id"], rec)
    puv.pop("dispatch", None)
    db_save_puv(puv["id"], puv)
    return True

@app.get("/field_officers", response_class=HTMLResponse)
async def field_officers_page(request: Request):
    if get_role(request) != 'ltfrb': return RedirectResponse(url="/dashboard", status_code=302)
    compute_puv_stats()
    officers, any_orders = officers_overview()
    needing = [{"id": p["id"], "plate": p["plate"], "lat": p["lat"], "lng": p["lng"], "has_gps": p["has_gps"],
                "passengers": p["passengers"], "limit": p["limit"], "temp": p.get("temp", 0),
                "is_violator": p["is_violator"], "is_overheating": p["is_overheating"], "sent": bool(open_dispatch(p))}
               for p in puv_database if p["is_violator"] or p["is_overheating"]]
    return TR(request, "enforcer/field_officers.html", {
        "role": "ltfrb", "officers": officers, "any_orders": any_orders, "needing": needing,
    })

@app.get("/api/ltfrb/officers")
async def ltfrb_officers(request: Request):
    """Polled by the Field officers page to move the officers on the map."""
    if get_role(request) != 'ltfrb':
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    officers, any_orders = officers_overview()
    return JSONResponse({"officers": officers, "any_orders": any_orders}, headers={"Cache-Control": "no-store"})

@app.get("/dispatch_orders", response_class=HTMLResponse)
async def dispatch_orders(request: Request):
    if get_role(request) != 'ltfrb': return RedirectResponse(url="/dashboard", status_code=302)
    compute_puv_stats()
    needing = [p for p in puv_database if (p['is_violator'] or p['is_overheating']) and not open_dispatch(p)]
    records = [dispatch_view(r) for r in db_load_records("dispatch", limit=150)]
    return TR(request, "enforcer/dispatch_order.html", {
        "role": "ltfrb", "needing": needing, "officers": field_officers(),
        "open_orders": [r for r in records if r.get("status") == "open"],
        "closed_orders": [r for r in records if r.get("status") != "open"][:60],
    })

@app.post("/api/ltfrb/dispatch")
async def ltfrb_issue_dispatch(request: Request):
    if get_role(request) != 'ltfrb':
        return JSONResponse({"success": False, "error": "Only LTFRB admins send dispatch orders."}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    pid = _as_int(data.get("puv_id"), None)
    puv = next((p for p in puv_database if p.get("id") == pid), None)
    if not puv:
        return JSONResponse({"success": False, "error": "Vehicle not found."})
    if open_dispatch(puv):
        return JSONResponse({"success": False, "error": f"{puv['plate']} already has an open dispatch order."})
    officer = clean_text(data.get("officer", ""), 60)
    if officer and users.get(officer, {}).get("role") != "enforcer":
        return JSONResponse({"success": False, "error": "Pick a field officer from the list."})
    note = clean_text(data.get("note", ""), 300)
    _normalize_puv(puv)
    pax, cap, temp = puv["passengers"], pax_limit(puv), puv.get("temp", 0)
    me = request.session.get('username', 'ltfrb')
    officer_name = (list_name(users[officer]) or f"ID {officer}") if officer else "Any field officer on duty"
    rec = {"plate": puv["plate"], "company": puv.get("company", ""), "coop_owner": puv.get("coop_owner", ""),
           "driver": puv.get("driver", ""), "status": "open", "issued_at": ph_now_iso(), "issued_by": me,
           "issued_by_name": list_name(users.get(me, {})) or me, "officer": officer, "officer_name": officer_name,
           "note": note, "passengers": pax, "capacity": cap, "temp": temp, "loc_name": puv.get("loc_name", ""),
           "lat": puv.get("lat"), "lng": puv.get("lng"),
           "violations": [v for v, hit in (("OVERLOAD", pax > cap > 0), ("THERMAL", temp >= HOT_C)) if hit]}
    rec_id = db_add_records([("dispatch", puv["id"], time.time(), rec)])[0]
    puv["dispatch"] = {"id": rec_id, "at": rec["issued_at"], "officer": officer, "officer_name": officer_name, "note": note}
    db_save_puv(puv["id"], puv)
    log_audit(me, f"DISPATCH_ISSUED: {puv['plate']} · {officer_name}", request.client.host if request.client else "unknown", "red")
    await notify_data_changed("dispatch", puv["id"])
    return JSONResponse({"success": True, "id": rec_id, "plate": puv["plate"], "officer_name": officer_name})

@app.post("/api/ltfrb/dispatch/{order_id}/cancel")
async def ltfrb_cancel_dispatch(order_id: int, request: Request):
    if get_role(request) != 'ltfrb':
        return JSONResponse({"success": False, "error": "Only LTFRB admins cancel dispatch orders."}, status_code=403)
    rec = db_get_record(order_id)
    if not rec or rec.get("kind") != "dispatch":
        return JSONResponse({"success": False, "error": "Order not found."}, status_code=404)
    if rec.get("status") != "open":
        return JSONResponse({"success": False, "error": "This order is already closed."})
    me = request.session.get('username', 'ltfrb')
    puv = next((p for p in puv_database if str(p.get("id")) == str(rec.get("ref"))), None)
    if puv and (open_dispatch(puv) or {}).get("id") == rec["id"]:
        close_dispatch(puv, "cancelled", me)
    else:                                      # vehicle removed since: just close the record
        rec.update(status="cancelled", closed_at=ph_now_iso(), closed_by=me)
        db_update_record(rec["id"], rec)
    log_audit(me, f"DISPATCH_CANCELLED: {rec.get('plate', '')}", request.client.host if request.client else "unknown", "blue")
    await notify_data_changed("dispatch", rec.get("ref"))
    return JSONResponse({"success": True})

@app.get("/interception_status")
async def interception_status(request: Request):
    # Submit Interception Status belongs to the field officer (mobile app). Old links land on Dispatch.
    return RedirectResponse(url="/dispatch_orders" if get_role(request) == 'ltfrb' else "/dashboard", status_code=302)

# ==========================================
# COOPERATIVE ROUTES
# ==========================================
def assignable_drivers(coop_username: str) -> dict:
    """Drivers a cooperative can pick for a vehicle: existing driver accounts that are free,
    or already drive one of this cooperative's vehicles. Deleted accounts and drivers on
    another cooperative's vehicle are left out. Sorted by last name."""
    mine = {p["id"] for p in get_coop_puvs(coop_username)}
    taken_elsewhere = {p.get("username") for p in puv_database if p.get("username") and p["id"] not in mine}
    pool = {k: v for k, v in users.items() if v.get("role") == "driver" and k not in taken_elsewhere
            and v.get("coop_owner") in (None, "", coop_username)}
    return dict(sorted(pool.items(), key=lambda kv: (list_name(kv[1]) or kv[0]).lower()))

# Old links to the separate enforcer page: enforcers are on Users & accounts now
@app.get("/enforcers")
@app.get("/ltfrb/enforcers")
async def old_enforcers_link(request: Request):
    return RedirectResponse(url="/user_management" if get_role(request) == 'admin' else "/dashboard", status_code=302)

# --- CO-OPS: their own driver accounts ---
@app.post("/api/coop/drivers")
async def coop_create_driver(request: Request):
    if get_role(request) != 'cooperative':
        return JSONResponse({"success": False, "error": "Only cooperatives can add drivers here."}, status_code=403)
    me = request.session.get('username', '')
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    data["operator"] = users.get(me, {}).get("organization") or me
    puv_id = data.pop("assigned_puv_id", None)
    res = await create_account(request, data, "driver", me, extra={"coop_owner": me})
    out = json.loads(res.body)
    if out.get("success") and puv_id not in (None, ""):
        puv = next((p for p in get_coop_puvs(me) if p["id"] == _as_int(puv_id, -1)), None)
        if puv:
            puv["username"] = out["username"]
            puv["driver"]   = users[out["username"]].get("full_name", out["username"])
            db_save_puv(puv["id"], puv)
            out["vehicle"] = puv.get("plate")
            await notify_data_changed("fleet")
    return JSONResponse(out, status_code=res.status_code)

@app.get("/coop/fleet", response_class=HTMLResponse)
async def coop_fleet(request: Request):
    if get_role(request) != 'cooperative': return RedirectResponse(url="/dashboard", status_code=302)
    username  = request.session.get('username')
    udata     = users.get(username, {})
    coop_puvs = get_coop_puvs(username)
    drivers   = assignable_drivers(username)
    return TR(request, "cooperative/fleet.html", {"role": "cooperative", "puvs": coop_puvs, "drivers": drivers, "user_data": udata})

@app.get("/coop/drivers", response_class=HTMLResponse)
async def coop_drivers(request: Request):
    if get_role(request) != 'cooperative': return RedirectResponse(url="/dashboard", status_code=302)
    username  = request.session.get('username')
    coop_puvs = get_coop_puvs(username)
    # Drivers on this coop's vehicles, plus drivers this coop created (even before they get a vehicle)
    coop_driver_usernames = {p.get('username') for p in coop_puvs if p.get('username')}
    drivers = {k: v for k, v in users.items() if v.get('role') == 'driver'
               and (k in coop_driver_usernames or v.get('coop_owner') == username)}
    # Also include unassigned drivers for assignment purposes
    all_drivers = assignable_drivers(username)
    confirmed = {k for k, v in drivers.items() if mobile_is_confirmed(v)}
    return TR(request, "cooperative/drivers.html", {"role": "cooperative", "drivers": drivers, "all_drivers": all_drivers,
                                                    "puvs": coop_puvs, "confirmed": confirmed, "messages": get_flash(request)})

@app.get("/coop/violations", response_class=HTMLResponse)
async def coop_violations(request: Request):
    if get_role(request) != 'cooperative': return RedirectResponse(url="/dashboard", status_code=302)
    username  = request.session.get('username')
    coop_puvs = get_coop_puvs(username)
    coop_plates = {p['plate'] for p in coop_puvs}
    coop_cits = [c for c in citations_db if c.get('plate') in coop_plates]
    stats = compute_puv_stats_for(coop_puvs)
    return TR(request, "cooperative/violations.html", {"role": "cooperative", "puvs": coop_puvs, "citations": coop_cits, "stats": stats})

@app.get("/coop/reports", response_class=HTMLResponse)
async def coop_reports(request: Request):
    if get_role(request) != 'cooperative': return RedirectResponse(url="/dashboard", status_code=302)
    return _reports_page(request, "cooperative")

@app.post("/api/coop/update_capacity")
async def coop_update_capacity(request: Request):
    """Same as /api/coop/request_capacity: the new limit waits for LTFRB approval."""
    return await coop_request_capacity(request)

@app.post("/api/coop/update_driver")
async def coop_update_driver(request: Request):
    if get_role(request) != 'cooperative':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    data     = await request.json()
    username = data.get("username", "")
    allowed_fields = ["full_name", "license", "operator", "mobile", "emergency_contact", "email"]
    if username not in users or users[username].get("role") != "driver":
        return JSONResponse({"success": False, "error": "Driver not found."})
    my_ids = {p["id"] for p in get_coop_puvs(request.session.get('username'))}
    if any(p.get("username") == username and p["id"] not in my_ids for p in puv_database):
        return JSONResponse({"success": False, "error": "This driver belongs to another cooperative's vehicle."}, status_code=403)
    for field in allowed_fields:
        if field in data and data[field] is not None:
            if field == "full_name" and clean_text(data[field]) != users[username].get("full_name"):
                users[username].pop("first_name", None)      # name changed: the old split no longer matches
                users[username].pop("last_name", None)
            users[username][field] = clean_text(data[field])
    assigned_puv_id = data.get("assigned_puv_id")
    if assigned_puv_id is not None:
        for p in puv_database:
            if p["username"] == username:
                p["username"] = ""
                p["driver"]   = "Unassigned"
                db_save_puv(p["id"], p)
        if assigned_puv_id != "":
            puv = next((p for p in puv_database if p["id"] == _as_int(assigned_puv_id, -1) and p["id"] in my_ids), None)
            if puv:
                puv["username"] = username
                puv["driver"]   = users[username].get("full_name", username)
                db_save_puv(puv["id"], puv)
    db_save_user(username, users[username])
    log_audit(request.session.get('username', 'cooperative'), f"DRIVER_UPDATED: {username}", request.client.host if request.client else "unknown", "blue")
    await notify_data_changed("fleet")
    return JSONResponse({"success": True})

# ==========================================
# ACCOUNT CONFIRMATION (mobile number by text, email by email)
# ==========================================
# Mobile number: we text a 6-digit code to the person's number and they type it in. The text is
# sent from our own phone: an Android phone running the free "SMS Gateway for Android" app, which
# sends whatever we hand it. No links in texts: Philippine telcos block texts that have links.
#
# Email: a link plus a 6-digit code. Tapping the link confirms right away, and the waiting app
# screen notices by itself (it checks /api/confirm/status every few seconds).
#
# Who confirms what:
#   passenger (mobile app)                      mobile number + email, right after sign-up
#   enforcer (mobile app)                       mobile number, on first sign-in
#   admin, ltfrb, cooperative, driver (web)     mobile number, on first sign-in
# Changing the number or email later asks for a new confirmation.
#
# Vercel settings:
#   SMSGATE_USERNAME, SMSGATE_PASSWORD   from the SMS Gateway app: Home tab, Cloud server
#   CONFIRM_ACCOUNTS=off                 turns confirmation off everywhere (emergency switch)
#   PUBLIC_URL                           the site address used in email links (default: the address in use)
# tools/sms_gateway.py --test sends a test text to check the phone works.
# Until those are set, texting runs in TEST MODE: nothing is texted and the code is shown on
# screen instead. Email works the same way when no email sender is set up.
SMSGATE_API         = os.environ.get("SMSGATE_URL", "https://api.sms-gate.app/3rdparty/v1").strip().rstrip("/")
SMSGATE_USERNAME    = os.environ.get("SMSGATE_USERNAME", "").strip()
SMSGATE_PASSWORD    = os.environ.get("SMSGATE_PASSWORD", "").strip()
SMSGATE_AGENT      = "MaxSeat-Alert/1.0"   # the gateway (behind Cloudflare) refuses default library names
CONFIRM_ON          = os.environ.get("CONFIRM_ACCOUNTS", "on").strip().lower() not in ("off", "0", "false", "no")
PUBLIC_URL          = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")

CONFIRM_LINK_MIN  = 30          # a code or link stays good for 30 minutes
CONFIRM_WAIT_S    = 60          # wait between sends
CONFIRM_PER_HOUR  = 5           # sends per hour per account and channel
CONFIRM_TRIES     = 5           # wrong codes allowed per send

_confirm_links = TokenStore("confirm")       # hash of the link token -> what it confirms
_confirm_last  = TokenStore("confirmlast")   # "username|channel" -> latest send for that account

WEB_ROLES = ("admin", "ltfrb", "cooperative", "driver")

def sms_ready() -> bool:
    """We can send texts from our phone."""
    return bool(SMSGATE_USERNAME and SMSGATE_PASSWORD)

def email_ready() -> bool:
    return bool(GOOGLE_SCRIPT_URL or RESEND_API_KEY or GMAIL_APP_PASSWORD)

def ph_mobile(value) -> str:
    """A Philippine mobile number as 639XXXXXXXXX, or "" if it isn't one.
    Accepts 0917 123 4567, 917-123-4567, +63 917 123 4567, 639171234567."""
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("63"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = digits[1:]
    return "63" + digits if re.fullmatch(r"9\d{9}", digits) else ""

def mobile_is_confirmed(user: dict) -> bool:
    """True when the account's current mobile number is the one that was confirmed."""
    num = ph_mobile(user.get("mobile"))
    return bool(num) and num == user.get("mobile_confirmed")

def local_mobile(msisdn: str) -> str:
    """639171234567 -> 09171234567 (how numbers are shown in the apps)."""
    return "0" + msisdn[2:] if msisdn.startswith("63") else msisdn

def clean_email(value) -> str:
    e = clean_text(value, 120).lower()
    return e if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", e) else ""

def mask_mobile(msisdn: str) -> str:
    n = local_mobile(msisdn)
    return f"{n[:4]} ••• {n[-4:]}" if len(n) == 11 else n

def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:2] + "•••" + "@" + domain) if domain else email

def needs_confirm(user: dict, strict: bool = False) -> dict:
    """What this account still has to confirm. Empty values mean nothing is missing.
    strict=True also counts an enforcer's email (the app's first sign-in setup asks for it).
    It is left out otherwise so older app versions, which only show the mobile number, keep working."""
    out = {"mobile": False, "email": False}
    if not CONFIRM_ON or not user:
        return out
    role = user.get("role")
    if role in WEB_ROLES or role in ("enforcer", "passenger"):
        num = ph_mobile(user.get("mobile"))
        out["mobile"] = not num or num != user.get("mobile_confirmed")
    if role == "passenger" or (strict and role == "enforcer"):
        em = clean_email(user.get("email"))
        out["email"] = not em or em != user.get("email_confirmed")
    return out

def needs_any(user: dict) -> bool:
    n = needs_confirm(user)
    return n["mobile"] or n["email"]

def site_url(request: Request) -> str:
    if PUBLIC_URL:
        return PUBLIC_URL
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host  = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"

async def send_sms(msisdn: str, text: str) -> dict:
    """One text from our phone, through SMS Gateway for Android. Returns {"success": bool, "reason": str}.
    The phone sends it within seconds when it's online; if it's off, the text is dropped after
    the code expires instead of arriving late."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(f"{SMSGATE_API}/messages", auth=(SMSGATE_USERNAME, SMSGATE_PASSWORD),
                                     headers={"User-Agent": SMSGATE_AGENT, "Accept": "application/json"}, json={
                "textMessage": {"text": text}, "phoneNumbers": ["+" + msisdn],
                "ttl": CONFIRM_LINK_MIN * 60, "withDeliveryReport": False,
            })
        if resp.status_code in (200, 201, 202):
            return {"success": True}
        print(f"[SMS] gateway error {resp.status_code}: {resp.text[:300]}")
        try:
            reason = resp.json().get("message") or resp.text[:200]
        except ValueError:
            reason = resp.text[:200]
        return {"success": False, "reason": f"SMS gateway: {reason}"}
    except Exception as e:
        print(f"[SMS] gateway call failed: {e}")
        return {"success": False, "reason": f"Could not reach the SMS gateway: {e}"}

def _confirm_email_html(name: str, link: str, code: str) -> str:
    n, l, c = _html.escape(name), _html.escape(link), _html.escape(code)
    return f"""
    <div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;border:1px solid #dce8e1;border-radius:14px;overflow:hidden;">
      <div style="background:#2F6F5A;padding:22px 28px;">
        <h2 style="color:#fff;margin:0;font-size:19px;">MaxSeat Alert</h2>
        <p style="color:#d6eadf;margin:4px 0 0;font-size:13px;">Confirm your email</p>
      </div>
      <div style="padding:26px 28px;background:#fff;color:#14211B;">
        <p style="margin:0 0 14px;">Hi <strong>{n}</strong>,</p>
        <p style="margin:0 0 20px;">Tap the button to confirm this is your email. The MaxSeat app will continue by itself.</p>
        <p style="margin:0 0 22px;"><a href="{l}" style="display:inline-block;background:#2F6F5A;color:#fff;text-decoration:none;font-weight:bold;padding:13px 26px;border-radius:10px;">Confirm my email</a></p>
        <p style="margin:0 0 6px;color:#5E6F67;font-size:13px;">Or type this code in the app:</p>
        <p style="margin:0 0 20px;font-size:26px;font-weight:bold;letter-spacing:6px;">{c}</p>
        <p style="margin:0;color:#7E8F87;font-size:12px;">This expires in {CONFIRM_LINK_MIN} minutes. If you didn't sign up for MaxSeat, ignore this email.</p>
      </div>
    </div>"""

def _set_mobile(username: str, user: dict, target) -> tuple:
    """Save a new or corrected mobile number. Returns an (error body, status) or None."""
    num = ph_mobile(target)
    if not num:
        return {"error": "Enter a Philippine mobile number, like 0917 123 4567."}, 400
    if local_mobile(num) != user.get("mobile"):
        user["mobile"] = local_mobile(num)
        db_save_user(username, user)
    return None

async def start_confirm(request: Request, username: str, channel: str, target: str = None) -> tuple:
    """Send a confirmation code (and, for email, a link). target (optional) replaces the number or
    email first. Returns (body, status_code)."""
    user = users.get(username)
    if not user:
        return {"error": "Account not found."}, 404
    if channel not in ("mobile", "email"):
        return {"error": "Choose mobile or email."}, 400
    if channel == "email" and user.get("role") not in ("passenger", "enforcer"):
        return {"error": "Only app accounts confirm an email here."}, 400

    if target is not None:                       # new or corrected number / email
        if channel == "mobile":
            err = _set_mobile(username, user, target)
            if err:
                return err
        else:
            em = clean_email(target)
            if not em:
                return {"error": "Enter a valid email address."}, 400
            if em != (user.get("email") or "").lower():
                user["email"] = em
                db_save_user(username, user)

    dest = ph_mobile(user.get("mobile")) if channel == "mobile" else clean_email(user.get("email"))
    if not dest:
        return {"error": "Add your mobile number first." if channel == "mobile" else "Add your email first."}, 400
    if not needs_confirm(user, strict=True)[channel]:
        return {"ok": True, "already": True}, 200

    # Limits: one send per minute, a few per hour (texts cost money)
    last_key = f"{username}|{channel}"
    last = _confirm_last.get(last_key, {}) or {}
    now = time.time()
    if last.get("dest") == dest and now - last.get("sent", 0) < CONFIRM_WAIT_S:
        return {"error": "Please wait a moment before sending again.",
                "wait": int(CONFIRM_WAIT_S - (now - last.get("sent", 0)))}, 429
    hour = [t for t in last.get("hour", []) if now - t < 3600]
    if len(hour) >= CONFIRM_PER_HOUR:
        return {"error": "Too many tries. Please wait an hour and try again."}, 429

    link_token = secrets.token_urlsafe(12)
    code       = f"{secrets.randbelow(1_000_000):06d}"
    key        = hashlib.sha256(link_token.encode()).hexdigest()
    _confirm_links[key] = {"username": username, "channel": channel, "dest": dest,
                           "code": hashlib.sha256(code.encode()).hexdigest(),
                           "expires": now + CONFIRM_LINK_MIN * 60, "tries": 0}
    old = last.get("key")
    if old and old != key:
        _confirm_links.pop(old, None)            # only the newest link/code works
    _confirm_last[last_key] = {"key": key, "dest": dest, "sent": now, "hour": hour + [now]}

    link = f"{site_url(request)}/c/{link_token}"
    name = user.get("full_name") or username
    body = {"ok": True, "channel": channel, "sent_to": mask_mobile(dest) if channel == "mobile" else mask_email(dest),
            "wait": CONFIRM_WAIT_S, "expires_min": CONFIRM_LINK_MIN}

    test = (channel == "mobile" and not sms_ready()) or (channel == "email" and not email_ready())
    if test:
        body["test"] = {"code": code} if channel == "mobile" else {"link": link, "code": code}
        print(f"[CONFIRM] TEST MODE {channel} for {username}: code {code}")
    elif channel == "mobile":
        res = await send_sms(dest, f"Your MaxSeat code is {code}. Type it in MaxSeat to confirm your number. "
                                   f"It expires in {CONFIRM_LINK_MIN} minutes. Don't share it.")
        if not res.get("success"):
            _confirm_last[last_key] = {**_confirm_last.get(last_key, {}), "sent": 0}
            return {"error": "We couldn't send the text right now. Please try again in a minute.",
                    "reason": res.get("reason", "")}, 502
    else:
        text = (f"Hi {name},\n\nConfirm your MaxSeat email by opening this link:\n{link}\n\n"
                f"Or type this code in the app: {code}\n\nThis expires in {CONFIRM_LINK_MIN} minutes.")
        res = await send_email(dest, name, text, subject="MaxSeat: confirm your email",
                               html=_confirm_email_html(name, link, code))
        if not res.get("success"):
            _confirm_last[last_key] = {**_confirm_last.get(last_key, {}), "sent": 0}
            return {"error": "We couldn't send the email right now. Please try again in a minute.",
                    "reason": res.get("reason", "")}, 502
    log_audit(username, f"CONFIRM_SENT: {channel}", request.client.host if request.client else "unknown", "blue")
    return body, 200

def _mark_confirmed(rec: dict) -> bool:
    """Apply a confirmation if it still matches the account's current number/email."""
    user = users.get(rec.get("username"))
    if not user:
        return False
    current = ph_mobile(user.get("mobile")) if rec["channel"] == "mobile" else clean_email(user.get("email"))
    if current != rec.get("dest"):
        return False                              # number/email changed after this was sent
    user["mobile_confirmed" if rec["channel"] == "mobile" else "email_confirmed"] = rec["dest"]
    db_save_user(rec["username"], user)
    return True

def confirm_status(username: str) -> dict:
    user = users.get(username) or {}
    need = needs_confirm(user)
    num, em = ph_mobile(user.get("mobile")), clean_email(user.get("email"))
    out = {"needs": need, "done": not (need["mobile"] or need["email"]),
           "mobile": local_mobile(num) if num else "", "mobile_masked": mask_mobile(num) if num else "",
           "email": em, "email_masked": mask_email(em) if em else "",
           "role": user.get("role"), "test_sms": not sms_ready(), "test_email": not email_ready()}
    return out

def _confirm_account(request: Request):
    """Who is asking: the app's Bearer token (passenger or enforcer) or the web login cookie."""
    if request.headers.get("Authorization", "").startswith("Bearer "):
        p = get_passenger_user(request)
        if p:
            return p.get("username")
        m = get_mobile_user(request)
        return m.get("username") if m else None
    return request.session.get("username") if is_logged_in(request) else None

@app.post("/api/confirm/send")
async def confirm_send(request: Request):
    username = _confirm_account(request)
    if not username:
        return JSONResponse({"error": "Please sign in again."}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    target = data.get("target")
    body, code = await start_confirm(request, username, str(data.get("channel", "mobile")),
                                     str(target) if target not in (None, "") else None)
    return JSONResponse(body, status_code=code)

@app.get("/api/confirm/status")
async def confirm_status_api(request: Request):
    username = _confirm_account(request)
    if not username:
        return JSONResponse({"error": "Please sign in again."}, status_code=401)
    return JSONResponse(confirm_status(username))

def check_confirm_code(request: Request, username: str, channel: str, code) -> tuple:
    """Check a typed code against the newest one sent. Returns (body, status_code)."""
    code = re.sub(r"\D", "", str(code or ""))[:6]
    last = _confirm_last.get(f"{username}|{channel}", {}) or {}
    rec  = _confirm_links.get(last.get("key", ""), None) if last.get("key") else None
    if not rec or rec.get("username") != username or time.time() > rec.get("expires", 0):
        if not needs_confirm(users.get(username, {}), strict=True).get(channel, True):
            return {"ok": True, "verified": True, **confirm_status(username)}, 200   # already done by link
        return {"error": "That code has expired. Tap Resend to get a new one."}, 400
    if rec.get("tries", 0) >= CONFIRM_TRIES:
        return {"error": "Too many wrong codes. Tap Resend to get a new one."}, 429
    if not secrets.compare_digest(hashlib.sha256(code.encode()).hexdigest(), rec.get("code", "")):
        rec["tries"] = rec.get("tries", 0) + 1
        _confirm_links[last["key"]] = rec
        left = CONFIRM_TRIES - rec["tries"]
        return {"error": f"Wrong code. {left} {'try' if left == 1 else 'tries'} left."}, 400
    if not _mark_confirmed(rec):
        return {"error": "Your number or email changed. Tap Resend to confirm the new one."}, 409
    _confirm_links.pop(last["key"], None)
    log_audit(username, f"CONFIRMED: {channel} (code)", request.client.host if request.client else "unknown", "green")
    return {"ok": True, "verified": True, **confirm_status(username)}, 200

def confirm_flags(user: dict) -> dict:
    """Added to app login/sign-up/profile replies so the app knows what is still unconfirmed."""
    n = needs_confirm(user)
    return {"needs_confirm": n, "mobile_verified": not n["mobile"], "email_verified": not n["email"]}

@app.post("/api/confirm/code")
async def confirm_code(request: Request):
    username = _confirm_account(request)
    if not username:
        return JSONResponse({"error": "Please sign in again."}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    body, status = check_confirm_code(request, username, str(data.get("channel", "mobile")), data.get("code"))
    return JSONResponse(body, status_code=status)

# The passenger Profile screen's "Verify email / Verify mobile" buttons use these two.
@app.post("/api/passenger/send-otp")
async def passenger_send_otp(request: Request):
    pax = get_passenger_user(request)
    if not pax:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    value = data.get("value")
    body, status = await start_confirm(request, pax["username"], str(data.get("channel", "mobile")),
                                       str(value) if value not in (None, "") else None)
    return JSONResponse(body, status_code=status)

@app.post("/api/passenger/verify-otp")
async def passenger_verify_otp(request: Request):
    pax = get_passenger_user(request)
    if not pax:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    body, status = check_confirm_code(request, pax["username"], str(data.get("channel", "mobile")), data.get("code"))
    return JSONResponse(body, status_code=status)

@app.get("/c/{token}", response_class=HTMLResponse)
async def confirm_link(request: Request, token: str):
    """The link inside the text or email. Confirms and shows a short "done" page."""
    key = hashlib.sha256(token.encode()).hexdigest()
    rec = _confirm_links.get(key)
    state, what = ("expired" if rec else "used"), "link"
    if rec and time.time() <= rec.get("expires", 0):
        what = "number" if rec["channel"] == "mobile" else "email"
        if _mark_confirmed(rec):
            _confirm_links.pop(key, None)
            state = "ok"
            log_audit(rec["username"], f"CONFIRMED: {rec['channel']} (link)",
                      request.client.host if request.client else "unknown", "green")
        else:
            state = "changed"
    role = (users.get(rec["username"]) or {}).get("role") if rec else None
    return templates.TemplateResponse(request=request, name="confirmed.html",
                                      context={"state": state, "what": what, "web": role in WEB_ROLES})

# ==========================================
# MOBILE API  (React Native — Field Enforcer)
# ==========================================
def get_mobile_user(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:]
    try:
        username = mobile_tokens.get(token, strict=True)
    except Exception:
        raise ServerBusy()
    if not username:
        return None
    user = users.get(username)
    if getattr(request.state, "users_fresh", False) and (not user or user.get("role") != "enforcer"
                                                         or access_block(username, user)):
        return None                       # account deleted or changed
    return {"username": username, **(user or {})}

@app.post("/api/mobile/login")
async def mobile_login(request: Request):
    data     = await request.json()
    username = clean_text(data.get("username", ""), 60)
    password = data.get("password", "")
    user, err = check_password_login("mobile", username, password if isinstance(password, str) else "", "enforcer")
    if not user:
        return JSONResponse({"success": False, "error": err or "Invalid credentials."}, status_code=(429 if err == LOCKED_MSG else 403) if err else 401)
    for t, u in list(mobile_tokens.items()):
        if u == username:
            del mobile_tokens[t]
    token = secrets.token_hex(32)
    mobile_tokens[token] = username
    log_audit(username, "MOBILE_LOGIN", request.client.host if request.client else "unknown", "green")
    return JSONResponse({
        "success":      True,
        "token":        token,
        "username":     username,
        "full_name":    user.get("full_name", username),
        "badge":        user.get("badge", ""),
        "precinct":     user.get("precinct", ""),
        "shift_status": user.get("shift_status", "On Duty"),
        "mobile":       user.get("mobile", ""),
        **confirm_flags(user),
        **enforcer_profile(username, user),          # adds agency, email and needs_setup
    })

@app.post("/api/mobile/logout")
async def mobile_logout(request: Request):
    mobile_user = get_mobile_user(request)
    if not mobile_user:
        return JSONResponse({"success": False, "error": "Unauthorized."}, status_code=401)
    auth  = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    mobile_tokens.pop(token, None)
    _officer_loc.pop(mobile_user.get("username", ""), None)   # signed out: location no longer shared
    return JSONResponse({"success": True})

# ==========================================
# FIELD ENFORCER (app): first sign-in setup, profile, shift, records
# A new enforcer gets only an ID and a default password from the LTFRB admin. On the
# first sign-in the app asks for their details, mobile number and email (each confirmed
# with a code) and a new password, and only then opens Dispatch.
# ==========================================
AGENCIES = ("LTFRB", "RTA", "LTO", "PNP")     # partner agencies under the Joint Operating Agreement
SHIFTS   = ("On Duty", "On Break", "Off Duty")
ACTION_LABELS = {"warning": "Warning", "ticket": "Citation ticket", "apprehend": "Hold / flag"}

def enforcer_setup(user: dict) -> dict:
    """What a field enforcer still has to do on the app. All False means ready."""
    if (user or {}).get("role") != "enforcer":
        return {"details": False, "contact": False, "password": False}
    n = needs_confirm(user, strict=True)
    details = not ((user.get("full_name") or "").strip() and user.get("agency") in AGENCIES
                   and (user.get("badge") or "").strip() and (user.get("precinct") or "").strip())
    contact = n["mobile"] or n["email"] or not ph_mobile(user.get("mobile")) or not clean_email(user.get("email"))
    return {"details": details, "contact": contact, "password": bool(user.get("must_change_password"))}

def enforcer_profile(username: str, user: dict) -> dict:
    n = needs_confirm(user, strict=True)
    num, em = ph_mobile(user.get("mobile")), clean_email(user.get("email"))
    return {
        "username":     username,
        "full_name":    user.get("full_name", ""),
        "first_name":   user.get("first_name", ""),
        "last_name":    user.get("last_name", ""),
        "agency":       user.get("agency", ""),
        "badge":        user.get("badge", ""),
        "precinct":     user.get("precinct", ""),
        "shift_status": user.get("shift_status", "On Duty"),
        "mobile":       local_mobile(num) if num else "",
        "email":        em or "",
        "mobile_ok":    bool(num) and not n["mobile"],
        "email_ok":     bool(em) and not n["email"],
        "needs_setup":  enforcer_setup(user),
    }

def _enforcer_account(request: Request):
    """(username, user) for the signed-in enforcer, or (None, error reply)."""
    m = get_mobile_user(request)
    if not m or m.get("username") not in users:
        return None, JSONResponse({"success": False, "error": "Please sign in again."}, status_code=401)
    return m["username"], users[m["username"]]

async def _json_body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}

@app.get("/api/mobile/me")
async def mobile_me(request: Request):
    username, user = _enforcer_account(request)
    if not username:
        return user
    return JSONResponse({"success": True, **enforcer_profile(username, user)})

@app.post("/api/mobile/profile")
async def mobile_profile(request: Request):
    """Name, agency, badge and station. Used by setup step 1 and by Edit details."""
    username, user = _enforcer_account(request)
    if not username:
        return user
    data    = await _json_body(request)
    first   = clean_text(data.get("first_name", ""), 60)
    last    = clean_text(data.get("last_name", ""), 60)
    agency  = clean_text(data.get("agency", ""), 10).upper()
    badge   = clean_text(data.get("badge", ""), 40)
    station = clean_text(data.get("station", data.get("precinct", "")), 80)
    if not first or not last:
        return JSONResponse({"success": False, "error": "Type your first name and last name."}, status_code=400)
    if agency not in AGENCIES:
        return JSONResponse({"success": False, "error": "Pick your agency: LTFRB, RTA, LTO or PNP."}, status_code=400)
    if not badge:
        return JSONResponse({"success": False, "error": "Type your badge or ID number."}, status_code=400)
    if not station:
        return JSONResponse({"success": False, "error": "Type your station or unit."}, status_code=400)
    user.update({"first_name": first, "last_name": last, "full_name": f"{first} {last}",
                 "agency": agency, "badge": badge, "precinct": station})
    db_save_user(username, user)
    log_audit(username, "ENFORCER_DETAILS_SAVED", request.client.host if request.client else "unknown", "blue")
    return JSONResponse({"success": True, **enforcer_profile(username, user)})

@app.post("/api/mobile/password")
async def mobile_password(request: Request):
    """New password. At first sign-in the default one is replaced without asking for it again."""
    username, user = _enforcer_account(request)
    if not username:
        return user
    data    = await _json_body(request)
    new     = data.get("new_password", "")
    current = data.get("current_password", "")
    if not isinstance(new, str) or not isinstance(current, str) or len(new) > 200:
        return JSONResponse({"success": False, "error": "Password is not valid."}, status_code=400)
    first_time = bool(user.get("must_change_password"))
    if not first_time and not verify_password(user.get("password"), current):
        return JSONResponse({"success": False, "error": "Your current password is wrong."}, status_code=400)
    if len(new) < 8:
        return JSONResponse({"success": False, "error": "Use at least 8 characters."}, status_code=400)
    if verify_password(user.get("password"), new):
        return JSONResponse({"success": False, "error": "Pick a password different from the old one."}, status_code=400)
    user["password"] = hash_password(new)
    user["must_change_password"] = False
    db_save_user(username, user)
    log_audit(username, "PASSWORD_CHANGED (app)", request.client.host if request.client else "unknown", "blue")
    return JSONResponse({"success": True, **enforcer_profile(username, user)})

@app.post("/api/mobile/shift")
async def mobile_shift(request: Request):
    """On duty, on break or off duty. Shown on Users & accounts and when the LTFRB picks an officer."""
    username, user = _enforcer_account(request)
    if not username:
        return user
    status = clean_text((await _json_body(request)).get("status", ""), 20)
    if status not in SHIFTS:
        return JSONResponse({"success": False, "error": "Pick On Duty, On Break or Off Duty."}, status_code=400)
    user["shift_status"] = status
    db_save_user(username, user)
    if status == "Off Duty":
        _officer_loc.pop(username, None)        # off duty: the LTFRB no longer sees where they are
    log_audit(username, f"SHIFT: {status}", request.client.host if request.client else "unknown", "blue")
    return JSONResponse({"success": True, **enforcer_profile(username, user)})

@app.post("/api/mobile/location")
async def mobile_location(request: Request):
    """The enforcer app's position, sent about every 30 seconds while the officer is On Duty
    (also from the background in the installed app). The LTFRB sees it on Field officers."""
    username, user = _enforcer_account(request)
    if not username:
        return user
    if (user.get("shift_status") or "On Duty") != "On Duty":
        return JSONResponse({"success": False, "sharing": False,
                             "error": "You're not On Duty, so your location isn't shared."}, status_code=409)
    data = await _json_body(request)
    coords = _valid_coords(data.get("lat"), data.get("lng"))
    if not coords:
        return JSONResponse({"success": False, "error": "No location fix yet."}, status_code=400)
    acc = _as_float(data.get("accuracy"), None)
    fix = {"lat": round(coords[0], 6), "lng": round(coords[1], 6),
           "acc": round(acc) if acc is not None else None, "bg": bool(data.get("background")),
           "ts": int(time.time()), "at": ph_now_iso()}
    try:
        _officer_loc[username] = fix
    except Exception:
        return JSONResponse({"success": False, "error": "Couldn't save your location. Trying again soon."}, status_code=503)
    return JSONResponse({"success": True, "sharing": True, "at": fix["at"]})

def _record_row(c: dict, me: str) -> dict:
    """One citation as a violation record for the app."""
    action = c.get("action")
    if action not in ACTION_LABELS:                 # older records only kept the fine
        action = {"₱0.00": "warning", "₱10,000.00": "apprehend"}.get(c.get("fine"), "ticket")
    officer = c.get("officer", "")
    who = users.get(officer, {})
    return {
        "serial":       c.get("serial", ""),
        "plate":        c.get("plate", ""),
        "company":      c.get("company", ""),
        "action":       action,
        "action_label": ACTION_LABELS[action],
        "status":       (c.get("status") or "PENDING").upper(),
        "date":         c.get("date", ""),
        "at":           c.get("at", ""),
        "notes":        c.get("notes", ""),
        "officer":      officer,
        "officer_name": who.get("full_name") or officer,
        "agency":       c.get("agency") or who.get("agency", ""),
        "mine":         officer == me,
        "violations":   c.get("violations") or [],
        "passengers":   c.get("passengers"),
        "capacity":     c.get("capacity"),
        "temp":         c.get("temp"),
        "loc_name":     c.get("loc_name", ""),
        "fine":         c.get("fine", ""),
        "penalty":      penalty_note(c),
        "report":       c.get("report", ""),
        "photos":       [{"id": p.get("id"), "kind": p.get("kind"), "label": p.get("label")}
                         for p in (c.get("photos") or []) if isinstance(p, dict) and p.get("id")],
    }

@app.get("/api/mobile/records")
async def mobile_records(request: Request):
    """View Violation Records (everyone's) and View Enforcement Actions (your own)."""
    username, user = _enforcer_account(request)
    if not username:
        return user
    newest = sorted(enumerate(citations_db), key=lambda ic: (ic[1].get("at") or ic[1].get("date") or "", ic[0]), reverse=True)
    rows = [_record_row(c, username) for _, c in newest]
    mine = [r for r in rows if r["mine"]]
    counts = {k: sum(1 for r in mine if r["action"] == k) for k in ACTION_LABELS}
    return JSONResponse({"success": True, "violations": rows[:300], "mine": mine[:300],
                         "counts": counts, "total": len(rows)})

@app.get("/api/mobile/dispatch")
async def mobile_dispatch(request: Request):
    mobile_user = get_mobile_user(request)
    if not mobile_user:
        return JSONResponse({"success": False, "error": "Unauthorized."}, status_code=401)
    compute_puv_stats()
    orders = []
    for p in puv_database:
        violations = []
        lim = pax_limit(p)
        if p["passengers"] > lim:
            violations.append({
                "type":    "OVERLOAD",
                "label":   "Passenger overload",
                "detail":  f"{p['passengers']}/{lim} passengers, over the legal limit",
                "severity": "critical",
            })
        if p.get("temp", 0) >= HOT_C:
            violations.append({
                "type":    "THERMAL",
                "label":   "Thermal alert",
                "detail":  f"Cabin temperature at {p['temp']}°C, above the {HOT_C:g}°C limit",
                "severity": "warning",
            })
        if violations:
            orders.append({
                "puv_id":      p["id"],
                "plate":       p["plate"],
                "company":     p["company"],
                "driver":      p["driver"],
                "loc_name":    p["loc_name"],
                "lat":         p["lat"],
                "lng":         p["lng"],
                "has_gps":     p.get("has_gps", False),
                "passengers":  p["passengers"],
                "capacity":    lim,
                "seated":      p["capacity"],
                "standing":    p.get("standing_capacity", 0) or 0,
                "temp":        p.get("temp", 0),
                "speed":       p.get("speed", "—"),
                "last_update": p.get("last_update", "—"),
                "schedule":    p.get("schedule", "—"),
                "violations":  violations,
                "ltfrb_order": open_dispatch(p),      # the LTFRB's dispatch order for this vehicle, or null
            })
    issued = [dict(open_dispatch(p), puv_id=p["id"], plate=p["plate"], company=p.get("company", ""),
                   loc_name=p.get("loc_name", ""), lat=p.get("lat"), lng=p.get("lng"))
              for p in puv_database if open_dispatch(p)]
    return JSONResponse({"success": True, "dispatch_orders": orders, "total": len(orders), "ltfrb_orders": issued})

def next_citation_serial() -> str:
    """Next free CT-####-M number. Counting up from the highest one keeps numbers unique
    even if a record was removed or this server's copy of the list is a little behind."""
    top = 0
    for c in citations_db:
        m = re.match(r"CT-(\d+)", str(c.get("serial", "")))
        if m:
            top = max(top, int(m.group(1)))
    return f"CT-{max(top, len(citations_db)) + 1:04d}-M"

# Overloading penalties per driver, rising with each offense (proposed legislation, Tulfo 2026,
# as cited in the MaxSeat Alert manuscript). A ticket or a hold uses this schedule; a warning has no fine.
OVERLOAD_PENALTIES = [
    ("₱20,000.00",  "1-month license suspension"),
    ("₱50,000.00",  "3-month license suspension"),
    ("₱100,000.00", "6-month license suspension"),
    ("₱200,000.00", "license revoked"),
]

def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"

def offender_key(c: dict) -> str:
    """Who an offense counts against: the driver's account, else their name, else the plate."""
    if c.get("driver_id"):
        return "id:" + str(c["driver_id"])
    name = (c.get("driver") or "").strip()
    if name and name.lower() not in ("unassigned", "—", "-", "none"):
        return "name:" + name.lower()
    return "plate:" + (c.get("plate") or "").upper()

def penalty_for(key: str):
    """(offense number, fine, license penalty) for this driver's next fined offense."""
    prior = sum(1 for c in citations_db
                if offender_key(c) == key and report_engine.fine_amount(c.get("fine")) > 0)
    n = prior + 1
    fine, suspension = OVERLOAD_PENALTIES[min(n, len(OVERLOAD_PENALTIES)) - 1]
    return n, fine, suspension

def penalty_note(c: dict) -> str:
    """e.g. "2nd offense · 3-month license suspension" (empty when there is no fine)."""
    if not c.get("offense") or report_engine.fine_amount(c.get("fine")) <= 0:
        return ""
    return f"{_ordinal(int(c['offense']))} offense · {c.get('suspension', '')}".rstrip(" ·")

templates.env.globals["penalty_note"] = penalty_note     # shown under the fine on the citation pages

def file_enforcement_action(officer: dict, plate: str, action: str, notes: str, photos: list,
                            violations: list, snapshot: dict, report: str = "", serial: str = "") -> dict:
    """Save a warning, ticket or hold by a field officer. Used when they Respond to a vehicle
    and when they resolve a passenger report. It then shows in the officer's Records
    (My actions), the LTFRB's and admin's Enforcement actions, and the cooperative's page.
    The action is saved as the officer picked it, so it counts under that kind in Records.
    A ticket or hold is fined by the driver's offense count (OVERLOAD_PENALTIES).
    No fine for a warning, or when the cabin temperature is the only violation."""
    temp_only = violations == ["THERMAL"]
    puv = next((p for p in puv_database if (p.get("plate") or "").upper() == plate.upper()), None) or {}
    driver_id = puv.get("username") or ""
    driver = (puv.get("driver") if puv.get("driver") not in (None, "", "Unassigned") else snapshot.get("driver")) or ""
    offense, fine, suspension = None, "₱0.00", ""
    if action in ("ticket", "apprehend") and not temp_only:
        offense, fine, suspension = penalty_for(offender_key({"driver_id": driver_id, "driver": driver, "plate": plate}))
    citation = {
        "serial":  serial or next_citation_serial(),
        "plate":   plate,
        "company": puv.get("company") or snapshot.get("company") or "Unknown",
        "officer": officer["username"],
        "agency":  officer.get("agency", ""),
        "fine":    fine,
        "status":  "PENDING" if action in ("ticket", "apprehend") and fine != "₱0.00" else "RESOLVED",
        "date":    datetime.date.today().isoformat(),
        "at":      ph_now_iso(),
        "notes":   notes,
        "source":  "mobile",
        "action":  action,
        # What the PUV looked like when the enforcer acted (for Violation Records)
        "passengers": snapshot.get("passengers"), "capacity": snapshot.get("capacity"),
        "temp":       snapshot.get("temp"),       "loc_name": snapshot.get("loc_name", ""),
        "violations": violations,
        "photos":     photos,
        "driver":     driver,
        "driver_id":  driver_id,
    }
    if offense:
        citation.update({"offense": offense, "suspension": suspension})
    if report:
        citation["report"] = report          # the passenger report this answers
    db_append_citation(citation)             # save first: never say it was filed if it wasn't
    citations_db.append(citation)
    return citation

@app.post("/api/mobile/intercept")
async def mobile_intercept(request: Request):
    mobile_user = get_mobile_user(request)
    if not mobile_user:
        return JSONResponse({"success": False, "error": "Unauthorized."}, status_code=401)
    # The app sends a form with the two proof photos (plate_photo, vehicle_photo)
    uploads = {}
    if (request.headers.get("content-type") or "").startswith("multipart/form-data"):
        form = await request.form()
        data = {k: form.get(k) for k in ("plate", "action", "notes")}
        uploads = {"plate": form.get("plate_photo"), "vehicle": form.get("vehicle_photo")}
    else:
        try:
            data = await request.json()
        except Exception:
            data = {}
        data = data if isinstance(data, dict) else {}
    plate  = clean_text(data.get("plate") or "", 20)
    action = clean_text(data.get("action") or "", 20)
    notes  = clean_text(data.get("notes") or "", 1000)
    if action not in ("ticket", "apprehend", "warning"):
        action = "warning" if action else ""
    if not plate or not action:
        return JSONResponse({"success": False, "error": "Plate and action are required."})
    # Proof the officer responded: a photo of the plate number and one of the PUV
    shots = {}
    for kind, label in REPORT_PHOTO_KINDS.items():
        if uploads.get(kind) is None or not hasattr(uploads.get(kind), "read"):
            return JSONResponse({"success": False, "missing_photos": [l for k, l in REPORT_PHOTO_KINDS.items() if not hasattr(uploads.get(k), "read")],
                                 "error": "Take a photo of the plate number and of the PUV first, to show you responded. "
                                          "If you don't see the camera buttons, update the MaxSeat app."}, status_code=400)
        ctype, blob = await read_proof_photo(uploads[kind])
        if not ctype:
            return JSONResponse({"success": False, "error": f"{label}: {blob}"}, status_code=400)
        shots[kind] = (ctype, blob)
    serial = next_citation_serial()
    me = mobile_user["username"]
    photos = []
    try:
        for kind, (ctype, blob) in shots.items():
            photos.append(photo_meta(db_save_report_photo(serial, kind, ctype, blob), kind, me))
    except Exception:
        for ph in photos:
            db_delete_report_photo(ph["id"])
        return JSONResponse({"success": False, "error": "Couldn't save the photos. Please try again."}, status_code=503)
    puv = next((p for p in puv_database if p["plate"] == plate), None) or {}
    violations = [v for v, hit in (("OVERLOAD", (puv.get("passengers") or 0) > pax_limit(puv) > 0),
                                   ("THERMAL",  (puv.get("temp") or 0) >= HOT_C)) if hit]
    temp_only = violations == ["THERMAL"]          # no fines for cabin temperature
    snapshot = {"passengers": puv.get("passengers"), "capacity": pax_limit(puv),
                "temp": puv.get("temp"), "loc_name": puv.get("loc_name", "")}
    try:
        citation = file_enforcement_action(mobile_user, plate, action, notes, photos, violations, snapshot,
                                           serial=serial)
    except Exception:
        for ph in photos:
            db_delete_report_photo(ph["id"])
        return JSONResponse({"success": False, "error": "Couldn't save the report. Please try again."}, status_code=503)
    action, fine = citation["action"], citation["fine"]
    if puv:
        close_dispatch(puv, "handled", mobile_user["username"], serial)   # the order this answers, if any
    log_audit(mobile_user["username"], f"MOBILE_INTERCEPT: {plate} · {action.upper()}", request.client.host if request.client else "unknown", "red")
    await notify_data_changed("citations")
    return JSONResponse({
        "success": True,
        "serial":  serial,
        "plate":   plate,
        "action":  action,
        "fine":    fine,
        "penalty": penalty_note(citation),
        "message": f"Interception report {serial} submitted successfully."
                   + (" No fine: cabin temperature only." if temp_only and action != "warning" else "")
                   + (f" Fine {fine}, {penalty_note(citation)}." if penalty_note(citation) else ""),
    })

# ==========================================
# MOBILE API  (React Native — Passenger)
# ==========================================
def get_passenger_user(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:]
    try:
        data = passenger_tokens.get(token, strict=True)
    except Exception:
        raise ServerBusy()
    if not data:
        return None
    u = users.get(data.get("username"))
    if getattr(request.state, "users_fresh", False) and (not u or u.get("role") != "passenger"
                                                         or access_block(data.get("username"), u)):
        return None                       # account was deleted
    return data

@app.post("/api/passenger/register")
async def passenger_register(request: Request):
    data      = await request.json()
    if not isinstance(data, dict):
        return JSONResponse({"error": "Bad request."}, status_code=400)
    username  = clean_text(data.get("username", ""), 60).lower()
    password  = data.get("password", "")
    full_name = clean_text(data.get("full_name", ""), 80)
    mobile    = clean_text(data.get("mobile", ""), 20)
    email     = clean_text(data.get("email", ""), 120)

    if not username:
        return JSONResponse({"error": "Username is required."}, status_code=400)
    if not re.fullmatch(r"[a-z0-9._@-]{3,40}", username):
        return JSONResponse({"error": "Username can use letters, numbers, dot, dash, underscore or @ (3 to 40 characters)."}, status_code=400)
    if not isinstance(password, str) or len(password) > 200:
        return JSONResponse({"error": "Password is not valid."}, status_code=400)
    if username in users:
        return JSONResponse({"error": "Username already taken."}, status_code=409)
    if len(password) < 6:
        return JSONResponse({"error": "Password must be at least 6 characters."}, status_code=400)
    if not full_name:
        return JSONResponse({"error": "Full name is required."}, status_code=400)
    if CONFIRM_ON and mobile and not ph_mobile(mobile):
        return JSONResponse({"error": "Enter a Philippine mobile number, like 0917 123 4567."}, status_code=400)
    if email and not clean_email(email):
        return JSONResponse({"error": "Enter a valid email address."}, status_code=400)
    if ph_mobile(mobile):
        mobile = local_mobile(ph_mobile(mobile))
    email = clean_email(email) or email

    record = {
        "password":             hash_password(password),
        "role":                 "passenger",
        "full_name":            full_name,
        "mobile":               mobile,
        "email":                email,
        "must_change_password": False,
    }
    users[username] = record
    db_save_user(username, record)
    log_audit("self-register", f"PASSENGER_REGISTERED: {username}", request.client.host if request.client else "unknown", "green")

    # Auto-issue a token so the user is logged in immediately after registering
    token = secrets.token_hex(32)
    passenger_tokens[token] = {
        "username":  username,
        "full_name": full_name,
        "mobile":    mobile,
        "role":      "passenger",
    }
    return JSONResponse({
        "token":     token,
        "username":  username,
        "full_name": full_name,
        "mobile":    mobile,
        "email":     email,
        "role":      "passenger",
        **confirm_flags(record),
    }, status_code=201)

@app.post("/api/passenger/login")
async def passenger_login(request: Request):
    data     = await request.json()
    username = clean_text(data.get("username", ""), 60)
    password = data.get("password", "")
    # Registration saves usernames in lowercase, so "Bradley" must find "bradley"
    if username not in users and username.lower() in users:
        username = username.lower()
    user, err = check_password_login("passenger", username, password if isinstance(password, str) else "", "passenger")
    if not user:
        return JSONResponse({"error": err or "Invalid credentials."}, status_code=(429 if err == LOCKED_MSG else 403) if err else 401)
    token = secrets.token_hex(32)
    passenger_tokens[token] = {
        "username":  username,
        "full_name": user.get("full_name", username),
        "mobile":    user.get("mobile", ""),
        "role":      "passenger",
    }
    log_audit(username, "PASSENGER_LOGIN", request.client.host if request.client else "unknown", "green")
    return JSONResponse({
        "token":     token,
        "username":  username,
        "full_name": user.get("full_name", username),
        "mobile":    user.get("mobile", ""),
        "email":     user.get("email", ""),
        "role":      "passenger",
        **confirm_flags(user),
    })

@app.post("/api/passenger/logout")
async def passenger_logout(request: Request):
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        passenger_tokens.pop(auth[7:], None)
    return JSONResponse({"ok": True})

@app.get("/api/passenger/puvs")
async def passenger_list_puvs(request: Request):
    pax_user = get_passenger_user(request)
    if not pax_user:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    compute_puv_stats()            # fills in missing numbers and clean coordinates
    result = []
    for puv in puv_database:
        if puv.get("status", "Active") != "Active":
            continue
        lim        = pax_limit(puv)
        load_pct   = round((puv["passengers"] / lim) * 100) if lim else 0
        overloaded = puv["passengers"] > lim
        result.append({
            "puv_id":      puv["id"],
            "plate":       puv["plate"],
            "company":     puv.get("company", "OROTSCO"),
            "route":       puv.get("route", "Bugo–Igpit"),
            "driver":      puv.get("driver", "—"),
            "capacity":    lim,                       # passenger limit: seated + standing
            "seated":      puv["capacity"],
            "standing":    puv.get("standing_capacity", 0) or 0,
            "passengers":  puv["passengers"],
            "load_pct":    load_pct,
            "overloaded":  overloaded,
            "temp":        puv["temp"],
            "hot":         puv["temp"] >= HOT_C,
            "loc_name":    puv.get("loc_name", "—"),
            "last_update": puv.get("last_update", "—"),
            "lat":         puv["lat"],
            "lng":         puv["lng"],
            "has_gps":     puv["has_gps"],
        })
    return JSONResponse({"puvs": result})

@app.get("/api/passenger/puv/{plate}")
async def passenger_puv_detail(plate: str, request: Request):
    pax_user = get_passenger_user(request)
    if not pax_user:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    plate_up = plate.upper()
    puv = next((p for p in puv_database if p["plate"].upper() == plate_up), None)
    if not puv:
        return JSONResponse({"error": f"Vehicle '{plate_up}' not found."}, status_code=404)
    _normalize_puv(puv)
    lim        = pax_limit(puv)
    load_pct   = round((puv["passengers"] / lim) * 100) if lim else 0
    overloaded = puv["passengers"] > lim
    hot        = puv["temp"] >= HOT_C
    return JSONResponse({
        "puv_id":      puv["id"],
        "plate":       puv["plate"],
        "company":     puv.get("company", "OROTSCO"),
        "route":       puv.get("route", "Bugo–Igpit"),
        "driver":      puv.get("driver", "—"),
        "schedule":    puv.get("schedule", "—"),
        "capacity":    lim,                       # passenger limit: seated + standing
        "seated":      puv["capacity"],
        "standing":    puv.get("standing_capacity", 0) or 0,
        "passengers":  puv["passengers"],
        "load_pct":    load_pct,
        "overloaded":  overloaded,
        "temp":        puv["temp"],
        "hot":         hot,
        "speed":       puv.get("speed", "—"),
        "lat":         puv["lat"],
        "lng":         puv["lng"],
        "has_gps":     puv["has_gps"],
        "loc_name":    puv.get("loc_name", "—"),
        "status":      puv.get("status", "Active"),
        "last_update": puv.get("last_update", "—"),
    })

@app.post("/api/passenger/complaint")
async def passenger_complaint(request: Request):
    pax_user = get_passenger_user(request)
    if not pax_user:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    if needs_any(users.get(pax_user.get("username"), {})):
        return JSONResponse({"error": "Please confirm your mobile number and email first.",
                             "needs_confirm": True}, status_code=403)
    body        = await request.json()
    plate       = clean_text(body.get("plate", ""), 20).upper()
    complaint   = clean_text(body.get("complaint", ""), 60)
    description = clean_text(body.get("description", ""), 1000)
    if not plate or not complaint:
        return JSONResponse({"error": "Plate and complaint type are required."}, status_code=400)
    puv    = next((p for p in puv_database if p["plate"].upper() == plate), None)
    serial = f"CMP-{uuid.uuid4().hex[:8].upper()}"
    record = {
        "serial":      serial,
        "plate":       plate,
        "puv_id":      puv["id"]         if puv else None,
        "company":     puv.get("company", "") if puv else "",
        "driver":      puv.get("driver", "")  if puv else "",
        "loc_name":    puv.get("loc_name", "") if puv else "",
        "complaint":   complaint,
        "description": description,
        "passengers":  puv["passengers"] if puv else None,
        "capacity":    pax_limit(puv)    if puv else None,
        "temp":        puv["temp"]       if puv else None,
        "reporter":    pax_user["username"],
        "timestamp":   ph_now_iso(),
        "status":      "open",
    }
    try:
        db_append_complaint(record)          # save first: never tell the passenger it was sent if it wasn't
    except Exception as e:
        print(f"[DB] complaint save failed: {e}")
        return JSONResponse({"error": "Couldn't send the report right now. Please try again."}, status_code=503)
    complaints_db.append(record)
    log_audit(pax_user["username"], f"PASSENGER_COMPLAINT: {plate} · {complaint.upper()}", request.client.host if request.client else "unknown", "blue")
    await notify_data_changed("complaints")
    return JSONResponse({
        "message": "Complaint submitted successfully. Thank you for your report.",
        "serial":  serial,
    })



# --- PASSENGER: own reports, profile, password (used by the mobile app) ---
@app.get("/api/passenger/my-complaints")
async def passenger_my_complaints(request: Request):
    pax_user = get_passenger_user(request)
    if not pax_user:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    mine = [{**{k: v for k, v in c.items() if k not in ("status_by", "dispatch", "actions_done", "photos")},
             "actions_done": public_actions(c)}
            for c in complaints_db if c.get("reporter") == pax_user["username"]]
    mine.sort(key=lambda c: c.get("timestamp", ""), reverse=True)   # newest first
    return JSONResponse({"complaints": mine})


# --- PASSENGER REPORTS: LTFRB / Admin review them, the cooperative sees its own vehicles ---
REPORT_TYPES = {
    "overload": "Passenger overloading",
    "thermal":  "Elevated temperature",
    "other":    "Other violation",
}
REPORT_STATUSES = ("open", "reviewed", "resolved")
# What a cooperative did about a report on one of its vehicles. The passenger sees these
# as "Actions done" in the app; the LTFRB sees them on Passenger reports.
COOP_REPORT_ACTIONS = {
    "talked":      "Talked to the driver",
    "reprimanded": "Reprimanded the driver",
    "suspended":   "Suspended the driver",
    "other":       "Other action",
}

# Proof an officer responded: photos they take before resolving a report in the app
REPORT_PHOTO_KINDS = {"plate": "Plate number", "vehicle": "The PUV"}
MAX_REPORT_PHOTO   = 4 * 1024 * 1024        # Vercel takes at most 4.5 MB per request

async def read_proof_photo(upload):
    """(content_type, bytes) from an uploaded photo, or (None, error text)."""
    if upload is None or not hasattr(upload, "read"):
        return None, "Missing photo."
    ctype = (getattr(upload, "content_type", "") or "").lower().replace("image/jpg", "image/jpeg")
    data = await upload.read(MAX_REPORT_PHOTO + 1)
    if len(data) > MAX_REPORT_PHOTO:
        return None, "That photo is too big. Please take it again."
    magic = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
    if ctype not in magic or not data.startswith(magic[ctype]):
        return None, "That file is not a photo."
    return ctype, data

def photo_meta(pid: int, kind: str, me: str) -> dict:
    return {"id": pid, "kind": kind, "label": REPORT_PHOTO_KINDS[kind], "at": ph_now_iso(),
            "by": me, "by_name": list_name(users.get(me, {})) or me}

def missing_photos(c: dict) -> list:
    """Proof photos a report still needs before an officer can resolve it in the app."""
    have = {p.get("kind") for p in (c.get("photos") or []) if isinstance(p, dict)}
    return [label for kind, label in REPORT_PHOTO_KINDS.items() if kind not in have]

def public_actions(c: dict) -> list:
    """A report's actions done, without staff usernames (safe for the passenger app)."""
    return [{"label": a.get("label", ""), "note": a.get("note", ""), "at": a.get("at", ""), "org": a.get("org", "")}
            for a in (c.get("actions_done") or []) if isinstance(a, dict)]
REPORT_VIEWERS  = ("ltfrb", "cooperative")   # system admins don't handle passenger reports
REPORT_EDITORS  = ("ltfrb",)


def ph_now_iso() -> str:
    """Philippine time like 2026-11-27T09:15:02 (Vercel's clock is UTC)."""
    return datetime.datetime.now(PH_TZ).replace(tzinfo=None).isoformat(timespec="seconds")


def visible_reports(request: Request) -> list:
    """Passenger reports this user may see, newest first."""
    role = get_role(request)
    if role not in REPORT_VIEWERS:
        return []
    items = list(complaints_db)
    if role == "cooperative":
        plates = {p.get("plate", "").upper() for p in get_coop_puvs(request.session.get("username", ""))}
        items = [c for c in items if (c.get("plate") or "").upper() in plates]
    items.sort(key=lambda c: c.get("timestamp", ""), reverse=True)
    return items


def count_new_reports(request: Request) -> int:
    """Number shown next to "Passenger reports" in the sidebar."""
    try:
        return sum(1 for c in visible_reports(request) if c.get("status", "open") == "open")
    except Exception:
        return 0


@app.get("/passenger_reports", response_class=HTMLResponse)
async def passenger_reports_page(request: Request, status: str = "all"):
    if not is_logged_in(request):
        return RedirectResponse(url="/login", status_code=302)
    role = get_role(request)
    if role not in REPORT_VIEWERS:
        return RedirectResponse(url="/dashboard", status_code=302)
    items  = visible_reports(request)
    counts = {s: sum(1 for c in items if c.get("status", "open") == s) for s in REPORT_STATUSES}
    counts["all"] = len(items)
    if status not in REPORT_STATUSES:
        status = "all"
    shown = items if status == "all" else [c for c in items if c.get("status", "open") == status]
    company = {p.get("plate", "").upper(): p.get("company", "") for p in puv_database}
    return TR(request, "passenger_reports.html", {
        "role": role, "reports": shown, "counts": counts, "filter": status,
        "types": REPORT_TYPES, "company": company, "can_update": role in REPORT_EDITORS,
        "officers": field_officers() if role == "ltfrb" else [],
        "can_act": role == "cooperative", "coop_actions": COOP_REPORT_ACTIONS,
    })


async def set_report_status(serial: str, body: dict, username: str, ip: str,
                            extra: dict = None, reply_extra: dict = None) -> JSONResponse:
    """Mark a passenger report open / reviewed / resolved (website and LTFRB mobile app).
    extra: more fields to save on the report; reply_extra: more fields for the answer."""
    new_status = clean_text(body.get("status", ""), 20).lower()
    if new_status not in REPORT_STATUSES:
        return JSONResponse({"error": "Status must be open, reviewed or resolved."}, status_code=400)
    serial = clean_text(serial, 40).upper()
    record = next((c for c in complaints_db if c.get("serial") == serial), None)
    if not record:
        return JSONResponse({"error": "That report no longer exists."}, status_code=404)
    changes = {
        "status":    new_status,
        "status_by": username,
        "status_at": ph_now_iso(),
    }
    if "note" in body:
        changes["note"] = clean_text(body.get("note", ""), 300)
    changes.update(extra or {})
    try:
        saved = db_update_complaint(serial, changes)
    except Exception as e:
        print(f"[DB] report status update failed: {e}")
        return JSONResponse({"error": "Couldn't save. Please try again."}, status_code=503)
    record.update(saved or changes)
    log_audit(username, f"PASSENGER_REPORT_{new_status.upper()}: {serial} · {record.get('plate', '')}",
              ip, "green" if new_status == "resolved" else "blue")
    await notify_data_changed("complaints")
    return JSONResponse({"success": True, "serial": serial, "status": new_status,
                         "status_at": record.get("status_at"), "note": record.get("note", ""),
                         **(reply_extra or {})})


@app.post("/api/complaints/{serial}/status")
async def update_report_status(serial: str, request: Request):
    if not is_logged_in(request):
        return JSONResponse({"error": "Please log in again."}, status_code=401)
    role = get_role(request)
    if role not in REPORT_EDITORS:
        return JSONResponse({"error": "Only LTFRB and the administrator can update reports."}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await set_report_status(serial, body if isinstance(body, dict) else {},
                                   request.session.get("username", ""),
                                   request.client.host if request.client else "unknown")


@app.post("/api/ltfrb/reports/{serial}/dispatch")
async def ltfrb_report_dispatch(serial: str, request: Request):
    """Send a field officer (or any officer on duty) to a passenger report.
    Officers only see a report in the app after this."""
    if get_role(request) != 'ltfrb':
        return JSONResponse({"success": False, "error": "Only LTFRB admins send officers."}, status_code=403)
    data = await _json_body(request)
    serial = clean_text(serial, 40).upper()
    record = next((c for c in complaints_db if c.get("serial") == serial), None)
    if not record:
        return JSONResponse({"success": False, "error": "That report no longer exists."}, status_code=404)
    if record.get("status") == "resolved":
        return JSONResponse({"success": False, "error": "This report is already resolved. Reopen it first."})
    officer = clean_text(data.get("officer", ""), 60)
    if officer and users.get(officer, {}).get("role") != "enforcer":
        return JSONResponse({"success": False, "error": "Pick a field officer from the list."})
    me = request.session.get('username', 'ltfrb')
    officer_name = (list_name(users[officer]) or f"ID {officer}") if officer else "Any field officer on duty"
    puv = next((p for p in puv_database if (p.get("plate") or "").upper() == (record.get("plate") or "").upper()), None)
    where = _valid_coords(puv.get("lat"), puv.get("lng")) if puv and _has_gps(puv) else None
    d = {"officer": officer, "officer_name": officer_name, "at": ph_now_iso(), "by": me,
         "by_name": list_name(users.get(me, {})) or me, "note": clean_text(data.get("note", ""), 300),
         "lat": where[0] if where else None, "lng": where[1] if where else None}
    try:
        saved = db_update_complaint(serial, {"dispatch": d})
    except Exception as e:
        print(f"[DB] report dispatch failed: {e}")
        return JSONResponse({"success": False, "error": "Couldn't save. Please try again."}, status_code=503)
    record.update(saved or {"dispatch": d})
    log_audit(me, f"REPORT_DISPATCH: {serial} · {record.get('plate', '')} · {officer_name}",
              request.client.host if request.client else "unknown", "red")
    await notify_data_changed("complaints")
    return JSONResponse({"success": True, "serial": serial, "officer_name": officer_name})

@app.post("/api/ltfrb/reports/{serial}/dispatch/cancel")
async def ltfrb_report_dispatch_cancel(serial: str, request: Request):
    if get_role(request) != 'ltfrb':
        return JSONResponse({"success": False, "error": "Only LTFRB admins cancel this."}, status_code=403)
    serial = clean_text(serial, 40).upper()
    record = next((c for c in complaints_db if c.get("serial") == serial), None)
    if not record or not report_dispatch(record):
        return JSONResponse({"success": False, "error": "No officer was sent to this report."}, status_code=404)
    me = request.session.get('username', 'ltfrb')
    try:
        saved = db_update_complaint(serial, {"dispatch": None})
    except Exception as e:
        print(f"[DB] report dispatch cancel failed: {e}")
        return JSONResponse({"success": False, "error": "Couldn't save. Please try again."}, status_code=503)
    record.update(saved or {"dispatch": None})
    log_audit(me, f"REPORT_DISPATCH_CANCELLED: {serial}", request.client.host if request.client else "unknown", "blue")
    await notify_data_changed("complaints")
    return JSONResponse({"success": True})

@app.post("/api/mobile/passenger-reports/{serial}/photo")
async def mobile_report_photo(serial: str, request: Request, kind: str = Form(...), photo: UploadFile = File(...)):
    """A field officer's proof photo for a report they were sent to: kind "plate" or "vehicle".
    A new photo of the same kind replaces the old one. Only the LTFRB can view them."""
    mobile_user = get_mobile_user(request)
    if not mobile_user:
        return JSONResponse({"success": False, "error": "Unauthorized."}, status_code=401)
    me = mobile_user.get("username", "")
    serial = clean_text(serial, 40).upper()
    record = next((c for c in complaints_db if c.get("serial") == serial), None)
    if not record:
        return JSONResponse({"success": False, "error": "That report no longer exists."}, status_code=404)
    if not report_for_officer(record, me):
        return JSONResponse({"success": False, "error": "The LTFRB hasn't sent you to this report."}, status_code=403)
    kind = clean_text(kind, 20).lower()
    if kind not in REPORT_PHOTO_KINDS:
        return JSONResponse({"success": False, "error": "Photo must be of the plate number or the PUV."}, status_code=400)
    ctype, data = await read_proof_photo(photo)
    if not ctype:
        return JSONResponse({"success": False, "error": data}, status_code=400)
    try:
        pid = db_save_report_photo(serial, kind, ctype, data)
    except Exception:
        return JSONResponse({"success": False, "error": "Couldn't save the photo. Please try again."}, status_code=503)
    old = [p for p in (record.get("photos") or []) if isinstance(p, dict) and p.get("kind") == kind]
    entry = photo_meta(pid, kind, me)
    photos = [p for p in (record.get("photos") or []) if isinstance(p, dict) and p.get("kind") != kind] + [entry]
    try:
        saved = db_update_complaint(serial, {"photos": photos})
    except Exception as e:
        print(f"[DB] report photo list failed: {e}")
        db_delete_report_photo(pid)
        return JSONResponse({"success": False, "error": "Couldn't save the photo. Please try again."}, status_code=503)
    record.update(saved or {"photos": photos})
    in_use = {ph.get("id") for c in citations_db for ph in (c.get("photos") or []) if isinstance(ph, dict)}
    for p in old:
        if p.get("id") not in in_use:          # an enforcement action may still show this photo
            db_delete_report_photo(p.get("id"))
    log_audit(me, f"REPORT_PHOTO: {serial} · {entry['label']}", request.client.host if request.client else "unknown", "blue")
    await notify_data_changed("complaints")
    return JSONResponse({"success": True, "photo": entry, "missing": missing_photos(record)})

@app.get("/report_photos/{photo_id}")
async def report_photo(photo_id: int, request: Request):
    """A proof photo, for the LTFRB (and the system admin's Enforcement actions)."""
    if get_role(request) not in ('ltfrb', 'admin'):
        return Response(status_code=403)
    found = db_load_report_photo(photo_id)
    if not found:
        return Response(status_code=404)
    _serial, ctype, image = found
    return Response(content=image, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})

@app.get("/api/mobile/photos/{photo_id}")
async def mobile_photo(photo_id: int, request: Request):
    """A proof photo for field officers in the app (shown in their reports and records)."""
    m = get_mobile_user(request)
    if not m or users.get(m.get("username", ""), {}).get("role") != "enforcer":
        return Response(status_code=401)
    found = db_load_report_photo(photo_id)
    if not found:
        return Response(status_code=404)
    _serial, ctype, image = found
    return Response(content=image, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})

@app.post("/api/coop/reports/{serial}/action")
async def coop_report_action(serial: str, request: Request):
    """The cooperative records what it did about a report on one of its vehicles,
    like reprimanding the driver. The passenger sees it in My Reports."""
    if get_role(request) != 'cooperative':
        return JSONResponse({"success": False, "error": "Only the vehicle's cooperative records this."}, status_code=403)
    data = await _json_body(request)
    serial = clean_text(serial, 40).upper()
    record = next((c for c in visible_reports(request) if c.get("serial") == serial), None)
    if not record:
        return JSONResponse({"success": False, "error": "That report isn't about one of your vehicles."}, status_code=404)
    action = clean_text(data.get("action", ""), 20)
    if action not in COOP_REPORT_ACTIONS:
        return JSONResponse({"success": False, "error": "Pick what you did."}, status_code=400)
    note = clean_text(data.get("note", ""), 300)
    if action == "other" and not note:
        return JSONResponse({"success": False, "error": "Write what you did."}, status_code=400)
    me = request.session.get('username', '')
    u = users.get(me, {})
    entry = {"by": "cooperative", "action": action, "label": COOP_REPORT_ACTIONS[action], "note": note,
             "at": ph_now_iso(), "org": u.get("organization") or list_name(u) or "The cooperative", "user": me}
    actions = (list(record.get("actions_done") or []) + [entry])[-20:]
    try:
        saved = db_update_complaint(serial, {"actions_done": actions})
    except Exception as e:
        print(f"[DB] report action failed: {e}")
        return JSONResponse({"success": False, "error": "Couldn't save. Please try again."}, status_code=503)
    record.update(saved or {"actions_done": actions})
    log_audit(me, f"REPORT_ACTION: {serial} · {record.get('plate', '')} · {entry['label']}",
              request.client.host if request.client else "unknown", "green")
    await notify_data_changed("complaints")
    return JSONResponse({"success": True, "serial": serial, "actions_done": public_actions(record)})

# --- LTFRB field officers: passenger reports in the mobile app ---
@app.get("/api/mobile/passenger-reports")
async def mobile_passenger_reports(request: Request, status: str = "all"):
    mobile_user = get_mobile_user(request)
    if not mobile_user:
        return JSONResponse({"success": False, "error": "Unauthorized."}, status_code=401)
    me = mobile_user.get("username", "")
    items = sorted((c for c in complaints_db if report_for_officer(c, me)),     # only reports the LTFRB sent them to
                   key=lambda c: (report_dispatch(c) or {}).get("at", "") or c.get("timestamp", ""), reverse=True)
    counts = {s: sum(1 for c in items if c.get("status", "open") == s) for s in REPORT_STATUSES}
    counts["all"] = len(items)
    if status in REPORT_STATUSES:
        items = [c for c in items if c.get("status", "open") == status]
    company = {p.get("plate", "").upper(): p.get("company", "") for p in puv_database}
    reports = [{**{k: v for k, v in c.items() if k != "status_by"},
                "status":  c.get("status", "open"),
                "company": company.get((c.get("plate") or "").upper()) or c.get("company", ""),
                "type_label": REPORT_TYPES.get(c.get("complaint"), (c.get("complaint") or "Report").capitalize())}
               for c in items[:200]]
    return JSONResponse({"success": True, "reports": reports, "counts": counts})


@app.post("/api/mobile/passenger-reports/{serial}/status")
async def mobile_passenger_report_status(serial: str, request: Request):
    mobile_user = get_mobile_user(request)
    if not mobile_user:
        return JSONResponse({"success": False, "error": "Unauthorized."}, status_code=401)
    record = next((c for c in complaints_db if c.get("serial") == clean_text(serial, 40).upper()), None)
    if record and not report_for_officer(record, mobile_user.get("username", "")):
        return JSONResponse({"error": "The LTFRB hasn't sent you to this report."}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    resolving = str(body.get("status", "")).lower() == "resolved"
    if record and resolving and missing_photos(record):
        return JSONResponse({"error": "Take a photo of the " + " and ".join(m.lower() for m in missing_photos(record))
                                      + " first, to show you responded.", "missing_photos": missing_photos(record)}, status_code=400)
    ip = request.client.host if request.client else "unknown"
    # What the officer did: a warning, ticket or hold is also saved as an enforcement action,
    # so it shows in their Records (My actions) like one filed from Dispatch.
    # "none" = no violation found. Older app versions send no action.
    action = clean_text(str(body.get("action") or ""), 20).lower()
    extra, reply = {}, {}
    if record and resolving and action in ACTION_LABELS:
        citation = next((c for c in citations_db if c.get("report") == record.get("serial")), None)
        if not citation:                       # not filed yet (a retry never files it twice)
            kind = record.get("complaint")
            violations = ["OVERLOAD"] if kind == "overload" else ["THERMAL"] if kind == "thermal" else []
            snapshot = {k: record.get(k) for k in ("passengers", "capacity", "temp", "loc_name", "company")}
            try:
                citation = file_enforcement_action(mobile_user, record.get("plate", ""), action,
                                                   clean_text(body.get("note", ""), 1000),
                                                   [p for p in (record.get("photos") or []) if isinstance(p, dict)],
                                                   violations, snapshot, report=record.get("serial", ""))
            except Exception as e:
                print(f"[DB] report action save failed: {e}")
                return JSONResponse({"error": "Couldn't save. Please try again."}, status_code=503)
            log_audit(mobile_user["username"], f"REPORT_ACTION: {record.get('serial')} · {record.get('plate', '')} · "
                                               f"{citation['action'].upper()} · {citation['serial']}", ip, "red")
            await notify_data_changed("citations")
        extra = {"enforcement": {"serial": citation["serial"], "action": citation["action"],
                                 "action_label": ACTION_LABELS[citation["action"]], "fine": citation["fine"],
                                 "penalty": penalty_note(citation)}}
        reply = {"citation": citation["serial"], "action": citation["action"],
                 "action_label": ACTION_LABELS[citation["action"]], "fine": citation["fine"],
                 "penalty": penalty_note(citation),
                 "no_fine_reason": "cabin temperature only" if citation["fine"] == "₱0.00" and citation["violations"] == ["THERMAL"]
                                   and citation["action"] != "warning" else ""}
    elif record and resolving and action == "none":
        extra = {"enforcement": {"action": "none", "action_label": "No violation found"}}
    return await set_report_status(serial, body, mobile_user["username"], ip, extra=extra, reply_extra=reply)

@app.put("/api/passenger/profile")
async def passenger_update_profile(request: Request):
    auth     = request.headers.get("Authorization", "")
    token    = auth[7:] if auth.startswith("Bearer ") else ""
    pax_user = get_passenger_user(request)
    if not pax_user:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    username = pax_user["username"]
    if username not in users:
        return JSONResponse({"error": "Account not found."}, status_code=404)
    data = await request.json()
    for key in ("mobile", "full_name", "email"):
        if key in data and isinstance(data[key], str):
            value = clean_text(data[key], 80 if key == "full_name" else 120)
            if key == "full_name" and not value:
                return JSONResponse({"error": "Full name can't be empty."}, status_code=400)
            users[username][key] = value
            if key in ("mobile", "full_name"):
                pax_user[key] = value
    db_save_user(username, users[username])
    passenger_tokens[token] = pax_user        # keep the saved login in step with the new details
    return JSONResponse({
        "success":   True,
        "username":  username,
        "full_name": users[username].get("full_name", ""),
        "mobile":    users[username].get("mobile", ""),
        "email":     users[username].get("email", ""),
        **confirm_flags(users[username]),
    })

@app.put("/api/passenger/change-password")
async def passenger_change_password(request: Request):
    pax_user = get_passenger_user(request)
    if not pax_user:
        return JSONResponse({"error": "Unauthorized."}, status_code=401)
    username = pax_user["username"]
    user     = users.get(username)
    if not user:
        return JSONResponse({"error": "Account not found."}, status_code=404)
    data = await request.json()
    current_pw = data.get("current_password", "")
    new_pw     = data.get("new_password", "")
    if login_locked("passenger", username):
        return JSONResponse({"error": LOCKED_MSG}, status_code=429)
    if not verify_password(user.get("password"), current_pw):
        note_login_fail("passenger", username)
        return JSONResponse({"error": "Current password is incorrect."}, status_code=400)
    if not isinstance(new_pw, str) or not 6 <= len(new_pw) <= 200:
        return JSONResponse({"error": "Password must be at least 6 characters."}, status_code=400)
    set_password(username, new_pw)
    log_audit(username, "PASSWORD_CHANGED (mobile)", request.client.host if request.client else "unknown", "green")
    return JSONResponse({"success": True})

# --- ID GENERATOR ---
@app.get("/api/next_id")
async def next_id(role: str, request: Request):
    me = get_role(request)
    if not ((me == 'admin' and role in ADMIN_CREATES)
            or (me == 'cooperative' and role == 'driver')):
        return JSONResponse({"error": "Unauthorized"}, status_code=403)
    return JSONResponse({"next_id": next_account_id(role)})


# --- PROFILE & PASSWORD API ---
@app.post("/api/update_profile")
async def update_profile(request: Request):
    if not is_logged_in(request):
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=401)
    username = request.session.get('username')
    role     = get_role(request)
    data     = await request.json()

    allowed = {
        'admin':       ['full_name', 'email'],
        'ltfrb':       ['full_name', 'email', 'mobile'],
        'enforcer':    ['full_name', 'email', 'mobile', 'shift_status'],
        'driver':      ['full_name', 'mobile', 'emergency_contact'],
        'cooperative': ['full_name', 'email', 'mobile', 'address'],
        'passenger':   ['full_name', 'mobile', 'email'],
    }
    if username not in users or not isinstance(data, dict):
        return JSONResponse({"success": False, "error": "Account not found."}, status_code=404)
    for key, value in data.items():
        if key in allowed.get(role, []) and value is not None:
            users[username][key] = clean_text(value)
    db_save_user(username, users[username])
    log_audit(username, "PROFILE_UPDATED", request.client.host if request.client else "unknown", "blue")
    return JSONResponse({"success": True})

@app.post("/api/change_password")
async def change_password_api(request: Request):
    if not is_logged_in(request):
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=401)
    username = request.session.get('username')
    data     = await request.json()
    current  = data.get("current_password", "")
    new_pw   = data.get("new_password", "")
    if login_locked("web", username):
        return JSONResponse({"success": False, "error": LOCKED_MSG})
    if not verify_password(users.get(username, {}).get('password'), current):
        note_login_fail("web", username)
        return JSONResponse({"success": False, "error": "Current password is incorrect."})
    if not isinstance(new_pw, str) or not 6 <= len(new_pw) <= 200:
        return JSONResponse({"success": False, "error": "New password must be at least 6 characters."})
    set_password(username, new_pw)
    request.session['ver'] = users[username]['session_ver']    # stay logged in here
    log_audit(username, "PASSWORD_CHANGED", request.client.host if request.client else "unknown", "green")
    return JSONResponse({"success": True})


# --- AVATAR UPLOAD ---
# Pictures are stored in the database (Vercel's disk is read-only) and served by /avatar/<username>.
@app.post("/api/upload_avatar")
async def upload_avatar(request: Request, file: UploadFile = File(...)):
    if not is_logged_in(request):
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=401)
    username = request.session.get('username')
    if username not in users:
        return JSONResponse({"success": False, "error": "User not found."}, status_code=404)

    # Validate file type
    allowed_types = ["image/jpeg", "image/png", "image/webp", "image/gif"]
    if file.content_type not in allowed_types:
        return JSONResponse({"success": False, "error": "Only JPG, PNG, WEBP or GIF images are allowed."})

    # Validate file size (max 2MB)
    contents = await file.read()
    if len(contents) > 2 * 1024 * 1024:
        return JSONResponse({"success": False, "error": "Image must be under 2MB."})
    magic = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",),
             "image/gif": (b"GIF87a", b"GIF89a"), "image/webp": (b"RIFF",)}
    if not contents.startswith(magic[file.content_type]) or (file.content_type == "image/webp" and contents[8:12] != b"WEBP"):
        return JSONResponse({"success": False, "error": "That file is not a real image."})

    db_save_avatar(username, file.content_type, contents)

    # ?v= changes on every upload so browsers don't keep showing the old picture
    avatar_url = f"/avatar/{username}?v={int(time.time())}"
    users[username]['avatar'] = avatar_url
    db_save_user(username, users[username])
    log_audit(username, "AVATAR_UPDATED", request.client.host if request.client else "unknown", "blue")
    return JSONResponse({"success": True, "avatar_url": avatar_url})

@app.get("/avatar/{username}")
async def get_avatar(username: str):
    found = db_load_avatar(username)
    if not found:
        return Response(status_code=404)
    content_type, image = found
    return Response(content=image, media_type=content_type,
                    headers={"Cache-Control": "public, max-age=86400"})

@app.post("/api/remove_avatar")
async def remove_avatar(request: Request):
    if not is_logged_in(request):
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=401)
    username = request.session.get('username')
    if username not in users:
        return JSONResponse({"success": False, "error": "User not found."}, status_code=404)
    db_delete_avatar(username)
    users[username].pop('avatar', None)
    db_save_user(username, users[username])
    return JSONResponse({"success": True})


@app.post("/api/coop/add_vehicle")
async def coop_add_vehicle(request: Request):
    if get_role(request) != 'cooperative':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    data     = await request.json()
    if not isinstance(data, dict):
        return JSONResponse({"success": False, "error": "Bad request."})
    data     = {k: (clean_text(v, 120) if isinstance(v, str) else v) for k, v in data.items()}
    plate    = clean_text(data.get("plate", ""), 20).upper()
    company  = clean_text(data.get("company", ""), 80)
    capacity = _as_int(data.get("capacity", 22), 0)
    if not 0 < capacity <= 100:
        return JSONResponse({"success": False, "error": "Please enter a valid seated capacity."})

    if not plate:
        return JSONResponse({"success": False, "error": "Plate number is required."})
    if any(p["plate"].upper() == plate for p in puv_database):
        return JSONResponse({"success": False, "error": f"Plate {plate} is already registered."})

    # Assign driver if provided
    driver_username = data.get("driver_username", "")
    driver_name     = "Unassigned"
    if driver_username and driver_username in assignable_drivers(request.session.get('username', '')):
        driver_name = users[driver_username].get("full_name", driver_username)
    else:
        driver_username = ""          # deleted account, or already driving another co-op's vehicle

    new_id = max((p["id"] for p in puv_database), default=0) + 1
    coop_username = request.session.get('username', '')
    new_puv = {
        "id":                new_id,
        "username":          driver_username or "",
        "coop_owner":        coop_username,
        "company":           company,
        "plate":             plate,
        "driver":            driver_name,
        "passengers":        0,
        "capacity":          capacity,
        "standing_capacity": max(0, min(100, _as_int(data.get("standing_capacity", 0), 0))),
        "seat_status":       "pending",     # used right away, and sent to the LTFRB to check
        "loc_name":          "CDO · Not yet tracked",
        "lat":               8.4822,
        "lng":               124.6472,
        "status":            "Active",
        "speed":             "0 km/h",
        "temp":              0.0,
        "last_update":       "Just now",
        "show_name":         True,
        "schedule":          data.get("schedule", ""),
        "route":             data.get("route", ""),
        "vehicle_type":      data.get("vehicle_type", ""),
        "engine_type":       data.get("engine_type", ""),
        "year_model":        data.get("year_model", ""),
        "chassis_no":        data.get("chassis_no", ""),
        "franchise_no":      data.get("franchise_no", ""),
        "color_coding":      data.get("color_coding", ""),
    }
    seat_request(new_puv, new_puv["capacity"], new_puv["standing_capacity"], coop_username)
    puv_database.append(new_puv)
    db_save_puv(new_id, new_puv)
    # Assign to driver record
    if driver_username and driver_username in users:
        users[driver_username]["plate"] = plate
        db_save_user(driver_username, users[driver_username])
    log_audit(
        request.session.get('username', 'cooperative'),
        f"VEHICLE_ADDED: {plate}",
        request.client.host if request.client else "unknown",
        "blue"
    )
    await notify_data_changed("fleet", new_id)
    return JSONResponse({"success": True, "plate": plate, "id": new_id})


# --- SEATING SETUP: the cooperative sets it, the LTFRB checks and approves it ---
def seat_state(puv: dict) -> str:
    """approved, pending (waiting for the LTFRB) or rejected. Vehicles from before this
    check existed count as approved."""
    st = puv.get("seat_status") or "approved"
    return st if st in ("approved", "pending", "rejected") else "approved"

def seat_request(puv: dict, seated: int, standing: int, by: str) -> dict:
    """Save a new seating setup on the vehicle as waiting for the LTFRB. The limit in use doesn't
    change until it's approved. A new request replaces one that's still waiting."""
    puv["pending_capacity"] = {"seated": int(seated), "standing": int(standing), "total": int(seated) + int(standing),
                               "at": ph_now_iso(), "by": by}
    puv.pop("seat_note", None)
    return puv["pending_capacity"]

@app.post("/api/coop/request_capacity")
async def coop_request_capacity(request: Request):
    if get_role(request) != 'cooperative':
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    puv = _puv_for_role(request, data.get("puv_id"))
    if not puv:
        return JSONResponse({"success": False, "error": "Vehicle not found."})
    seated = _as_int(data.get("capacity"), 0)
    if not 0 < seated <= 100:
        return JSONResponse({"success": False, "error": "Seated capacity must be from 1 to 100."})
    standing_in = data.get("standing_capacity")
    standing = puv.get("standing_capacity", 0) if standing_in in (None, "") else _as_int(standing_in, -1)
    if not 0 <= standing <= 100:
        return JSONResponse({"success": False, "error": "Standing allowance must be from 0 to 100."})
    me = request.session.get('username', 'cooperative')
    pending = seat_request(puv, seated, standing, me)
    db_save_puv(puv['id'], puv)
    log_audit(me, f"CAPACITY_REQUEST: {puv['plate']} · {seated} seated + {standing} standing (waiting for LTFRB)",
              request.client.host if request.client else "unknown", "blue")
    await notify_data_changed("fleet", puv['id'])
    return JSONResponse({"success": True, "pending": True, "plate": puv['plate'], "pending_capacity": pending,
                         "message": f"Sent to the LTFRB. {puv['plate']} keeps its current limit until they approve it."})

# --- LTFRB: Validate and Approve Seat Configuration ---
@app.get("/ltfrb/seating", response_class=HTMLResponse)
async def ltfrb_seating(request: Request):
    if get_role(request) != 'ltfrb': return RedirectResponse(url="/dashboard", status_code=302)
    waiting = []
    for p in puv_database:
        if isinstance(p.get("pending_capacity"), dict):
            owner = users.get(p.get("coop_owner") or "", {})
            waiting.append(dict(p, owner_name=owner.get("organization") or p.get("company", ""),
                                sent_by=list_name(users.get(p["pending_capacity"].get("by") or "", {})) or p["pending_capacity"].get("by", ""),
                                is_new=seat_state(p) == "pending"))
    waiting.sort(key=lambda x: x["pending_capacity"].get("at") or "")
    decided = db_load_records("seat", limit=60)
    return TR(request, "enforcer/seat_approvals.html", {"role": "ltfrb", "waiting": waiting, "decided": decided})

@app.post("/api/ltfrb/seating")
async def ltfrb_decide_seating(request: Request):
    if get_role(request) != 'ltfrb':
        return JSONResponse({"success": False, "error": "Only LTFRB admins approve seating setups."}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    data = data if isinstance(data, dict) else {}
    pid = _as_int(data.get("puv_id"), None)
    puv = next((p for p in puv_database if p.get("id") == pid), None)
    pending = (puv or {}).get("pending_capacity")
    if not puv or not isinstance(pending, dict):
        return JSONResponse({"success": False, "error": "This request was already handled. Refresh the page."})
    decision = data.get("decision")
    reason = clean_text(data.get("reason", ""), 300)
    if decision not in ("approve", "reject"):
        return JSONResponse({"success": False, "error": "Pick Approve or Turn down."})
    if decision == "reject" and not reason:
        return JSONResponse({"success": False, "error": "Please give a reason so the cooperative knows what to fix."})
    me = request.session.get('username', 'ltfrb')
    old = {"seated": puv.get("capacity", 0), "standing": puv.get("standing_capacity", 0)}
    if decision == "approve":
        puv["capacity"], puv["standing_capacity"] = int(pending["seated"]), int(pending["standing"])
        puv["seat_status"] = "approved"
        puv.pop("seat_note", None)
    else:
        if seat_state(puv) == "pending":          # a new vehicle's first setup was turned down
            puv["seat_status"] = "rejected"
        puv["seat_note"] = reason
    puv["seat_checked"] = {"at": ph_now_iso(), "by": me, "decision": decision}
    puv.pop("pending_capacity", None)
    db_save_puv(puv["id"], puv)
    db_add_records([("seat", puv["id"], time.time(), {
        "plate": puv.get("plate"), "company": puv.get("company"), "coop_owner": puv.get("coop_owner", ""),
        "decision": decision, "reason": reason, "by": me, "by_name": list_name(users.get(me, {})) or me,
        "requested": {k: pending.get(k) for k in ("seated", "standing", "total")},
        "requested_at": pending.get("at"), "requested_by": pending.get("by"), "before": old,
    })])
    word = "SEAT_APPROVED" if decision == "approve" else "SEAT_REJECTED"
    log_audit(me, f"{word}: {puv['plate']} · {pending['seated']} seated + {pending['standing']} standing",
              request.client.host if request.client else "unknown", "green" if decision == "approve" else "red")
    await notify_data_changed("fleet", puv["id"])
    return JSONResponse({"success": True, "plate": puv["plate"], "decision": decision})

# --- SENSOR APIs ---
PH_TZ = datetime.timezone(datetime.timedelta(hours=8))   # Philippine time (Vercel runs in UTC)

# The counter sends a reading at least every 60 s. No reading for this long = counter offline.
DEVICE_ONLINE_S = 150

def _stamp_now() -> str:
    return datetime.datetime.now(PH_TZ).strftime("%I:%M:%S %p").lstrip("0")

@app.get("/api/driver/status")
async def driver_status(request: Request):
    """Current reading for the logged-in driver's vehicle (used as a fallback when the WebSocket drops)."""
    if get_role(request) != 'driver':
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    puv = find_driver_puv(request.session.get('username'))
    if not puv:
        return JSONResponse({"assigned": False})
    return JSONResponse({"assigned": True, **puv_live_payload(puv)})

@app.post("/api/toggle_name")
async def toggle_name(request: Request):
    if get_role(request) != 'driver': return JSONResponse({"error": "Unauthorized"})
    puv = find_driver_puv(request.session.get('username'))
    if puv:
        puv['show_name'] = not puv.get('show_name', True)
        db_save_puv(puv['id'], puv)
        return JSONResponse({"success": True, "show_name": puv['show_name']})
    return JSONResponse({"error": "Vehicle not found"})

# --- SENSOR READINGS ---
# The Pi (or dummy_sensor.py) sends readings like:
#   {"puv_id": 1, "passengers": 12, "temp": 33.5, "lat": 8.48, "lng": 124.64, "speed": "18 km/h"}
# ("plate" may be sent instead of "puv_id").
#   • On Vercel:  POST it to /api/sensor with header  X-Device-Key: <SENSOR_API_KEY>
#   • Elsewhere:  POST to /api/sensor works too, or send it over the /ws WebSocket
#                 with "type": "sensor_update".
# Every reading is saved to the database, so pages on any server see it.
def _find_puv_for_payload(payload: dict):
    puv_id = payload.get("puv_id")
    if puv_id is not None:
        pid = _as_int(puv_id, None)
        puv = next((p for p in puv_database if p.get('id') == pid), None)
        if puv:
            return puv
    plate = str(payload.get("plate", "")).strip().upper()
    if plate:
        return next((p for p in puv_database if str(p.get('plate', '')).upper() == plate), None)
    return None

def apply_sensor_update(payload: dict):
    """Apply one reading to its vehicle and save it. Returns the vehicle, or None if unknown."""
    puv = _find_puv_for_payload(payload)
    if not puv:
        return None
    _normalize_puv(puv)
    before = {k: puv.get(k) for k in ("device_ts", "passengers", "temp", "lat", "lng", "is_violator", "is_overheating")}
    # Coerce values so a sensor sending "12" or null can't break page rendering later
    if "passengers" in payload:
        puv['passengers'] = max(0, _as_int(payload["passengers"], puv.get('passengers', 0)))
    if "temp" in payload:
        puv['temp'] = _as_float(payload["temp"], puv.get('temp', 0))
    # Only move the vehicle on a real fix. 0,0 or missing values (GPS still searching,
    # e.g. indoors) keep the last good position instead of jumping into the ocean.
    coords = _valid_coords(payload.get("lat"), payload.get("lng"))
    if coords:
        puv['lat'], puv['lng'] = coords
        puv['gps_at'] = _stamp_now()
        puv['gps_ts'] = int(time.time())
    if payload.get("loc_name"):
        puv['loc_name'] = clean_text(payload["loc_name"], 80)
    if payload.get("speed") is not None:
        puv['speed'] = clean_text(payload["speed"], 20)
    if payload.get("humidity") is not None:
        puv['humidity'] = _as_float(payload["humidity"], puv.get('humidity'))
    puv['device_ts']      = int(time.time())     # the counter is online: shown on the driver dashboard
    puv['last_update']    = _stamp_now()
    puv['is_violator']    = puv['passengers'] > pax_limit(puv)
    puv['is_overheating'] = puv.get('temp', 0) >= HOT_C
    logs = vehicle_log_rows(puv, before, bool(coords))
    db_save_puv(puv['id'], puv)
    try:
        db_add_records(logs)
        if logs and secrets.randbelow(400) == 0:      # now and then, drop logs older than 60 days
            db_prune_records(("status", "reading", "gnss"), time.time() - 60 * 86400)
    except Exception as e:
        print(f"[logs] not saved for {puv.get('plate')}: {e}")   # a log never blocks the reading itself
    return puv

# --- VEHICLE LOGS (status, sensor readings, GPS, driver shifts) ---
LOG_EVERY_S = 60       # an unchanged reading or position is still saved once a minute

def vehicle_log_rows(puv: dict, before: dict, new_fix: bool) -> list:
    """What this reading adds to the vehicle's logs, as rows for db_add_records.
    Also starts a new driver shift when the sensor box comes back after being off.
    A shift is the time the sensor box keeps sending readings with a driver assigned."""
    now, pid, rows = time.time(), puv["id"], []
    last = before.get("device_ts")
    who = {"driver": puv.get("username") or "", "driver_name": puv.get("driver") or "Unassigned"}
    if not last or now - last > DEVICE_ONLINE_S:
        if last:
            rows.append(("status", pid, last, {"event": "offline", "plate": puv.get("plate"),
                                               **{"driver": puv.get("shift_driver", ""), "driver_name": puv.get("shift_driver_name", "")}}))
        rows.append(("status", pid, now, {"event": "online", "plate": puv.get("plate"), **who}))
        puv["shift_start"], puv["shift_driver"], puv["shift_driver_name"] = int(now), who["driver"], who["driver_name"]
    pax, cap, temp = puv.get("passengers", 0), pax_limit(puv), puv.get("temp", 0)
    if bool(puv["is_violator"]) != bool(before.get("is_violator")):
        rows.append(("status", pid, now, {"event": "overload_start" if puv["is_violator"] else "overload_end",
                                          "plate": puv.get("plate"), "passengers": pax, "capacity": cap, **who}))
    if bool(puv["is_overheating"]) != bool(before.get("is_overheating")):
        rows.append(("status", pid, now, {"event": "heat_start" if puv["is_overheating"] else "heat_end",
                                          "plate": puv.get("plate"), "temp": temp, **who}))
    if (pax != before.get("passengers") or round(temp or 0) != round(before.get("temp") or 0)
            or now - (puv.get("log_reading_ts") or 0) >= LOG_EVERY_S):
        rows.append(("reading", pid, now, {"plate": puv.get("plate"), "passengers": pax, "capacity": cap,
                                           "temp": temp, "humidity": puv.get("humidity"), **who}))
        puv["log_reading_ts"] = int(now)
    if new_fix and ((puv.get("lat"), puv.get("lng")) != (before.get("lat"), before.get("lng"))
                    or now - (puv.get("log_gnss_ts") or 0) >= LOG_EVERY_S):
        rows.append(("gnss", pid, now, {"plate": puv.get("plate"), "lat": puv.get("lat"), "lng": puv.get("lng"),
                                        "speed": puv.get("speed", ""), "loc_name": puv.get("loc_name", "")}))
        puv["log_gnss_ts"] = int(now)
    return rows

@app.post("/api/sensor")
async def sensor_post(request: Request):
    """HTTP endpoint for the Pi. Works on Vercel (which has no WebSockets)."""
    if SENSOR_API_KEY and not secrets.compare_digest(request.headers.get("X-Device-Key", ""), SENSOR_API_KEY):
        return JSONResponse({"success": False, "error": "Invalid device key"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"success": False, "error": "Body must be JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"success": False, "error": "Body must be a JSON object"}, status_code=400)
    puv = apply_sensor_update(payload)
    if not puv:
        return JSONResponse({"success": False, "error": "Unknown vehicle (check puv_id or plate)"}, status_code=404)
    live = puv_live_payload(puv)
    await manager.broadcast(live)            # reaches WebSocket pages when running outside Vercel
    return JSONResponse({"success": True, **live})

def _live_version(n_citations: int, n_complaints) -> str:
    """Changes whenever anything on the fleet changes (readings, vehicles added/removed,
    capacity, driver, citations). Pages refresh their server-rendered parts when it changes."""
    parts = [str(n_citations), str(n_complaints)]
    for p in sorted(puv_database, key=lambda x: x.get('id', 0)):
        parts.append(json.dumps(p, sort_keys=True, default=str))
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]

@app.get("/api/live")
async def live_feed(request: Request):
    """Polled every few seconds by open pages when LIVE_MODE is "poll"."""
    if not is_logged_in(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    # One database session for the whole answer: this runs every few seconds per open page
    try:
        fresh, n_citations, n_complaints = db_live_snapshot()
        puv_database[:] = fresh
    except Exception as e:
        print(f"[DB] live snapshot failed, sending current data: {e}")
        n_citations = len(citations_db)
        n_complaints = "{}.{}.{}".format(len(complaints_db),
                                         sum(1 for c in complaints_db if c.get("status") == "reviewed"),
                                         sum(1 for c in complaints_db if c.get("status") == "resolved"))
    return JSONResponse(
        {"version": _live_version(n_citations, n_complaints),
         "puvs": [puv_live_payload(p) for p in puv_database]},
        headers={"Cache-Control": "no-store"},
    )

@app.get("/api/health")
async def health():
    """Quick check that the server and database are working.
    "database": "postgres" is what you want on Vercel. "temporary" means no database is
    connected, so accounts and data are lost on every deploy."""
    ok = True
    try:
        db_load_users(strict=True)
    except Exception:
        ok = False
    return JSONResponse({
        "ok":        ok,
        "database":  DB_KIND,
        "persistent": DB_KIND != "temporary",
        "db_setting": DB_URL_SOURCE or None,      # name of the setting used, never its value
        "deploy":    {"env": VERCEL_ENV or None, "branch": DEPLOY_BRANCH or None, "commit": DEPLOY_COMMIT or None},
        "vehicles":  len(puv_database),
    }, headers={"Cache-Control": "no-store"})

# --- WEBSOCKET (not available on Vercel; used when running locally or on a regular server) ---
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            try:
                payload = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                continue                      # ignore malformed frames instead of dropping the connection
            if not isinstance(payload, dict) or payload.get("type") != "sensor_update":
                continue
            if SENSOR_API_KEY and not secrets.compare_digest(str(payload.get("key", websocket.query_params.get("key", ""))), SENSOR_API_KEY):
                continue                      # readings must carry the device key
            _ensure_ready()
            reload_puvs()
            puv = apply_sensor_update(payload)
            if puv:
                await manager.broadcast(puv_live_payload(puv))
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[WS] connection closed after error: {e}")
    finally:
        manager.disconnect(websocket)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
