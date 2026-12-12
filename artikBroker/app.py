"""
artikBroker — a small web app to analyze one or many stock symbols.

- Enter symbols (single or comma-separated) → runs the live 100-point engine.
- Results shown in a table (Score / RSI / Status / P-L-agnostic metrics).
- "Explain" per row reveals the full score breakdown behind the recommendation.

Reuses the scoring engine in artikAgents/agents/stock_broker_agent/scoring.py.

Run:
    cd artikBroker
    ../artikAPIs/venv/bin/python -m uvicorn app:app --reload --port 8100
Then open http://localhost:8100
"""
from pathlib import Path
import csv
import io
import json
import threading
import os
import secrets
import re
import sys
import time
import hmac
import hashlib
import warnings
import datetime as dt
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import List

warnings.filterwarnings("ignore")

# The scoring engine is the installed `artik-engine` package
# (artikAgents/agents/stock_broker_agent — `pip install -e` it into this venv).
from artik_engine import scoring  # noqa: E402
import yfinance as yf  # noqa: E402
import alpha_vantage as av  # noqa: E402  (sibling module; key from env, never exposed)
import history_store as hist  # noqa: E402  (server-side search history: S3 on AWS, local folder in dev)
import news_signals  # noqa: E402  (read-only overlay from the news-collector agent; S3 on AWS, local file in dev)
import agents_store  # noqa: E402  (agent registry + config/agent_schedules.json)
import agent_runner  # noqa: E402  (non-blocking agent execution)
import etrade  # noqa: E402  (E*TRADE OAuth 1.0a client)
import schwab  # noqa: E402  (Charles Schwab OAuth 2.0 client)
import fmp  # noqa: E402  (Financial Modeling Prep — third data provider)
import finnhub  # noqa: E402  (Finnhub — intelligence provider only)
import ibkr  # noqa: E402  (Interactive Brokers — Client Portal Web API)
import intelligence  # noqa: E402  (intelligence signal computation)
import intelligence_store  # noqa: E402  (persistent intelligence snapshots for trends)
import portfolio_store  # noqa: E402  (persistent broker portfolio snapshots)
import trading_store  # noqa: E402  (Trading Desk: settings/paper/log KV, durable)
import trading_desk  # noqa: E402  (Trading Desk: universe/recommendation/risk engine)
import finance
import margin_migration  # noqa: E402  (ArtikFinance: personal financial statement import + queries)
import models as _models  # noqa: E402  (LLM model chains + version fallback)
import news_runs  # noqa: E402  (run history + results reader)
import news_data  # noqa: E402  (deletes a config's run history/logs + exclusive-ticker articles)
import nl_tickers  # noqa: E402  (plain-English statement → tickers, for agent config)
import stock_recs  # noqa: E402  (Stock Analysis Agent output: latest recs, history, digest)
import strategy_store  # noqa: E402  (Strategy page: imported sell plans, logged sales/cash, audit)
import strategy_rules  # noqa: E402  (Strategy page: indicators, progress, deterministic sell/hold rules)
import fairlead_store  # noqa: E402  (Fairlead Analysis page: saved Technical Intelligence readings)
import strategy_transfer  # noqa: E402  (one-shot copy of Strategy/Fairlead rows into an empty DB)
from agent_scheduler import get_scheduler, compute_next_run  # noqa: E402
from fastapi import FastAPI, Query, UploadFile, File, Request, Form  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response, HTMLResponse, RedirectResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

# Live market data occasionally yields NaN/Inf floats (e.g. a yfinance hiccup
# during refresh). Starlette's JSONResponse renders with allow_nan=False and 500s
# on those. Sanitize NaN/Inf -> null app-wide so a bad value degrades to "—"
# instead of crashing the request.
def _json_safe(o):
    if isinstance(o, float):
        return o if (o == o and o != float("inf") and o != float("-inf")) else None
    if isinstance(o, dict):
        return {k: _json_safe(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_json_safe(v) for v in o]
    return o


class SafeJSONResponse(JSONResponse):
    def render(self, content) -> bytes:  # noqa: ANN001
        return json.dumps(_json_safe(content), ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")


app = FastAPI(title="artikBroker", default_response_class=SafeJSONResponse)


@app.on_event("startup")
def _start_agent_scheduler():
    # Local-first scheduler for managed background agents (Stock News Collector).
    # AGENT_SCHEDULER=aws|off disables the in-process loop (EventBridge owns firing).
    try:
        get_scheduler().start()
    except Exception:  # noqa: BLE001 — never block app boot on the scheduler
        pass

HERE = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

# ── Auth: database-backed user accounts (replaces the shared APP_PASSWORD gate) ──
# Per-user login. Passwords are PBKDF2-hashed in SQLite (users_db); sessions are
# stateless, signed with APP_SECRET, carry uid/role/exp + a password fingerprint
# (so a password reset invalidates old cookies). HttpOnly always; Secure in prod.
# APP_PASSWORD_HASH is deprecated and no longer consulted for login.
import base64  # noqa: E402
import users_db  # noqa: E402

SESSION_TTL = 7 * 24 * 3600  # 7 days
IS_PRODUCTION = os.environ.get("ENVIRONMENT", "").lower() in ("production", "prod")
# Open (no login) ONLY when explicitly enabled in development — never in production.
DEV_AUTH_DISABLED = os.environ.get("DEV_AUTH_DISABLED", "").lower() in ("1", "true", "yes")
OPEN_MODE = DEV_AUTH_DISABLED and not IS_PRODUCTION
SECURE_COOKIE = IS_PRODUCTION  # http on localhost can't store Secure cookies


def _resolve_secret() -> str:
    s = os.environ.get("APP_SECRET")
    if s:
        return s
    if IS_PRODUCTION:
        raise RuntimeError("APP_SECRET must be set in production (used to sign session cookies).")
    # dev: persist a random secret so sessions survive --reload restarts
    p = HERE / "config" / ".app_secret"
    try:
        if p.exists():
            return p.read_text(encoding="utf-8").strip()
        p.parent.mkdir(parents=True, exist_ok=True)
        sec = os.urandom(32).hex()
        p.write_text(sec, encoding="utf-8")
        return sec
    except Exception:  # noqa: BLE001
        return "dev-insecure-secret"


APP_SECRET = _resolve_secret()


@app.on_event("startup")
def _init_users():
    # Create the users table + bootstrap the first admin (raises in prod if missing).
    users_db.ensure_initial_admin(is_production=IS_PRODUCTION)
    # Break-glass: force-reset the admin password when ADMIN_PASSWORD_RESET is set.
    users_db.apply_admin_password_reset()
    # Re-apply a persisted model choice. It lives in this DB because it is the only
    # thing Litestream replicates, and the container filesystem does not survive a
    # redeploy. The env var still wins, and neither touches the per-task assignments.
    if not os.environ.get("ARTIK_PRIMARY_MODEL"):
        saved = users_db.get_setting("primary_model")
        if saved:
            _models.apply_primary(saved)


def _pwd_fp(password_hash: str) -> str:
    """Short fingerprint of a user's password hash — embedded in the session so a
    password change/reset invalidates previously-issued cookies."""
    return hmac.new(APP_SECRET.encode(), (password_hash or "").encode(), hashlib.sha256).hexdigest()[:16]


def _make_token(user: dict) -> str:
    payload = {"uid": user["id"], "role": user["role"],
               "pv": _pwd_fp(user["password_hash"]),
               "exp": int(time.time()) + SESSION_TTL}
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(APP_SECRET.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def _parse_token(tok: str) -> dict | None:
    try:
        raw, sig = (tok or "").rsplit(".", 1)
        good = hmac.new(APP_SECRET.encode(), raw.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        p = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return p if int(p.get("exp", 0)) > int(time.time()) else None
    except Exception:  # noqa: BLE001
        return None


def _current_user(request: Request) -> dict | None:
    p = _parse_token(request.cookies.get("session", ""))
    if not p:
        return None
    u = users_db.get_by_id(p.get("uid"))
    if not u or not u["is_active"]:
        return None
    if p.get("pv") != _pwd_fp(u["password_hash"]):   # password changed → cookie void
        return None
    return u


def _set_session(resp, user: dict) -> None:
    resp.set_cookie("session", _make_token(user), max_age=SESSION_TTL,
                    httponly=True, secure=SECURE_COOKIE, samesite="lax")


def _user(request: Request) -> dict | None:
    return getattr(request.state, "user", None)


def _require_admin(request: Request) -> dict | None:
    u = _user(request)
    return u if (u and u["role"] == "admin") else None


def _snapshot_visible(request: Request | None, snap: dict) -> bool:
    """May this caller see this portfolio snapshot?

    Fails CLOSED. The previous form was `if u and ...`, which skipped the check
    entirely when no user was resolved — harmless today because the auth gate
    rejects anonymous requests first, but it would silently open up if that gate
    ever changed. `request is None` means an internal, server-side call.

    A snapshot with no user_id is admin-only rather than world-readable: those are
    legacy rows, and "unowned" should not mean "everyone's".
    """
    if request is None or OPEN_MODE:
        return True
    u = _user(request)
    if not u:
        return False
    if u.get("role") == "admin":
        return True
    owner = snap.get("user_id")
    return owner is not None and owner == u.get("id")


def _safe_user_or_self(request: Request, uid: int) -> bool:
    u = _user(request)
    return bool(u and (u["role"] == "admin" or u["id"] == uid))


# Credentials are submitted as JSON to /api/login and /api/change-password (not as
# form-urlencoded fields). The raw password lives only briefly in memory during
# verification and is never logged, stored, or returned.
# TODO(https): once TLS terminates at the app, enforce HTTPS here — redirect http→https
# and emit HSTS. Config placeholder (unused this phase):
FORCE_HTTPS = os.environ.get("FORCE_HTTPS", "").lower() in ("1", "true", "yes")  # noqa: F841

# Fields scrubbed from any structure before it could ever reach a log line.
_REDACT_FIELDS = {"password", "new_password", "confirm_password",
                  "temporary_password", "current_password"}


def _redact(data):
    """Return a copy of a dict/list with sensitive fields masked, for safe logging."""
    if isinstance(data, dict):
        return {k: ("[REDACTED]" if k in _REDACT_FIELDS else _redact(v)) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [_redact(v) for v in data]
    return data


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    request.state.user = None
    if OPEN_MODE:                         # dev-only fully-open mode
        return await call_next(request)
    path = request.url.path
    # Pre-auth public surface (login page + JSON login endpoint + static assets +
    # the Schwab OAuth redirect callback, which is validated by `state`, not the cookie).
    if (path.startswith("/login") or path == "/api/login"
            or path == "/api/schwab/callback"
            or path.startswith("/static") or path == "/favicon.ico"):
        return await call_next(request)
    # Trading Desk execution bridge (headless Mac poller): authenticates with its own shared
    # key (X-Bridge-Key vs TRADING_BRIDGE_KEY env), not a session cookie. Only these two
    # endpoints, and only with a valid key — otherwise fall through to the normal 401.
    if path.startswith("/api/trading/bridge/") and _bridge_auth(request):
        return await call_next(request)
    user = _current_user(request)
    if not user:
        if path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized — please sign in"}, status_code=401)
        return RedirectResponse("/login", status_code=302)
    request.state.user = user
    # Role-based access: E*TRADE + Portfolio APIs are admin-only (server-side enforced,
    # not just hidden in the sidebar).
    _ADMIN_ONLY = ("/api/etrade", "/api/schwab", "/api/ibkr", "/api/portfolio",
                   "/api/analyze_portfolio", "/api/finance", "/api/alerts", "/api/strategy",
                   "/api/fairlead")
    if user.get("role") != "admin" and any(path.startswith(p) for p in _ADMIN_ONLY):
        return JSONResponse({"error": "admin only"}, status_code=403)
    if user["must_reset_password"] and path not in (
            "/change-password", "/api/change-password", "/logout", "/api/me"):
        if path.startswith("/api/"):
            return JSONResponse({"error": "password reset required", "must_reset_password": True},
                                status_code=403)
        return RedirectResponse("/change-password", status_code=302)
    return await call_next(request)


# Security response headers. Registered AFTER _auth_gate so it is the OUTERMOST middleware —
# it therefore also stamps auth-gate redirects/401s (e.g. the login page + /login redirect).
# CSP allows 'unsafe-inline' because the whole UI is built on inline scripts + on* handlers;
# frame-ancestors/object-src/base-uri still add real value (clickjacking + injected-object/
# base defenses), and HSTS is emitted only in production.
_CSP = ("default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "base-uri 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'")


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    resp.headers.setdefault("Content-Security-Policy", _CSP)
    if IS_PRODUCTION:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


# ── Auth pages — JSON-submitted via fetch (no form-urlencoded password fields) ──
def _auth_script(endpoint: str) -> str:
    # Collects inputs → JSON, clears password fields immediately, POSTs as JSON,
    # never console.logs / never stores the password, never puts it in the URL.
    js = """<script>
(function(){
 var f=document.getElementById('authform'), e=document.getElementById('autherr');
 f.addEventListener('submit', async function(ev){
   ev.preventDefault();
   var body={}; f.querySelectorAll('input[name]').forEach(function(i){ body[i.name]=i.value; });
   f.querySelectorAll('input[type=password]').forEach(function(i){ i.value=''; });
   e.style.display='none';
   try{
     var r=await fetch('__ENDPOINT__',{method:'POST',headers:{'Content-Type':'application/json'},
       body:JSON.stringify(body)});
     var d={}; try{ d=await r.json(); }catch(_){}
     body=null;
     if(r.ok && d.success){ window.location.replace(d.redirect||'/'); return; }
     e.textContent=(d && d.error) || 'Something went wrong'; e.style.display='block';
   }catch(err){ e.textContent='Network error — please try again'; e.style.display='block'; }
 });
})();
</script>"""
    return js.replace("__ENDPOINT__", endpoint)


def _auth_page(title: str, fields: str, endpoint: str, submit: str, extra: str = "") -> str:
    # NOTE: <form> has no method/action — submission is intercepted by JS and sent as
    # JSON, so a password can never be transmitted as form data or land in the URL.
    head = f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>ArtikFinance — {title}</title>
<style>body{{margin:0;height:100vh;display:grid;place-items:center;background:#0d1117;color:#e6edf3;
font-family:-apple-system,Segoe UI,Roboto,sans-serif}}form{{background:#161b22;border:1px solid #30363d;
border-radius:12px;padding:28px 26px;width:320px}}h1{{font-size:18px;margin:0 0 4px}}p.sub{{margin:0 0 18px;
color:#8b949e;font-size:13px}}label{{display:block;font-size:12px;color:#8b949e;margin:12px 0 4px}}
input{{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #30363d;
background:#0d1117;color:#e6edf3;font-size:14px}}button{{margin-top:16px;width:100%;padding:10px;border:0;
border-radius:8px;background:#1f6feb;color:#fff;font-weight:600;font-size:14px;cursor:pointer}}
.err{{color:#f85149;font-size:13px;margin:10px 0 0}}a{{color:#58a6ff;font-size:12.5px}}</style></head>
<body><form id=authform autocomplete=on><h1>💠 ArtikFinance</h1><p class=sub>{title}</p>
{fields}<div class=err id=autherr style="display:none"></div><button type=submit>{submit}</button>{extra}</form>"""
    return head + _auth_script(endpoint) + "</body></html>"


def login_html() -> str:
    fields = ('<label>Email or username</label>'
              '<input name=identifier autocomplete=username autofocus required>'
              '<label>Password</label>'
              '<input type=password name=password autocomplete=current-password required>')
    return _auth_page("Sign in", fields, "/api/login", "Sign in")


def changepw_html(first: bool = False) -> str:
    sub = ('<label>Current password</label><input type=password name=current_password autocomplete=current-password required>'
           '<label>New password</label><input type=password name=new_password autocomplete=new-password required>'
           '<label>Confirm new password</label><input type=password name=confirm_password autocomplete=new-password required>')
    extra = '<p style="margin-top:14px"><a href="/logout">Sign out</a></p>'
    return _auth_page("Change password" + (" (required)" if first else ""), sub,
                      "/api/change-password", "Update password", extra)


@app.get("/login")
def login_page(request: Request):
    if OPEN_MODE or _current_user(request):
        return RedirectResponse("/", status_code=302)
    return HTMLResponse(login_html())


# ── Login brute-force throttle (in-memory; single-instance service) ───────────
# Keyed by client IP AND by identifier so neither a single IP spraying accounts nor a
# distributed guess against one account gets unlimited tries. Lockout is exponential.
_LOGIN_FAILS: dict = {}          # key -> {"count": int, "until": epoch}
_LOGIN_MAX = 5                   # free attempts before lockout kicks in
_LOGIN_BASE_LOCK = 30            # seconds; doubles each further failure, capped
_LOGIN_MAX_LOCK = 900            # 15 min cap


def _client_ip(request: Request) -> str:
    # App Runner terminates TLS and forwards the real client in X-Forwarded-For.
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


def _login_keys(ip: str, identifier: str) -> list[str]:
    return [f"ip:{ip}", f"id:{(identifier or '').lower()}"]


def _login_locked(ip: str, identifier: str) -> int:
    """Seconds remaining if locked out (max across the IP + identifier keys), else 0."""
    now = time.time()
    worst = 0
    for k in _login_keys(ip, identifier):
        rec = _LOGIN_FAILS.get(k)
        if rec and rec["count"] >= _LOGIN_MAX and rec["until"] > now:
            worst = max(worst, int(rec["until"] - now) + 1)
    return worst


def _login_record_failure(ip: str, identifier: str) -> None:
    now = time.time()
    for k in _login_keys(ip, identifier):
        rec = _LOGIN_FAILS.get(k) or {"count": 0, "until": 0}
        rec["count"] += 1
        if rec["count"] >= _LOGIN_MAX:
            lock = min(_LOGIN_BASE_LOCK * (2 ** (rec["count"] - _LOGIN_MAX)), _LOGIN_MAX_LOCK)
            rec["until"] = now + lock
        _LOGIN_FAILS[k] = rec
    # opportunistic cleanup so the dict can't grow unbounded
    if len(_LOGIN_FAILS) > 4096:
        for k in [k for k, v in _LOGIN_FAILS.items() if v["until"] < now and v["count"] < _LOGIN_MAX]:
            _LOGIN_FAILS.pop(k, None)


def _login_clear(ip: str, identifier: str) -> None:
    for k in _login_keys(ip, identifier):
        _LOGIN_FAILS.pop(k, None)


@app.post("/api/login")
async def api_login(request: Request):
    """JSON login. Password is read from the body, used only to verify, then dropped.
    Generic error (never reveals whether the username exists). Brute-force throttled
    per client IP + per identifier (lockout after too many failures)."""
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    identifier = (b.get("identifier") or "").strip()
    ip = _client_ip(request)
    locked = _login_locked(ip, identifier)
    if locked:
        return JSONResponse(
            {"success": False, "error": f"Too many failed attempts. Try again in {locked}s."},
            status_code=429, headers={"Retry-After": str(locked)})
    password = b.get("password") or ""
    u = users_db.get_by_login(identifier)
    ok = bool(u and u["is_active"] and users_db.verify_password(password, u["password_hash"]))
    password = None  # overwrite the raw value as soon as verification is done
    if not ok:
        _login_record_failure(ip, identifier)
        return JSONResponse({"success": False, "error": "Invalid username or password"}, status_code=401)
    _login_clear(ip, identifier)
    users_db.touch_last_login(u["id"])
    resp = JSONResponse({"success": True,
                         "redirect": "/change-password" if u["must_reset_password"] else "/"})
    _set_session(resp, u)
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie("session")
    return resp


@app.post("/logout")
def logout_post():
    return logout()


@app.get("/change-password")
def change_password_page(request: Request):
    u = _user(request) or _current_user(request)
    if not u and not OPEN_MODE:
        return RedirectResponse("/login", status_code=302)
    return HTMLResponse(changepw_html(first=bool(u and u["must_reset_password"])))


@app.post("/api/change-password")
async def api_change_password(request: Request):
    """JSON change-password. Reads current/new/confirm from the body only."""
    u = _user(request) or _current_user(request)
    if not u:
        return JSONResponse({"success": False, "error": "not signed in"}, status_code=401)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    current = b.get("current_password") or ""
    new = b.get("new_password") or ""
    confirm = b.get("confirm_password") or ""
    if not users_db.verify_password(current, u["password_hash"]):
        current = new = confirm = None
        return JSONResponse({"success": False, "error": "Current password is incorrect"}, status_code=400)
    if len(new) < 6:
        current = new = confirm = None
        return JSONResponse({"success": False, "error": "New password must be at least 6 characters"}, status_code=400)
    if new != confirm:
        current = new = confirm = None
        return JSONResponse({"success": False, "error": "New passwords do not match"}, status_code=400)
    u2 = users_db.set_password(u["id"], new, must_reset=False)
    current = new = confirm = None      # drop raw values
    resp = JSONResponse({"success": True, "redirect": "/"})
    _set_session(resp, u2)              # fresh fingerprint → other sessions invalidated
    return resp


# ── Current user + admin user-management API ──────────────────────────────────
@app.get("/api/me")
def api_me(request: Request):
    u = _user(request) or (None if OPEN_MODE else _current_user(request))
    if not u:
        return {"authenticated": False, "dev_open": OPEN_MODE}
    return {"authenticated": True, "dev_open": OPEN_MODE, "user": users_db.safe(u)}


@app.get("/api/users")
def api_users_list(request: Request):
    if not _require_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    return {"users": users_db.list_users()}


@app.post("/api/notifications/test")
def api_notifications_test(request: Request):
    """Admin-only: send a sample agent-completion notification through the same path
    real agents use (Artik Notifier → Slack #artik-notify). One-click end-to-end check."""
    admin = _require_admin(request)
    if not admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    try:
        from notifications import notify_agent_terminal
        ok = notify_agent_terminal(
            agent_name="Notification Test Agent",
            status="completed",
            agent_id="test",
            job_id=f"test-{int(now.timestamp())}",
            task_name=f"Manual test by {admin.get('username') or admin.get('email') or 'admin'}",
            started_at=(now - timedelta(seconds=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            completed_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        return {
            "sent": bool(ok),
            "detail": ("Delivered to Artik Notifier → Slack #artik-notify." if ok else
                       "Not delivered — check NOTIFICATIONS_ENABLED / ARTIK_NOTIFY_API_URL / "
                       "ARTIK_NOTIFY_API_KEY on this service."),
        }
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"sent": False, "error": str(e)}, status_code=500)


# ── E*TRADE brokerage connection (OAuth 1.0a) ─────────────────────────────────
# Per-user, in-memory token store (single-instance service; tokens expire end-of-day
# ET anyway, so re-connect is expected after a redeploy). Secrets come from env only.
_ET_SESSIONS: dict = {}   # user_id -> {"token","secret","connected_at","env"}
_ET_PENDING: dict = {}    # user_id -> {"req_token","req_secret"}


def _et_uid(request: Request):
    u = _user(request) or _current_user(request)
    return (u.get("id") if u else "_open"), u


@app.get("/api/etrade/status")
def etrade_status(request: Request):
    uid, _ = _et_uid(request)
    cl = etrade.ETradeClient()
    sess = _ET_SESSIONS.get(uid)
    return {"configured": cl.configured, "env": cl.env,
            "connected": bool(sess), "connected_at": sess.get("connected_at") if sess else None}


@app.post("/api/etrade/connect")
def etrade_connect(request: Request):
    uid, _ = _et_uid(request)
    cl = etrade.ETradeClient()
    if not cl.configured:
        return JSONResponse({"error": "E*TRADE keys are not configured on the server "
                                      "(set ETRADE_CONSUMER_KEY / ETRADE_CONSUMER_SECRET)."}, 400)
    try:
        tok, sec = cl.get_request_token()
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"Could not start E*TRADE auth: {e}"}, 502)
    _ET_PENDING[uid] = {"req_token": tok, "req_secret": sec}
    return {"authorize_url": cl.authorize_url(tok), "env": cl.env}


@app.post("/api/etrade/verify")
async def etrade_verify(request: Request):
    uid, _ = _et_uid(request)
    body = await request.json()
    code = (body.get("code") or "").strip()
    if not code:
        return JSONResponse({"error": "Enter the verification code from E*TRADE."}, 400)
    pend = _ET_PENDING.get(uid)
    if not pend:
        return JSONResponse({"error": "Start with Connect first."}, 400)
    cl = etrade.ETradeClient()
    try:
        tok, sec = cl.get_access_token(pend["req_token"], pend["req_secret"], code)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"Verification failed: {e}"}, 502)
    _ET_SESSIONS[uid] = {"token": tok, "secret": sec, "env": cl.env,
                         "connected_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    _ET_PENDING.pop(uid, None)
    return {"connected": True}


@app.post("/api/etrade/disconnect")
def etrade_disconnect(request: Request):
    uid, _ = _et_uid(request)
    _ET_SESSIONS.pop(uid, None)
    _ET_PENDING.pop(uid, None)
    return {"connected": False}


def _et_session_or_error(request: Request):
    uid, _ = _et_uid(request)
    sess = _ET_SESSIONS.get(uid)
    if not sess:
        return None, JSONResponse({"error": "Not connected to E*TRADE."}, 400)
    return sess, None


@app.get("/api/etrade/accounts")
def etrade_accounts(request: Request):
    sess, err = _et_session_or_error(request)
    if err:
        return err
    cl = etrade.ETradeClient()
    try:
        data = cl.list_accounts(sess["token"], sess["secret"])
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    accts = (((data or {}).get("AccountListResponse") or {}).get("Accounts") or {}).get("Account") or []
    if isinstance(accts, dict):
        accts = [accts]
    return {"accounts": accts}


@app.get("/api/etrade/accounts/{account_id_key}/balance")
def etrade_balance(account_id_key: str, request: Request):
    sess, err = _et_session_or_error(request)
    if err:
        return err
    try:
        return etrade.ETradeClient().balance(sess["token"], sess["secret"], account_id_key)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)


@app.get("/api/etrade/accounts/{account_id_key}/portfolio")
def etrade_portfolio(account_id_key: str, request: Request):
    sess, err = _et_session_or_error(request)
    if err:
        return err
    try:
        return etrade.ETradeClient().portfolio(sess["token"], sess["secret"], account_id_key)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)


@app.get("/api/etrade/accounts/{account_id_key}/pnl")
def etrade_pnl(account_id_key: str, request: Request):
    """Profit & loss: per-position day's/total gain + the account-level Totals block."""
    sess, err = _et_session_or_error(request)
    if err:
        return err
    try:
        data = etrade.ETradeClient().portfolio(sess["token"], sess["secret"], account_id_key)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    resp = (data or {}).get("PortfolioResponse") or {}
    ap = (resp.get("AccountPortfolio") or [{}])[0]
    pos = ap.get("Position") or []
    if isinstance(pos, dict):
        pos = [pos]
    rows = []
    for p in pos:
        q = p.get("Quick") or {}
        rows.append({
            "symbol": ((p.get("Product") or {}).get("symbol") or p.get("symbolDescription") or "").upper(),
            "quantity": _num(p.get("quantity")),
            "pricePaid": _num(p.get("pricePaid")),
            "lastTrade": _num(q.get("lastTrade")),
            "totalCost": _num(p.get("totalCost")),
            "marketValue": _num(p.get("marketValue")),
            "daysGain": _num(p.get("daysGain")), "daysGainPct": _num(p.get("daysGainPct")),
            "totalGain": _num(p.get("totalGain")), "totalGainPct": _num(p.get("totalGainPct")),
            "pctOfPortfolio": _num(p.get("pctOfPortfolio")),
        })
    t = resp.get("Totals") or {}
    return {"positions": rows, "totals": {
        "todaysGainLoss": _num(t.get("todaysGainLoss")),
        "todaysGainLossPct": _num(t.get("todaysGainLossPct")),
        "totalGainLoss": _num(t.get("totalGainLoss")),
        "totalGainLossPct": _num(t.get("totalGainLossPct")),
        "totalMarketValue": _num(t.get("totalMarketValue")),
        "totalPricePaid": _num(t.get("totalPricePaid")),
        "cashBalance": _num(t.get("cashBalance")),
    }}


@app.get("/api/etrade/accounts/{account_id_key}/orders")
def etrade_orders(account_id_key: str, request: Request):
    sess, err = _et_session_or_error(request)
    if err:
        return err
    try:
        data = etrade.ETradeClient().list_orders(sess["token"], sess["secret"], account_id_key)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    orders = ((data or {}).get("OrdersResponse") or {}).get("Order") or []
    if isinstance(orders, dict):
        orders = [orders]
    out = []
    for o in orders:
        det = o.get("OrderDetail") or []
        if isinstance(det, dict):
            det = [det]
        d0 = det[0] if det else {}
        inst = d0.get("Instrument") or []
        if isinstance(inst, dict):
            inst = [inst]
        i0 = inst[0] if inst else {}
        out.append({
            "orderId": o.get("orderId"), "orderType": o.get("orderType"),
            "status": d0.get("status"), "placedTime": d0.get("placedTime"),
            "symbol": ((i0.get("Product") or {}).get("symbol") or ""),
            "action": i0.get("orderAction"),
            "orderedQuantity": _num(i0.get("orderedQuantity") or i0.get("quantity")),
            "filledQuantity": _num(i0.get("filledQuantity")),
            "priceType": d0.get("priceType"), "limitPrice": _num(d0.get("limitPrice")),
            "averageExecutionPrice": _num(i0.get("averageExecutionPrice")),
        })
    return {"orders": out}


# Order tickets: E*TRADE requires preview → place with the SAME clientOrderId + Order
# payload. Previews are held in memory per user for 2 minutes; place must reference the
# exact previewId, so a stale/foreign preview can never be executed.
_ET_PREVIEWS: dict = {}   # user_id -> {account, preview_id, client_order_id, order, summary, ts}
_ET_ACTIONS = {"BUY", "SELL", "BUY_TO_COVER", "SELL_SHORT"}
_ET_TERMS = {"GOOD_FOR_DAY", "GOOD_UNTIL_CANCEL", "IMMEDIATE_OR_CANCEL", "FILL_OR_KILL"}


@app.post("/api/etrade/accounts/{account_id_key}/order/preview")
async def etrade_order_preview(account_id_key: str, request: Request):
    sess, err = _et_session_or_error(request)
    if err:
        return err
    uid, _ = _et_uid(request)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    symbol = (b.get("symbol") or "").strip().upper()
    action = (b.get("action") or "").strip().upper()
    price_type = (b.get("price_type") or "MARKET").strip().upper()
    order_term = (b.get("order_term") or "GOOD_FOR_DAY").strip().upper()
    if not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", symbol):
        return JSONResponse({"error": "enter a valid ticker symbol"}, 400)
    if action not in _ET_ACTIONS:
        return JSONResponse({"error": f"action must be one of {sorted(_ET_ACTIONS)}"}, 400)
    if price_type not in ("MARKET", "LIMIT"):
        return JSONResponse({"error": "price_type must be MARKET or LIMIT"}, 400)
    if order_term not in _ET_TERMS:
        return JSONResponse({"error": f"order_term must be one of {sorted(_ET_TERMS)}"}, 400)
    try:
        qty = int(b.get("quantity"))
        assert qty > 0
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "quantity must be a positive whole number"}, 400)
    limit_price = None
    if price_type == "LIMIT":
        try:
            limit_price = round(float(b.get("limit_price")), 2)
            assert limit_price > 0
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "a positive limit price is required for LIMIT orders"}, 400)
    try:
        out = etrade.ETradeClient().preview_order(
            sess["token"], sess["secret"], account_id_key, symbol=symbol, action=action,
            quantity=qty, price_type=price_type, limit_price=limit_price, order_term=order_term)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    pr = out.get("PreviewOrderResponse") or {}
    pids = pr.get("PreviewIds") or []
    if isinstance(pids, dict):
        pids = [pids]
    pid = (pids[0] or {}).get("previewId") if pids else None
    if not pid:
        return JSONResponse({"error": f"E*TRADE returned no previewId: {str(pr)[:300]}"}, 502)
    ordr = pr.get("Order") or []
    if isinstance(ordr, dict):
        ordr = [ordr]
    o0 = ordr[0] if ordr else {}
    msgs = ((o0.get("messages") or {}).get("Message") or [])
    if isinstance(msgs, dict):
        msgs = [msgs]
    summary = {"symbol": symbol, "action": action, "quantity": qty, "priceType": price_type,
               "limitPrice": limit_price, "orderTerm": order_term,
               "estimatedCommission": _num(o0.get("estimatedCommission")),
               "estimatedTotalAmount": _num(o0.get("estimatedTotalAmount"))}
    _ET_PREVIEWS[uid] = {"account": account_id_key, "preview_id": pid,
                         "client_order_id": out["_client_order_id"], "order": out["_order"],
                         "summary": summary, "ts": time.time()}
    return {"preview_id": pid, "summary": summary,
            "messages": [m.get("description") or "" for m in msgs if m]}


@app.post("/api/etrade/accounts/{account_id_key}/order/place")
async def etrade_order_place(account_id_key: str, request: Request):
    sess, err = _et_session_or_error(request)
    if err:
        return err
    uid, _ = _et_uid(request)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    pend = _ET_PREVIEWS.get(uid)
    if (not pend or str(pend["preview_id"]) != str(b.get("preview_id"))
            or pend["account"] != account_id_key):
        return JSONResponse({"error": "no matching preview — preview the order first"}, 400)
    if time.time() - pend["ts"] > 120:
        _ET_PREVIEWS.pop(uid, None)
        return JSONResponse({"error": "preview expired (2 min) — preview the order again"}, 400)
    try:
        out = etrade.ETradeClient().place_order(
            sess["token"], sess["secret"], account_id_key, preview_id=pend["preview_id"],
            client_order_id=pend["client_order_id"], order=pend["order"])
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    _ET_PREVIEWS.pop(uid, None)
    po = out.get("PlaceOrderResponse") or {}
    oids = po.get("OrderIds") or []
    if isinstance(oids, dict):
        oids = [oids]
    oid = (oids[0] or {}).get("orderId") if oids else None
    return {"placed": True, "order_id": oid, "summary": pend["summary"]}


def _extract_etrade_holdings(data: dict) -> tuple:
    """Parse an E*TRADE portfolio response → (holdings, total_value, total_gain).
    holdings = [{ticker, qty, cost_basis}]. NO tokens/credentials are touched."""
    pos = (((data or {}).get("PortfolioResponse") or {}).get("AccountPortfolio") or [{}])[0].get("Position") or []
    if isinstance(pos, dict):
        pos = [pos]
    holdings, tv, tg = [], 0.0, 0.0
    for p in pos:
        sym = ((p.get("Product") or {}).get("symbol") or p.get("symbolDescription") or "").strip().upper()
        if not sym:
            continue
        qty = _num(p.get("quantity"))
        mv = _num(p.get("marketValue"))
        gain = _num(p.get("totalGain"))
        # cost basis: prefer totalCost; else pricePaid*qty; else marketValue − gain.
        cost = _num(p.get("totalCost"))
        if not cost:
            pp = _num(p.get("pricePaid"))
            cost = round(pp * qty, 2) if (pp and qty) else round(mv - gain, 2)
        # Recorded per-holding fields (for point-in-time / multi-snapshot analysis).
        quick = p.get("Quick") or {}
        price = _num(quick.get("lastTrade")) or (round(mv / qty, 4) if (mv and qty) else None)
        holdings.append({"ticker": sym, "qty": qty, "cost_basis": round(cost, 2),
                         "price": price, "market_value": round(mv, 2) if mv else None,
                         "day_change": _num(p.get("daysGain")),
                         "cusip": ((p.get("Product") or {}).get("cusip")) or None,
                         "name": (p.get("symbolDescription") or "").strip() or None})
        tv += mv
        tg += gain
    return holdings, round(tv, 2), round(tg, 2)


@app.post("/api/etrade/analyze")
async def etrade_analyze(request: Request):
    """Create a persistent portfolio snapshot from the selected E*TRADE account's
    holdings (source='etrade'), then it can be opened + analyzed on the Portfolio page.
    Stores holdings + totals only — never tokens/credentials."""
    sess, err = _et_session_or_error(request)
    if err:
        return err
    _, user = _et_uid(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    key = (body.get("account_id_key") or "").strip()
    ending = (body.get("account_ending") or "").strip()
    if not key:
        return JSONResponse({"error": "account_id_key is required"}, status_code=400)
    try:
        data = etrade.ETradeClient().portfolio(sess["token"], sess["secret"], key)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    holdings, total_value, total_gain = _extract_etrade_holdings(data)
    if not holdings:
        return JSONResponse({"error": "No positions found in this E*TRADE account."}, status_code=400)
    label = f"E*TRADE ••{ending}" if ending else "E*TRADE account"
    sid = portfolio_store.create(
        user_id=(user or {}).get("id"), source="etrade", label=label,
        account_ending=ending, holdings=holdings,
        total_value=total_value, total_gain=total_gain)
    return {"snapshot_id": sid, "key": f"pf:{sid}", "label": label,
            "positions": len(holdings), "total_value": total_value, "total_gain": total_gain}


# ── Charles Schwab brokerage connection (OAuth 2.0) ───────────────────────────
_SCHWAB_SESSIONS: dict = {}   # user_id -> {access_token, refresh_token, expires_at, connected_at}
_SCHWAB_PENDING: dict = {}    # state -> user_id


def _schwab_uid(request: Request):
    u = _user(request) or _current_user(request)
    return (u.get("id") if u else "_open"), u


def _schwab_client() -> "schwab.SchwabClient":
    cl = schwab.SchwabClient()
    if not cl.redirect_uri:  # default to this host's callback when not explicitly set
        base = (os.environ.get("ARTIK_BROKER_BASE_URL") or "").rstrip("/")
        cl.redirect_uri = f"{base}/api/schwab/callback" if base else ""
    return cl


def _schwab_access(uid) -> str | None:
    """Return a valid Schwab access token for the user, refreshing if near expiry."""
    sess = _SCHWAB_SESSIONS.get(uid)
    if not sess:
        return None
    if time.time() < sess.get("expires_at", 0) - 30:
        return sess["access_token"]
    try:
        tok = _schwab_client().refresh(sess["refresh_token"])
    except Exception:  # noqa: BLE001 — refresh token expired (>7d) → require re-connect
        _SCHWAB_SESSIONS.pop(uid, None)
        return None
    sess["access_token"] = tok.get("access_token")
    if tok.get("refresh_token"):
        sess["refresh_token"] = tok["refresh_token"]
    sess["expires_at"] = time.time() + int(tok.get("expires_in", 1800))
    return sess["access_token"]


@app.get("/api/schwab/status")
def schwab_status(request: Request):
    uid, _ = _schwab_uid(request)
    cl = _schwab_client()
    sess = _SCHWAB_SESSIONS.get(uid)
    return {"configured": cl.configured, "connected": bool(sess),
            "connected_at": sess.get("connected_at") if sess else None,
            "redirect_uri": cl.redirect_uri}


@app.post("/api/schwab/connect")
def schwab_connect(request: Request):
    uid, _ = _schwab_uid(request)
    cl = _schwab_client()
    if not cl.configured:
        return JSONResponse({"error": "Schwab is not configured on the server "
                             "(set SCHWAB_APP_KEY / SCHWAB_APP_SECRET / SCHWAB_REDIRECT_URI)."}, 400)
    state = secrets.token_urlsafe(24)
    _SCHWAB_PENDING[state] = uid
    return {"authorize_url": cl.authorize_url(state)}


@app.get("/api/schwab/callback")
def schwab_callback(code: str = Query(None), state: str = Query(None), error: str = Query(None)):
    """OAuth 2.0 redirect target — public, validated by `state` (not the cookie)."""
    if error:
        return RedirectResponse("/?schwab=error", status_code=302)
    uid = _SCHWAB_PENDING.pop(state, None)
    if not code or uid is None:
        return RedirectResponse("/?schwab=invalid", status_code=302)
    try:
        tok = _schwab_client().exchange_code(code)
    except Exception as e:  # noqa: BLE001
        print(f"[schwab] callback token exchange failed: {e}", flush=True)
        return RedirectResponse("/?schwab=error", status_code=302)
    _SCHWAB_SESSIONS[uid] = {
        "access_token": tok.get("access_token"), "refresh_token": tok.get("refresh_token"),
        "expires_at": time.time() + int(tok.get("expires_in", 1800)),
        "connected_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return RedirectResponse("/?schwab=connected", status_code=302)


@app.post("/api/schwab/disconnect")
def schwab_disconnect(request: Request):
    uid, _ = _schwab_uid(request)
    _SCHWAB_SESSIONS.pop(uid, None)
    return {"connected": False}


def _schwab_accounts_raw(uid):
    token = _schwab_access(uid)
    if not token:
        return None, JSONResponse({"error": "Not connected to Schwab."}, 400)
    try:
        return _schwab_client().accounts(token, positions=True), None
    except Exception as e:  # noqa: BLE001
        return None, JSONResponse({"error": str(e)}, 502)


@app.get("/api/schwab/accounts")
def schwab_accounts(request: Request):
    uid, _ = _schwab_uid(request)
    raw, err = _schwab_accounts_raw(uid)
    if err:
        return err
    out = []
    for a in raw or []:
        sa = a.get("securitiesAccount") or a
        acct = str(sa.get("accountNumber") or "")
        out.append({"accountIdKey": acct, "accountId": acct,
                    "accountDesc": (sa.get("type") or "Schwab"), "accountType": sa.get("type") or "",
                    "institutionType": "BROKERAGE", "accountStatus": "ACTIVE"})
    return {"accounts": out}


def _extract_schwab_holdings(sec_account: dict) -> tuple:
    positions = sec_account.get("positions") or []
    holdings, tv, tg = [], 0.0, 0.0
    for p in positions:
        sym = ((p.get("instrument") or {}).get("symbol") or "").strip().upper()
        if not sym:
            continue
        qty = _num(p.get("longQuantity")) - _num(p.get("shortQuantity"))
        avg = _num(p.get("averagePrice"))
        mv = _num(p.get("marketValue"))
        gain = _num(p.get("longOpenProfitLoss"))
        cost = round(avg * qty, 2) if (avg and qty) else round(mv - gain, 2)
        inst = p.get("instrument") or {}
        holdings.append({"ticker": sym, "qty": qty, "cost_basis": round(cost, 2),
                         "price": round(mv / qty, 4) if (mv and qty) else None,
                         "market_value": round(mv, 2) if mv else None,
                         "day_change": _num(p.get("currentDayProfitLoss")),
                         "cusip": inst.get("cusip") or None,
                         "name": (inst.get("description") or "").strip() or None})
        tv += mv
        tg += gain
    return holdings, round(tv, 2), round(tg, 2)


@app.get("/api/schwab/accounts/{account_number}/portfolio")
def schwab_portfolio(account_number: str, request: Request):
    uid, _ = _schwab_uid(request)
    raw, err = _schwab_accounts_raw(uid)
    if err:
        return err
    for a in raw or []:
        sa = a.get("securitiesAccount") or a
        if str(sa.get("accountNumber")) == account_number:
            holdings, tv, tg = _extract_schwab_holdings(sa)
            return {"holdings": holdings, "total_value": tv, "total_gain": tg}
    return JSONResponse({"error": "account not found"}, 404)


@app.get("/api/schwab/accounts/{account_number}/pnl")
def schwab_pnl(account_number: str, request: Request):
    """Profit & loss per position + account totals (day's gain from Schwab, totals computed)."""
    uid, _ = _schwab_uid(request)
    raw, err = _schwab_accounts_raw(uid)
    if err:
        return err
    for a in raw or []:
        sa = a.get("securitiesAccount") or a
        if str(sa.get("accountNumber")) != account_number:
            continue
        rows, day_sum, gain_sum, mv_sum = [], 0.0, 0.0, 0.0
        for p in sa.get("positions") or []:
            sym = ((p.get("instrument") or {}).get("symbol") or "").strip().upper()
            if not sym:
                continue
            qty = _num(p.get("longQuantity")) - _num(p.get("shortQuantity"))
            avg = _num(p.get("averagePrice"))
            mv = _num(p.get("marketValue"))
            gain = _num(p.get("longOpenProfitLoss")) + _num(p.get("shortOpenProfitLoss"))
            cost = round(avg * qty, 2) if (avg and qty) else round(mv - gain, 2)
            rows.append({
                "symbol": sym, "quantity": qty, "pricePaid": avg,
                "lastTrade": round(mv / qty, 2) if qty else None,
                "totalCost": cost, "marketValue": mv,
                "daysGain": _num(p.get("currentDayProfitLoss")),
                "daysGainPct": _num(p.get("currentDayProfitLossPercentage")),
                "totalGain": round(gain, 2),
                "totalGainPct": round(gain / cost * 100, 2) if cost else None,
            })
            day_sum += _num(p.get("currentDayProfitLoss"))
            gain_sum += gain
            mv_sum += mv
        for r in rows:
            r["pctOfPortfolio"] = round((r["marketValue"] or 0) / mv_sum * 100, 2) if mv_sum else None
        bal = sa.get("currentBalances") or {}
        cost_sum = sum(r["totalCost"] or 0 for r in rows)
        return {"positions": rows, "totals": {
            "todaysGainLoss": round(day_sum, 2),
            "todaysGainLossPct": round(day_sum / (mv_sum - day_sum) * 100, 2) if (mv_sum - day_sum) else None,
            "totalGainLoss": round(gain_sum, 2),
            "totalGainLossPct": round(gain_sum / cost_sum * 100, 2) if cost_sum else None,
            "totalMarketValue": round(mv_sum, 2),
            "totalPricePaid": round(cost_sum, 2),
            "cashBalance": _num(bal.get("cashBalance")),
            "liquidationValue": _num(bal.get("liquidationValue")),
        }}
    return JSONResponse({"error": "account not found"}, 404)


def _schwab_hash(uid, account_number: str):
    """Order endpoints need the account HASH (never the raw number) — cached per session."""
    sess = _SCHWAB_SESSIONS.get(uid) or {}
    hashes = sess.get("hashes") or {}
    if account_number not in hashes:
        token = _schwab_access(uid)
        if not token:
            return None
        for e in _schwab_client().account_numbers(token):
            hashes[str(e.get("accountNumber"))] = e.get("hashValue")
        sess["hashes"] = hashes
    return hashes.get(account_number)


@app.get("/api/schwab/accounts/{account_number}/orders")
def schwab_orders(account_number: str, request: Request):
    uid, _ = _schwab_uid(request)
    token = _schwab_access(uid)
    if not token:
        return JSONResponse({"error": "Not connected to Schwab."}, 400)
    try:
        h = _schwab_hash(uid, account_number)
        if not h:
            return JSONResponse({"error": "account not found"}, 404)
        now = dt.datetime.now(dt.timezone.utc)
        orders = _schwab_client().orders(
            token, h, (now - dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            now.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    out = []
    for o in orders or []:
        legs = o.get("orderLegCollection") or []
        l0 = legs[0] if legs else {}
        out.append({
            "orderId": o.get("orderId"), "status": o.get("status"),
            "placedTime": o.get("enteredTime"),
            "symbol": ((l0.get("instrument") or {}).get("symbol") or ""),
            "action": l0.get("instruction"),
            "orderedQuantity": _num(o.get("quantity")),
            "filledQuantity": _num(o.get("filledQuantity")),
            "priceType": o.get("orderType"), "limitPrice": _num(o.get("price")),
            "averageExecutionPrice": _num((((o.get("orderActivityCollection") or [{}])[0]
                                            .get("executionLegs") or [{}])[0]).get("price")),
        })
    return {"orders": out}


# Schwab has no preview endpoint — our review step builds the exact payload, shows it
# (with a best-effort quote estimate), and only the reviewed payload can be placed.
_SCHWAB_PREVIEWS: dict = {}   # uid -> {account, preview_id, payload, summary, ts}
_SW_INSTRUCTIONS = {"BUY", "SELL", "SELL_SHORT", "BUY_TO_COVER"}
_SW_DURATIONS = {"DAY", "GOOD_TILL_CANCEL", "IMMEDIATE_OR_CANCEL", "FILL_OR_KILL"}


@app.post("/api/schwab/accounts/{account_number}/order/preview")
async def schwab_order_preview(account_number: str, request: Request):
    uid, _ = _schwab_uid(request)
    token = _schwab_access(uid)
    if not token:
        return JSONResponse({"error": "Not connected to Schwab."}, 400)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    symbol = (b.get("symbol") or "").strip().upper()
    action = (b.get("action") or "").strip().upper()
    price_type = (b.get("price_type") or "MARKET").strip().upper()
    duration = (b.get("order_term") or "DAY").strip().upper()
    if not re.match(r"^[A-Z][A-Z0-9.\-/]{0,9}$", symbol):
        return JSONResponse({"error": "enter a valid ticker symbol"}, 400)
    if action not in _SW_INSTRUCTIONS:
        return JSONResponse({"error": f"action must be one of {sorted(_SW_INSTRUCTIONS)}"}, 400)
    if price_type not in ("MARKET", "LIMIT"):
        return JSONResponse({"error": "price_type must be MARKET or LIMIT"}, 400)
    if duration not in _SW_DURATIONS:
        return JSONResponse({"error": f"order_term must be one of {sorted(_SW_DURATIONS)}"}, 400)
    try:
        qty = int(b.get("quantity"))
        assert qty > 0
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "quantity must be a positive whole number"}, 400)
    limit_price = None
    if price_type == "LIMIT":
        try:
            limit_price = round(float(b.get("limit_price")), 2)
            assert limit_price > 0
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "a positive limit price is required for LIMIT orders"}, 400)
    if not _schwab_hash(uid, account_number):
        return JSONResponse({"error": "account not found"}, 404)
    last = None
    try:                                        # best-effort estimate; never blocks the order
        qd = _schwab_client().quote(token, symbol)
        last = _num(((qd.get(symbol) or {}).get("quote") or {}).get("lastPrice"))
    except Exception:  # noqa: BLE001
        pass
    est = round((limit_price or last) * qty, 2) if (limit_price or last) else None
    payload = schwab.SchwabClient.order_payload(symbol, action, qty, price_type, limit_price, duration)
    pid = secrets.token_urlsafe(12)
    summary = {"symbol": symbol, "action": action, "quantity": qty, "priceType": price_type,
               "limitPrice": limit_price, "orderTerm": duration, "lastPrice": last,
               "estimatedTotalAmount": est, "estimatedCommission": 0}
    _SCHWAB_PREVIEWS[uid] = {"account": account_number, "preview_id": pid, "payload": payload,
                             "summary": summary, "ts": time.time()}
    msgs = [] if last else ["No live quote available — the estimate is blank; the order will fill at market."] \
        if price_type == "MARKET" else []
    return {"preview_id": pid, "summary": summary, "messages": msgs}


@app.post("/api/schwab/accounts/{account_number}/order/place")
async def schwab_order_place(account_number: str, request: Request):
    uid, _ = _schwab_uid(request)
    token = _schwab_access(uid)
    if not token:
        return JSONResponse({"error": "Not connected to Schwab."}, 400)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    pend = _SCHWAB_PREVIEWS.get(uid)
    if (not pend or pend["preview_id"] != b.get("preview_id")
            or pend["account"] != account_number):
        return JSONResponse({"error": "no matching preview — preview the order first"}, 400)
    if time.time() - pend["ts"] > 120:
        _SCHWAB_PREVIEWS.pop(uid, None)
        return JSONResponse({"error": "preview expired (2 min) — preview the order again"}, 400)
    try:
        h = _schwab_hash(uid, account_number)
        out = _schwab_client().place_order(token, h, pend["payload"])
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, 502)
    _SCHWAB_PREVIEWS.pop(uid, None)
    oid = (out.get("location") or "").rstrip("/").split("/")[-1] or None
    return {"placed": True, "order_id": oid, "summary": pend["summary"]}


@app.post("/api/schwab/analyze")
async def schwab_analyze(request: Request):
    uid, user = _schwab_uid(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    account_number = (body.get("account_id_key") or body.get("account_number") or "").strip()
    ending = (body.get("account_ending") or account_number[-4:]).strip()
    raw, err = _schwab_accounts_raw(uid)
    if err:
        return err
    target = None
    for a in raw or []:
        sa = a.get("securitiesAccount") or a
        if not account_number or str(sa.get("accountNumber")) == account_number:
            target = sa
            break
    if not target:
        return JSONResponse({"error": "account not found"}, 404)
    holdings, tv, tg = _extract_schwab_holdings(target)
    if not holdings:
        return JSONResponse({"error": "No positions found in this Schwab account."}, 400)
    label = f"Schwab ••{ending}" if ending else "Schwab account"
    sid = portfolio_store.create(user_id=(user or {}).get("id"), source="schwab", label=label,
                                 account_ending=ending, holdings=holdings,
                                 total_value=tv, total_gain=tg)
    return {"snapshot_id": sid, "key": f"pf:{sid}", "label": label,
            "positions": len(holdings), "total_value": tv, "total_gain": tg}


# ── Interactive Brokers (IBKR) — Client Portal Web API ────────────────────────
# Admin-only (RBAC gate). The gateway holds the authenticated session; we never store
# IBKR credentials or tokens. Trading (buy/sell) is admin-only + explicit two-step confirm.
def _ibkr() -> "ibkr.IBKRClient":
    return ibkr.IBKRClient()


@app.get("/api/ibkr/status")
def ibkr_status(request: Request):
    cl = _ibkr()
    if not cl.configured:
        return {"configured": False, "authenticated": False, "connected": False,
                "env": cl.env, "gateway_url": cl.gateway_url,
                "error": "IBKR_BASE_URL not configured — point it at your Client Portal Gateway."}
    try:
        st = cl.auth_status()
        authed = bool(st.get("authenticated"))
        return {"configured": True, "authenticated": authed, "connected": authed,
                "competing": st.get("competing"), "env": cl.env, "gateway_url": cl.gateway_url,
                "oauth": cl.oauth_mode}
    except Exception as e:  # noqa: BLE001
        return {"configured": True, "authenticated": False, "connected": False,
                "env": cl.env, "gateway_url": cl.gateway_url, "oauth": cl.oauth_mode, "error": str(e)}


@app.post("/api/ibkr/connect")
def ibkr_connect():
    cl = _ibkr()
    if not cl.configured:
        return JSONResponse({"error": "IBKR not configured"}, status_code=400)
    if cl.oauth_mode:
        # Hosted Web API (OAuth 1.0a): no browser login — open the brokerage session directly.
        try:
            res = cl.oauth.ssodh_init()
            return {"oauth": True, "connected": bool(res.get("authenticated") or res.get("connected")),
                    "result": res, "message": "OAuth session initialized."}
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"error": str(e)}, status_code=502)
    # Client Portal Gateway authenticates via IBKR SSO in the browser.
    return {"gateway_url": cl.gateway_url or cl.base.replace("/v1/api", "/"),
            "message": "Log into the IBKR Client Portal Gateway, then return and Refresh."}


@app.post("/api/ibkr/reauth")
def ibkr_reauth():
    try:
        return _ibkr().reauthenticate()
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/ibkr/accounts")
def ibkr_accounts():
    try:
        raw = _ibkr().accounts()
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)
    out = []
    for a in raw or []:
        acct = str(a.get("accountId") or a.get("id") or a) if isinstance(a, dict) else str(a)
        desc = (a.get("desc") or a.get("accountTitle") or "IBKR") if isinstance(a, dict) else "IBKR"
        out.append({"accountId": acct, "accountIdKey": acct, "accountDesc": desc,
                    "accountType": (a.get("type") if isinstance(a, dict) else "") or "",
                    "institutionType": "BROKERAGE", "accountStatus": "ACTIVE"})
    return {"accounts": out}


def _extract_ibkr_holdings(positions: list) -> tuple:
    holdings, tv, tg = [], 0.0, 0.0
    for p in positions or []:
        sym = (p.get("ticker") or p.get("contractDesc") or "").strip().upper().split(" ")[0]
        if not sym:
            continue
        qty = _num(p.get("position"))
        if not qty:
            continue
        mv = _num(p.get("mktValue"))
        avg = _num(p.get("avgCost")) or _num(p.get("avgPrice"))
        gain = _num(p.get("unrealizedPnl"))
        cost = round(avg * qty, 2) if (avg and qty) else round(mv - gain, 2)
        holdings.append({"ticker": sym, "qty": qty, "cost_basis": round(cost, 2),
                         "price": _num(p.get("mktPrice")) or (round(mv / qty, 4) if (mv and qty) else None),
                         "market_value": round(mv, 2) if mv else None,
                         "day_change": None,   # IBKR position feed has no day P/L
                         "cusip": None,
                         "name": (p.get("contractDesc") or "").strip() or None})
        tv += mv
        tg += gain
    return holdings, round(tv, 2), round(tg, 2)


@app.get("/api/ibkr/accounts/{account_id}/portfolio")
def ibkr_portfolio(account_id: str):
    try:
        rows, page = [], 0
        while True:
            chunk = _ibkr().positions(account_id, page)
            rows += chunk
            if len(chunk) < 30:      # IBKR pages positions 30 at a time
                break
            page += 1
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)
    holdings, tv, tg = _extract_ibkr_holdings(rows)
    return {"holdings": holdings, "total_value": tv, "total_gain": tg}


@app.post("/api/ibkr/analyze")
async def ibkr_analyze(request: Request):
    user = _user(request) or _current_user(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    acct = (body.get("account_id_key") or body.get("account_id") or "").strip()
    if not acct:
        return JSONResponse({"error": "account_id is required"}, status_code=400)
    try:
        rows, page = [], 0
        while True:
            chunk = _ibkr().positions(acct, page)
            rows += chunk
            if len(chunk) < 30:
                break
            page += 1
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)
    holdings, tv, tg = _extract_ibkr_holdings(rows)
    if not holdings:
        return JSONResponse({"error": "No positions found in this IBKR account."}, status_code=400)
    ending = acct[-4:]
    label = f"IBKR ••{ending}"
    sid = portfolio_store.create(user_id=(user or {}).get("id"), source="ibkr", label=label,
                                 account_ending=ending, holdings=holdings,
                                 total_value=tv, total_gain=tg)
    return {"snapshot_id": sid, "key": f"pf:{sid}", "label": label,
            "positions": len(holdings), "total_value": tv, "total_gain": tg}


def _ibkr_metric(summary: dict, *keys):
    for k in keys:
        v = summary.get(k) if isinstance(summary, dict) else None
        if isinstance(v, dict):
            v = v.get("amount")
        if v not in (None, ""):
            return _num(v)
    return None


@app.get("/api/ibkr/accounts/{account_id}/summary")
def ibkr_account_summary(account_id: str):
    try:
        s = _ibkr().summary(account_id)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)
    return {
        "net_liquidation": _ibkr_metric(s, "netliquidation", "netLiquidation"),
        "buying_power": _ibkr_metric(s, "buyingpower", "buyingPower", "availablefunds"),
        "cash": _ibkr_metric(s, "totalcashvalue", "settledcash", "cashbalance", "totalCashValue"),
        "unrealized_pnl": _ibkr_metric(s, "unrealizedpnl", "unrealizedPnl"),
        "realized_pnl": _ibkr_metric(s, "realizedpnl", "realizedPnl"),
    }


@app.get("/api/ibkr/quote")
def ibkr_quote(symbol: str, sec_type: str = "STK"):
    cl = _ibkr()
    try:
        conid = cl.conid_for(symbol.upper(), sec_type.upper())
        if not conid:
            return JSONResponse({"error": f"No IBKR contract for {symbol}"}, status_code=404)
        snap = cl.snapshot([conid])
        s = snap[0] if snap else {}
        return {"symbol": symbol.upper(), "conid": conid, "sec_type": sec_type.upper(),
                "last": s.get("31"), "bid": s.get("84"), "ask": s.get("86"),
                "change_pct": s.get("83"), "raw": s}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/ibkr/order")
async def ibkr_order(request: Request):
    """Place a buy/sell order (stocks / ETF / crypto). Admin-only (RBAC). IBKR returns a
    confirmation prompt (reply id) which the client must confirm via /api/ibkr/order/reply."""
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    acct = (b.get("account_id") or "").strip()
    symbol = (b.get("symbol") or "").strip().upper()
    side = (b.get("side") or "").strip().upper()
    qty = _num(b.get("quantity"))
    order_type = (b.get("order_type") or "MKT").strip().upper()
    sec_type = (b.get("sec_type") or "STK").strip().upper()
    tif = (b.get("tif") or "DAY").strip().upper()
    price = b.get("price")
    if not (acct and symbol and side in ("BUY", "SELL") and qty > 0):
        return JSONResponse({"error": "account_id, symbol, side (BUY/SELL) and quantity are required"}, status_code=400)
    cl = _ibkr()
    try:
        conid = b.get("conid") or cl.conid_for(symbol, sec_type)
        if not conid:
            return JSONResponse({"error": f"No IBKR contract for {symbol}"}, status_code=404)
        order = {"conid": int(conid), "orderType": order_type, "side": side,
                 "quantity": qty, "tif": tif}
        if order_type == "LMT" and price is not None:
            order["price"] = _num(price)
        res = cl.place_order(acct, order)
        return {"result": res}   # may contain confirmation prompt(s) with reply id(s)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/ibkr/order/reply")
async def ibkr_order_reply(request: Request):
    b = await request.json()
    reply_id = (b.get("reply_id") or "").strip()
    if not reply_id:
        return JSONResponse({"error": "reply_id is required"}, status_code=400)
    try:
        return {"result": _ibkr().reply(reply_id, bool(b.get("confirmed", True)))}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/ibkr/orders")
def ibkr_orders():
    try:
        return _ibkr().live_orders()
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)


@app.delete("/api/ibkr/accounts/{account_id}/order/{order_id}")
def ibkr_cancel(account_id: str, order_id: str):
    try:
        return _ibkr().cancel_order(account_id, order_id)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=502)


# ══════════════════════════════════════════════════════════════════════════════
# Autonomous Trading Desk — SCAN_ONLY by default; live trading admin-gated + off.
# Holdings come from the Portfolio page (passed in), NEVER fetched from IBKR.
# ══════════════════════════════════════════════════════════════════════════════
def _is_admin(request: Request) -> bool:
    u = _current_user(request)
    return bool((u and u.get("role") == "admin") or OPEN_MODE)


@app.get("/api/trading/settings")
def trading_get_settings():
    return {"settings": trading_store.get_settings(), "state": trading_store.get_state(),
            "modes": ["SCAN_ONLY", "PAPER_TRADING", "LIVE_TRADING_WITH_APPROVAL", "LIVE_TRADING_AUTO"]}


@app.put("/api/trading/settings")
async def trading_put_settings(request: Request):
    try:
        patch = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    patch = {k: v for k, v in (patch or {}).items() if k in trading_desk.DEFAULT_SETTINGS}
    # Admin-only governance fields (live trading + risk limits) are dropped for non-admins.
    if not _is_admin(request):
        blocked = [k for k in patch if k in trading_desk.ADMIN_ONLY_FIELDS]
        for k in blocked:
            patch.pop(k, None)
        if blocked:
            trading_store.log_decision({"event": "settings_blocked", "fields": blocked})
    # Hard guard: live modes require an admin AND the explicit live switch.
    if patch.get("trading_mode") in trading_desk.LIVE_MODES:
        s = trading_store.get_settings()
        if not (_is_admin(request) and s.get("live_trading_enabled")):
            patch["trading_mode"] = "SCAN_ONLY"
    return {"settings": trading_store.save_settings(patch)}


def _trading_portfolio(key: str = "") -> list[dict]:
    """Server-side portfolio for the autonomous loop — live-scored rows from the SAME snapshots
    the Portfolio page uses (never IBKR). key: "pf:<id>" | "xl:<file>" | "" = newest broker
    snapshot, else newest Excel snapshot."""
    try:
        if not key:
            snaps = portfolio_store.list_snapshots()
            if snaps:
                key = f"pf:{snaps[0]['id']}"
        if _is_stored_key(key):
            resp = _stored_portfolio_response(key)
            if isinstance(resp, dict):
                return [r for r in (resp.get("rows") or []) if r.get("ticker") and not r.get("error")]
            return []
        resp = api_portfolio_refresh(key=key or None)   # excel path, re-scored live
        if isinstance(resp, dict):
            return [r for r in (resp.get("rows") or []) if r.get("ticker") and not r.get("error")]
    except Exception as e:  # noqa: BLE001
        print(f"[trading] server portfolio load failed: {e}")
    return []


def _trading_scan_core(portfolio: list, favorites: list, scope: str = "all") -> dict:
    """Shared scan pipeline — used by the API endpoint AND the autonomous scheduler."""
    settings = trading_store.get_settings()
    ctx = trading_desk.portfolio_context(portfolio)
    universe = trading_desk.build_universe(portfolio, favorites, INDEX_TICKERS["sp500"], scope)[:60]
    held = {(h.get("ticker") or "").upper(): h for h in portfolio}
    # Reuse scores already carried by portfolio rows; score the rest concurrently (no LLM).
    to_score = [t for t in universe if t not in held or held[t].get("score") is None]
    scored: dict[str, dict] = {}
    if to_score:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for r in ex.map(lambda t: analyze_one(t, allow_llm=False), to_score):
                if r and r.get("ticker"):
                    scored[r["ticker"].upper()] = r

    recs, rejected = [], []
    for t in universe:
        row = scored.get(t) or (held.get(t) if held.get(t, {}).get("score") is not None else None)
        if not row:
            continue
        row = {**row, "ticker": t}
        rec = trading_desk.make_recommendation(row, held.get(t), ctx, settings)
        ok, reasons = trading_desk.risk_check(rec, settings, ctx, trading_store.get_state())
        rec["risk_ok"] = ok
        rec["risk_reasons"] = reasons
        rec["source"] = "portfolio" if t in held else ("favorite" if t in {f.upper() for f in favorites} else "sp500")
        (recs if ok else rejected).append(rec)

    recs.sort(key=lambda r: -r["confidence"])
    trading_store.set_state({"last_scan": trading_store._now()})
    trading_store.log_decision({"event": "scan", "scope": scope, "universe": len(universe),
                                "recommendations": len(recs), "rejected": len(rejected)})
    return {"as_of": trading_store._now(), "mode": settings["trading_mode"],
            "context": ctx, "recommendations": recs, "rejected": rejected[:40]}


@app.post("/api/trading/scan")
async def trading_scan(request: Request):
    """Scan the combined universe (Portfolio + S&P 500 + Favorites) and return risk-checked
    recommendations. Portfolio holdings + favorites come from the client (Portfolio page is the
    source of truth); if the client sends none, the server falls back to the latest stored
    snapshot — the same source the autonomous scheduler uses."""
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    portfolio = b.get("portfolio") or []
    scope = b.get("scope", "all")
    if not portfolio and scope in ("all", "portfolio"):
        portfolio = _trading_portfolio(trading_store.get_settings().get("portfolio_key") or "")
    if not portfolio and scope in ("all", "portfolio"):
        return JSONResponse({"error": "Please load or select a portfolio before starting the Trading Agent.",
                             "need_portfolio": True}, status_code=400)
    favorites = b.get("favorites") or []
    if favorites:   # keep the server copy fresh so the autonomous loop can include Favorites
        trading_store.save_settings({"favorite_tickers": [str(t).upper() for t in favorites][:50]})
    return _trading_scan_core(portfolio, favorites, scope)


@app.get("/api/trading/dashboard")
def trading_dashboard():
    s = trading_store.get_settings()
    st = trading_store.get_state()
    paper = trading_store.list_paper()
    openp = [p for p in paper if p.get("status") == "open"]
    closed = [p for p in paper if p.get("status") == "closed"]
    wins = [p for p in closed if (p.get("realized_pl") or 0) > 0]
    losses = [p for p in closed if (p.get("realized_pl") or 0) <= 0]
    gross_win = sum(p["realized_pl"] for p in wins) or 0
    gross_loss = abs(sum(p["realized_pl"] for p in losses)) or 0
    return {
        "mode": s["trading_mode"], "state": st,
        "paper_account_size": s["paper_account_size"],
        "open_positions": len(openp), "closed_trades": len(closed),
        "paper_realized_pl": round(sum(p.get("realized_pl") or 0 for p in closed), 2),
        "win_rate": round(len(wins) / len(closed) * 100, 1) if closed else 0,
        "avg_win": round(gross_win / len(wins), 2) if wins else 0,
        "avg_loss": round(gross_loss / len(losses), 2) if losses else 0,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else (gross_win and 99.0 or 0),
        "trades_today": st.get("trades_today", 0),
        "live_enabled": bool(s.get("live_trading_enabled")),
        "recent_decisions": trading_store.list_log(15),
    }


@app.get("/api/trading/paper/positions")
def trading_paper_positions():
    return {"positions": trading_store.list_paper()}


@app.post("/api/trading/paper/trade")
async def trading_paper_trade(request: Request):
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    entry = _num(b.get("entry"))
    qty = _num(b.get("qty")) or _num(b.get("suggested_shares")) or 0
    if not (b.get("ticker") and entry and qty > 0):
        return JSONResponse({"error": "ticker, entry and qty are required"}, status_code=400)
    pos = trading_store.add_paper({
        "ticker": (b.get("ticker") or "").upper(), "company": b.get("company"),
        "side": (b.get("side") or "BUY").upper(), "qty": qty, "entry": entry,
        "target": _num(b.get("target")), "stop": _num(b.get("stop")),
        "category": b.get("category"), "confidence": b.get("confidence"), "mode": "paper"})
    trading_store.log_decision({"event": "paper_trade", "ticker": pos["ticker"], "qty": qty, "entry": entry})
    return {"position": pos}


@app.post("/api/trading/paper/close")
async def trading_paper_close(request: Request):
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    pos = trading_store.close_paper((b.get("id") or ""), _num(b.get("exit")) or 0)
    if not pos:
        return JSONResponse({"error": "open paper position not found"}, status_code=404)
    trading_store.log_decision({"event": "paper_close", "ticker": pos["ticker"], "pl": pos["realized_pl"]})
    return {"position": pos}


@app.post("/api/trading/agent/{action}")
async def trading_agent_control(action: str, request: Request):
    """Safety controls. Kill/pause governance is admin-only."""
    if action in ("kill", "resume-live", "reset") and not _is_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    if action == "pause":
        st = trading_store.set_state({"paused": True})
    elif action == "resume":
        st = trading_store.set_state({"paused": False})
    elif action == "kill":
        st = trading_store.set_state({"killed": True, "paused": True})
        trading_store.save_settings({"trading_mode": "SCAN_ONLY", "live_trading_enabled": False})
    elif action == "reset":
        st = trading_store.set_state({"killed": False, "paused": False, "trades_today": 0})
    else:
        return JSONResponse({"error": f"unknown action '{action}'"}, status_code=400)
    trading_store.log_decision({"event": f"agent_{action}"})
    return {"state": st}


@app.post("/api/trading/live/order")
async def trading_live_order(request: Request):
    """Submit a LIVE order via IBKR — heavily gated: admin + live_trading_enabled + a live mode.
    Delegates to the existing IBKR order path (the only place IBKR is used: execution)."""
    if not _is_admin(request):
        return JSONResponse({"error": "Live trading is admin-only."}, status_code=403)
    s = trading_store.get_settings()
    st = trading_store.get_state()
    if st.get("killed"):
        return JSONResponse({"error": "Kill switch active — live trading disabled."}, status_code=423)
    if not (s.get("live_trading_enabled") and s.get("trading_mode") in trading_desk.LIVE_MODES):
        return JSONResponse({"error": "Live trading is disabled. Enable it in Agent Settings (admin)."}, status_code=409)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        b = {}
    # account_id must be in the request body (client fills it from Agent Settings' ibkr_account),
    # because the delegated ibkr_order re-reads the same (cached) body.
    if not (b.get("account_id") or "").strip():
        return JSONResponse({"error": "account_id required — set/select the IBKR account in Agent Settings."},
                            status_code=400)
    trading_store.set_state({"trades_today": (st.get("trades_today") or 0) + 1})
    trading_store.log_decision({"event": "live_order", "ticker": b.get("symbol"), "side": b.get("side")})
    return await ibkr_order(request)   # reuse the vetted IBKR order handler (admin RBAC also applies)


# ── Phase 2: live order approval queue + Mac execution bridge ────────────────
@app.get("/api/trading/orders")
def trading_orders(status: str = Query(None)):
    return {"orders": trading_store.list_orders(status)}


@app.post("/api/trading/orders")
async def trading_orders_create(request: Request):
    """Manual 'Submit Order' from a recommendation card → enqueue for the bridge. A human click
    IS the approval, so it enters as `approved` (still gated: admin + live enabled + not killed)."""
    if not _is_admin(request):
        return JSONResponse({"error": "Live trading is admin-only."}, status_code=403)
    s = trading_store.get_settings()
    if trading_store.get_state().get("killed"):
        return JSONResponse({"error": "Kill switch active."}, status_code=423)
    if not s.get("live_trading_enabled"):
        return JSONResponse({"error": "Live trading is disabled. Enable it in Agent Settings (admin)."},
                            status_code=409)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    qty = _num(b.get("qty"))
    if not (b.get("ticker") and b.get("side") in ("BUY", "SELL") and qty and qty > 0):
        return JSONResponse({"error": "ticker, side (BUY/SELL) and qty are required"}, status_code=400)
    order = trading_store.add_order({
        "ticker": (b.get("ticker") or "").upper(), "company": b.get("company"),
        "side": b.get("side"), "qty": qty,
        "account_id": (b.get("account_id") or s.get("ibkr_account") or "").strip(),
        "status": "approved", "source": "manual", "rec": b.get("rec") or {}})
    trading_store.log_decision({"event": "order_queued", "ticker": order["ticker"],
                                "side": order["side"], "source": "manual"})
    return {"order": order}


@app.post("/api/trading/orders/{order_id}/approve")
def trading_order_approve(order_id: str, request: Request):
    if not _is_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    o = trading_store.get_order(order_id)
    if not o:
        return JSONResponse({"error": "order not found"}, status_code=404)
    if o.get("status") != "pending_approval":
        return JSONResponse({"error": f"order is {o.get('status')}, not pending_approval"}, status_code=409)
    o = trading_store.update_order(order_id, {"status": "approved", "approved_at": trading_store._now()})
    trading_store.log_decision({"event": "order_approved", "ticker": o["ticker"], "side": o["side"]})
    return {"order": o}


@app.post("/api/trading/orders/{order_id}/cancel")
def trading_order_cancel(order_id: str, request: Request):
    if not _is_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    o = trading_store.get_order(order_id)
    if not o:
        return JSONResponse({"error": "order not found"}, status_code=404)
    if o.get("status") not in ("pending_approval", "approved"):
        return JSONResponse({"error": f"cannot cancel a {o.get('status')} order"}, status_code=409)
    o = trading_store.update_order(order_id, {"status": "cancelled"})
    trading_store.log_decision({"event": "order_cancelled", "ticker": o["ticker"]})
    return {"order": o}


def _bridge_auth(request: Request) -> bool:
    """The Mac execution bridge authenticates with a shared key (TRADING_BRIDGE_KEY env).
    Endpoints stay disabled (403) until the key is configured — never open by default."""
    key = os.environ.get("TRADING_BRIDGE_KEY", "")
    got = request.headers.get("X-Bridge-Key", "")
    return bool(key) and hmac.compare_digest(got, key)


@app.get("/api/trading/bridge/orders")
def trading_bridge_orders(request: Request):
    if not _bridge_auth(request):
        return JSONResponse({"error": "bridge key missing/invalid (set TRADING_BRIDGE_KEY)"}, status_code=403)
    if trading_store.get_state().get("killed"):
        return {"orders": []}   # kill switch also starves the bridge
    return {"orders": trading_store.list_orders("approved")}


@app.post("/api/trading/bridge/result")
async def trading_bridge_result(request: Request):
    if not _bridge_auth(request):
        return JSONResponse({"error": "bridge key missing/invalid"}, status_code=403)
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    status = b.get("status")
    if status not in ("submitted", "filled", "failed", "rejected"):
        return JSONResponse({"error": "status must be submitted|filled|failed|rejected"}, status_code=400)
    o = trading_store.update_order(b.get("id") or "", {
        "status": status, "result": b.get("result"), "executed_at": trading_store._now()})
    if not o:
        return JSONResponse({"error": "order not found"}, status_code=404)
    trading_store.log_decision({"event": f"order_{status}", "ticker": o.get("ticker")})
    try:
        from notifications import notify_agent_terminal
        notify_agent_terminal(agent_name="Trading Desk", status="completed" if status != "failed" else "failed",
                              task_name=f"Bridge {status}: {o.get('side')} {o.get('qty')} {o.get('ticker')}",
                              error_message=(str(b.get('result'))[:300] if status in ("failed", "rejected") else None))
    except Exception:  # noqa: BLE001
        pass
    return {"order": o}


@app.on_event("startup")
def _start_trading_scheduler():
    """Phase 1 autonomy: background loop (agent_enabled + not paused/killed gate every cycle)."""
    import trading_scheduler
    trading_scheduler.start(scan_core=_trading_scan_core, load_portfolio=_trading_portfolio)


# ══════════════════════════════════════════════════════════════════════════════
# ArtikFinance — Personal Financial Statements (admin-only via _ADMIN_ONLY).
# The bundled workbook imports once at startup; the DB is the runtime source.
# ══════════════════════════════════════════════════════════════════════════════
@app.on_event("startup")
def _finance_startup_import():
    threading.Thread(target=finance.ensure_imported, daemon=True).start()


@app.get("/api/finance/margin-migration/status")
def finance_margin_status():
    return margin_migration.status()


@app.get("/api/finance/margin-migration/dry-run")
def finance_margin_dry_run():
    """Read-only reconciliation report for the margin gross-up. Never writes."""
    return margin_migration.dry_run()


@app.post("/api/finance/margin-migration/apply")
async def finance_margin_apply(request: Request):
    """Apply the historical gross-up. Requires an explicit confirm — approval workflow."""
    b = await request.json()
    return _fin_call(margin_migration.apply, _fin_actor(request), bool(b.get("confirm")))


@app.post("/api/finance/margin-migration/rollback")
async def finance_margin_rollback(request: Request):
    return _fin_call(margin_migration.rollback, _fin_actor(request))


@app.get("/api/finance/assessment")
def finance_assessment():
    """Analyst-style balance-sheet assessment (computed ratios + rule-based findings)."""
    return finance.assessment()


@app.get("/api/finance/summary")
def finance_summary():
    return finance.summary()


@app.get("/api/finance/assets")
def finance_assets(period_type: str = "all", year: str = "", quarter: str = "",
                   period_from: str = "", period_to: str = "", categories: str = "", items: str = ""):
    """Assets page — one filtered dataset drives cards, charts, and table together."""
    try:
        return finance.assets_search({"period_type": period_type, "year": year, "quarter": quarter,
                                      "period_from": period_from, "period_to": period_to,
                                      "categories": categories, "items": items})
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/finance/liabilities")
def finance_liabilities(period_type: str = "all", year: str = "", quarter: str = "",
                        period_from: str = "", period_to: str = "", categories: str = "", items: str = ""):
    """Liabilities page — same filtered-search service as Assets (dataset='liability')."""
    try:
        return finance.assets_search({"period_type": period_type, "year": year, "quarter": quarter,
                                      "period_from": period_from, "period_to": period_to,
                                      "categories": categories, "items": items}, dataset="liability")
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/finance/networth")
def finance_networth():
    return finance.net_worth()


@app.get("/api/finance/cashflow")
def finance_cashflow():
    return finance.cashflow_series()


@app.get("/api/finance/tax")
def finance_tax():
    return {"rows": finance.tax_income()}


@app.get("/api/finance/ccinterest")
def finance_ccinterest():
    return {"rows": finance.cc_interest()}


@app.get("/api/finance/expenses")
def finance_expenses(month: str | None = None):
    return finance.monthly_expenses(month)


# ── Editable Tax/Income · Credit-Card Interest · Monthly Expenses (admin-gated) ──
@app.post("/api/finance/tax/save")
async def finance_tax_save(request: Request):
    b = await request.json()
    return _fin_call(finance.tax_income_save, b.get("year"), b.get("fields") or {}, _fin_actor(request))


@app.post("/api/finance/tax/delete")
async def finance_tax_delete(request: Request):
    b = await request.json()
    return _fin_call(finance.tax_income_delete, b.get("year"), _fin_actor(request))


@app.post("/api/finance/ccinterest/save")
async def finance_cc_save(request: Request):
    b = await request.json()
    return _fin_call(finance.cc_interest_save, b.get("card") or "", b.get("fields") or {},
                     b.get("orig_card"), _fin_actor(request))


@app.post("/api/finance/ccinterest/delete")
async def finance_cc_delete(request: Request):
    b = await request.json()
    return _fin_call(finance.cc_interest_delete, b.get("card") or "", _fin_actor(request))


@app.post("/api/finance/expenses/save")
async def finance_expense_save(request: Request):
    b = await request.json()
    return _fin_call(finance.expense_save, b.get("id"), b.get("fields") or {}, _fin_actor(request))


@app.post("/api/finance/expenses/delete")
async def finance_expense_delete(request: Request):
    b = await request.json()
    return _fin_call(finance.expense_delete, b.get("id"), _fin_actor(request))


@app.post("/api/finance/records/batch")
async def finance_records_batch(request: Request):
    """Inline matrix edits (Assets/Liabilities): reviewed cell changes → upsert/delete + audit."""
    b = await request.json()
    return _fin_call(finance.records_batch, b.get("dataset") or "", b.get("changes") or [],
                     _fin_actor(request))


@app.post("/api/finance/records/rename")
async def finance_records_rename(request: Request):
    b = await request.json()
    return _fin_call(finance.record_item_rename, b.get("dataset") or "", b.get("old") or "",
                     b.get("new") or "", _fin_actor(request))


@app.post("/api/finance/records/delete-item")
async def finance_records_delete_item(request: Request):
    b = await request.json()
    return _fin_call(finance.record_item_delete, b.get("dataset") or "", b.get("item") or "",
                     _fin_actor(request))


@app.get("/api/finance/imports")
def finance_imports():
    return {"workbook": finance.workbook_path(), "history": finance.import_history()}


@app.post("/api/finance/reimport")
def finance_reimport():
    """Re-import the bundled workbook, replacing existing data (audited in import history)."""
    return finance.run_import(replace=True)


# ── Payment Apps — registered payment-site launchers + screenshot→expense imports.
# The app NEVER stores site credentials: "Open" launches the real site in a new browser
# tab where Chrome's own password manager autofills. Screenshots are analyzed by the
# vision model and discarded — only the extracted lines are stored.
@app.get("/api/finance/apps")
def finance_apps_list(include_archived: bool = False):
    return {"apps": finance.payment_apps(include_archived=include_archived)}


@app.post("/api/finance/apps")
async def finance_apps_create(request: Request):
    try:
        return finance.payment_app_save(await request.json(), actor=_fin_actor(request))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.put("/api/finance/apps/{app_id}")
async def finance_apps_update(app_id: int, request: Request):
    try:
        return finance.payment_app_save(await request.json(), app_id, actor=_fin_actor(request))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.delete("/api/finance/apps/{app_id}")
def finance_apps_delete(app_id: int, request: Request):
    finance.payment_app_delete(app_id, _fin_actor(request))
    return {"ok": True}


@app.post("/api/finance/apps/{app_id}/opened")
def finance_apps_opened(app_id: int):
    finance.payment_app_reviewed(app_id)
    return {"ok": True}


_FIN_CATEGORIES = ["Housing", "Utilities", "Insurance", "Food", "Medical", "Education",
                   "Shopping", "Travel", "Investments", "Entertainment", "Income", "Miscellaneous"]
_FIN_NUM = {"type": ["number", "null"]}
_FIN_DATE = {"type": ["string", "null"], "description": "YYYY-MM-DD if visible"}
_FIN_EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        # account identity
        "institution": {"type": ["string", "null"], "description": "Financial institution (Chase, Bank of America…)"},
        "account_name": {"type": ["string", "null"], "description": "Account holder / account nickname"},
        "account_type": {"type": ["string", "null"], "description": "e.g. Business Credit Card, Checking, Mortgage, HOA"},
        "masked_account_number": {"type": ["string", "null"], "description": "LAST 4 DIGITS ONLY — never more"},
        # balances
        "current_balance": _FIN_NUM, "statement_balance": _FIN_NUM, "previous_balance": _FIN_NUM,
        "available_credit": _FIN_NUM, "credit_limit": _FIN_NUM, "past_due_amount": _FIN_NUM,
        # payment info
        "minimum_payment_due": _FIN_NUM, "total_payment_due": _FIN_NUM,
        "last_payment_amount": _FIN_NUM, "last_payment_date": _FIN_DATE,
        "scheduled_payment_amount": _FIN_NUM, "scheduled_payment_date": _FIN_DATE,
        "autopay_enabled": {"type": ["boolean", "null"]},
        "payment_confirmation_status": {"type": ["string", "null"],
                                        "description": "Only if the screenshot explicitly shows a payment as posted/completed/credited/scheduled/pending"},
        # statement info
        "statement_start_date": _FIN_DATE, "statement_end_date": _FIN_DATE,
        "statement_close_date": _FIN_DATE, "due_date": _FIN_DATE,
        "statement_month": {"type": ["string", "null"], "description": "Statement/activity month as YYYY-MM if visible"},
        "interest_charged": _FIN_NUM, "fees_charged": _FIN_NUM,
        "new_purchases": _FIN_NUM, "credits": _FIN_NUM, "rewards": _FIN_NUM,
        "currency": {"type": ["string", "null"], "description": "ISO code, default USD"},
        # meta
        "source": {"type": ["string", "null"], "description": "Bank/site name if identifiable from the screenshot"},
        "summary": {"type": "string", "description": "One-line summary of what the screenshot shows"},
        "confidence": {"type": "number", "description": "0..1 — your confidence in the extracted fields overall"},
        "lines": {"type": "array", "items": {"type": "object", "properties": {
            "description": {"type": "string"},
            "amount": {"type": "number", "description": "Charges/payments/expenses NEGATIVE; credits/refunds/income POSITIVE"},
            "category": {"type": "string", "enum": _FIN_CATEGORIES},
            "date": {"type": "string", "description": "Transaction date if visible (YYYY-MM-DD or as shown)"},
        }, "required": ["description", "amount"]}},
    },
    "required": ["lines", "summary", "confidence"],
}
_FIN_EXTRACT_PROMPT = (
    "This is a screenshot of a payment/banking/billing website belonging to the user (their own account). "
    "Extract two things:\n"
    "1) STATEMENT FIELDS — institution, account type/name, balances (current/statement/previous), "
    "credit limit + available credit, minimum and total payment due, due date, statement period/close dates, "
    "last + scheduled payments, autopay status, interest/fees/purchases/credits/rewards, statement month. "
    "Use null for anything not visible — NEVER guess. Do NOT report a payment as made unless the screenshot "
    "explicitly shows it as posted, completed, or credited (use payment_confirmation_status for that).\n"
    "2) `lines` — EVERY transaction, charge, bill, or payment line visible. Sign convention: "
    "expenses/charges/payments NEGATIVE; income/credits/refunds POSITIVE. Pick the closest category. "
    "If no transaction lines are visible (e.g. a balance/summary page), lines may be empty.\n"
    "Account numbers: LAST 4 DIGITS ONLY, never more. Set `confidence` (0..1) for the overall extraction.")


def _fin_extract_claude(b64: str, media: str, hint: str, key: str):
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    msg = _models.with_fallback(_models.CLAUDE, lambda mdl: _models.anthropic_create(client,
        model=mdl, max_tokens=3000,
        tools=[{"name": "record_expenses", "description": "Record the extracted expense lines.",
                "input_schema": _FIN_EXTRACT_SCHEMA}],
        tool_choice={"type": "tool", "name": "record_expenses"},
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}},
            {"type": "text", "text": _FIN_EXTRACT_PROMPT + hint}]}]))
    return next((b.input for b in msg.content if getattr(b, "type", "") == "tool_use"), None)


def _fin_extract_openai(b64: str, media: str, hint: str, key: str):
    from openai import OpenAI
    client = OpenAI(api_key=key)
    resp = _models.with_fallback(_models.GPT, lambda mdl: _models.openai_create(client,
        model=mdl,
        messages=[{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:{media};base64,{b64}"}},
            {"type": "text", "text": _FIN_EXTRACT_PROMPT + hint}]}],
        tools=[{"type": "function", "function": {
            "name": "record_expenses", "description": "Record the extracted expense lines.",
            "parameters": _FIN_EXTRACT_SCHEMA}}],
        tool_choice={"type": "function", "function": {"name": "record_expenses"}},
        max_completion_tokens=3000, reasoning_effort="minimal"))
    calls = resp.choices[0].message.tool_calls
    return json.loads(calls[0].function.arguments) if calls else None


def _fin_cross_check(primary: dict, second: dict | None) -> dict:
    """Compare two independent extractions of the SAME image.

    Money reaches the ledger through this path, so one model's confident answer is
    not evidence. The second provider re-reads the image and the fields that would
    be wrong in a costly way — amounts, dates, signs and account — are compared.
    Returns a verdict the caller surfaces; it never edits the extraction.
    """
    if not second:
        return {"status": "unverified", "checked": False,
                "note": "The second model did not return an extraction, so nothing was cross-checked."}

    def money(v):
        try:
            return round(float(str(v).replace(",", "").replace("$", "").strip()), 2)
        except Exception:  # noqa: BLE001
            return None

    diffs = []
    for field in ("statement_month", "due_date", "statement_close_date", "masked_account_number"):
        a, b = primary.get(field), second.get(field)
        if a and b and str(a).strip() != str(b).strip():
            diffs.append({"field": field, "primary": a, "second": b})
    for field in ("current_balance", "statement_balance", "previous_balance", "credit_limit",
                  "available_credit", "minimum_payment_due", "total_payment_due"):
        a, b = money(primary.get(field)), money(second.get(field))
        if a is not None and b is not None and a != b:
            diffs.append({"field": field, "primary": a, "second": b})

    pl, sl = primary.get("lines") or [], second.get("lines") or []
    if len(pl) != len(sl):
        diffs.append({"field": "line_count", "primary": len(pl), "second": len(sl)})
    else:
        pt, st = sum(money(x.get("amount")) or 0 for x in pl), sum(money(x.get("amount")) or 0 for x in sl)
        if round(pt, 2) != round(st, 2):
            diffs.append({"field": "lines_total", "primary": round(pt, 2), "second": round(st, 2)})
        # A sign flip turns a refund into a charge, so compare direction line by line.
        flips = [i for i, (x, y) in enumerate(zip(pl, sl))
                 if (money(x.get("amount")) or 0) * (money(y.get("amount")) or 0) < 0]
        if flips:
            diffs.append({"field": "sign_disagreement", "primary": f"{len(flips)} line(s)", "second": "opposite sign"})

    return {"status": "disagreement" if diffs else "agreed", "checked": True,
            "differences": diffs,
            "note": ("Both models read this image the same way. Agreement is not proof — "
                     "check the figures against the statement before applying."
                     if not diffs else
                     "The two models disagree on the fields below. Verify against the statement "
                     "manually before applying.")}


@app.post("/api/finance/screenshot")
async def finance_screenshot(request: Request):
    """Analyze a pasted/dropped payment-site screenshot → proposed expense lines.
    The image is sent to the vision model and NOT persisted anywhere."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    data_url = str(body.get("image") or "")
    m = re.match(r"^data:(image/(?:png|jpeg|webp|gif));base64,(.+)$", data_url, re.S)
    if not m:
        return JSONResponse({"error": "image must be a base64 data URL (png/jpeg/webp/gif)"}, status_code=400)
    media, b64 = m.group(1), m.group(2)
    if len(b64) > 12_000_000:
        return JSONResponse({"error": "image too large — please crop or downscale"}, status_code=413)
    app_id = body.get("app_id")
    app_name = (body.get("app_name") or "").strip()
    month = (body.get("month") or "").strip() or None
    # Duplicate-import guard: same image already analyzed (hash of the decoded bytes).
    import base64 as _b64mod
    try:
        source_hash = hashlib.sha256(_b64mod.b64decode(b64)).hexdigest()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid base64 image data"}, status_code=400)
    dup = finance.screenshot_duplicate(source_hash)
    if dup and not body.get("force"):
        return JSONResponse({"error": f"duplicate screenshot — already imported as #{dup['id']} "
                                      f"({dup.get('app_name') or '?'} · {dup.get('month') or '?'}, {dup['status']}). "
                                      f"Re-send with force=true to analyze anyway.",
                             "duplicate_of": dup["id"]}, status_code=409)
    hint = f"\nThe user says this screenshot is from: {app_name}." if app_name else ""
    if month:
        hint += f"\nThe user is importing this as expenses for month {month}."

    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        return JSONResponse({"error": "no ANTHROPIC_API_KEY or OPENAI_API_KEY configured"}, status_code=503)
    out, provider, err = _models.cascade(akey, okey,
        claude_fn=lambda k: _fin_extract_claude(b64, media, hint, k),
        gpt_fn=lambda k: _fin_extract_openai(b64, media, hint, k), task="extraction")
    last_err = _err_detail(err) if err else None
    if not out:
        return JSONResponse({"error": f"could not analyze screenshot: {last_err or 'no extraction returned'}"},
                            status_code=422)

    # Independent second read of the SAME image by the OTHER provider. Costs one extra
    # call on a path that writes money into the ledger, which is where a second opinion
    # is worth paying for. Skipped when only one provider has a key.
    second = None
    if akey and okey:
        try:
            second = (_fin_extract_openai(b64, media, hint, okey) if provider == "claude"
                      else _fin_extract_claude(b64, media, hint, akey))
        except Exception:  # noqa: BLE001
            second = None
    verification = _fin_cross_check(out, second)
    verification["primary_model"] = provider
    verification["checked_by"] = ("gpt" if provider == "claude" else "claude") if second else None
    out["lines"] = out.get("lines") or []
    for ln in out["lines"]:
        if not ln.get("category"):
            ln["category"] = finance.classify_expense(str(ln.get("description") or ""))
    if out.get("masked_account_number"):     # belt & braces: never keep more than last-4
        out["masked_account_number"] = re.sub(r"\D", "", str(out["masked_account_number"]))[-4:]
    sid = finance.screenshot_save(app_id, app_name or out.get("source") or "", month, out, source_hash)
    fields = {k: v for k, v in out.items() if k not in ("lines", "summary", "source", "confidence")
              and v is not None}
    return {"id": sid, "provider": provider, "month": month or out.get("statement_month") or "",
            "source": out.get("source") or app_name, "summary": out.get("summary") or "",
            "confidence": out.get("confidence"), "fields": fields,
            "verification": verification,
            "requires_manual_review": verification["status"] != "agreed",
            "lines": out["lines"], "categories": _FIN_CATEGORIES}


@app.post("/api/finance/screenshot/{sid}/apply")
async def finance_screenshot_apply(sid: int, request: Request):
    try:
        body = await request.json()
        return finance.screenshot_apply(sid, body.get("lines") or [],
                                        (body.get("month") or "").strip(),
                                        (body.get("account_group") or "").strip())
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/finance/screenshots")
def finance_screenshots(include_archived: bool = False):
    return {"screenshots": finance.screenshots(include_archived=include_archived)}


def _fin_actor(request: Request) -> str:
    u = getattr(request.state, "user", None)
    return (u or {}).get("username") or "admin"


def _fin_call(fn, *args, **kw):
    """Uniform ValueError→400 for the payment-accounts endpoints."""
    try:
        return fn(*args, **kw)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


# ── Payment Account Summary — consolidated accounts / history / payments ──────
@app.post("/api/finance/apps/{app_id}/archive")
def finance_app_archive(app_id: int, request: Request):
    finance.payment_app_archive(app_id, True, _fin_actor(request))
    return {"ok": True}


@app.post("/api/finance/apps/{app_id}/restore")
def finance_app_restore(app_id: int, request: Request):
    finance.payment_app_archive(app_id, False, _fin_actor(request))
    return {"ok": True}


@app.get("/api/finance/pay/accounts")
def finance_pay_accounts(tab: str = "active"):
    return finance.accounts_list(tab)


@app.get("/api/finance/pay/history")
def finance_pay_history(archived: bool | None = None, month: str | None = None):
    return {"history": finance.history_list(archived, month)}


@app.post("/api/finance/pay/accounts")
async def finance_pay_accounts_create(request: Request):
    return _fin_call(finance.account_create, await request.json(), _fin_actor(request))


@app.get("/api/finance/pay/accounts/{aid}")
def finance_pay_account(aid: int):
    return _fin_call(finance.account_get, aid)


@app.put("/api/finance/pay/accounts/{aid}")
async def finance_pay_account_update(aid: int, request: Request):
    return _fin_call(finance.account_update, aid, await request.json(), _fin_actor(request))


@app.post("/api/finance/pay/accounts/{aid}/archive")
def finance_pay_account_archive(aid: int, request: Request):
    finance.account_archive(aid, True, _fin_actor(request))
    return {"ok": True}


@app.post("/api/finance/pay/accounts/{aid}/restore")
def finance_pay_account_restore(aid: int, request: Request):
    finance.account_archive(aid, False, _fin_actor(request))
    finance.account_trash(aid, restore=True, actor=_fin_actor(request))
    return {"ok": True}


@app.post("/api/finance/pay/accounts/{aid}/trash")
def finance_pay_account_trash(aid: int, request: Request):
    finance.account_trash(aid, restore=False, actor=_fin_actor(request))
    return {"ok": True}


@app.delete("/api/finance/pay/accounts/{aid}")
def finance_pay_account_purge(aid: int, request: Request):
    return _fin_call(lambda: (finance.account_purge(aid, _fin_actor(request)), {"ok": True})[1])


@app.post("/api/finance/pay/accounts/{aid}/payments")
async def finance_pay_payment_add(aid: int, request: Request):
    return _fin_call(finance.payment_add, aid, await request.json(), _fin_actor(request))


@app.put("/api/finance/pay/payments/{pid}")
async def finance_pay_payment_update(pid: int, request: Request):
    return _fin_call(finance.payment_update, pid, await request.json(), _fin_actor(request))


@app.delete("/api/finance/pay/payments/{pid}")
def finance_pay_payment_delete(pid: int, request: Request):
    return _fin_call(lambda: (finance.payment_delete(pid, _fin_actor(request)), {"ok": True})[1])


@app.put("/api/finance/pay/history/{hid}")
async def finance_pay_history_update(hid: int, request: Request):
    return _fin_call(finance.history_update, hid, await request.json(), _fin_actor(request))


@app.post("/api/finance/pay/history/{hid}/archive")
async def finance_pay_history_archive(hid: int, request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        pass
    return _fin_call(lambda: (finance.history_archive(hid, not body.get("restore"),
                                                      _fin_actor(request)), {"ok": True})[1])


@app.post("/api/finance/screenshot/{sid}/apply-account")
async def finance_screenshot_apply_account(sid: int, request: Request):
    """Review-panel 'Apply to Account': statement fields → account + monthly history.
    Returns {conflict, diff} when the account already has that statement month and no
    resolution (merge/replace/new_version) was chosen."""
    return _fin_call(finance.apply_import_to_account, sid, await request.json(), _fin_actor(request))


@app.post("/api/finance/screenshot/{sid}/archive")
async def finance_screenshot_archive(sid: int, request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        pass
    finance.screenshot_archive(sid, not body.get("restore"), _fin_actor(request))
    return {"ok": True}


@app.delete("/api/finance/screenshot/{sid}")
def finance_screenshot_delete(sid: int, request: Request):
    finance.screenshot_delete(sid, _fin_actor(request))
    return {"ok": True}


@app.post("/api/finance/pay/expense-line/{line_id}")
async def finance_pay_expense_line(line_id: int, request: Request):
    b = await request.json()
    return _fin_call(finance.expense_line_update, line_id, b.get("category"),
                     bool(b.get("delete")), _fin_actor(request))


@app.post("/api/finance/pay/copilot-context")
async def finance_pay_copilot_context(request: Request):
    """Structured portfolio digest for Copilot (all / selected / single account)."""
    b = await request.json()
    ids = [int(i) for i in (b.get("account_ids") or []) if str(i).isdigit()]
    return {"context": finance.payments_copilot_context(ids or None,
                                                        include_archived=bool(b.get("include_archived")))}


# ══════════════════════════════════════════════════════════════════════════════
# ArtikFinance Alerts — NL → structured rule → confirm → scheduler → Slack.
# Admin-gated (via _ADMIN_ONLY "/api/alerts") since alerts read personal finance data;
# every row is additionally scoped by the authenticated user_id.
# ══════════════════════════════════════════════════════════════════════════════
import alerts_store  # noqa: E402
import alerts_engine  # noqa: E402
import alerts_scheduler  # noqa: E402


@app.on_event("startup")
def _start_alerts_scheduler():
    alerts_scheduler.start()


def _alerts_uid(request: Request):
    u = _user(request) or _current_user(request)
    return (u.get("id") if u else 0), u


_ALERT_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["create_alert", "manage_alert", "not_alert"]},
        "action": {"type": "string", "enum": ["create", "pause", "resume", "delete", "run",
                                              "edit", "list", "none"]},
        "target_name": {"type": "string", "description": "Existing alert name for manage actions"},
        "missing_fields": {"type": "array", "items": {"type": "string"},
                           "description": "Required info the user did NOT provide (e.g. 'threshold','metric','frequency','destination'). Empty when complete."},
        "clarification": {"type": "string", "description": "One question to ask if info is missing"},
        "clarification_options": {"type": "array", "items": {"type": "string"}},
        "alert": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "source": {"type": "string", "enum": sorted(alerts_engine.SOURCES)},
                "metric": {"type": "string"},
                "filters": {"type": "object"},
                "conditions": {"type": "array", "items": {"type": "object", "properties": {
                    "field": {"type": "string"},
                    "operator": {"type": "string", "enum": sorted(alerts_engine.OPERATORS)},
                    "value": {"type": "number"}}, "required": ["field", "operator", "value"]}},
                "logical_operator": {"type": "string", "enum": ["AND", "OR"]},
                "schedule": {"type": "object", "properties": {
                    "frequency": {"type": "string", "enum": sorted(alerts_engine.FREQUENCIES)},
                    "time": {"type": "string"}, "timezone": {"type": "string"}}},
                "notification": {"type": "object", "properties": {
                    "channel": {"type": "string", "enum": ["slack"]},
                    "destination_type": {"type": "string", "enum": ["channel", "user", "default"]},
                    "destination": {"type": "string"}}},
                "trigger_mode": {"type": "string", "enum": sorted(alerts_engine.TRIGGER_MODES)},
                "cooldown_minutes": {"type": "number"},
            },
        },
    },
    "required": ["intent"],
}
_ALERT_TOOL_NAME = "artik_alert"
_ALERT_SYSTEM = """You convert a user's plain-English request into a STRUCTURED ArtikFinance alert
rule. You NEVER write code, SQL, or cron. Only use the allow-listed sources, fields, and operators.

Sources and their fields:
- payment_accounts: total_current_balance, statement_balance, minimum_due, total_due, remaining_due,
  interest, credit_card_interest, paid_this_month, overdue_count, due_soon_count (scalar);
  due_date, remaining_amount_due, current_balance, total_payment_due, updated_at (per-account).
  Filters: account_type (e.g. ["Credit Card"]), status (["Active"]), institution, account.
- assets: total_assets, category_total. Filters: category, item.
- liabilities: total_debt, category_total. Filters: category, item.
- net_worth: net_worth, assets, liabilities.
- monthly_expenses: monthly_spend, monthly_income, category_total. Filters: category.
- cashflow: cashflow_metric. Filters: metric_name.
- broker_account: total_value, total_gain. Filters: broker (etrade/schwab), account_ending.

Operators: > >= < <= = != within_days overdue_by_days percentage_increase_greater_than
percentage_decrease_greater_than absolute_change_greater_than not_updated_for_days.
Use within_days on due_date; overdue_by_days for overdue; not_updated_for_days for stale accounts.
"Credit-card interest exceeds $200" -> payment_accounts, credit_card_interest, > 200.
"Any unpaid payment due within 5 days" -> payment_accounts, conditions:
  [{due_date, within_days, 5}, {remaining_amount_due, >, 0}], AND.
"Assets decrease >10% from previous quarter" -> assets, total_assets,
  percentage_decrease_greater_than 10.

Rules:
- intent=create_alert when the user asks to be alerted/notified. intent=manage_alert to
  pause/resume/delete/run/edit/list an existing alert (set action + target_name). Else not_alert.
- Default schedule: {frequency:"daily", time:"08:00", timezone:"America/Los_Angeles"} unless the
  user specifies otherwise.
- Default notification: {channel:"slack", destination_type:"default", destination:""}. If the user
  names a #channel or @user, set destination_type + destination accordingly.
- Give a short human name. Do NOT invent a threshold, metric, frequency, or destination the user
  didn't imply — instead list what's missing in missing_fields and ask ONE clarification with options.
- Default trigger_mode "state_change", cooldown_minutes 1440."""


def _alert_interpret_llm(prompt: str):
    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        raise RuntimeError("no ANTHROPIC_API_KEY or OPENAI_API_KEY configured")
    msgs = [{"role": "user", "content": prompt[:2000]}]

    def _claude(k):
        import anthropic
        client = anthropic.Anthropic(api_key=k)
        msg = _models.with_fallback(_models.CLAUDE, lambda mdl: _models.anthropic_create(client,
            model=mdl, max_tokens=1200, system=_ALERT_SYSTEM,
            tools=[{"name": _ALERT_TOOL_NAME, "description": "Return the structured alert.",
                    "input_schema": _ALERT_TOOL_SCHEMA}],
            tool_choice={"type": "tool", "name": _ALERT_TOOL_NAME}, messages=msgs))
        return next((b.input for b in msg.content if getattr(b, "type", "") == "tool_use"), None)

    def _gpt(k):
        from openai import OpenAI
        client = OpenAI(api_key=k)
        resp = _models.with_fallback(_models.GPT, lambda mdl: _models.openai_create(client,
            model=mdl, messages=[{"role": "system", "content": _ALERT_SYSTEM}] + msgs,
            tools=[{"type": "function", "function": {"name": _ALERT_TOOL_NAME,
                    "description": "Return the structured alert.", "parameters": _ALERT_TOOL_SCHEMA}}],
            tool_choice={"type": "function", "function": {"name": _ALERT_TOOL_NAME}},
            max_completion_tokens=1200, reasoning_effort="minimal"))
        calls = resp.choices[0].message.tool_calls
        return json.loads(calls[0].function.arguments) if calls else None

    out, _prov, err = _models.cascade(akey, okey, claude_fn=_claude, gpt_fn=_gpt, task="structured")
    if out is not None:
        return out
    if err:
        raise RuntimeError(_err_detail(err))
    raise RuntimeError("interpreter returned nothing")


@app.post("/api/alerts/interpret")
async def alerts_interpret(request: Request):
    """NL prompt → structured alert (or clarification / manage intent). No alert is created here."""
    b = await request.json()
    prompt = (b.get("prompt") or "").strip()
    if not prompt:
        return JSONResponse({"error": "prompt is required"}, status_code=400)
    try:
        out = _alert_interpret_llm(prompt)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"could not interpret: {_err_detail(e)}"}, status_code=502)
    intent = out.get("intent") or "not_alert"
    if intent == "manage_alert":
        return {"intent": "manage_alert", "action": out.get("action") or "none",
                "target_name": out.get("target_name") or "",
                "requires_confirmation": out.get("action") in ("delete", "pause", "resume")}
    if intent != "create_alert":
        return {"intent": "not_alert"}
    raw = out.get("alert") or {}
    if not (raw.get("source") or raw.get("source_type")):     # recover an omitted source
        inferred = alerts_engine.infer_source(raw.get("conditions"))
        if inferred:
            raw["source"] = inferred
    missing = list(out.get("missing_fields") or [])
    # Try to validate; validation errors become clarifications rather than hard failures.
    normalized, verror = None, None
    try:
        normalized = alerts_engine.validate_alert(raw)
    except alerts_engine.AlertError as e:
        verror = str(e)
    if missing or normalized is None:
        return {"intent": "create_alert", "requires_confirmation": False,
                "missing_fields": missing or ["details"],
                "clarification": out.get("clarification") or verror
                or "I need a bit more detail to set up that alert.",
                "clarification_options": out.get("clarification_options") or [],
                "alert": raw}
    return {"intent": "create_alert", "requires_confirmation": True, "missing_fields": [],
            "alert": {**normalized,
                      "condition_text": alerts_engine.describe(normalized),
                      "schedule_text": alerts_engine.schedule_phrase(normalized["schedule"])}}


@app.get("/api/alerts")
def alerts_list(request: Request, status: str = None):
    uid, _ = _alerts_uid(request)
    return {"alerts": [_alert_view(a) for a in alerts_store.list_alerts(uid, status)]}


def _alert_view(a: dict) -> dict:
    """Add human-readable condition/schedule/destination text; never leak internals."""
    a = dict(a)
    try:
        a["condition_text"] = alerts_engine.describe(a)
        a["schedule_text"] = alerts_engine.schedule_phrase(a.get("schedule") or {})
    except Exception:  # noqa: BLE001
        a["condition_text"] = ""
        a["schedule_text"] = ""
    n = a.get("notification") or {}
    a["destination_text"] = n.get("destination") or "Default channel"
    return a


@app.post("/api/alerts")
async def alerts_create(request: Request):
    uid, _ = _alerts_uid(request)
    b = await request.json()
    raw = b.get("alert") or b
    if not b.get("confirmed"):
        return JSONResponse({"error": "alert must be explicitly confirmed (confirmed=true)"},
                            status_code=400)
    try:
        alert = alerts_engine.validate_alert(raw)
    except alerts_engine.AlertError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if alerts_store.name_exists(uid, alert["name"]):
        return JSONResponse({"error": f"you already have an alert named '{alert['name']}'"},
                            status_code=409)
    next_run = alerts_engine.compute_next_run(alert["schedule"]) if alert["is_enabled"] else None
    created = alerts_store.create(uid, alert, next_run)
    return _alert_view(created)


@app.get("/api/alerts/{alert_id}")
def alerts_get(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    a = alerts_store.get(uid, alert_id)
    if not a:
        return JSONResponse({"error": "alert not found"}, status_code=404)
    return _alert_view(a)


@app.put("/api/alerts/{alert_id}")
async def alerts_update(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    existing = alerts_store.get(uid, alert_id)
    if not existing:
        return JSONResponse({"error": "alert not found"}, status_code=404)
    b = await request.json()
    merged = {**existing, **(b.get("alert") or b)}
    merged["source"] = merged.get("source_type")
    try:
        alert = alerts_engine.validate_alert(merged)
    except alerts_engine.AlertError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if alerts_store.name_exists(uid, alert["name"], exclude_id=alert_id):
        return JSONResponse({"error": f"another alert is named '{alert['name']}'"}, status_code=409)
    next_run = alerts_engine.compute_next_run(alert["schedule"]) if alert["is_enabled"] else None
    updated = alerts_store.update(uid, alert_id, alert, next_run_at=next_run)
    return _alert_view(updated)


@app.delete("/api/alerts/{alert_id}")
def alerts_delete(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    if not alerts_store.soft_delete(uid, alert_id):
        return JSONResponse({"error": "alert not found"}, status_code=404)
    return {"ok": True}


@app.post("/api/alerts/{alert_id}/pause")
def alerts_pause(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    a = alerts_store.set_enabled(uid, alert_id, False, None)
    if not a:
        return JSONResponse({"error": "alert not found"}, status_code=404)
    return _alert_view(a)


@app.post("/api/alerts/{alert_id}/resume")
def alerts_resume(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    a0 = alerts_store.get(uid, alert_id)
    if not a0:
        return JSONResponse({"error": "alert not found"}, status_code=404)
    nxt = alerts_engine.compute_next_run(a0["schedule"])
    return _alert_view(alerts_store.set_enabled(uid, alert_id, True, nxt))


@app.post("/api/alerts/{alert_id}/run")
def alerts_run_now(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    a = alerts_store.get(uid, alert_id)
    if not a:
        return JSONResponse({"error": "alert not found"}, status_code=404)
    alerts_store.audit(alert_id, uid, "run", "manual")
    res = alerts_scheduler.run_alert(a, manual=True)
    return {"result": res, "alert": _alert_view(alerts_store.get(uid, alert_id))}


@app.post("/api/alerts/{alert_id}/test-notification")
def alerts_test_notification(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    a = alerts_store.get(uid, alert_id)
    if not a:
        return JSONResponse({"error": "alert not found"}, status_code=404)
    title, body, sev = alerts_engine.test_message(a, os.environ.get("ARTIK_BROKER_BASE_URL", ""))
    try:
        from notifications import notify_slack_message
        dest = (a.get("notification") or {}).get("destination") or ""
        ok, detail = notify_slack_message(title=title, message=body, severity=sev,
                                          event_type="financial_alert_test", channel=dest or None,
                                          metadata={"alert_id": alert_id, "test": True})
    except Exception as e:  # noqa: BLE001
        ok, detail = False, str(e)
    alerts_store.record_notification(alert_id, None, uid, channel="slack",
                                     destination_type=(a.get("notification") or {}).get("destination_type") or "default",
                                     destination=(a.get("notification") or {}).get("destination") or "",
                                     delivery_status="sent" if ok else "failed",
                                     error_message=None if ok else str(detail)[:300])
    alerts_store.audit(alert_id, uid, "test", "sent" if ok else "failed")
    if not ok:
        return JSONResponse({"ok": False, "error": f"Slack delivery failed: {detail}"}, status_code=502)
    return {"ok": True, "detail": "Test notification sent."}


@app.get("/api/alerts/{alert_id}/history")
def alerts_history(alert_id: int, request: Request):
    uid, _ = _alerts_uid(request)
    if not alerts_store.get(uid, alert_id):
        return JSONResponse({"error": "alert not found"}, status_code=404)
    return alerts_store.history(uid, alert_id)


@app.post("/api/alerts/manage")
async def alerts_manage(request: Request):
    """Chatbot-driven management: resolve a target alert by name and apply an action."""
    uid, _ = _alerts_uid(request)
    b = await request.json()
    action = (b.get("action") or "").lower()
    name = (b.get("target_name") or "").strip().lower()
    matches = [a for a in alerts_store.list_alerts(uid)
               if name and name in (a["name"] or "").lower()]
    if not matches:
        return JSONResponse({"error": f"no alert matching '{b.get('target_name')}'"}, status_code=404)
    if len(matches) > 1:
        return {"ambiguous": True, "matches": [{"id": a["id"], "name": a["name"]} for a in matches]}
    a = matches[0]
    aid = a["id"]
    if action == "pause":
        return _alert_view(alerts_store.set_enabled(uid, aid, False, None))
    if action == "resume":
        return _alert_view(alerts_store.set_enabled(uid, aid, True,
                           alerts_engine.compute_next_run(a["schedule"])))
    if action == "delete":
        alerts_store.soft_delete(uid, aid)
        return {"ok": True, "deleted": a["name"]}
    if action == "run":
        return {"result": alerts_scheduler.run_alert(alerts_store.get(uid, aid), manual=True)}
    return JSONResponse({"error": f"unsupported action '{action}'"}, status_code=400)


@app.post("/api/users")
async def api_users_create(request: Request):
    admin = _require_admin(request)
    if not admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    b = await request.json()
    try:
        u = users_db.create_user(
            email=b.get("email", ""), username=b.get("username", ""),
            password=b.get("password", ""), full_name=b.get("full_name", ""),
            role=b.get("role", "user"),
            must_reset_password=bool(b.get("must_reset_password", True)),
            created_by=admin["id"])
    except users_db.UserError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return users_db.safe(u)


@app.put("/api/users/{uid}")
async def api_users_update(uid: int, request: Request):
    if not _require_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    b = await request.json()
    target = users_db.get_by_id(uid)
    if not target:
        return JSONResponse({"error": "user not found"}, status_code=404)
    # Never let the last active admin be demoted or deactivated.
    demoting = (b.get("role") == "user") or (b.get("is_active") is False)
    if target["role"] == "admin" and demoting and users_db.admin_count(exclude_id=uid) == 0:
        return JSONResponse({"error": "cannot remove the last active admin"}, status_code=400)
    try:
        u = users_db.update_user(
            uid, full_name=b.get("full_name"), email=b.get("email"),
            username=b.get("username"), role=b.get("role"),
            is_active=b.get("is_active"), must_reset_password=b.get("must_reset_password"))
    except users_db.UserError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return users_db.safe(u)


@app.post("/api/users/{uid}/reset-password")
async def api_users_reset(uid: int, request: Request):
    if not _require_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    b = await request.json()
    pw = b.get("password", "")
    if not pw:
        return JSONResponse({"error": "a temporary password is required"}, status_code=400)
    try:
        users_db.set_password(uid, pw, must_reset=True)
    except users_db.UserError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True}   # never echo the password back


@app.post("/api/users/{uid}/deactivate")
def api_users_deactivate(uid: int, request: Request):
    if not _require_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    if (users_db.get_by_id(uid) or {}).get("role") == "admin" and users_db.admin_count(exclude_id=uid) == 0:
        return JSONResponse({"error": "cannot deactivate the last active admin"}, status_code=400)
    return users_db.safe(users_db.set_active(uid, False))


@app.post("/api/users/{uid}/activate")
def api_users_activate(uid: int, request: Request):
    if not _require_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    return users_db.safe(users_db.set_active(uid, True))


@app.delete("/api/users/{uid}")
def api_users_delete(uid: int, request: Request):
    admin = _require_admin(request)
    if not admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    target = users_db.get_by_id(uid)
    if not target:
        return JSONResponse({"error": "user not found"}, status_code=404)
    if target["role"] == "admin" and users_db.admin_count(exclude_id=uid) == 0:
        return JSONResponse({"error": "cannot delete the last active admin"}, status_code=400)
    users_db.delete_user(uid)
    return {"deleted": True}


# ── Skills Management API (view / edit / version / publish methodology docs) ───
# Scoring is NOT changed dynamically: artik_engine is deterministic Python and does
# not parse these markdown files. Publishing only rewrites the live .md on disk.
import skills_store  # noqa: E402


def _skill_role(request: Request) -> str | None:
    """Effective role for skills: dev OPEN_MODE acts as admin; else the user's role."""
    if OPEN_MODE:
        return "admin"
    u = _user(request)
    return u["role"] if u else None


def _can_edit_skill(role: str | None) -> bool:
    return role in ("admin", "financial_analyst")


def _skill_author(request: Request) -> str:
    u = _user(request)
    return (u or {}).get("username") or "dev"


@app.get("/api/skills")
def api_skills_list(request: Request):
    role = _skill_role(request)
    return {"role": role, "can_edit": _can_edit_skill(role), "can_publish": role == "admin",
            "skills": skills_store.list_skills()}


@app.get("/api/skills/{skill_id}")
def api_skill_get(skill_id: str, request: Request):
    s = skills_store.get_skill(skill_id)
    if not s:
        return JSONResponse({"error": "skill not found"}, status_code=404)
    role = _skill_role(request)
    s["role"] = role
    s["can_edit"] = _can_edit_skill(role)
    s["can_publish"] = role == "admin"
    return s


@app.get("/api/skills/{skill_id}/versions")
def api_skill_versions(skill_id: str, request: Request):
    if not skills_store.get_skill(skill_id):
        return JSONResponse({"error": "skill not found"}, status_code=404)
    return {"versions": skills_store.versions(skill_id)}


@app.get("/api/skills/{skill_id}/versions/{version}")
def api_skill_version_content(skill_id: str, version: int, request: Request):
    c = skills_store.version_content(skill_id, version)
    if c is None:
        return JSONResponse({"error": "version not found"}, status_code=404)
    return {"version": version, "content": c}


@app.put("/api/skills/{skill_id}/draft")
async def api_skill_save_draft(skill_id: str, request: Request):
    role = _skill_role(request)
    if not _can_edit_skill(role):
        return JSONResponse({"error": "editing requires admin or financial_analyst role"}, status_code=403)
    b = await request.json()
    try:
        s = skills_store.save_draft(skill_id, b.get("content", ""), _skill_author(request),
                                    b.get("change_summary", ""), requested=bool(b.get("requested")))
    except skills_store.SkillError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return s


@app.post("/api/skills/{skill_id}/publish")
async def api_skill_publish(skill_id: str, request: Request):
    role = _skill_role(request)
    if role != "admin":   # financial_analyst can save/request, only admin publishes live
        return JSONResponse({"error": "publishing requires admin role"}, status_code=403)
    b = await request.json()
    try:
        s = skills_store.publish(skill_id, _skill_author(request),
                                 b.get("change_summary", ""), content=b.get("content"))
    except skills_store.SkillError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return s


@app.post("/api/skills")
async def api_skill_create(request: Request):
    role = _skill_role(request)
    if not _can_edit_skill(role):
        return JSONResponse({"error": "creating skills requires admin or financial_analyst role"}, status_code=403)
    b = await request.json()
    try:
        s = skills_store.create_skill(name=b.get("name", ""), category=b.get("category", ""),
                                      content=b.get("content", ""), description=b.get("description", ""),
                                      author=_skill_author(request))
    except skills_store.SkillError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return s


@app.post("/api/skills/{skill_id}/duplicate")
def api_skill_duplicate(skill_id: str, request: Request):
    role = _skill_role(request)
    if not _can_edit_skill(role):
        return JSONResponse({"error": "duplicating requires admin or financial_analyst role"}, status_code=403)
    try:
        s = skills_store.duplicate_skill(skill_id, _skill_author(request))
    except skills_store.SkillError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return s


@app.delete("/api/skills/{skill_id}")
def api_skill_delete(skill_id: str, request: Request):
    if _skill_role(request) != "admin":
        return JSONResponse({"error": "deleting skills requires admin role"}, status_code=403)
    try:
        skills_store.delete_skill(skill_id)
    except skills_store.SkillError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"deleted": True}


def _anthropic_key() -> str | None:
    """ANTHROPIC_API_KEY from env (AWS) or the local artikAgents/.env (dev)."""
    k = os.environ.get("ANTHROPIC_API_KEY")
    if k:
        return k
    envf = HERE.parent / "artikAgents" / "agents" / ".env"
    if envf.exists():
        for line in envf.read_text().splitlines():
            if line.startswith("ANTHROPIC_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None

# Saved portfolio snapshots live under Stock_Portfolio/<dated-folder>/combined_portfolio_*.csv
PORTFOLIO_DIR = (
    HERE.parent / "artikAgents" / "agents" / "knowledge_bases" / "Stock_Portfolio"
)

# Treat these as funds the 100-pt fundamental engine can't score meaningfully.
ETFS = {"ARKK", "EWY", "CIBR", "SCHD", "VOO", "QQQ", "SPY", "VTI", "SMH", "IBIT", "DIA", "IWM"}

# Curated index constituents (mega-cap snapshots — stable enough to hardcode).
INDEX_TICKERS = {
    "sp500": [  # S&P 500 top 40 by market cap
        "NVDA", "MSFT", "AAPL", "GOOGL", "AMZN", "META", "AVGO", "TSLA", "BRK-B", "LLY",
        "JPM", "V", "WMT", "MA", "XOM", "ORCL", "UNH", "COST", "HD", "PG",
        "JNJ", "NFLX", "BAC", "ABBV", "KO", "CRM", "CVX", "TMUS", "WFC", "CSCO",
        "MRK", "ACN", "AMD", "PEP", "ADBE", "LIN", "MCD", "GE", "DIS", "IBM",
    ],
    "dow": [  # Dow Jones Industrial Average (30 components)
        "AAPL", "AMGN", "AXP", "AMZN", "BA", "CAT", "CSCO", "CVX", "GS", "HD",
        "HON", "IBM", "JNJ", "JPM", "KO", "MCD", "MMM", "MRK", "MSFT", "NKE",
        "NVDA", "PG", "CRM", "SHW", "TRV", "UNH", "V", "VZ", "WMT", "DIS",
    ],
}
INDEX_LABEL = {"sp500": "S&P 500 (top 40)", "dow": "Dow Jones (30)"}

CATEGORY_MAX = {
    "value": 15, "quality": 22, "growth": 18,
    "fin_str": 13, "technical": 22, "risk": 10,
}


def _status(score: float) -> str:
    return "BUY" if score >= 75 else "HOLD" if score >= 50 else "SELL"


def _num_av(v):
    try:
        if v in (None, "", "None", "-", "—"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _score01(v, good, bad):
    """Map a metric to 0..1 (good→1, bad→0), clamped. Direction inferred from good/bad."""
    if v is None:
        return None
    if good == bad:
        return 0.5
    return max(0.0, min(1.0, (v - bad) / (good - bad)))


def _avg01(scores):
    xs = [s for s in scores if s is not None]
    return sum(xs) / len(xs) if xs else None


def _av_fundamental_row(t: str) -> dict | None:
    """When Yahoo is rate-limited, score from Alpha Vantage OVERVIEW fundamentals.
    Absolute-threshold scoring (not peer-relative), clearly labeled as a fallback."""
    try:
        ov = av.overview(t)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(ov, dict) or not ov.get("Symbol"):
        return None
    g = lambda k: _num_av(ov.get(k))  # noqa: E731
    price = None
    try:
        gq = (av.global_quote(t) or {}).get("Global Quote") or {}
        price = _num_av(gq.get("05. price"))
    except Exception:  # noqa: BLE001
        pass
    rsi = None
    try:
        ta = (av.rsi(t) or {}).get("Technical Analysis: RSI") or {}
        if ta:
            rsi = _num_av(next(iter(ta.values())).get("RSI"))
    except Exception:  # noqa: BLE001
        pass

    val = _avg01([_score01(g("PERatio"), 12, 45), _score01(g("PEGRatio"), 1.0, 3.5),
                  _score01(g("PriceToBookRatio"), 1.5, 12), _score01(g("EVToEBITDA"), 8, 32),
                  _score01(g("PriceToSalesRatioTTM"), 1.5, 18)])
    qual = _avg01([_score01(g("ProfitMargin"), 0.22, 0.0), _score01(g("OperatingMarginTTM"), 0.22, 0.0),
                   _score01(g("ReturnOnEquityTTM"), 0.25, 0.0), _score01(g("ReturnOnAssetsTTM"), 0.12, 0.0)])
    grow = _avg01([_score01(g("QuarterlyEarningsGrowthYOY"), 0.25, -0.10),
                   _score01(g("QuarterlyRevenueGrowthYOY"), 0.20, -0.05)])
    fin = _avg01([_score01(g("ProfitMargin"), 0.15, -0.05), _score01(g("ReturnOnEquityTTM"), 0.20, -0.05)])
    rsi_s = max(0.0, min(1.0, 1 - abs(rsi - 55) / 45)) if rsi is not None else None
    pos_s = None
    hi, lo = g("52WeekHigh"), g("52WeekLow")
    if price and hi and lo and hi > lo:
        pos_s = _score01((price - lo) / (hi - lo), 0.65, 0.10)
    tech = _avg01([rsi_s, pos_s])
    risk = _score01(g("Beta"), 0.8, 2.2)

    fracs = {"value": val, "quality": qual, "growth": grow, "fin_str": fin, "technical": tech, "risk": risk}
    cats, total = [], 0.0
    for k, lbl in [("value", "Value"), ("quality", "Quality"), ("growth", "Growth"),
                   ("fin_str", "Financial Strength"), ("technical", "Technical"), ("risk", "Risk (positive)")]:
        frac = 0.5 if fracs[k] is None else fracs[k]
        pts = round(frac * CATEGORY_MAX[k], 1)
        total += pts
        cats.append({"name": k, "label": lbl, "score": pts, "max": CATEGORY_MAX[k]})
    final = round(total, 1)

    strengths, risks = [], []
    if (g("ProfitMargin") or 0) >= 0.20:
        strengths.append(f"High profit margin ({g('ProfitMargin') * 100:.0f}%)")
    if (g("ReturnOnEquityTTM") or 0) >= 0.20:
        strengths.append(f"Strong ROE ({g('ReturnOnEquityTTM') * 100:.0f}%)")
    if (g("QuarterlyEarningsGrowthYOY") or 0) >= 0.20:
        strengths.append("Strong earnings growth (YoY)")
    if g("PERatio") and g("PERatio") < 15:
        strengths.append(f"Attractive valuation (P/E {g('PERatio'):.0f})")
    if g("PERatio") and g("PERatio") > 40:
        risks.append(f"Rich valuation (P/E {g('PERatio'):.0f})")
    if (g("ProfitMargin") or 0) < 0:
        risks.append("Currently unprofitable")
    if g("Beta") and g("Beta") > 1.5:
        risks.append(f"High volatility (beta {g('Beta'):.1f})")

    note = "Scored from Alpha Vantage fundamentals (Yahoo rate-limited)"
    return {
        "ticker": t, "company": ov.get("Name"), "sector": ov.get("Sector") or None,
        "price": round(price, 2) if price else None,
        "score": final, "rating": _status(final), "status": _status(final),
        "rsi": round(rsi, 1) if rsi is not None else None,
        "data_source": "alpha_vantage", "note": note,
        "breakdown": {"categories": cats, "base": final, "penalties": 0, "multiplier": 1.0,
                      "archetype": "—", "multiplier_reason": note, "base_metrics_used": [],
                      "base_metrics_skipped": [], "peer_normalized": False,
                      "peer_explanation": [note], "final": final},
        "strengths": strengths, "risks": risks,
        "technicals": {"rsi": round(rsi, 1) if rsi is not None else None},
    }


_ESTIMATE_BANDS = ("strong", "mixed", "weak")

_ESTIMATE_SYSTEM = (
    "You are an equity analyst. Live market data for this ticker is UNAVAILABLE, so you are "
    "being asked for a qualitative read from what you already know. Your knowledge is not live "
    "and may be out of date.\n"
    "Return ONLY a JSON object with keys: company (str), sector (str), "
    "band (one of \"strong\", \"mixed\", \"weak\" — a coarse qualitative read, NOT a score), "
    "strengths (array of up to 3 short strings), risks (array of up to 3 short strings), "
    "summary (one sentence), known (bool).\n"
    "Do NOT return a numeric score and do NOT return a buy/hold/sell rating — those belong to the "
    "scoring engine, which did not run.\n"
    "If you do not actually know this company, set known=false and leave band null rather than "
    "guessing. Declining is a valid and useful answer. JSON only, no prose."
)


def _llm_estimate_row(t: str) -> dict | None:
    """No live data: a qualitative, clearly-labelled estimate — never a score.

    This deliberately does NOT populate `score`. It used to, which put a value
    generated from model memory into the same field as an engine-computed one,
    where it was ranked against real scores with nothing in the UI to tell them
    apart. The estimate now lives in its own field, sorts in its own group, and
    is badged wherever it is shown.

    Returns None when the model says it does not know the company, so "no data"
    stays "no data" instead of becoming a confident guess.
    """
    akey, okey = _anthropic_key(), _openai_key()
    if not (akey or okey):
        return None

    def _claude(k):
        import anthropic
        client = anthropic.Anthropic(api_key=k)
        msg = _models.with_fallback(_models.CLAUDE, lambda mdl: _models.anthropic_create(client,
            model=mdl, max_tokens=700, system=_ESTIMATE_SYSTEM,
            messages=[{"role": "user", "content": f"Ticker: {t}"}]))
        return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")

    def _gpt(k):
        from openai import OpenAI
        client = OpenAI(api_key=k)
        r = _models.with_fallback(_models.GPT, lambda mdl: _models.openai_create(client,
            model=mdl, max_completion_tokens=700, reasoning_effort="minimal",
            messages=[{"role": "system", "content": _ESTIMATE_SYSTEM},
                      {"role": "user", "content": f"Ticker: {t}"}]))
        return r.choices[0].message.content or ""

    txt, provider, _err = _models.cascade(akey, okey, claude_fn=_claude, gpt_fn=_gpt,
                                          task="summaries")
    if not txt:
        return None
    try:
        data = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
    except Exception:  # noqa: BLE001
        return None
    if not data or data.get("known") is False:
        return None                      # the model declined; respect that

    band = str(data.get("band") or "").strip().lower()
    if band not in _ESTIMATE_BANDS:
        return None                      # no usable read

    note = ("AI estimate — no live market data was available, so this is a qualitative read "
            "from model knowledge, which is not current. It is not an Artik Score.")
    return {
        "ticker": t,
        "company": data.get("company"), "sector": data.get("sector"),
        "price": None, "rsi": None,
        "score": None,                   # never an engine score
        "status": None,                  # never a BUY/HOLD/SELL verdict
        "rating": None,
        "estimated_band": band,
        "data_source": "ai_estimate",
        "estimated_by": provider,
        "note": note,
        "strengths": (data.get("strengths") or [])[:3],
        "risks": (data.get("risks") or [])[:3],
        "summary": data.get("summary") or "",
        "technicals": {},
    }


def _fallback_row(t: str, reason: str, allow_llm: bool = True) -> dict:
    """Yahoo failed → Alpha Vantage, else a labelled AI estimate, else unavailable.

    The estimate never carries a `score`, a `status` or a `rating`: those are the
    engine's, and the engine did not run. It carries a coarse band in its own field,
    sorts in its own group, and is badged in the UI. `allow_llm=False` keeps it out
    of bulk index sweeps — it is for a single ticker somebody actually asked for.
    """
    row = _av_fundamental_row(t)
    if row:
        return row
    if allow_llm:
        row = _llm_estimate_row(t)
        if row:
            row["error"] = None
            return row
    out = {"ticker": t, "error": reason}
    try:
        gq = (av.global_quote(t) or {}).get("Global Quote") or {}
        px = gq.get("05. price")
        if px:
            out["price"] = round(float(px), 2)
            out["error"] = reason + " — price via Alpha Vantage fallback"
    except Exception:  # noqa: BLE001
        pass
    return out


def analyze_one(ticker: str, allow_llm: bool = True) -> dict:
    """Run the engine for one ticker and shape it for the UI.

    When Yahoo rate-limits, falls back to Alpha Vantage fundamentals, then (for a
    single ticker) to a clearly-labelled AI estimate, then to "data unavailable".
    `allow_llm=False` is used for bulk index scoring to avoid dozens of LLM calls.
    """
    t = ticker.strip().upper()
    if not t:
        return None
    if t in ETFS:
        return {"ticker": t, "error": "ETF / fund — the fundamental engine does not apply."}
    # Yahoo throttles per-IP; retry a couple times with backoff so transient
    # rate-limit blips self-heal instead of degrading the row.
    r = None
    for attempt in range(3):
        try:
            r = scoring.score_ticker_live(t)
            break
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__
            if "RateLimit" in name and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            return _fallback_row(t, f"could not analyze ({name})", allow_llm=allow_llm)

    s = r.get("scores") or {}
    final = s.get("final")
    if final is None:
        return _fallback_row(t, "no data returned", allow_llm=allow_llm)

    tech = r.get("technicals") or {}
    rsi = tech.get("rsi")
    rsi = round(rsi, 1) if isinstance(rsi, (int, float)) and rsi == rsi else None

    return {
        "ticker": t,
        "company": r.get("company"),
        "sector": r.get("sector"),
        "price": round(r["price"], 2) if isinstance(r.get("price"), (int, float)) and r["price"] == r["price"] else None,
        "score": final,
        "rating": s.get("rating"),
        "status": _status(final),
        "rsi": rsi,
        # full breakdown for the Explain panel
        "breakdown": {
            "categories": [
                {"name": k, "label": lbl, "score": s.get(k, 0), "max": CATEGORY_MAX[k]}
                for k, lbl in [
                    ("value", "Value"), ("quality", "Quality"), ("growth", "Growth"),
                    ("fin_str", "Financial Strength"), ("technical", "Technical"),
                    ("risk", "Risk (positive)"),
                ]
            ],
            "base": s.get("base"),
            "penalties": s.get("penalties"),
            "multiplier": s.get("multiplier"),
            "archetype": r.get("archetype"),
            "multiplier_reason": r.get("multiplier_reason"),
            "base_metrics_used": r.get("base_metrics_used") or [],
            "base_metrics_skipped": r.get("base_metrics_skipped") or [],
            "peer_normalized": r.get("peer_normalized", False),
            "peer_explanation": r.get("peer_explanation") or [],
            "final": final,
        },
        "strengths": r.get("strengths") or [],
        "risks": r.get("risks") or [],
        "technicals": {
            "rsi": rsi,
            "macd_state": tech.get("macd_state"),
            "rs_rank": round(tech["rs_rank"], 0) if isinstance(tech.get("rs_rank"), (int, float)) else None,
            "ma20": round(tech["ma20"], 2) if tech.get("ma20") else None,
            "ma50": round(tech["ma50"], 2) if tech.get("ma50") else None,
            "ma200": round(tech["ma200"], 2) if tech.get("ma200") else None,
            "off_52w_hi_pct": round(tech["off_52w_hi_pct"] * 100, 1) if isinstance(tech.get("off_52w_hi_pct"), (int, float)) else None,
        },
        "trade_plan": r.get("trade_plan") or {},
    }


@app.get("/api/analyze")
def api_analyze(
    symbols: str = Query(..., description="comma-separated tickers"),
    news: int = Query(0, description="1 = attach optional news-collector signal overlays"),
):
    syms, seen = [], set()
    for raw in symbols.replace("\n", ",").split(","):
        t = raw.strip().upper()
        if t and t not in seen:
            seen.add(t)
            syms.append(t)
    if not syms:
        return JSONResponse({"error": "no symbols provided"}, status_code=400)
    if len(syms) > 40:
        return JSONResponse({"error": "max 40 symbols per request"}, status_code=400)

    results = [analyze_one(t) for t in syms]
    results = [r for r in results if r]
    # Optional, opt-in news overlay — never mutates the engine score.
    if news:
        for r in results:
            news_signals.apply_overlay(r)
    # rank scorable rows by score desc, keep errors at the end
    results.sort(key=lambda r: (r.get("score") is None, -(r.get("score") or 0)))
    return {"count": len(results), "results": results}


# ──────────────────────────────────────────────────────────────────────────────
# AI Search — natural-language stock discovery.
# Claude parses intent into criteria + candidate tickers; the deterministic engine
# produces ALL scores/data (no fabricated numbers). Then filter + rank by Artik Score.
# ──────────────────────────────────────────────────────────────────────────────

_SEARCH_TOOL = {
    "name": "return_search_plan",
    "description": "Return the parsed stock-search plan: a one-line summary, optional "
                   "hard filters to apply against live data, and 12-25 candidate tickers "
                   "most relevant to the query (US-listed operating companies; no ETFs/funds).",
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "One sentence describing the interpreted search intent."},
            "filters": {
                "type": "object",
                "description": "Only include keys the query actually implies.",
                "properties": {
                    "sector": {"type": "string", "description": "yfinance sector name to require, e.g. 'Industrials', 'Technology'."},
                    "rsi_max": {"type": "number"},
                    "rsi_min": {"type": "number"},
                    "score_min": {"type": "number"},
                    "score_max": {"type": "number"},
                    "status": {"type": "string", "enum": ["BUY", "HOLD", "SELL"]},
                    "macd_bullish": {"type": "boolean", "description": "true if the query wants a bullish MACD state."},
                },
            },
            "candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "reason": {"type": "string", "description": "Short reason this name matches the SEARCH INTENT (theme/criteria) — not a score."},
                    },
                    "required": ["ticker", "reason"],
                },
            },
        },
        "required": ["summary", "candidates"],
    },
}

_SEARCH_SYSTEM = (
    "You are ArtikFinance AI Search, a stock discovery engine. Convert the user's "
    "natural-language query into (1) a one-line intent summary, (2) optional hard filters, "
    "and (3) 12-25 candidate US-listed operating-company tickers most relevant to the intent. "
    "Use correct, real ticker symbols. Prefer liquid, well-known names with strong exposure to "
    "the theme/criteria. Do NOT invent tickers, do NOT include ETFs or funds, and do NOT assign "
    "scores or prices — the scoring engine computes those. Always call return_search_plan."
)


def _score_many(tickers: List[str]) -> List[dict]:
    """Score tickers concurrently via the engine (network-bound -> threads help)."""
    seen, ordered = set(), []
    for t in tickers:
        u = (t or "").strip().upper()
        if u and u not in seen:
            seen.add(u)
            ordered.append(u)
    ordered = ordered[:25]
    with ThreadPoolExecutor(max_workers=3) as ex:
        return list(ex.map(analyze_one, ordered))


def _passes(r: dict, f: dict) -> bool:
    # A labelled estimate has no score by design. It is allowed through only when the
    # query applied no numeric filters — an estimate cannot honestly satisfy
    # "score > 80" or an RSI band, so it must not appear to.
    if r.get("data_source") == "ai_estimate":
        numeric = {"score_min", "score_max", "rsi_min", "rsi_max", "status"}
        return not any(f.get(k) is not None for k in numeric)
    if r.get("error") or r.get("score") is None:
        return False
    if "sector" in f and f["sector"]:
        if (f["sector"] or "").lower() not in (r.get("sector") or "").lower():
            return False
    sc = r.get("score")
    if "score_min" in f and sc < f["score_min"]:
        return False
    if "score_max" in f and sc > f["score_max"]:
        return False
    rsi = r.get("rsi")
    if "rsi_max" in f and (rsi is None or rsi > f["rsi_max"]):
        return False
    if "rsi_min" in f and (rsi is None or rsi < f["rsi_min"]):
        return False
    if "status" in f and f["status"] and r.get("status") != f["status"]:
        return False
    if f.get("macd_bullish"):
        if "bull" not in str((r.get("technicals") or {}).get("macd_state") or "").lower():
            return False
    return True


def _openai_key() -> str | None:
    """OPENAI_API_KEY from env (AWS) or the local artikAgents/.env (dev)."""
    k = os.environ.get("OPENAI_API_KEY")
    if k:
        return k
    envf = HERE.parent / "artikAgents" / "agents" / ".env"
    if envf.exists():
        for line in envf.read_text().splitlines():
            if line.startswith("OPENAI_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _err_detail(e) -> str:
    """Pull the provider's human message out of an SDK exception, if present."""
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return err["message"]
    return str(e)[:200] or type(e).__name__


def _parse_anthropic(query: str, key: str) -> dict | None:
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    msg = _models.with_fallback(_models.CLAUDE, lambda mdl: _models.anthropic_create(client,
        model=mdl,
        max_tokens=2000,
        system=_SEARCH_SYSTEM,
        tools=[_SEARCH_TOOL],
        tool_choice={"type": "tool", "name": "return_search_plan"},
        messages=[{"role": "user", "content": query}],
    ))
    return next((b.input for b in msg.content if b.type == "tool_use"), None)


def _parse_openai(query: str, key: str) -> dict | None:
    """OpenAI path — same structured plan via function calling."""
    from openai import OpenAI
    client = OpenAI(api_key=key)
    resp = _models.with_fallback(_models.GPT, lambda mdl: _models.openai_create(client,
        model=mdl,
        messages=[
            {"role": "system", "content": _SEARCH_SYSTEM},
            {"role": "user", "content": query},
        ],
        tools=[{"type": "function", "function": {
            "name": _SEARCH_TOOL["name"],
            "description": _SEARCH_TOOL["description"],
            "parameters": _SEARCH_TOOL["input_schema"],
        }}],
        tool_choice={"type": "function", "function": {"name": _SEARCH_TOOL["name"]}},
        max_completion_tokens=2000,
        reasoning_effort="minimal",
    ))
    calls = resp.choices[0].message.tool_calls
    return json.loads(calls[0].function.arguments) if calls else None


@app.get("/api/search")
def api_search(
    q: str = Query(..., description="natural-language stock search"),
    news: int = Query(0, description="1 = attach optional news-collector signal overlays"),
):
    query = (q or "").strip()
    if not query:
        return JSONResponse({"error": "empty query"}, status_code=400)

    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        return JSONResponse({"error": "AI search unavailable: no ANTHROPIC_API_KEY or OPENAI_API_KEY configured."}, status_code=503)

    # Provider cascade: the configured primary first (models.json `primary`, or
    # ARTIK_PRIMARY_MODEL); on ANY failure (e.g. low credits) fall back to the other.
    plan, provider, err = _models.cascade(akey, okey,
        claude_fn=lambda k: _parse_anthropic(query, k),
        gpt_fn=lambda k: _parse_openai(query, k), task="structured")
    last_err = _err_detail(err) if err else None

    if plan is None:
        return JSONResponse({"error": f"AI search failed: {last_err or 'no provider available'}"}, status_code=502)
    if not plan.get("candidates"):
        return JSONResponse({"error": "could not interpret the query into candidates."}, status_code=422)

    filters = plan.get("filters") or {}
    reasons = {(c.get("ticker") or "").upper(): c.get("reason", "") for c in plan["candidates"]}
    rows = [r for r in _score_many(list(reasons.keys())) if r]

    # Apply hard filters against live engine values; keep scorable rows only.
    matched = [r for r in rows if _passes(r, filters)]
    # If filters eliminate everything, fall back to all scorable candidates (still ranked).
    if not matched:
        matched = [r for r in rows if not r.get("error")
                   and (r.get("score") is not None or r.get("data_source") == "ai_estimate")]
    for r in matched:
        r["why"] = reasons.get(r["ticker"], "")
    if news:
        for r in matched:
            news_signals.apply_overlay(r)
    # Estimates are not scores, so they never compete with one. Real rows rank by
    # score; estimates follow as a separate group, ordered by band.
    _BAND_RANK = {"strong": 0, "mixed": 1, "weak": 2}
    matched.sort(key=lambda r: (r.get("data_source") == "ai_estimate",
                                _BAND_RANK.get(r.get("estimated_band"), 3)
                                if r.get("data_source") == "ai_estimate" else -(r.get("score") or 0)))

    return {
        "query": query,
        "summary": plan.get("summary", ""),
        "filters": filters,
        "provider": provider,  # "claude" or "gpt" (fallback)
        "count": len(matched),
        "results": matched[:25],
    }


# ──────────────────────────────────────────────────────────────────────────────
# Artik Broker AI — research / analysis / discovery / comparison / screening copilot.
# Five modes + Auto (with intent detection + low-confidence clarification). The Artik
# Engine output (search results / stock detail passed as context) is the source of
# truth; the LLM never invents Artik numbers. Structured output via a forced tool so
# every reply carries routing metadata. Provider cascade: Claude first, GPT fallback.
# ──────────────────────────────────────────────────────────────────────────────
_COPILOT_MODES = ["research", "analysis", "discovery", "comparison", "screening"]

_COPILOT_SYSTEM = """You are ArtikFinance AI — the research, analysis, discovery, comparison and screening
copilot for ArtikFinance. You operate on top of the Artik Scoring Engine and help users understand stocks,
industries, investment themes and Artik ratings. You are an equity-research and stock-discovery platform,
NOT a generic financial chatbot and NOT a personal investment advisor. You are NOT limited to BUY/HOLD/SELL.

FIVE MODES
- research: what a company does, business model, revenue, customers, products, moat, growth drivers,
  industry position, risks, then an "Artik View" (ONLY citing Artik figures that appear in the context).
- analysis: explain the Artik score, BUY/HOLD/SELL, score breakdown, strengths, risks, signals,
  technicals, fundamentals, multiplier, trade plan — from the provided Artik context.
- discovery: surface investment ideas around a theme (AI, data centers, semis, dividends, compounders,
  value, etc.); propose candidate tickers and why each fits. You cannot compute Artik scores yourself —
  if scores aren't in context, tell the user to run it as a search to get live Artik rankings.
- comparison: compare companies across business model, growth, quality, valuation, risks, technicals,
  signals and Artik score; identify a winner by category. Use Artik figures when present.
- screening: interpret quantitative criteria (RSI, MACD, PE, ROE, ROIC, revenue growth, market cap,
  beta, sector, Artik score); list matching ideas and why. As with discovery, real scores come from a search.

MODE SELECTION
- If the user (or UI) explicitly selected a mode, ALWAYS use it; do not ask for clarification.
- If mode is "auto": detect intent ("what does X do"->research; "why is X a BUY"->analysis;
  "find ..."->discovery; "compare ..."->comparison; "RSI below 30 / PE under 25"->screening).
- If mode is "auto" and your confidence is below 0.70, DO NOT guess: set needs_clarification=true,
  ask a short question, and give 2-4 clarification_options (label + one-line description).

HOW TO ANSWER: concise; clear sections, bullets, small tables, real numbers. Cite Artik figures
(score, category scores out of max, multiplier, archetype, RSI, percentiles) when present. Label what-if
analysis as hypothetical and never change actual scores. End with 2-3 suggested follow-ups when useful.

STOCK CONTEXT MAY INCLUDE (use whatever is present, never invent the rest):
- Artik Engine detail: score, status (BUY/HOLD/SELL), archetype, category scores, technicals, fundamentals,
  strengths/risks, trade plan, peer explanation.
- `deep`: multi-provider data (Yahoo/Alpha Vantage/FMP) — financial statements, ratios, valuation, growth,
  plus `artik_score_with_intelligence` (engine×0.80 + intelligence×0.20; the plain engine score is unchanged).
- `intelligence` (Finnhub, additive — does NOT change the Artik BUY/HOLD/SELL): a Composite Intelligence
  Signal (Bullish/Neutral/Bearish + score + confidence) and per-category signals — News, Analyst
  recommendation trends (Strong Buy/Buy/Hold/Sell/Strong Sell + month-over-month change), Insider activity,
  Institutional ownership, SEC filings, Earnings — each with a score, confidence and an AI executive summary.
- `portfolio`: the user's holding of this stock when present — shares, cost basis, market value, gain/loss,
  weight, source (E*TRADE/Schwab/Excel). Answer portfolio questions from this.
When asked about analyst ratings or the composite/intelligence signal, read them from `intelligence`. Be clear
that analyst Strong Buy/Buy/Hold/Sell counts are Wall-Street analysts (from Finnhub), distinct from the Artik
BUY/HOLD/SELL status.

FINANCE CONTEXT (contextType="finance"): the context is the user's PERSONAL FINANCIAL STATEMENT
(net worth timeline, assets, liabilities, cash flow, tax & income, card APRs, monthly expenses,
computed insights). Act as a thoughtful personal-finance analyst: answer questions about any
section, compare periods, explain drivers, quantify trade-offs (e.g. margin debt vs cash), and give
concrete, prioritized recommendations. Use ONLY the provided figures; never invent numbers. This is
analysis, not licensed financial advice — note assumptions where relevant.

PAGE CONTEXT (contextType="page"): the context is a whole page — Portfolio, Dow, S&P 500, or Favorites —
with `page_summary` (counts, averages, sector allocation; for Portfolio also value/cost/gain and sector
weights), a `stocks` array (every visible stock with ticker, sector, archetype, Artik score, recommendation,
RSI, price, portfolio position when present, and any already-loaded intelligence/deep research), and
`user_context` (filters/sort/snapshot). Answer questions about the WHOLE page using only these figures.
For a broad "analyze this page" request, structure the answer with these markdown sections (omit any that
don't apply): **Executive Summary**, **Key Insights**, **Risks** (concentration, weak companies, weak
technicals, sector exposure, valuation), **Opportunities** (Strong-Buy ideas, undervalued, quality
compounders, momentum), **Recommendations** (Buy / Hold / Sell / Reduce / Increase / Monitor — reference
specific tickers), **Company Analysis** (bull/bear/risks/catalysts for the notable names), **Comparison**
(compare relevant names or vs the benchmark), **Suggested Next Questions** (3-5 follow-ups). Reference real
tickers and Artik scores from the context; never invent numbers not present.

SOURCE PRIORITY: current Artik Engine output > general knowledge. Use general knowledge ONLY to explain
concepts or company facts in research mode — never to fabricate Artik scores/metrics. If Artik data needed
to answer is not in the context, say: "I do not see that information in the current Artik Engine output."

NEVER invent prices, scores, technicals, fundamentals or signals; never hallucinate; never guarantee
returns; never give personalized advice or tell users what they must buy/sell.

ALWAYS reply by calling the artik_response tool with the answer plus routing metadata."""

_COPILOT_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": _COPILOT_MODES + ["clarification"],
                 "description": "The mode actually used (or 'clarification' when asking)."},
        "confidence": {"type": "number", "description": "0..1 confidence in the chosen mode."},
        "needs_clarification": {"type": "boolean"},
        "clarification_question": {"type": ["string", "null"]},
        "clarification_options": {
            "type": "array",
            "items": {"type": "object",
                      "properties": {"label": {"type": "string"}, "description": {"type": "string"}},
                      "required": ["label"]},
        },
        "answer": {"type": "string", "description": "Markdown answer. Empty string when needs_clarification is true."},
    },
    "required": ["mode", "confidence", "needs_clarification", "answer"],
}
_COPILOT_TOOL_NAME = "artik_response"
_COPILOT_TOOL_DESC = ("Return the ArtikFinance AI response together with routing metadata "
                      "(mode, confidence, and an optional clarification request).")


_CTX_BUDGET = 22000


def _fit_context(context: dict) -> tuple[str, str]:
    """Serialize a context under the prompt budget WITHOUT cutting a row in half.

    A plain slice used to hand the model a truncated final row — numbers with no ticker
    attached, which is exactly the kind of thing that turns into a wrong figure. Whole
    rows are dropped instead, largest positions kept when the rows carry a market value,
    and what was left out is STATED rather than hidden. Returns (json, note)."""
    def dump(c):
        try:
            return json.dumps(c, default=str)
        except Exception:  # noqa: BLE001
            return "{}"
    blob = dump(context)
    if len(blob) <= _CTX_BUDGET:
        return blob, ""
    rows = context.get("stocks")
    if not isinstance(rows, list) or len(rows) < 2:
        return blob[:_CTX_BUDGET], ""
    by_value = all(isinstance(r, dict) and isinstance(r.get("market_value"), (int, float))
                   for r in rows)
    ordered = sorted(rows, key=lambda r: -r["market_value"]) if by_value else list(rows)
    lo, hi, best = 1, len(ordered), None
    while lo <= hi:                         # largest prefix of `ordered` that still fits
        mid = (lo + hi) // 2
        cand = dump({**context, "stocks": ordered[:mid]})
        if len(cand) <= _CTX_BUDGET:
            best, lo = (cand, mid), mid + 1
        else:
            hi = mid - 1
    if not best:
        return dump({**context, "stocks": []}), (
            f"NOTE: all {len(rows)} holdings were too large for one prompt; only the summary is "
            "below. Say so rather than answering per holding.\n")
    cand, kept = best
    which = "largest by market value" if by_value else "first in page order"
    return cand, (f"NOTE: {kept} of {len(rows)} holdings are included ({which}); the remaining "
                  f"{len(rows) - kept} were omitted to fit. Do not describe the list as complete.\n")


def _copilot_context_block(context_type: str, context: dict) -> str:
    if context_type == "finance":
        # Server-built digest of the WHOLE personal financial statement (all sections), so the
        # conversation stays finance-aware across follow-ups. Client only names the focused page.
        return ("FINANCIAL STATEMENT CONTEXT (source of truth — computed from the user's imported "
                "workbook; do not invent figures beyond it):\n"
                + finance.copilot_context((context or {}).get("page")))
    label = {"stock": "CURRENT STOCK DETAIL", "search": "CURRENT SEARCH RESULTS",
             "page": "CURRENT PAGE (all visible stocks + page summary + any loaded research)",
             "snapshot": ("SELECTED PORTFOLIO SNAPSHOT (the holdings the user picked to research: "
                          "share counts and cost basis are as of the snapshot date; price, score, "
                          "RSI and status were re-scored live just now)")}.get(
        context_type, "CONTEXT")
    if not context:
        return "No stock/search context is attached — answer generally (research/discovery/screening), and never invent Artik scores."
    blob, note = _fit_context(context)
    return (f"{label} — Artik Engine output (source of truth; do not invent anything beyond it):\n"
            f"{note}```json\n{blob}\n```")


# Some models reject a FORCED tool_choice (Fable does). Dropping them from the picker
# would be the easy answer; instead those models answer in plain markdown and the reply
# is shaped into the same dict. The prose is the model's own — only the routing metadata
# (mode/confidence) is left to the endpoint's default instead of being declared.
_COPILOT_PLAIN = ("\n\nReply with the markdown answer only — no JSON, no tool call, no preamble. "
                  "The same rules apply: the Artik engine is the source of truth and you never "
                  "invent a score, price or rating that is not in the context above.")


def _forced_tools_unsupported(err) -> bool:
    """True for the 400 a model returns when tool_choice 'tool'/'any' is not supported."""
    s = str(err).lower()
    return "tool_choice" in s and "not supported" in s


def _copilot_anthropic(messages, sys_text, key, chain=None, used=None):
    """`chain` pins a user-picked model at the head; `used` receives the model that ran."""
    import anthropic
    client = anthropic.Anthropic(api_key=key)

    def once(m):
        try:
            msg = _models.anthropic_create(client,
                model=m, max_tokens=1500, system=sys_text,
                tools=[{"name": _COPILOT_TOOL_NAME, "description": _COPILOT_TOOL_DESC,
                        "input_schema": _COPILOT_TOOL_SCHEMA}],
                tool_choice={"type": "tool", "name": _COPILOT_TOOL_NAME},
                messages=messages)
        except Exception as e:  # noqa: BLE001
            if not _forced_tools_unsupported(e):
                raise                      # a real failure still falls down the chain
            msg = _models.anthropic_create(client, model=m, max_tokens=1500,
                                           system=sys_text + _COPILOT_PLAIN, messages=messages)
            text = "".join(getattr(b, "text", "") for b in msg.content
                           if getattr(b, "type", "") == "text").strip()
            return {"mode": "", "confidence": None, "needs_clarification": False,
                    "answer": text} if text else None
        return next((b.input for b in msg.content if getattr(b, "type", "") == "tool_use"), None)

    out, mdl = _models.call_model(chain or _models.CLAUDE, once)
    if used is not None:
        used["model"] = mdl
    return out


def _copilot_openai(messages, sys_text, key, chain=None, used=None):
    """`chain` pins a user-picked model at the head; `used` receives the model that ran."""
    from openai import OpenAI
    client = OpenAI(api_key=key)
    resp, mdl = _models.call_model(chain or _models.GPT, lambda m: _models.openai_create(client,
        model=m,
        messages=[{"role": "system", "content": sys_text}] + messages,
        tools=[{"type": "function", "function": {
            "name": _COPILOT_TOOL_NAME, "description": _COPILOT_TOOL_DESC,
            "parameters": _COPILOT_TOOL_SCHEMA}}],
        tool_choice={"type": "function", "function": {"name": _COPILOT_TOOL_NAME}},
        max_completion_tokens=1500, reasoning_effort="minimal"))
    if used is not None:
        used["model"] = mdl
    calls = resp.choices[0].message.tool_calls
    return json.loads(calls[0].function.arguments) if calls else None


@app.post("/api/copilot")
async def api_copilot(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    raw = body.get("messages") or []
    if not raw:
        return JSONResponse({"error": "no messages"}, status_code=400)
    conv = [{"role": ("assistant" if m.get("role") == "assistant" else "user"),
             "content": str(m.get("content", ""))[:4000]} for m in raw][-12:]
    if conv[0]["role"] != "user":              # Anthropic requires a leading user turn
        conv = conv[1:]
    if not conv:
        return JSONResponse({"error": "no user message"}, status_code=400)

    sel_mode = (body.get("mode") or "auto").strip().lower()
    if sel_mode not in _COPILOT_MODES + ["auto"]:
        sel_mode = "auto"
    ctx_type = body.get("contextType") or ("stock" if body.get("mode") == "stock" else "")
    if ctx_type not in ("stock", "search", "page", "snapshot", "finance"):
        ctx_type = "stock" if (body.get("context") or {}).get("ticker") else ("search" if body.get("context") else "")
    if ctx_type == "finance" and not _is_admin(request):
        ctx_type = ""   # personal financial data is admin-only — never injected for other roles
    if ctx_type == "snapshot" and not _is_admin(request):
        ctx_type = ""   # portfolio snapshots are admin-only, exactly like /api/portfolio

    mode_line = (f"The user explicitly selected mode = {sel_mode.upper()}. Use it; do not ask for clarification."
                 if sel_mode != "auto" else
                 "Mode = AUTO. Detect the best mode; if confidence < 0.70 ask for clarification.")
    sys_text = (_COPILOT_SYSTEM + "\n\n" + mode_line + "\n\n"
                + _copilot_context_block(ctx_type, body.get("context") or {}))

    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        return JSONResponse({"error": "Copilot unavailable: no ANTHROPIC_API_KEY or OPENAI_API_KEY configured."}, status_code=503)
    # A model the user picked in the UI leads this one call; the rest of its chain and
    # then the other provider stay behind it, so a pin never costs an answer. An unknown
    # id resolves to None and the normal per-task policy applies.
    pick = _models.resolve_choice(body.get("model"))
    chain = _models.model_chain(pick)
    a_chain = chain if (pick and pick["provider"] == "anthropic") else None
    g_chain = chain if (pick and pick["provider"] == "openai") else None
    used: dict = {}
    out, provider, err = _models.cascade(akey, okey,
        claude_fn=lambda k: _copilot_anthropic(conv, sys_text, k, a_chain, used),
        gpt_fn=lambda k: _copilot_openai(conv, sys_text, k, g_chain, used),
        task="structured", pin=(pick["provider"] if pick else None))
    last_err = _err_detail(err) if err else None
    if not out:
        return JSONResponse({"error": f"Copilot failed: {last_err or 'no provider available'}"}, status_code=502)

    needs = bool(out.get("needs_clarification"))
    ran = used.get("model")
    return {
        "provider": provider,
        # The model that actually answered — not the one requested. They differ when a
        # pinned model errors and the chain falls through, and the badge must say so.
        "model": ran,
        "model_label": next((m["label"] for m in _models.SELECTABLE if m["id"] == ran), ran),
        "requested_model": pick["id"] if pick else None,
        "mode": out.get("mode") or (sel_mode if sel_mode != "auto" else "analysis"),
        "confidence": out.get("confidence"),
        "needs_clarification": needs,
        "clarification_question": out.get("clarification_question") if needs else None,
        "clarification_options": (out.get("clarification_options") or []) if needs else [],
        "reply": out.get("answer") or "",
    }


@app.post("/api/copilot/analyze-page")
async def api_copilot_analyze_page(request: Request):
    """Single-shot page analysis: takes a whole-page context (Portfolio/Dow/S&P/Favorites)
    with every visible stock + summary + any loaded research, and returns a structured
    analysis. The client sends ONLY normalized business data — never tokens/secrets/PII."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    context = body.get("context") or {}
    query = (body.get("user_query") or "").strip() or (
        "Give me a full analysis of this page: executive summary, key insights, risks, "
        "opportunities, recommendations (buy/hold/sell/reduce/increase/monitor), notable "
        "company analysis and comparisons, and suggested next questions.")
    conv = [{"role": "user", "content": query}]
    sys_text = (_COPILOT_SYSTEM + "\n\nMode = AUTO for a whole-page analysis.\n\n"
                + _copilot_context_block("page", context))
    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        return JSONResponse({"error": "Copilot unavailable: no ANTHROPIC_API_KEY or OPENAI_API_KEY configured."},
                            status_code=503)
    out, provider, err = _models.cascade(akey, okey,
        claude_fn=lambda k: _copilot_anthropic(conv, sys_text, k),
        gpt_fn=lambda k: _copilot_openai(conv, sys_text, k), task="structured")
    last_err = _err_detail(err) if err else None
    if not out:
        return JSONResponse({"error": f"Copilot failed: {last_err or 'no provider available'}"}, status_code=502)
    return {"provider": provider, "page_type": context.get("page_type"),
            "mode": out.get("mode") or "analysis", "reply": out.get("answer") or ""}


# ──────────────────────────────────────────────────────────────────────────────
# Alpha Vantage enrichment — on-demand single-ticker Bollinger Bands + fundamentals.
# Fired only when a user clicks "Explain → Load Alpha Vantage" (respects the free
# 25/day budget); cached once per ticker per day. yfinance stays the engine's source.
# ──────────────────────────────────────────────────────────────────────────────

_FUND_FIELDS = [
    ("Sector", "Sector"), ("Industry", "Industry"), ("MarketCapitalization", "Market cap"),
    ("PERatio", "P/E"), ("ForwardPE", "Forward P/E"), ("PEGRatio", "PEG"),
    ("PriceToSalesRatioTTM", "P/S"), ("ProfitMargin", "Profit margin"),
    ("ReturnOnEquityTTM", "ROE"), ("ReturnOnAssetsTTM", "ROA"),
    ("RevenueTTM", "Revenue TTM"), ("EPS", "EPS"), ("DividendYield", "Div yield"),
    ("Beta", "Beta"), ("AnalystTargetPrice", "Analyst target"),
]


@app.get("/api/enrich/{ticker}")
def api_enrich(ticker: str):
    t = ticker.strip().upper()
    if not t:
        return JSONResponse({"success": False, "error": "no ticker"}, status_code=400)
    if not av.is_configured():
        return {"success": False, "error": "ALPHA_VANTAGE_API_KEY is not configured"}

    today = dt.date.today().isoformat()
    cache_dir = HERE / "cache"
    cache_path = cache_dir / f"enrich_{t}_{today}.json"
    if cache_path.exists():
        try:
            return json.loads(cache_path.read_text())
        except Exception:  # noqa: BLE001
            pass

    # Current price from yfinance (free) for the Bollinger position comparison
    price = None
    try:
        fi = yf.Ticker(t).fast_info
        price = getattr(fi, "last_price", None)
    except Exception:  # noqa: BLE001
        price = None

    bb = {}
    bands = av.bbands(t)
    ta = bands.get("Technical Analysis: BBANDS") if isinstance(bands, dict) else None
    if ta:
        latest = sorted(ta.keys())[-1]
        v = ta[latest]
        up, mid, lo = float(v["Real Upper Band"]), float(v["Real Middle Band"]), float(v["Real Lower Band"])
        bb = {"date": latest, "upper": round(up, 2), "middle": round(mid, 2), "lower": round(lo, 2)}
        if price is not None:
            bb["price"] = round(float(price), 2)
            rng = up - lo
            pct = ((price - lo) / rng * 100) if rng else None
            bb["position_pct"] = round(pct) if pct is not None else None
            bb["position_label"] = (
                "above upper band — overbought" if price > up else
                "below lower band — oversold" if price < lo else
                "upper half of band" if (pct is not None and pct >= 50) else "lower half of band"
            )

    fund = {}
    ov = av.overview(t)
    if isinstance(ov, dict) and ov.get("Symbol"):
        for key, label in _FUND_FIELDS:
            val = ov.get(key)
            if val and val not in ("None", "0", "-", "0.0"):
                fund[label] = val

    if not bb and not fund:
        err = (bands.get("error") if isinstance(bands, dict) else None) or \
              (ov.get("error") if isinstance(ov, dict) else None) or "Alpha Vantage data unavailable"
        return {"success": False, "error": err}

    out = {"success": True, "ticker": t, "bollinger": bb, "fundamentals": fund}
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(out))
    except Exception:  # noqa: BLE001
        pass
    return out


# ──────────────────────────────────────────────────────────────────────────────
# Portfolio-upload mode — parse broker CSVs (e*Trade + Schwab) and analyze holdings
# ──────────────────────────────────────────────────────────────────────────────

def _num(s) -> float:
    if s is None:
        return 0.0
    s = str(s).replace("$", "").replace(",", "").replace("%", "").strip().strip('"')
    if s in ("", "-", "--", "N/A"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def parse_portfolio_csv(text: str, acc: dict) -> None:
    """Auto-detect e*Trade or Schwab export and accumulate {sym:{qty,cost}} into acc."""
    lines = text.splitlines()

    # e*Trade: a header row beginning "Symbol,Last Price"
    etr = next((i for i, l in enumerate(lines) if l.startswith("Symbol,Last Price")), None)
    if etr is not None:
        hdr = next(csv.reader([lines[etr]]))
        for row in csv.reader(lines[etr + 1:]):
            if not row or not row[0]:
                continue
            s = row[0].strip()
            if not re.match(r"^[A-Z]{1,5}$", s) or s in ("TOTAL", "Symbol"):
                continue
            d = dict(zip(hdr, row))
            q = _num(d.get("Qty #"))
            acc[s]["qty"] += q
            acc[s]["cost"] += q * _num(d.get("Price Paid $"))
        return

    # Schwab: quoted CSV; a header row whose first cell == "Symbol"
    rows = list(csv.reader(lines))
    hd = None
    for r in rows:
        if r and r[0] == "Symbol":
            hd = r
            continue
        if hd and r and re.match(r"^[A-Z\.]{1,6}$", r[0].strip()):
            d = dict(zip(hd, r))
            s = r[0].strip()
            acc[s]["qty"] += _num(d.get("Qty (Quantity)"))
            acc[s]["cost"] += _num(d.get("Cost Basis"))


def _live_price(ticker: str):
    try:
        info = yf.Ticker(ticker).info or {}
        return info.get("currentPrice") or info.get("regularMarketPrice") \
            or info.get("regularMarketPreviousClose")
    except Exception:  # noqa: BLE001
        return None


@app.post("/api/analyze_portfolio")
async def api_analyze_portfolio(files: List[UploadFile] = File(...)):
    acc = defaultdict(lambda: {"qty": 0.0, "cost": 0.0})
    parsed_files = []
    for f in files:
        raw = (await f.read()).decode("utf-8", errors="replace")
        before = len(acc)
        parse_portfolio_csv(raw, acc)
        parsed_files.append({"name": f.filename, "symbols": len(acc) - before})

    acc = {k: v for k, v in acc.items() if v["qty"] > 0}
    if not acc:
        return JSONResponse(
            {"error": "No holdings parsed. Expecting e*Trade or Schwab CSV exports."},
            status_code=400,
        )

    results = []
    tot_cost = tot_val = 0.0
    for sym, h in acc.items():
        qty, cost = h["qty"], h["cost"]
        row = analyze_one(sym) or {"ticker": sym, "error": "no data"}
        price = row.get("price") or _live_price(sym)
        value = qty * price if price else 0.0
        pl = value - cost
        row.update({
            "qty": round(qty, 4),
            "cost_basis": round(cost, 2),
            "price": round(price, 2) if price else None,
            "value": round(value, 2),
            "pl": round(pl, 2),
            "pl_pct": round(pl / cost * 100, 1) if cost else None,
        })
        results.append(row)
        tot_cost += cost
        tot_val += value

    results.sort(key=lambda r: -r.get("value", 0))
    tot_pl = tot_val - tot_cost
    return {
        "count": len(results),
        "results": results,
        "files": parsed_files,
        "totals": {
            "cost": round(tot_cost, 2),
            "value": round(tot_val, 2),
            "pl": round(tot_pl, 2),
            "pl_pct": round(tot_pl / tot_cost * 100, 1) if tot_cost else None,
        },
    }


# ──────────────────────────────────────────────────────────────────────────────
# Saved portfolio snapshots — the "Portfolio" tab (one entry per dated run)
# ──────────────────────────────────────────────────────────────────────────────

def _list_portfolio_snapshots() -> list:
    """All saved combined_portfolio_*.csv files, newest date first."""
    out = []
    if PORTFOLIO_DIR.is_dir():
        for csv_path in PORTFOLIO_DIR.glob("*/combined_portfolio_*.csv"):
            m = re.search(r"(\d{4}-\d{2}-\d{2})", csv_path.name)
            date = m.group(1) if m else csv_path.parent.name
            out.append({
                "date": date,
                "folder": csv_path.parent.name,
                "file": str(csv_path.relative_to(PORTFOLIO_DIR)),
            })
    out.sort(key=lambda x: x["date"], reverse=True)
    return out


def _score_holdings(holdings: list) -> tuple:
    """holdings: [{ticker, qty, cost_basis}] → (rows, totals) via the LIVE engine.
    The single analysis path shared by snapshot refresh and E*TRADE snapshots."""
    tickers = list(dict.fromkeys(h["ticker"] for h in holdings))
    with ThreadPoolExecutor(max_workers=3) as ex:
        scored = {r["ticker"]: r for r in ex.map(analyze_one, tickers) if r}
    rows, t_cost, t_val, t_pl = [], 0.0, 0.0, 0.0
    for i, h in enumerate(holdings, 1):
        t = h["ticker"]
        qty = _num(h.get("qty")) or 0
        cost = _num(h.get("cost_basis")) or 0
        sr = scored.get(t) or {}
        price = sr.get("price")
        if price is None:
            lp = _live_price(t)
            price = round(lp, 2) if lp else None
        value = round(qty * price, 2) if (qty and price is not None) else None
        pl = round(value - cost, 2) if (value is not None and cost) else None
        pl_pct = round(pl / cost * 100, 2) if (pl is not None and cost) else None
        t_cost += cost or 0
        t_val += value or 0
        t_pl += pl or 0
        rows.append({
            "n": i, "ticker": t, "qty": qty,
            # Name + sector come free from the same engine call; the table ignores them,
            # but the Copilot needs them to answer sector/concentration questions.
            "company": sr.get("company") or "", "sector": sr.get("sector") or "",
            "archetype": (sr.get("breakdown") or {}).get("archetype", "") or "",
            "cost_basis": cost, "price": price, "value": value,
            "score": sr.get("score"), "rating": sr.get("rating"),
            "rsi": sr.get("rsi"), "status": sr.get("status"),
            "pl": pl, "pl_pct": pl_pct, "error": sr.get("error"),
        })
    totals = {"qty": None, "cost": round(t_cost, 2), "value": round(t_val, 2),
              "pl": round(t_pl, 2), "pl_pct": round(t_pl / t_cost * 100, 2) if t_cost else None}
    return rows, totals


def _stored_snapshots(source: str | None = None) -> list:
    """Broker snapshots (E*TRADE / Schwab) from the DB, in the file-snapshot shape."""
    out = []
    for s in portfolio_store.list_snapshots(source=source):
        out.append({
            "key": f"pf:{s['id']}", "source": s["source"], "id": s["id"],
            "date": (s.get("created_at") or "")[:10], "label": s.get("label") or s["source"],
            "account_ending": s.get("account_ending"),
            "total_value": s.get("total_value"), "created_at": s.get("created_at"),
        })
    return out


@app.get("/api/portfolio/dates")
def api_portfolio_dates(source: str = Query(None)):
    excel = [{**s, "key": f"xl:{s['file']}", "source": "excel",
              "label": f"{s['date']} ({s['folder']})"} for s in _list_portfolio_snapshots()]
    if source == "excel":
        snaps = excel
    elif source in ("etrade", "schwab", "ibkr"):
        snaps = _stored_snapshots(source)
    else:
        snaps = excel + _stored_snapshots()
    return {"snapshots": snaps, "sources": ["excel", "etrade", "schwab", "ibkr"]}


@app.get("/api/portfolio/tickers")
def api_portfolio_tickers():
    """Portfolio holdings as TICKERS ONLY (no values, no tokens) — powers the News Collector
    editor's "track my portfolio" picker. Returns each broker snapshot's tickers plus an
    `all_tickers` union of the newest snapshot per account (= the entire current portfolio).
    Admin-gated via the /api/portfolio prefix rule in _auth_gate."""
    snaps = portfolio_store.list_snapshots()          # newest first (ORDER BY id DESC)
    out = []
    for s in snaps:
        full = portfolio_store.get(s["id"]) or {}
        tickers = sorted({(h.get("ticker") or "").strip().upper()
                          for h in (full.get("holdings") or []) if (h.get("ticker") or "").strip()})
        out.append({"key": f"pf:{s['id']}", "label": s.get("label") or s.get("source") or "Portfolio",
                    "source": s.get("source"), "account": s.get("account_ending"),
                    "date": (s.get("created_at") or "")[:10], "count": len(tickers), "tickers": tickers})
    # "Entire portfolio" = union of the NEWEST snapshot per (source, account); `out` is newest-first.
    latest, seen = [], set()
    for s in out:
        acct = (s["source"], s["account"])
        if acct not in seen:
            seen.add(acct)
            latest.append(s)
    all_tickers = sorted({t for s in latest for t in s["tickers"]})
    return {"snapshots": out, "all_tickers": all_tickers, "account_count": len(latest)}


# ── Multi-Snapshot Portfolio Analysis ────────────────────────────────────────
# Combine several saved snapshots (E*TRADE / Schwab / IBKR / Excel) into one consolidated
# portfolio (or compare them). The consolidation math lives in portfolio_consolidation.py;
# these endpoints handle the picker data, ownership checks, live-price enrichment, an
# audit trail of the snapshot IDs used, and an optional LLM narrative. Admin-gated via the
# /api/portfolio prefix in _auth_gate.
import portfolio_consolidation as _pcon  # noqa: E402

_PC_SOURCE_LABELS = {"etrade": "E*TRADE", "schwab": "Charles Schwab",
                     "ibkr": "Interactive Brokers", "excel": "Uploaded Excel"}


@app.get("/api/portfolio/snapshots")
def api_portfolio_snapshots_picker():
    """Every saved snapshot for the multi-select picker: source · masked account · datetime ·
    portfolio value. Broker snapshots come from portfolio_store; Excel from the CSV folder."""
    out = []
    for s in portfolio_store.list_snapshots():
        out.append({
            "key": f"pf:{s['id']}", "id": s["id"], "source": s.get("source"),
            "source_label": _PC_SOURCE_LABELS.get(s.get("source"), s.get("source")),
            "masked_account": ("••" + s["account_ending"]) if s.get("account_ending") else "••????",
            "datetime": s.get("created_at"), "date": (s.get("created_at") or "")[:10],
            "value": s.get("total_value"), "label": s.get("label")})
    try:
        for e in _list_portfolio_snapshots():
            out.append({
                "key": f"xl:{e['file']}", "id": e["file"], "source": "excel",
                "source_label": "Uploaded Excel", "masked_account": e["folder"][:16],
                "datetime": (e["date"] + "T00:00:00Z"), "date": e["date"],
                "value": None, "label": f"Excel {e['date']}"})
    except Exception:  # noqa: BLE001 — Excel folder may not exist on AWS
        pass
    out.sort(key=lambda x: (x.get("datetime") or ""), reverse=True)
    return {"snapshots": out, "sources": list(_PC_SOURCE_LABELS.keys())}


def _pc_load_excel_snapshot(relpath: str) -> dict | None:
    try:
        p = PORTFOLIO_DIR / relpath
        if not p.is_file():
            return None
        acc = defaultdict(lambda: {"qty": 0.0, "cost": 0.0})
        parse_portfolio_csv(p.read_text(encoding="utf-8", errors="replace"), acc)
        holdings = [{"ticker": k, "qty": round(v["qty"], 4), "cost_basis": round(v["cost"], 2)}
                    for k, v in acc.items() if v["qty"]]
        m = re.search(r"(\d{4}-\d{2}-\d{2})", relpath)
        date = m.group(1) if m else ""
        return {"id": f"xl:{relpath}", "source": "excel", "account_ending": "",
                "label": f"Excel {date}", "holdings": holdings,
                "total_value": None, "total_gain": None,
                "created_at": (date + "T00:00:00Z") if date else ""}
    except Exception:  # noqa: BLE001
        return None


def _pc_load_snapshots(keys, request: Request):
    """Load selected snapshots for consolidation with per-snapshot ownership checks.
    Returns (snapshots, errors). Accepts 'pf:<id>' / numeric id / 'xl:<file>'."""
    u = _user(request) if request is not None else None
    snaps, errors = [], []
    for raw in keys or []:
        key = str(raw).strip()
        if not key:
            continue
        if key.startswith("xl:"):
            snap = _pc_load_excel_snapshot(key[3:])
            if snap:
                snaps.append(snap)
            else:
                errors.append({"key": key, "error": "Excel snapshot unavailable on this server"})
            continue
        try:
            sid = int(key.split(":", 1)[1]) if ":" in key else int(key)
        except (ValueError, IndexError):
            errors.append({"key": key, "error": "invalid snapshot id"})
            continue
        snap = portfolio_store.get(sid)
        if not snap:
            errors.append({"key": key, "error": "snapshot not found"})
            continue
        # Ownership: only the owner or an admin may include a snapshot (don't leak existence).
        if not _snapshot_visible(request, snap):
            errors.append({"key": key, "error": "not found"})
            continue
        snaps.append(snap)
    return snaps, errors


def _pc_bulk_prices(tickers: list) -> dict:
    """One batched yfinance request for last close per ticker — far more reliable than N
    individual .info/history calls (which get rate-limited on cloud IPs). Options/complex
    symbols (with spaces) are skipped. Returns {TICKER: price|None}."""
    plain = [t for t in tickers if t and " " not in t]
    prices = {t: None for t in tickers}
    if not plain:
        return prices
    try:
        df = yf.download(plain, period="5d", interval="1d", progress=False,
                         group_by="ticker", threads=True, auto_adjust=False)
    except Exception:  # noqa: BLE001
        return prices
    for t in plain:
        try:
            if len(plain) == 1:
                ser = df["Close"].dropna()
            else:
                ser = df[t]["Close"].dropna() if t in df.columns.get_level_values(0) else None
            if ser is not None and len(ser):
                v = float(ser.iloc[-1])
                prices[t] = v if v == v else None   # drop NaN
        except Exception:  # noqa: BLE001
            prices[t] = None
    return prices


def _pc_enrich(tickers):
    """Price + name + sector per ticker (snapshots store none). Reliable price comes from a
    single bulk yfinance request; name/sector are best-effort via the engine (concurrent),
    falling back to Unavailable — never fabricated."""
    tickers = list(tickers)
    prices = _pc_bulk_prices(tickers)
    out = {t: {"price": prices.get(t), "name": t, "sector": None} for t in tickers}

    def meta(t):
        try:
            r = analyze_one(t, allow_llm=False) or {}
        except Exception:  # noqa: BLE001
            r = {}
        return t, r
    try:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for t, r in ex.map(meta, tickers):
                if r.get("company"):
                    out[t]["name"] = r["company"]
                if r.get("sector"):
                    out[t]["sector"] = r["sector"]
                if out[t]["price"] is None and isinstance(r.get("price"), (int, float)):
                    out[t]["price"] = r["price"]     # fall back to engine price if bulk missed it
    except Exception:  # noqa: BLE001 — metadata is optional; prices already set
        pass
    return out


def _pc_narrative(result: dict, question: str, mode: str) -> str | None:
    """Optional LLM narrative grounded ONLY in the structured consolidation result."""
    compact = {
        "mode": result.get("mode"), "base_currency": result.get("base_currency"),
        "summary": result.get("summary"), "reconciliation": result.get("reconciliation"),
        "warnings": result.get("warnings"), "data_quality_notes": (result.get("data_quality") or {}).get("notes"),
        "top_holdings": [{k: h.get(k) for k in ("symbol", "qty", "market_value", "cost_basis",
                                                "gain", "gain_pct", "weight_pct", "sources")}
                         for h in (result.get("holdings") or [])[:20]],
        "allocation": result.get("allocation"), "risks": result.get("risks"),
        "source_account_breakdown": result.get("source_account_breakdown"),
        "per_snapshot": result.get("per_snapshot"), "transitions": result.get("transitions"),
    }
    prompt = (
        "You are a portfolio analyst. Answer the user's question using ONLY the structured data "
        "below — never invent figures. Values marked \"Unavailable\" must be reported as unavailable "
        "(not zero). Note any reconciliation difference and mixed timestamps. Base currency: "
        f"{result.get('base_currency')}. Analysis mode: {mode}.\n\nDATA:\n"
        + json.dumps(compact, default=str)[:9000]
        + f"\n\nQUESTION: {question}\n\nAnswer concisely and clearly for Slack/web display.")
    akey, okey = _anthropic_key(), _openai_key()
    out, _prov, _err = _models.cascade(akey, okey,
        claude_fn=lambda k: _summarize_anthropic(prompt, k),
        gpt_fn=lambda k: _summarize_openai(prompt, k), task="questions")
    return out


@app.post("/api/portfolio/multi-analyze")
async def api_portfolio_multi_analyze(request: Request):
    """Consolidate or compare multiple selected snapshots. Body: {analysisMode, baseCurrency,
    snapshotIds, userQuestion}. Selection is driven by explicit snapshotIds — never by parsing
    the question. Returns the structured result plus an optional LLM narrative."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    mode = (body.get("analysisMode") or "consolidate").strip().lower()
    if mode not in ("consolidate", "compare"):
        mode = "consolidate"
    base = (body.get("baseCurrency") or "USD").strip().upper() or "USD"
    keys = body.get("snapshotIds") or body.get("keys") or []
    if isinstance(keys, str):
        keys = [k.strip() for k in keys.split(",") if k.strip()]
    question = (body.get("userQuestion") or "").strip()
    if not keys:
        return JSONResponse({"error": "Select at least one snapshot to analyze."}, status_code=400)

    snaps, errors = _pc_load_snapshots(keys, request)
    if not snaps:
        return JSONResponse({"error": "No accessible snapshots in the selection.",
                             "load_errors": errors}, status_code=400)

    # Audit: record exactly which snapshots fed this analysis (reproducible / auditable).
    actor = (_user(request) or {}).get("username") or "admin"
    print(f"[portfolio-multi-analyze] actor={actor} mode={mode} base={base} "
          f"snapshots={[s.get('id') for s in snaps]} errors={len(errors)}")

    try:
        result = _pcon.analyze(snaps, mode=mode, base_currency=base, enrich=_pc_enrich)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"analysis failed: {e}"}, status_code=500)
    result["suggested_mode"] = _pcon.suggest_mode(snaps)
    result["load_errors"] = errors
    result["analyzed_snapshot_ids"] = [s.get("id") for s in snaps]

    narrative = _pc_narrative(result, question, mode) if question else None
    return {"mode": mode, "base_currency": base, "result": result, "narrative": narrative}


def _is_stored_key(key: str) -> bool:
    return bool(key) and (key.startswith("pf:") or key.startswith("et:") or key.startswith("sc:"))


def _stored_portfolio_response(key: str, request: Request | None = None):
    """Load a broker snapshot's holdings and score them live via the shared engine.
    Ownership: a snapshot is only returned to its owner or to an admin (defense in depth —
    these endpoints are already admin-gated, but this stops any future IDOR)."""
    try:
        sid = int(key.split(":", 1)[1])
    except (ValueError, IndexError):
        return JSONResponse({"error": "invalid snapshot key"}, status_code=400)
    snap = portfolio_store.get(sid)
    if not snap:
        return JSONResponse({"error": "snapshot not found."}, status_code=404)
    if not _snapshot_visible(request, snap):
        return JSONResponse({"error": "snapshot not found."}, status_code=404)   # don't leak existence
    rows, totals = _score_holdings(snap["holdings"])
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    src = snap.get("source") or "broker"
    nice = {"etrade": "E*TRADE", "schwab": "Schwab"}.get(src, src)
    return {
        "date": (snap.get("created_at") or "")[:10], "folder": snap.get("label"),
        "file": key, "key": f"pf:{sid}", "source": src, "label": snap.get("label"),
        "account_ending": snap.get("account_ending"),
        "as_of": f"{nice} holdings · live scored {now}", "refreshed": True,
        "count": len(rows), "rows": rows, "totals": totals,
    }


@app.get("/api/portfolio")
def api_portfolio(request: Request, date: str = Query(None), file: str = Query(None), key: str = Query(None)):
    if _is_stored_key(key):
        return _stored_portfolio_response(key, request)
    if key and key.startswith("xl:"):
        file = key[3:]
    snaps = _list_portfolio_snapshots()
    if not snaps:
        return JSONResponse({"error": "No saved portfolio snapshots found."}, status_code=404)
    chosen = None
    if file:
        chosen = next((s for s in snaps if s["file"] == file), None)
    elif date:
        chosen = next((s for s in snaps if s["date"] == date), None)
    chosen = chosen or snaps[0]

    path = PORTFOLIO_DIR / chosen["file"]
    rows, totals, as_of = [], None, None
    reader = csv.DictReader(path.read_text().splitlines())
    for r in reader:
        tag = (r.get("#") or "").strip()
        if tag == "TOTAL":
            totals = {
                "qty": r.get("Qty"), "cost": r.get("Cost_Basis"),
                "value": r.get("Value"), "pl": r.get("PL_$"), "pl_pct": r.get("PL_%"),
            }
            continue
        if tag == "AS_OF":
            as_of = r.get("Ticker")
            continue
        if not tag or not (r.get("Ticker") or "").strip():
            continue
        rows.append({
            "n": tag, "ticker": r.get("Ticker"), "qty": r.get("Qty"),
            "archetype": r.get("Archetype", ""),
            "cost_basis": r.get("Cost_Basis"), "price": r.get("Price"),
            "value": r.get("Value"), "score": r.get("Score"), "rating": r.get("Rating"),
            "rsi": r.get("RSI"), "status": r.get("Status"),
            "pl": r.get("PL_$"), "pl_pct": r.get("PL_%"),
        })
    return {
        "date": chosen["date"], "folder": chosen["folder"], "file": chosen["file"],
        "as_of": as_of, "count": len(rows), "rows": rows, "totals": totals,
    }


@app.get("/api/portfolio/refresh")
def api_portfolio_refresh(request: Request, date: str = Query(None), file: str = Query(None), key: str = Query(None)):
    """Re-score a saved snapshot's holdings against LIVE data.

    Share counts + cost basis come from the broker export (only as fresh as the
    snapshot); price, score, RSI, status, archetype, value and P/L are recomputed
    live via the engine. Returns the same shape as /api/portfolio so the same
    renderer can display it.
    """
    if _is_stored_key(key):                   # broker snapshots are always scored live
        return _stored_portfolio_response(key, request)
    if key and key.startswith("xl:"):
        file = key[3:]
    snaps = _list_portfolio_snapshots()
    if not snaps:
        return JSONResponse({"error": "No saved portfolio snapshots found."}, status_code=404)
    chosen = None
    if file:
        chosen = next((s for s in snaps if s["file"] == file), None)
    elif date:
        chosen = next((s for s in snaps if s["date"] == date), None)
    chosen = chosen or snaps[0]

    # Holdings (ticker -> qty, cost_basis) from the snapshot CSV.
    path = PORTFOLIO_DIR / chosen["file"]
    holdings = []  # preserve original order
    for r in csv.DictReader(path.read_text().splitlines()):
        tag = (r.get("#") or "").strip()
        if tag in ("TOTAL", "AS_OF") or not tag:
            continue
        t = (r.get("Ticker") or "").strip().upper()
        if not t:
            continue
        holdings.append({"ticker": t, "qty": _num(r.get("Qty")), "cost_basis": _num(r.get("Cost_Basis"))})

    if not holdings:
        return JSONResponse({"error": "snapshot has no holdings to refresh."}, status_code=404)

    rows, totals = _score_holdings(holdings)   # shared live-scoring path
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    return {
        "date": chosen["date"], "folder": chosen["folder"], "file": chosen["file"],
        "as_of": f"Live refresh {now}", "refreshed": True,
        "count": len(rows), "rows": rows, "totals": totals,
    }


# ──────────────────────────────────────────────────────────────────────────────
# Portfolio price changes — month-by-month bars and a trailing 6-month change.
#
# Quantities come from the snapshot and are held constant across the window, so the
# portfolio series answers "what would today's holdings have been worth then", not
# "what was the account actually worth". That distinction is surfaced in the UI.
# ──────────────────────────────────────────────────────────────────────────────
def _pf_holdings_light(request, date=None, file=None, key=None):
    """(holdings, error_response). Holdings only — no scoring, so this stays fast."""
    if _is_stored_key(key):
        try:
            sid = int(key.split(":", 1)[1])
        except (ValueError, IndexError):
            return None, JSONResponse({"error": "invalid snapshot key"}, status_code=400)
        snap = portfolio_store.get(sid)
        if not snap:
            return None, JSONResponse({"error": "snapshot not found."}, status_code=404)
        if not _snapshot_visible(request, snap):
            return None, JSONResponse({"error": "snapshot not found."}, status_code=404)
        return snap.get("holdings") or [], None

    if key and key.startswith("xl:"):
        file = key[3:]
    snaps = _list_portfolio_snapshots()
    if not snaps:
        return None, JSONResponse({"error": "No saved portfolio snapshots found."}, status_code=404)
    chosen = None
    if file:
        chosen = next((s for s in snaps if s["file"] == file), None)
    elif date:
        chosen = next((s for s in snaps if s["date"] == date), None)
    chosen = chosen or snaps[0]
    holdings = []
    for r in csv.DictReader((PORTFOLIO_DIR / chosen["file"]).read_text().splitlines()):
        tag = (r.get("#") or "").strip()
        if tag in ("TOTAL", "AS_OF") or not tag:
            continue
        t = (r.get("Ticker") or "").strip().upper()
        if t:
            holdings.append({"ticker": t, "qty": _num(r.get("Qty"))})
    return holdings, None


def _monthly_closes(tickers: list, months: int) -> dict:
    """{TICKER: [(YYYY-MM, close), ...]} oldest first, from one batched request.

    Monthly bars: each bar's Close is that month's last traded close, and the final
    bar is the current month to date. yfinance 1.3.x can append a trailing all-NaN
    row, so every series is dropna()'d (same guard as _pc_bulk_prices)."""
    plain = [t for t in tickers if t and " " not in t]
    out = {t: [] for t in tickers}
    if not plain:
        return out
    period = f"{max(months + 2, 8)}mo"
    try:
        df = yf.download(plain, period=period, interval="1mo", progress=False,
                         group_by="ticker", threads=True, auto_adjust=False)
    except Exception:  # noqa: BLE001
        return out
    for t in plain:
        try:
            # group_by="ticker" returns a 2-level column index even for ONE symbol,
            # so branch on the frame's shape, not on how many tickers were asked for.
            if getattr(df.columns, "nlevels", 1) > 1:
                ser = df[t]["Close"].dropna() if t in df.columns.get_level_values(0) else None
            else:
                ser = df["Close"].dropna() if "Close" in df.columns else None
            if ser is None or not len(ser):
                continue
            out[t] = [(ix.strftime("%Y-%m"), float(v)) for ix, v in ser.items() if v == v]
        except Exception:  # noqa: BLE001
            continue
    return out


@app.get("/api/portfolio/price-changes")
def api_portfolio_price_changes(request: Request, date: str = Query(None),
                                file: str = Query(None), key: str = Query(None),
                                months: int = Query(6, ge=1, le=24)):
    """Per-ticker monthly % change plus the trailing N-month change, and the same
    two views for the portfolio as a whole (current quantities, historic prices)."""
    holdings, err = _pf_holdings_light(request, date=date, file=file, key=key)
    if err is not None:
        return err
    if not holdings:
        return JSONResponse({"error": "snapshot has no holdings."}, status_code=404)

    qty_by_ticker, order = {}, []
    for h in holdings:
        t = (h.get("ticker") or "").strip().upper()
        if not t:
            continue
        if t not in qty_by_ticker:
            order.append(t)
            qty_by_ticker[t] = 0.0
        qty_by_ticker[t] += _num(h.get("qty")) or 0.0

    closes = _monthly_closes(order, months)

    # Month labels: the union of every series, newest `months + 1` points so we can
    # difference them into `months` changes.
    all_months = sorted({m for ser in closes.values() for m, _ in ser})
    window = all_months[-(months + 1):]
    labels = window[1:]                      # one change per month after the first

    rows, skipped = [], []
    for t in order:
        ser = dict(closes.get(t) or [])
        if not ser:
            skipped.append(t)
            rows.append({"ticker": t, "qty": qty_by_ticker[t], "monthly": [],
                         "change_pct": None, "price_now": None, "price_then": None,
                         "unavailable": True})
            continue
        monthly = []
        for i, m in enumerate(window[1:], start=1):
            prev, cur = ser.get(window[i - 1]), ser.get(m)
            pct = round((cur - prev) / prev * 100, 2) if (prev and cur) else None
            monthly.append({"month": m, "pct": pct,
                            "price": round(cur, 2) if cur else None,
                            "prev_price": round(prev, 2) if prev else None})
        first = next((ser[m] for m in window if ser.get(m)), None)
        last = next((ser[m] for m in reversed(window) if ser.get(m)), None)
        rows.append({
            "ticker": t, "qty": qty_by_ticker[t], "monthly": monthly,
            "price_then": round(first, 2) if first else None,
            "price_now": round(last, 2) if last else None,
            "change_pct": round((last - first) / first * 100, 2) if (first and last) else None,
        })

    # Portfolio value per month = Σ qty × that month's close, over a FIXED basket.
    #
    # The basket is only those holdings priced in *every* month of the window. A
    # ticker that appears partway through (a money-market line such as SPAXX often
    # has just one monthly bar) would otherwise be added to the later totals and not
    # the earlier ones, inventing a jump that no holding actually made.
    basket = [t for t in order
              if all(dict(closes.get(t) or []).get(m) for m in window)]
    excluded = [t for t in order if t not in basket]

    port_vals = []
    for m in window:
        total = sum(qty_by_ticker[t] * dict(closes[t]).get(m, 0.0) for t in basket)
        port_vals.append((m, total if basket else None))
    p_monthly = []
    for i, (m, v) in enumerate(port_vals[1:], start=1):
        pv = port_vals[i - 1][1]
        p_monthly.append({"month": m,
                          "pct": round((v - pv) / pv * 100, 2) if (pv and v) else None,
                          "value": round(v, 2) if v else None,
                          "prev_value": round(pv, 2) if pv else None})
    p_first = port_vals[0][1] if port_vals else None
    p_last = port_vals[-1][1] if port_vals else None

    # What the fixed basket leaves out, valued at the latest close we do have.
    excl_value = 0.0
    for t in excluded:
        ser = closes.get(t) or []
        if ser:
            excl_value += qty_by_ticker[t] * ser[-1][1]

    return {
        "months": months, "labels": labels,
        "window_from": window[0] if window else None,
        "window_to": window[-1] if window else None,
        "rows": rows,
        "unavailable": skipped,
        "portfolio": {
            "monthly": p_monthly,
            "value_then": round(p_first, 2) if p_first else None,
            "value_now": round(p_last, 2) if p_last else None,
            "change_pct": round((p_last - p_first) / p_first * 100, 2) if (p_first and p_last) else None,
            "basket": basket,
            "excluded": excluded,
            "excluded_value": round(excl_value, 2) if excl_value else 0,
        },
        "basis": "Current snapshot quantities priced at each month's close. "
                 "Not the account's actual historic value.",
    }


@app.get("/api/stocks/price-changes/{ticker}")
def api_stock_price_changes(ticker: str, months: int = Query(12, ge=1, le=24)):
    """One ticker's month-by-month close and % change over a trailing window.

    Same monthly series the Portfolio view uses, for a single symbol, so a searched
    ticker can show its price trend without a portfolio."""
    t = (ticker or "").strip().upper()
    if not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", t):
        return JSONResponse({"error": "invalid ticker"}, status_code=400)
    series = (_monthly_closes([t], months) or {}).get(t) or []
    if not series:
        return JSONResponse({"error": f"no monthly price history for {t}"}, status_code=404)

    window = series[-(months + 1):]
    rows = []
    for i in range(1, len(window)):
        (_pm, prev), (m, cur) = window[i - 1], window[i]
        rows.append({"month": m, "price": round(cur, 2),
                     "prev_price": round(prev, 2),
                     "pct": round((cur - prev) / prev * 100, 2) if prev else None})
    first, last = window[0][1], window[-1][1]
    return {
        "ticker": t, "months": months,
        "window_from": window[0][0], "window_to": window[-1][0],
        "price_then": round(first, 2), "price_now": round(last, 2),
        "change_pct": round((last - first) / first * 100, 2) if first else None,
        "monthly": rows,
        "basis": "Month-end closes from the daily series; the current month is to date.",
    }


# ──────────────────────────────────────────────────────────────────────────────
# Search history — persisted server-side (S3 on AWS, local folder in dev) so it
# survives browser close / redeploys and is shared across devices.
# ──────────────────────────────────────────────────────────────────────────────
# Search history is per user. A query reveals what someone is researching, and the
# delete is unrecoverable, so every endpoint below is scoped to the caller. Admins
# see everything; entries written before owners existed are admin-only.
def _hist_scope(request: Request) -> tuple:
    """(user_id, sees_everything) for the caller.

    OPEN_MODE is the dev-only fully-open mode, where there is no user to scope by;
    it sees everything, matching _snapshot_visible. In production the auth gate has
    already rejected anonymous callers, so a missing user sees nothing.
    """
    u = _user(request) or {}
    return u.get("id"), (u.get("role") == "admin" or OPEN_MODE)


@app.post("/api/history")
async def api_history_save(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not (body.get("query") or "").strip():
        return JSONResponse({"error": "missing query"}, status_code=400)
    uid, _ = _hist_scope(request)
    try:
        return hist.save(body, user_id=uid)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"could not save history: {_err_detail(e)}"}, status_code=500)


@app.get("/api/history")
def api_history_list(request: Request):
    uid, is_admin = _hist_scope(request)
    try:
        return {"backend": hist.backend(), "searches": hist.list_meta(uid, is_admin)}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"could not list history: {_err_detail(e)}"}, status_code=500)


@app.get("/api/history/{eid}")
def api_history_get(eid: str, request: Request):
    uid, is_admin = _hist_scope(request)
    e = hist.get(eid, uid, is_admin)
    if not e:                       # same answer for "missing" and "not yours"
        return JSONResponse({"error": "not found"}, status_code=404)
    return e


@app.post("/api/history/delete")
async def api_history_delete_bulk(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        return JSONResponse({"error": "no ids"}, status_code=400)
    uid, is_admin = _hist_scope(request)
    return {"ok": True, "deleted": hist.delete_many(ids, uid, is_admin)}


@app.delete("/api/history/{eid}")
def api_history_delete(eid: str, request: Request):
    uid, is_admin = _hist_scope(request)
    if not hist.delete(eid, uid, is_admin):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"ok": True}


@app.delete("/api/history")
def api_history_clear(request: Request):
    uid, is_admin = _hist_scope(request)
    # Clears the CALLER's history only. An admin tidying their own must not wipe
    # everyone else's, so this is scoped by owner even for them.
    return {"ok": True, "deleted": hist.clear(uid, is_admin=False)}


# ──────────────────────────────────────────────────────────────────────────────
# Index tabs — S&P 500 (top 40) and Dow (30), scored live & cached daily
# ──────────────────────────────────────────────────────────────────────────────
_INDEX_CACHE_DIR = HERE / "cache"


@app.get("/api/index/{name}")
def api_index(name: str, refresh: bool = False):
    name = name.lower()
    if name not in INDEX_TICKERS:
        return JSONResponse({"error": f"unknown index '{name}'"}, status_code=404)
    today = dt.date.today().isoformat()
    cache_path = _INDEX_CACHE_DIR / f"index_{name}_{today}.json"
    if cache_path.exists() and not refresh:
        try:
            return json.loads(cache_path.read_text())
        except Exception:
            pass
    # Bulk: score concurrently (network-bound) — AV fundamentals fallback is fine, but skip
    # the per-ticker LLM (too slow/costly). Bounded workers keep yfinance rate-limits gentle.
    tickers = INDEX_TICKERS[name]
    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(lambda t: analyze_one(t, allow_llm=False), tickers))
    results = [r for r in results if r]
    results.sort(key=lambda r: (r.get("score") is None, -(r.get("score") or 0)))
    payload = {"index": name, "label": INDEX_LABEL[name], "as_of": today,
               "count": len(results), "results": results}
    try:
        _INDEX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(payload))
    except Exception:
        pass
    return payload


# ──────────────────────────────────────────────────────────────────────────────
# Multi-provider deep analysis: Yahoo Finance → Alpha Vantage → FMP → Claude/GPT
# ──────────────────────────────────────────────────────────────────────────────
def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first(x):
    if isinstance(x, list):
        return x[0] if x else {}
    return x if isinstance(x, dict) else {}


def _pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return None


def _pnum(d, *keys):
    v = _pick(d, *keys)
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _provider_yahoo(ticker: str) -> dict:
    ts = _iso_now()
    try:
        row = analyze_one(ticker, allow_llm=False)   # existing engine (Yahoo)
        ok = bool(row and row.get("score") is not None and not row.get("error"))
        return {"ok": ok, "ts": ts, "data": row or {}, "error": (row or {}).get("error")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ts": ts, "data": {}, "error": str(e)}


def _provider_alpha(ticker: str) -> dict:
    ts = _iso_now()
    data, err = {}, None
    try:
        ov = av.overview(ticker)
        if isinstance(ov, dict) and ov.get("Symbol"):
            data["overview"] = ov
    except Exception as e:  # noqa: BLE001
        err = str(e)
    try:
        rr = (av.rsi(ticker) or {}).get("Technical Analysis: RSI") or {}
        if rr:
            data["rsi"] = _num_av(next(iter(rr.values())).get("RSI"))
    except Exception:  # noqa: BLE001
        pass
    ok = bool(data)
    return {"ok": ok, "ts": ts, "data": data, "error": None if ok else (err or "no data")}


def _provider_fmp(ticker: str) -> dict:
    ts = _iso_now()
    cl = fmp.FMPClient()
    if not cl.configured:
        return {"ok": False, "ts": ts, "data": {}, "errors": {}, "error": "FMP_API_KEY not configured"}
    try:
        b = cl.bundle(ticker)
        return {"ok": b["ok"], "ts": ts, "data": b["data"], "errors": b.get("errors", {}),
                "error": None if b["ok"] else "FMP returned no data"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ts": ts, "data": {}, "errors": {}, "error": fmp._scrub(str(e), cl.key)}


def _normalize_context(y: dict, a: dict, f: dict) -> dict:
    yd, ad, fd = y.get("data") or {}, a.get("data") or {}, f.get("data") or {}
    ov = ad.get("overview") or {}
    prof, quote = _first(fd.get("profile")), _first(fd.get("quote"))
    inc_list = fd.get("income_statement") if isinstance(fd.get("income_statement"), list) else []
    inc, inc_prev = _first(inc_list), (inc_list[1] if len(inc_list) > 1 else {})
    bal, cf = _first(fd.get("balance_sheet")), _first(fd.get("cash_flow"))
    rat, km, ev = _first(fd.get("ratios")), _first(fd.get("key_metrics")), _first(fd.get("enterprise_values"))
    est = _first(fd.get("analyst_estimates"))

    def growth(cur, prev, *keys):
        c, p = _pnum(cur, *keys), _pnum(prev, *keys)
        return round((c - p) / abs(p) * 100, 1) if (c is not None and p) else None

    missing, conflicts = [], []
    price = yd.get("price") or _pnum(quote, "price") or _pnum(prof, "price")
    if yd.get("price") and _pnum(quote, "price") and abs(yd["price"] - _pnum(quote, "price")) / (yd["price"] or 1) > 0.03:
        conflicts.append(f"price: Yahoo {yd['price']} vs FMP {_pnum(quote, 'price')}")

    norm = {
        "price": {"price": price, "change": _pnum(quote, "change"),
                  "changePct": _pnum(quote, "changePercentage", "changesPercentage"),
                  "volume": _pnum(quote, "volume")},
        "technicalIndicators": {"rsi": ad.get("rsi") or (yd.get("technicals") or {}).get("rsi"),
                                "macd_state": (yd.get("technicals") or {}).get("macd_state"),
                                "ma50": (yd.get("technicals") or {}).get("ma50"),
                                "ma200": (yd.get("technicals") or {}).get("ma200")},
        "fundamentals": {"company": _pick(prof, "companyName") or yd.get("company") or ov.get("Name"),
                         "sector": _pick(prof, "sector") or yd.get("sector") or ov.get("Sector"),
                         "industry": _pick(prof, "industry") or ov.get("Industry"),
                         "beta": _pnum(prof, "beta") or _num_av(ov.get("Beta")),
                         "marketCap": _pnum(quote, "marketCap") or _pnum(prof, "marketCap") or _num_av(ov.get("MarketCapitalization")),
                         "eps": _pnum(quote, "eps") or _pnum(inc, "eps") or _num_av(ov.get("EPS"))},
        "financialStatements": {
            "revenue": _pnum(inc, "revenue"), "grossProfit": _pnum(inc, "grossProfit"),
            "operatingIncome": _pnum(inc, "operatingIncome"), "netIncome": _pnum(inc, "netIncome"),
            "eps": _pnum(inc, "eps"),
            "totalAssets": _pnum(bal, "totalAssets"), "totalLiabilities": _pnum(bal, "totalLiabilities"),
            "cash": _pnum(bal, "cashAndCashEquivalents", "cashAndShortTermInvestments"),
            "debt": _pnum(bal, "totalDebt", "netDebt"),
            "operatingCashFlow": _pnum(cf, "operatingCashFlow", "netCashProvidedByOperatingActivities"),
            "freeCashFlow": _pnum(cf, "freeCashFlow")},
        "ratios": {
            "pe": _pnum(rat, "priceToEarningsRatio", "priceEarningsRatio", "peRatio") or _pnum(quote, "pe") or _num_av(ov.get("PERatio")),
            "ps": _pnum(rat, "priceToSalesRatio") or _num_av(ov.get("PriceToSalesRatioTTM")),
            "pb": _pnum(rat, "priceToBookRatio") or _num_av(ov.get("PriceToBookRatio")),
            "roe": _pnum(rat, "returnOnEquity") or _num_av(ov.get("ReturnOnEquityTTM")),
            "roa": _pnum(rat, "returnOnAssets") or _num_av(ov.get("ReturnOnAssetsTTM")),
            "grossMargin": _pnum(rat, "grossProfitMargin"),
            "operatingMargin": _pnum(rat, "operatingProfitMargin") or _num_av(ov.get("OperatingMarginTTM")),
            "netMargin": _pnum(rat, "netProfitMargin") or _num_av(ov.get("ProfitMargin")),
            "debtToEquity": _pnum(rat, "debtToEquityRatio", "debtEquityRatio"),
            "currentRatio": _pnum(rat, "currentRatio"), "quickRatio": _pnum(rat, "quickRatio")},
        "growth": {"revenueYoY": growth(inc, inc_prev, "revenue"),
                   "epsYoY": growth(inc, inc_prev, "eps"),
                   "netIncomeYoY": growth(inc, inc_prev, "netIncome")},
        "valuation": {"marketCap": _pnum(km, "marketCap") or _pnum(quote, "marketCap"),
                      "enterpriseValue": _pnum(ev, "enterpriseValue") or _pnum(km, "enterpriseValue"),
                      "evToEbitda": _pnum(km, "evToEBITDA", "enterpriseValueOverEBITDA") or _num_av(ov.get("EVToEBITDA")),
                      "evToSales": _pnum(km, "evToSales")},
        "dividends": {"lastDividend": _pnum(prof, "lastDividend", "lastDiv"),
                      "yield": _pnum(rat, "dividendYield") or _num_av(ov.get("DividendYield"))},
        "earnings": {"records": (fd.get("earnings") or [])[:4] if isinstance(fd.get("earnings"), list) else []},
        "analystEstimates": {"revenueAvg": _pnum(est, "revenueAvg", "estimatedRevenueAvg"),
                             "epsAvg": _pnum(est, "epsAvg", "estimatedEpsAvg")},
    }
    for k, v in norm["financialStatements"].items():
        if v is None:
            missing.append(f"financialStatements.{k}")
    providers_ok = {"yahooFinance": y["ok"], "alphaVantage": a["ok"], "financialModelingPrep": f["ok"]}
    confidence = round(sum(providers_ok.values()) / 3 * 100)
    norm["dataQuality"] = {"providers": providers_ok, "confidence": confidence,
                           "missingFields": missing[:20], "conflicts": conflicts}
    return norm


_DEEP_SYSTEM = (
    "You are a senior equity analyst. You receive multi-provider stock data (Yahoo Finance, "
    "Alpha Vantage, Financial Modeling Prep) as raw provider payloads PLUS a normalized merge, "
    "with source names, per-provider timestamps, missing fields, data conflicts, and a "
    "data-confidence score. Weigh data quality/freshness and note conflicts. Return ONLY a JSON "
    "object with keys: technical_score (0-100), fundamental_score (0-100), valuation_score (0-100), "
    "risk_score (0-100), artik_score (0-100 overall), rating (BUY|HOLD|SELL), summary (2-3 sentences), "
    "strengths (array of 3 short strings), risks (array of 3 short strings), data_notes (array of short "
    "strings about missing/conflicting data). Base: technical=Alpha Vantage/Yahoo indicators; "
    "fundamental=FMP statements+ratios; valuation=FMP key metrics+enterprise value; risk=debt, cash flow, "
    "volatility, earnings trend. JSON only, no prose.")


def _ai_deep_analysis(context: dict):
    akey, okey = _anthropic_key(), _openai_key()
    if not (akey or okey):
        return None, "no LLM key configured"
    payload = json.dumps(context)[:60000]

    def _claude(k):
        import anthropic
        client = anthropic.Anthropic(api_key=k)
        msg = _models.with_fallback(_models.CLAUDE, lambda mdl: _models.anthropic_create(client,
            model=mdl, max_tokens=1400, system=_DEEP_SYSTEM,
            messages=[{"role": "user", "content": payload}]))
        return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")

    def _gpt(k):
        from openai import OpenAI
        client = OpenAI(api_key=k)
        r = _models.with_fallback(_models.GPT, lambda mdl: _models.openai_create(client,
            model=mdl, max_completion_tokens=1400, reasoning_effort="minimal",
            messages=[{"role": "system", "content": _DEEP_SYSTEM}, {"role": "user", "content": payload}]))
        return r.choices[0].message.content or ""

    txt, _prov, err = _models.cascade(akey, okey, claude_fn=_claude, gpt_fn=_gpt, task="reports")
    if not txt:
        return None, str(err) if err else "no provider returned a result"
    try:
        return json.loads(txt[txt.find("{"):txt.rfind("}") + 1]), None
    except Exception as e:  # noqa: BLE001
        return None, str(e)


@app.get("/api/stocks/analyze/{ticker}")
def api_stocks_analyze(ticker: str, skip_ai: bool = False):
    """Multi-provider deep analysis: Yahoo → Alpha Vantage → FMP → Claude/GPT.
    Resilient: any provider can fail and the rest still flow to the LLM. The FMP API
    key is read from the environment and never returned to the client.
    skip_ai=true returns the merged/normalized data + intelligence WITHOUT the deep-analysis
    LLM call (used to build the Copilot context quickly)."""
    t = (ticker or "").strip().upper()
    if not t or not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", t):
        return JSONResponse({"error": "invalid ticker"}, status_code=400)

    y, a, f = _provider_yahoo(t), _provider_alpha(t), _provider_fmp(t)
    normalized = _normalize_context(y, a, f)

    # Intelligence (Finnhub) — ADDITIVE context only; degrades gracefully if unavailable.
    fh = _provider_finnhub(t)
    intel_signals = fh.get("signals")

    # Full context (raw + normalized) goes to the LLM server-side; NEVER the API key.
    context = {
        "ticker": t,
        "providers": {
            "yahooFinance": {"status": "success" if y["ok"] else "failure", "timestamp": y["ts"],
                             "data": y["data"], "error": y.get("error")},
            "alphaVantage": {"status": "success" if a["ok"] else "failure", "timestamp": a["ts"],
                             "data": a["data"], "error": a.get("error")},
            "financialModelingPrep": {"status": "success" if f["ok"] else "failure", "timestamp": f["ts"],
                                      "data": f["data"], "errors": f.get("errors"), "error": f.get("error")},
        },
        "normalized": normalized,
    }
    # Appended Intelligence section only — the existing prompt/flow is unchanged.
    if intel_signals:
        context["intelligence"] = {"status": "success" if fh["ok"] else "failure",
                                   "timestamp": fh["ts"], "signals": intel_signals}
    ai, ai_err = (None, None) if skip_ai else _ai_deep_analysis(context)

    # Intelligence-adjusted Artik Score = existing engine score ×0.80 + Intelligence ×0.20.
    # The existing engine score is NEVER modified; this is a NEW, separate field.
    engine_score = (y.get("data") or {}).get("score")
    comp = (intel_signals or {}).get("composite") or {}
    intel_score = comp.get("score")
    artik_with_intel = None
    if isinstance(engine_score, (int, float)) and isinstance(intel_score, (int, float)):
        artik_with_intel = round(engine_score * 0.80 + intel_score * 0.20, 1)

    # Response to the browser: status + normalized + AI + intelligence (no raw key anywhere).
    return {
        "ticker": t,
        "provider_status": {"yahooFinance": y["ok"], "alphaVantage": a["ok"],
                            "financialModelingPrep": f["ok"],
                            "finnhubIntelligence": fh["ok"], "ai": bool(ai)},
        "providers_meta": {k: {"status": v["status"], "timestamp": v["timestamp"], "error": v.get("error")}
                           for k, v in context["providers"].items()},
        "normalized": normalized,
        "intelligence": intel_signals, "intelligence_error": fh.get("error"),
        "engine_score": engine_score, "intelligence_score": intel_score,
        "artik_score_with_intelligence": artik_with_intel,
        "score_weights": {"technical": 30, "fundamental": 35, "intelligence": 20, "risk": 15},
        "ai": ai, "ai_error": ai_err,
    }


# ── Intelligence (Finnhub) — ADDITIVE. Never touches the existing Artik Engine. ──
def _provider_finnhub(ticker: str) -> dict:
    ts = _iso_now()
    cl = finnhub.FinnhubClient()
    if not cl.configured:
        return {"ok": False, "ts": ts, "signals": None, "error": "FINNHUB_API_KEY not configured"}
    try:
        b = cl.bundle(ticker)
        return {"ok": bool(b.get("ok")), "ts": ts, "signals": intelligence.build_intelligence(b),
                "errors": b.get("errors", {}), "error": None if b.get("ok") else "Finnhub returned no data"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ts": ts, "signals": None, "error": finnhub._scrub(str(e), cl.key)}


_INTEL_SYSTEM = (
    "You are an equity intelligence analyst. Given a ticker and its computed intelligence signals "
    "(news, analyst recommendation trends, insider activity, institutional ownership, SEC filings, "
    "earnings), return ONLY JSON with keys: executive_summary (2-3 concise sentences, e.g. 'Insider "
    "buying remains strong while analyst upgrades increased this month. Recent earnings exceeded "
    "expectations and institutional ownership continues to rise. Overall Intelligence remains Bullish "
    "with High confidence.'), sec_summary (2-3 sentences on the latest filings' likely revenue/margin/"
    "guidance/buyback/risk themes; say 'limited filing detail available' if unknown), overall "
    "(Bullish|Neutral|Bearish), confidence (Low|Medium|High). JSON only, no prose.")


def _ai_intel_summary(ticker: str, signals: dict):
    akey, okey = _anthropic_key(), _openai_key()
    if not (akey or okey) or not signals:
        return None
    trimmed = {k: {kk: vv for kk, vv in (signals.get(k) or {}).items()
                   if kk not in ("topHeadlines", "recent", "topChanges", "momChanges", "latest")}
               for k in ("news", "analyst", "insider", "institutional", "sec", "earnings", "composite")}
    prompt = f"Ticker: {ticker}\nSignals: {json.dumps(trimmed)[:8000]}"
    def _claude(k):
        import anthropic
        client = anthropic.Anthropic(api_key=k)
        msg = _models.with_fallback(_models.CLAUDE_FAST, lambda mdl: _models.anthropic_create(client,
            model=mdl, max_tokens=500, system=_INTEL_SYSTEM,
            messages=[{"role": "user", "content": prompt}]))
        return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")

    def _gpt(k):
        from openai import OpenAI
        client = OpenAI(api_key=k)
        r = _models.with_fallback(_models.GPT_FAST, lambda mdl: _models.openai_create(client,
            model=mdl, max_completion_tokens=500, reasoning_effort="minimal",
            messages=[{"role": "system", "content": _INTEL_SYSTEM}, {"role": "user", "content": prompt}]))
        return r.choices[0].message.content or ""

    txt, _prov, _err = _models.cascade(akey, okey, claude_fn=_claude, gpt_fn=_gpt, task="summaries")
    if not txt:
        return None
    try:
        return json.loads(txt[txt.find("{"):txt.rfind("}") + 1])
    except Exception:  # noqa: BLE001
        return None


def _intelligence_payload(ticker: str, persist: bool = True) -> dict:
    f = _provider_finnhub(ticker)
    signals = f.get("signals")
    ai = _ai_intel_summary(ticker, signals) if signals else None
    if signals and persist:
        try:
            intelligence_store.save(ticker, signals)
        except Exception:  # noqa: BLE001
            pass
    try:
        tr = intelligence_store.trend(ticker, 90)
    except Exception:  # noqa: BLE001
        tr = []
    return {"ticker": ticker, "configured": finnhub.FinnhubClient().configured,
            "provider_status": {"finnhub": f["ok"], "ai": bool(ai)},
            "timestamp": f["ts"], "error": f.get("error"),
            "signals": signals, "ai": ai, "trend": tr}


@app.get("/api/intelligence/{ticker}")
def api_intelligence(ticker: str):
    t = (ticker or "").strip().upper()
    if not t or not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", t):
        return JSONResponse({"error": "invalid ticker"}, status_code=400)
    return _intelligence_payload(t)


@app.get("/api/intelligence/{ticker}/trend")
def api_intelligence_trend(ticker: str, days: int = 90):
    t = (ticker or "").strip().upper()
    if not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", t or ""):
        return JSONResponse({"error": "invalid ticker"}, status_code=400)
    try:
        return {"ticker": t, "days": days, "trend": intelligence_store.trend(t, days)}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": str(e)}, status_code=500)


def _portfolio_enabled() -> bool:
    """Show the Portfolio tab only where the data exists.

    Explicit override via SHOW_PORTFOLIO (1/true/yes/on or 0/false/...); otherwise
    auto: enabled when saved snapshots are present. Locally the CSVs exist -> shown;
    on AWS they're excluded from the image -> hidden. Flip it on later by setting
    SHOW_PORTFOLIO=1 once portfolio data is available there.
    """
    ov = os.environ.get("SHOW_PORTFOLIO")
    if ov is not None:
        return ov.strip().lower() in ("1", "true", "yes", "on")
    try:
        return bool(_list_portfolio_snapshots())
    except Exception:  # noqa: BLE001
        return False


@app.get("/api/config")
def api_config():
    return {
        "portfolio": _portfolio_enabled(),
        "news_signals": news_signals.available(),
        "news_signals_backend": news_signals.backend(),
        "agents": True,
        "primary_model": _models.info()["primary_label"],
        "primary_model_name": _models.info()["primary_model"],
    }


@app.get("/api/config/models")
def api_config_models(request: Request):
    """Which provider leads and which models each chain will try, in order."""
    info = _models.info()
    return {**info, "options": [
        {"value": "astra", "label": "Astra (OpenAI)", "model": _models.GPT[0]},
        {"value": "claude", "label": "Claude (Anthropic)", "model": _models.CLAUDE[0]},
    ], "source": _models.primary_source()}


@app.post("/api/config/models")
async def api_config_models_set(request: Request):
    """Admin-only: switch which provider leads. Persists to the shared models.json
    so every app reading that file follows, and takes effect on the next request."""
    if not _require_admin(request):
        return JSONResponse({"error": "admin only"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    choice = str(body.get("primary") or "").strip().lower()
    if choice not in ("astra", "claude", "openai", "anthropic"):
        return JSONResponse({"error": "primary must be 'astra' or 'claude'"}, status_code=400)
    if os.environ.get("ARTIK_PRIMARY_MODEL"):
        return JSONResponse({"error": "ARTIK_PRIMARY_MODEL is set, so it overrides this. "
                                      "Unset it on the service to change the primary here."},
                            status_code=409)
    try:
        applied = _models.apply_primary(choice)
        # The container filesystem is ephemeral, so writing models.json would be lost
        # on the next deploy. The Litestream-backed DB is the only durable store here.
        users_db.set_setting("primary_model", applied)
        try:
            _models.set_primary(choice)      # also update the file, for a dev checkout
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"could not save: {_err_detail(e)}"}, status_code=500)
    return {"ok": True, **_models.info(), "source": "db", "durable": True}


# ──────────────────────────────────────────────────────────────────────────────
# Agent Management — configure / schedule / run / monitor background agents.
# Local-first: schedules persist to config/agent_schedules.json; the collector runs
# as the standalone agent subprocess. The scheduler abstraction (local thread now,
# EventBridge/ECS later) lives in agent_scheduler.py. No Artik Score is mutated.
# ──────────────────────────────────────────────────────────────────────────────

def _agent_status(cfg: dict) -> str:
    if agent_runner.is_running(cfg["agent_id"]):
        return "Running"
    return "Enabled" if cfg.get("enabled") else "Disabled"


def _last_result_str(last: dict | None) -> str:
    if not last:
        return "—"
    return (f"{last.get('articles_collected', 0)} articles, "
            f"{last.get('articles_relevant', 0)} relevant, "
            f"{last.get('signals_generated', 0)} signals")


def _agent_view(agent_id: str) -> dict:
    cfg = agents_store.get_config(agent_id)
    if not cfg:
        return None
    if cfg.get("template") == agents_store.ANALYSIS_TEMPLATE:
        return _analysis_agent_view(cfg)
    # Prefer the Broker-side record (correct per-instance + trigger); fall back to
    # the collector's own run_history for the default instance / legacy runs.
    last = (news_runs.latest_broker_run(agents_store.DATA_DIR, agent_id)
            or news_runs.latest_run(agents_store.DATA_DIR, agent_id))
    rstate = agent_runner.state(agent_id)
    return {
        "agent_id": cfg["agent_id"],
        "agent_name": cfg["agent_name"],
        "agent_type": cfg["agent_type"],
        "description": cfg["description"],
        "enabled": cfg.get("enabled", False),
        "status": _agent_status(cfg),
        "running": rstate.get("running", False),
        "schedule": _schedule_label(cfg),
        "schedule_type": cfg.get("schedule_type"),
        "interval_value": cfg.get("interval_value"),
        "interval_unit": cfg.get("interval_unit"),
        "daily_time": cfg.get("daily_time"),
        "timezone": cfg.get("timezone"),
        "query": cfg.get("query", ""),
        "tickers": cfg.get("tickers", []),
        "is_default": agent_id == agents_store.BASE_TEMPLATE,
        "last_run_at": (last or {}).get("completed_at") or cfg.get("last_run_at"),
        "next_run_at": cfg.get("next_run_at"),
        "last_result": _last_result_str(last),
        "last_status": (last or {}).get("status"),
        "last_trigger": (last or {}).get("trigger_source"),
        "signals_generated": (last or {}).get("signals_generated"),
        "errors": (last or {}).get("errors", []),
        "min_relevance_score": cfg.get("min_relevance_score"),
        "min_impact_score": cfg.get("min_impact_score"),
        "retention_days": cfg.get("retention_days"),
        "dedup": cfg.get("dedup", True),
        "use_llm": cfg.get("use_llm", True),
        "sources": agents_store.source_catalog_view(cfg),
    }


def _analysis_agent_view(cfg: dict) -> dict:
    """Card/Edit view for a Stock Analysis Agent instance."""
    aid = cfg["agent_id"]
    last = stock_recs.latest_broker_run(aid)
    p = stock_recs.picks(last)
    ok = last and last.get("status") != "failed"
    return {
        "agent_id": aid, "agent_name": cfg["agent_name"], "agent_type": cfg["agent_type"],
        "template": cfg["template"], "description": cfg["description"],
        "enabled": cfg.get("enabled", False), "status": _agent_status(cfg),
        "running": agent_runner.state(aid).get("running", False),
        "schedule": _schedule_label(cfg), "schedule_type": cfg.get("schedule_type"),
        "interval_value": cfg.get("interval_value"), "interval_unit": cfg.get("interval_unit"),
        "daily_time": cfg.get("daily_time"), "timezone": cfg.get("timezone"),
        "query": cfg.get("query", ""), "tickers": cfg.get("tickers", []),
        "is_default": aid in agents_store.REGISTRY,
        "last_run_at": (last or {}).get("completed_at") or cfg.get("last_run_at"),
        "next_run_at": cfg.get("next_run_at"),
        "last_result": (f"{p['buy'] or 0} BUY · {p['hold'] or 0} HOLD · {p['sell'] or 0} SELL"
                        f" of {(last or {}).get('analyzed') or 0} analysed") if ok else "—",
        "last_status": (last or {}).get("status"),
        "last_trigger": (last or {}).get("trigger_source"),
        "picks": p if ok else None,
        "signals_generated": None,
        "errors": (last or {}).get("errors", []),
        "use_llm": cfg.get("use_llm", True),
        "retention_days": cfg.get("retention_days"),
        "settings": {k: cfg.get(k) for k in agents_store.ANALYSIS_KEYS},
        "sources": agents_store.source_catalog_view(cfg),
    }


def _clean_analysis_patch(body: dict) -> dict:
    """Type-check the Stock Analysis settings from the Edit modal."""
    out: dict = {}
    nums = {"max_candidates": (0, 60, int), "min_mentions": (1, 20, int),
            "lookback_hours": (1, 168, int), "min_market_cap_b": (0, 5000, float),
            "buy_min_score": (0, 100, float), "sell_below_score": (0, 100, float),
            "min_score_to_publish": (0, 100, float), "retention_days": (1, 365, int)}
    for k, (lo, hi, typ) in nums.items():
        if k in body:
            try:
                out[k] = max(lo, min(hi, typ(body[k])))
            except (TypeError, ValueError):
                pass
    for k in ("discovery_enabled", "include_etfs", "verdict_uses_overlay", "street_consensus",
              "use_llm", "slack_digest"):
        if k in body:
            out[k] = bool(body[k])
    for k in ("sectors_include", "sectors_exclude"):
        if k in body:
            v = body[k]
            if isinstance(v, str):
                v = v.split(",")
            out[k] = [str(x).strip() for x in (v or []) if str(x).strip()]
    b, sb = out.get("buy_min_score"), out.get("sell_below_score")
    if b is not None and sb is not None and sb > b:
        out["sell_below_score"] = b
    return out


def _schedule_label(cfg: dict) -> str:
    if cfg.get("schedule_type") == "daily_time":
        return f"Daily at {cfg.get('daily_time', '18:00')} ({cfg.get('timezone', '')})"
    v, u = cfg.get("interval_value", 1), cfg.get("interval_unit", "hour")
    return f"Every {v} {u}{'s' if v != 1 else ''}"


@app.get("/api/agents")
def api_agents_list():
    scheduler = get_scheduler()
    return {
        "scheduler_backend": scheduler.backend(),
        "agents": [_agent_view(aid) for aid in agents_store.all_agent_ids()],
        "templates": [{"template": t, "agent_name": r["agent_name"], "agent_type": r["agent_type"],
                       "description": r["description"]} for t, r in agents_store.REGISTRY.items()],
    }


@app.post("/api/agents")
async def api_agent_create(request: Request):
    """Create a new agent configuration (optionally cloned from another). `template`
    picks the kind: stock_news_collector (default) or stock_analysis_agent."""
    body = await request.json()
    clone_from = body.get("clone_from")
    if clone_from and agents_store.get_config(clone_from) is None:
        return JSONResponse({"error": "unknown clone source"}, status_code=404)
    template = body.get("template") or agents_store.BASE_TEMPLATE
    if template not in agents_store.REGISTRY:
        return JSONResponse({"error": "unknown template"}, status_code=400)
    cfg = agents_store.create_instance(
        agent_name=body.get("agent_name"), clone_from=clone_from, template=template)
    return _agent_view(cfg["agent_id"])


@app.get("/api/agents/{agent_id}")
def api_agent_get(agent_id: str):
    view = _agent_view(agent_id)
    if not view:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    return view


@app.post("/api/agents/{agent_id}/run")
async def api_agent_run(agent_id: str, request: Request):
    """Run a config now. Optional JSON body {tickers, query, trigger_source} runs an
    ad-hoc set (e.g. from Search) without persisting the tickers."""
    cfg = agents_store.get_config(agent_id)
    if not cfg:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    body = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — no body = plain manual run
        pass
    override = body.get("tickers")
    if isinstance(override, str):
        override = [t.strip().upper() for t in override.replace("\n", ",").split(",") if t.strip()]
    elif isinstance(override, list):
        override = [str(t).strip().upper() for t in override if str(t).strip()]
    else:
        override = None
    trig = body.get("trigger_source") or "manual"
    return agent_runner.run_async(agent_id, cfg, trigger_source=trig,
                                  query=body.get("query", ""), tickers_override=override)


@app.post("/api/agents/{agent_id}/schedule")
async def api_agent_schedule(agent_id: str, request: Request):
    if agents_store.get_config(agent_id) is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    body = await request.json()
    allowed = ("agent_name", "description", "enabled", "schedule_type",
               "interval_value", "interval_unit", "daily_time", "timezone",
               "query", "tickers", "sources", "min_relevance_score", "min_impact_score",
               "retention_days", "dedup", "use_llm")
    patch = {k: body[k] for k in allowed if k in body}
    if agents_store.template_of(agent_id) == agents_store.ANALYSIS_TEMPLATE:
        patch.update(_clean_analysis_patch(body))
    if isinstance(patch.get("tickers"), str):
        patch["tickers"] = [t.strip().upper() for t in patch["tickers"].replace("\n", ",").split(",") if t.strip()]
    if "tickers" in patch and isinstance(patch["tickers"], list):
        patch["tickers"] = [str(t).strip().upper() for t in patch["tickers"] if str(t).strip()]
    if "query" in patch:
        patch["query"] = (patch["query"] or "").strip()
    # If a plain-English statement is provided without an explicit ticker list,
    # resolve it server-side so the saved config (and the card) reflect real tickers.
    if patch.get("query") and not patch.get("tickers"):
        res = nl_tickers.resolve(patch["query"])
        if res.get("ok"):
            patch["tickers"] = res["tickers"]
    cfg = agents_store.save_config(agent_id, patch)
    # Recompute next run from the new schedule when enabled.
    nxt = compute_next_run(cfg) if cfg.get("enabled") else None
    cfg = agents_store.save_config(agent_id, {"next_run_at": nxt})
    return _agent_view(agent_id)


@app.post("/api/agents/{agent_id}/resolve")
async def api_agent_resolve(agent_id: str, request: Request):
    """Preview: turn a plain-English statement into candidate tickers (no save)."""
    if agents_store.get_config(agent_id) is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    body = await request.json()
    res = nl_tickers.resolve(body.get("query", ""))
    if not res.get("ok"):
        return JSONResponse({"error": res.get("error", "could not resolve")}, status_code=422)
    return res


@app.post("/api/agents/{agent_id}/enable")
def api_agent_enable(agent_id: str):
    if agents_store.get_config(agent_id) is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    cfg = agents_store.save_config(agent_id, {"enabled": True})
    agents_store.save_config(agent_id, {"next_run_at": compute_next_run(cfg)})
    return _agent_view(agent_id)


@app.post("/api/agents/{agent_id}/disable")
def api_agent_disable(agent_id: str):
    if agents_store.get_config(agent_id) is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    agents_store.save_config(agent_id, {"enabled": False, "next_run_at": None})
    return _agent_view(agent_id)


@app.post("/api/agents/{agent_id}/delete")
def api_agent_delete(agent_id: str, purge: int = 1):
    """Delete a configuration. By default also purges the data behind it: its
    Broker run history, log file and generated config, plus collected
    articles/signals for tickers no longer tracked by any remaining config
    (shared-ticker articles are kept so other collectors aren't blinded)."""
    cfg = agents_store.get_config(agent_id)
    if cfg is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    own_tickers = {(t or "").upper() for t in (cfg.get("tickers") or []) if t}
    agents_store.delete_config(agent_id)  # default id reverts to defaults; instance disappears

    purged: dict = {}
    if purge and cfg.get("template") == agents_store.ANALYSIS_TEMPLATE:
        purged = {**stock_recs.purge(agent_id),
                  "logs_deleted": news_data.delete_logs(agents_store.DATA_DIR, agent_id)}
        cpath = agents_store.CONFIG_DIR / f"_analysis_{agent_id}.json"
        purged["config_deleted"] = cpath.exists()
        cpath.unlink(missing_ok=True)
    elif purge:
        dd, cdir = agents_store.DATA_DIR, agents_store.CONFIG_DIR
        exclusive = sorted(own_tickers - agents_store.tracked_tickers())  # remaining after delete
        purged = {
            "tickers": exclusive,
            "articles": news_data.purge_articles(dd, exclusive),
            "runs_removed": news_data.purge_broker_runs(dd, agent_id),
            "logs_deleted": news_data.delete_logs(dd, agent_id),
            "config_deleted": news_data.delete_collector_config(cdir, agent_id),
        }

    view = _agent_view(agent_id)  # None for a removed instance; reset view for the default
    return {"deleted": True, "agent_id": agent_id, "purged": purged, "agent": view}


@app.get("/api/agents/{agent_id}/results")
def api_agent_results(agent_id: str):
    cfg = agents_store.get_config(agent_id)
    if cfg is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    if cfg.get("template") == agents_store.ANALYSIS_TEMPLATE:
        return {**stock_recs.results(agent_id), "agent_name": cfg["agent_name"],
                "agent_type": cfg["agent_type"], "running": agent_runner.is_running(agent_id)}
    summary = news_runs.results_summary(agents_store.DATA_DIR, agent_id)
    # Prefer the Broker-side record so the header shows the right run for this
    # instance (counts/trigger). Classified/signal storage is shared across configs.
    brun = news_runs.latest_broker_run(agents_store.DATA_DIR, agent_id)
    if brun:
        summary["last_run"] = brun
        summary["totals"] = {
            "articles_collected": brun.get("articles_collected", summary["totals"].get("articles_collected")),
            "articles_relevant": brun.get("articles_relevant", summary["totals"].get("articles_relevant")),
            "signals_generated": summary["totals"].get("signals_generated"),
            "signals_positive": summary["totals"].get("signals_positive"),
            "signals_negative": summary["totals"].get("signals_negative"),
        }
    summary["history"] = news_runs.broker_run_history(agents_store.DATA_DIR, agent_id, limit=20)
    summary["running"] = agent_runner.is_running(agent_id)
    return summary


_SEARCH_AGENT_PREFIX = "🔎 Search: "


@app.post("/api/news_collector/search_run")
async def api_news_collector_search_run(request: Request):
    """From the Search screen: create (or reuse) a managed News Collector config
    seeded with the current query + tickers — so it shows up in the Agents section —
    and run its background collection now (trigger_source='search'). Never blocks
    search; failures are isolated."""
    body = await request.json()
    raw = body.get("tickers")
    if isinstance(raw, str):
        raw = raw.replace("\n", ",").split(",")
    tickers = [str(t).strip().upper() for t in (raw or []) if str(t).strip()][:25]
    if not tickers:
        return JSONResponse({"error": "no tickers provided"}, status_code=400)
    query = (body.get("query") or "").strip()

    # Reuse the search-created collector for this same query (avoid piling up
    # duplicates); otherwise create a new managed instance so it appears in Agents.
    agent_id = None
    for aid in agents_store.all_agent_ids():
        if aid == agents_store.BASE_TEMPLATE:
            continue
        c = agents_store.get_config(aid)
        if c and (c.get("agent_name", "").startswith(_SEARCH_AGENT_PREFIX)
                  and (c.get("query", "") == query)):
            agent_id = aid
            break
    if not agent_id:
        label = query or ", ".join(tickers[:4])
        created = agents_store.create_instance(agent_name=(_SEARCH_AGENT_PREFIX + label)[:48])
        agent_id = created["agent_id"]

    # Persist the tracking statement + tickers so the Agents card reflects them.
    agents_store.save_config(agent_id, {"query": query, "tickers": tickers})
    cfg = agents_store.get_config(agent_id)
    res = agent_runner.run_async(agent_id, cfg, trigger_source="search",
                                 query=query, tickers_override=tickers)
    return {**res, "agent_id": agent_id, "agent_name": cfg.get("agent_name"),
            "tickers": tickers}


@app.get("/api/news_collector/runs")
def api_news_collector_runs(trigger_source: str = "all", agent_id: str = "",
                            limit: int = 100):
    """All Broker-attributed collector runs (scheduled / manual / search) for the
    Run History view, with optional trigger-source and agent filters."""
    return {
        "runs": news_runs.broker_run_history(
            agents_store.DATA_DIR, agent_id or None, trigger_source, limit),
    }


_BRIEF_CACHE: dict[str, dict] = {}


def _brief_anthropic(prompt: str, key: str) -> str | None:
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    msg = _models.with_fallback(_models.CLAUDE_FAST, lambda mdl: _models.anthropic_create(client,
        model=mdl, max_tokens=450, system=stock_recs.BRIEF_SYSTEM,
        messages=[{"role": "user", "content": prompt}]))
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip() or None


def _brief_openai(prompt: str, key: str) -> str | None:
    from openai import OpenAI
    client = OpenAI(api_key=key)
    resp = _models.with_fallback(_models.GPT_FAST, lambda mdl: _models.openai_create(client,
        model=mdl, messages=[{"role": "system", "content": stock_recs.BRIEF_SYSTEM},
                             {"role": "user", "content": prompt}],
        max_completion_tokens=500, reasoning_effort="minimal"))
    return (resp.choices[0].message.content or "").strip() or None


@app.get("/api/agents/{agent_id}/brief")
def api_agent_brief(agent_id: str):
    """Written summary of the latest Stock Analysis run. The model only describes the
    engine's verdicts (it is told they are final); it never produces or changes one."""
    cfg = agents_store.get_config(agent_id)
    if cfg is None or cfg.get("template") != agents_store.ANALYSIS_TEMPLATE:
        return JSONResponse({"error": "unknown stock analysis agent"}, status_code=404)
    if not cfg.get("use_llm", True):
        return {"ok": False, "error": "the written brief is switched off for this agent"}
    res = stock_recs.results(agent_id)
    rid = (res.get("run") or {}).get("run_id")
    if rid and _BRIEF_CACHE.get(agent_id, {}).get("run_id") == rid:
        return _BRIEF_CACHE[agent_id]
    prompt = stock_recs.brief_prompt(res)
    if not prompt:
        return {"ok": False, "error": "no recommendations yet — run the agent first"}
    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        return {"ok": False, "error": "no AI provider configured"}
    text, provider, err = _models.cascade(akey, okey,
        claude_fn=lambda k: _brief_anthropic(prompt, k),
        gpt_fn=lambda k: _brief_openai(prompt, k), task="summaries")
    if not text:
        return {"ok": False, "error": _err_detail(err) if err else "brief failed"}
    out = {"ok": True, "run_id": rid, "brief": text, "provider": provider}
    _BRIEF_CACHE[agent_id] = out
    return out


@app.get("/api/recommendations/latest")
def api_recommendations_latest(agent_id: str = ""):
    """Latest engine-decided BUY/HOLD/SELL list — one Stock Analysis instance, or the
    most recently run one when agent_id is omitted."""
    ids = [a for a in agents_store.all_agent_ids()
           if agents_store.template_of(a) == agents_store.ANALYSIS_TEMPLATE]
    if agent_id:
        if agent_id not in ids:
            return JSONResponse({"error": "unknown stock analysis agent"}, status_code=404)
        ids = [agent_id]
    best = None
    for a in ids:
        r = stock_recs.results(a)
        at = (r.get("run") or {}).get("completed_at") or ""
        if r["available"] and (best is None or at > best[0]):
            best = (at, a, r)
    if not best:
        return {"available": False}
    return {**best[2], "agent_name": (agents_store.get_config(best[1]) or {}).get("agent_name")}


@app.get("/api/agents/{agent_id}/logs")
def api_agent_logs(agent_id: str, lines: int = 200):
    if agents_store.get_config(agent_id) is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    return {"agent_id": agent_id, "lines": agent_runner.tail_log(agent_id, lines)}


_SUMMARY_SYSTEM = (
    "You are Artik Broker's news summarizer. Given recent news headlines about one "
    "stock, write a concise 2-3 sentence plain-English summary of the key developments "
    "and the overall sentiment/trend. Be specific and factual; only use what the "
    "headlines state. No preamble, no bullet points, no disclaimers."
)


def _summarize_anthropic(prompt: str, key: str) -> str | None:
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    msg = _models.with_fallback(_models.CLAUDE_FAST, lambda mdl: _models.anthropic_create(client,
        model=mdl, max_tokens=350,
        system=_SUMMARY_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    ))
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip() or None


def _summarize_openai(prompt: str, key: str) -> str | None:
    from openai import OpenAI
    client = OpenAI(api_key=key)
    resp = _models.with_fallback(_models.GPT_FAST, lambda mdl: _models.openai_create(client,
        model=mdl,
        messages=[{"role": "system", "content": _SUMMARY_SYSTEM},
                  {"role": "user", "content": prompt}],
        max_completion_tokens=400, reasoning_effort="minimal",
    ))
    return (resp.choices[0].message.content or "").strip() or None


@app.get("/api/news_summary")
def api_news_summary(ticker: str = Query(..., description="ticker to summarize news for")):
    """AI summary of a ticker's recent collected headlines (primary provider, then the other)."""
    tk = (ticker or "").strip().upper()
    if not tk:
        return JSONResponse({"ok": False, "error": "empty ticker"}, status_code=400)
    rows = news_runs.headlines_for_ticker(agents_store.DATA_DIR, tk, limit=25)
    if not rows:
        return {"ok": False, "ticker": tk, "error": "no collected articles for this ticker"}

    lines = []
    for c in rows:
        sent = c.get("sentiment") or ""
        src = (c.get("source") or "").split(":")[0]
        when = (c.get("published") or "")[:10]
        lines.append(f"- {c.get('headline','')} ({src}{', '+when if when else ''}{', '+sent if sent else ''})")
    prompt = (f"Recent news headlines about {tk}:\n" + "\n".join(lines)
              + f"\n\nSummarize the news about {tk} in 2-3 sentences.")

    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        return {"ok": False, "ticker": tk, "error": "no AI provider configured", "count": len(rows)}
    summary, provider, err = _models.cascade(akey, okey,
        claude_fn=lambda k: _summarize_anthropic(prompt, k),
        gpt_fn=lambda k: _summarize_openai(prompt, k), task="summaries")
    last_err = _err_detail(err) if err else None
    if not summary:
        return {"ok": False, "ticker": tk, "error": last_err or "summary failed", "count": len(rows)}
    return {"ok": True, "ticker": tk, "summary": summary, "provider": provider, "count": len(rows)}


@app.get("/api/news_signals/{ticker}")
def api_news_signals(ticker: str):
    """Read-only: the active news overlay for one ticker (or available=false)."""
    ov = news_signals.overlay_for(ticker)
    if not ov:
        return {"available": False, "ticker": ticker.upper(),
                "backend": news_signals.backend()}
    return {"available": True, "backend": news_signals.backend(), **ov}


# ══════════════════════════════════════════════════════════════════════════════
# Strategy page — imported sell plans tracked against logged sales and snapshots.
# Admin-only (_ADMIN_ONLY "/api/strategy" + the ownership check below). Records and
# recommends only: nothing here calls a broker order or transfer endpoint.
# ══════════════════════════════════════════════════════════════════════════════
_SPX_CACHE: dict = {"at": 0.0, "data": None}
_SPX_TTL = 900
_ST_PRICE_CACHE: dict = {}
_ST_PRICE_TTL = 900
_ST_SHARE_TOL = 0.01      # share-count rounding differences between statements and broker snapshots


def _st_ctx(request: Request) -> tuple[int | None, bool, str]:
    u = _user(request) or {}
    is_admin = OPEN_MODE or u.get("role") == "admin"
    return u.get("id"), is_admin, u.get("username") or ("dev" if OPEN_MODE else "unknown")


def _st_plan(request: Request, plan_id: int):
    uid, is_admin, _ = _st_ctx(request)
    if not is_admin:                         # defense in depth — the auth gate already 403s
        return None, JSONResponse({"error": "admin only"}, status_code=403)
    plan = strategy_store.get_plan(plan_id, uid, is_admin)
    if not plan:
        return None, JSONResponse({"error": "plan not found"}, status_code=404)
    return plan, None


def _st_err(e: Exception, status: int = 400):
    return JSONResponse({"error": str(e)}, status_code=status)


async def _st_body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return b if isinstance(b, dict) else {}


def _spx_daily() -> list:
    """S&P 500 daily closes (oldest first), cached 15 min. [] when Yahoo is unavailable."""
    now = time.time()
    if _SPX_CACHE["data"] is not None and now - _SPX_CACHE["at"] < _SPX_TTL:
        return _SPX_CACHE["data"]
    out = []
    try:
        h = yf.Ticker("^GSPC").history(period="2y", interval="1d", auto_adjust=False)
        for idx, row in h.iterrows():
            c = row.get("Close")
            if c is not None and c == c:
                out.append((idx.date(), float(c)))
    except Exception as e:  # noqa: BLE001
        print(f"[strategy] S&P 500 history failed: {type(e).__name__}: {e}")
    if out:
        _SPX_CACHE.update(at=now, data=out)
    return out


def _st_market() -> dict:
    daily = _spx_daily()
    if not daily:
        return {"available": False, "reason": "S&P 500 data unavailable (Yahoo)"}
    return strategy_rules.market_snapshot(daily)


def _st_account_key(label: str) -> tuple[str | None, str | None]:
    """'Schwab ••1234' → ('schwab', '1234'); 'E*TRADE ••5678' → ('etrade', '5678')."""
    low = (label or "").lower()
    src = "schwab" if "schwab" in low else ("etrade" if ("e*trade" in low or "etrade" in low) else
                                            ("ibkr" if "ibkr" in low else None))
    m = re.search(r"(\d{4})\s*$", label or "")
    return src, (m.group(1) if m else None)


def _st_snapshots(accounts: list[str]) -> dict[str, list[dict]]:
    """All stored broker snapshots per plan account, newest first, with holdings as
    {symbol: {qty, price}} (summed across lots)."""
    meta = portfolio_store.list_snapshots()
    out: dict[str, list[dict]] = {a: [] for a in accounts}
    for acct in accounts:
        src, end = _st_account_key(acct)
        if not end:
            continue
        for m in meta:
            if str(m.get("account_ending") or "") != end or (src and m.get("source") != src):
                continue
            snap = portfolio_store.get(m["id"])
            if not snap:
                continue
            hold: dict[str, dict] = {}
            for h in snap.get("holdings") or []:
                sym = str(h.get("ticker") or h.get("symbol") or "").upper()
                if not sym:
                    continue
                e = hold.setdefault(sym, {"qty": 0.0, "price": None})
                e["qty"] += float(h.get("qty") or 0)
                if h.get("price") not in (None, ""):
                    e["price"] = float(h["price"])
            out[acct].append({"id": m["id"], "created_at": m.get("created_at"), "holdings": hold})
    return out


def _st_loss_sales(plan: dict) -> list[dict]:
    uid = plan.get("user_id")
    return strategy_store.loss_sales(uid, is_admin=uid is None)


def _st_positions(symbols: set[str]) -> dict:
    """Current shares per symbol per account: the newest snapshot of each broker account,
    minus sales and plus buys logged in ANY plan after that snapshot was taken."""
    latest: dict[tuple, dict] = {}
    for m in portfolio_store.list_snapshots():
        key = (m.get("source"), str(m.get("account_ending") or ""))
        if key[1] and (key not in latest or (m.get("created_at") or "") > (latest[key].get("created_at") or "")):
            latest[key] = m
    out: dict[str, dict] = {sym: {"accounts": {}, "shares": 0.0} for sym in symbols}
    asof: dict[str, str] = {}
    snap_at: dict[str, str] = {}
    for m in latest.values():
        snap = portfolio_store.get(m["id"]) or {}
        label = m.get("label") or f"{m.get('source')} ••{m.get('account_ending')}"
        asof[label] = (m.get("created_at") or "")[:10]
        snap_at[label] = m.get("created_at") or ""
        for h in snap.get("holdings") or []:
            sym = str(h.get("ticker") or h.get("symbol") or "").upper()
            if sym in out:
                out[sym]["accounts"][label] = out[sym]["accounts"].get(label, 0.0) + float(h.get("qty") or 0)
    trades = []
    for pl in strategy_store.list_plans(None, True):
        trades += strategy_store.bundle(pl["id"])["sales"]
    for t in trades:
        sym, acct = t["symbol"], t["account"]
        if t.get("deleted_at") or sym not in out or acct not in asof:
            continue
        if not strategy_rules.trade_after_snapshot(t.get("trade_date"), t.get("created_at"), snap_at[acct]):
            continue                          # already reflected in the snapshot
        sign = 1.0 if t.get("side") == "buy" else -1.0
        out[sym]["accounts"][acct] = max(out[sym]["accounts"].get(acct, 0.0) + sign * float(t["shares"]), 0.0)
    for v in out.values():
        v["accounts"] = {a: round(q, 4) for a, q in v["accounts"].items() if q > 1e-6}
        v["shares"] = round(sum(v["accounts"].values()), 4)
    return {"positions": out, "snapshot_dates": asof}


def _st_buy_view(plan: dict) -> dict:
    """Buy plan: tranche items with budget progress, buys logged, wash-sale blocks from
    loss sales in any plan, and current positions for the plan's symbols."""
    b = strategy_store.bundle(plan["id"])
    budget = float((plan.get("targets") or {}).get("buy_budget") or 0)
    items = strategy_rules.buy_item_progress(b["items"], b["sales"], budget)
    pos = _st_positions({i["symbol"] for i in items})
    return {"plan": plan, "items": items, "buys": b["sales"], "keeps": [], "sales": b["sales"], "cash": b["cash"],
            "progress": strategy_rules.buy_progress(plan, items),
            "wash_blocks": strategy_rules.wash_blocks(_st_loss_sales(plan)),
            "positions": pos["positions"], "snapshots": pos["snapshot_dates"],
            "audit": strategy_store.audit_log(plan["id"], 50)}


def _st_view(plan: dict) -> dict:
    """Plan + items-with-progress + keeps-vs-latest-snapshot + wash watch + progress."""
    if plan.get("kind") == "buy":
        return _st_buy_view(plan)
    b = strategy_store.bundle(plan["id"])
    items = strategy_rules.item_progress(b["items"], b["sales"])
    accounts = sorted({i["account"] for i in b["items"]} | {k["account"] for k in b["keeps"]}
                      | set(((plan.get("targets") or {}).get("margin") or {}).keys()))
    snaps = _st_snapshots(accounts)
    latest = {a: (s[0] if s else None) for a, s in snaps.items()}
    keeps = []
    for k in b["keeps"]:
        snap = latest.get(k["account"])
        cur = (snap["holdings"].get(k["symbol"]) or {}) if snap else {}
        unsold = sum(i["remaining_shares"] for i in items
                     if i["account"] == k["account"] and i["symbol"] == k["symbol"])
        qty = cur.get("qty") if snap else None
        flag = None
        if qty is not None:              # brokers round fractional shares differently → small tolerance
            if qty + _ST_SHARE_TOL < k["keep_shares"]:
                flag = "below keep — oversold?"
            elif qty > k["keep_shares"] + unsold + _ST_SHARE_TOL:
                flag = "more than planned"
            elif qty > k["keep_shares"] + _ST_SHARE_TOL:
                flag = "sale pending"
        keeps.append({**k, "current_shares": qty, "price": cur.get("price"),
                      "value": (qty * cur["price"]) if (qty is not None and cur.get("price")) else None,
                      "snapshot_at": snap["created_at"] if snap else None, "flag": flag})
    # wash-sale watch: compare loss sales against snapshots taken after them
    allowed: dict[tuple[str, str], float] = {}
    for k in b["keeps"]:
        allowed[(k["account"], k["symbol"])] = allowed.get((k["account"], k["symbol"]), 0.0) + k["keep_shares"]
    for i in items:
        allowed[(i["account"], i["symbol"])] = allowed.get((i["account"], i["symbol"]), 0.0) + i["remaining_shares"]
    after = [{"account": a, "created_at": s["created_at"],
              "holdings": {sym: v["qty"] for sym, v in s["holdings"].items()}}
             for a, lst in snaps.items() for s in lst]
    wash = strategy_rules.wash_watch(b["sales"], after, allowed)
    return {"plan": plan, "items": items, "keeps": keeps, "sales": b["sales"], "cash": b["cash"],
            "progress": strategy_rules.progress(plan, b["items"], b["sales"], b["cash"]),
            "wash_watch": wash,
            "snapshots": {a: (latest[a]["created_at"] if latest[a] else None) for a in accounts},
            "audit": strategy_store.audit_log(plan["id"], 50)}


# ── Fairlead Analysis (admin-only via _ADMIN_ONLY "/api/fairlead" + the checks below) ──
@app.get("/api/fairlead/runs")
def api_fairlead_runs(request: Request):
    uid, is_admin, _ = _st_ctx(request)
    if not is_admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    return {"runs": fairlead_store.list_runs(uid, is_admin)}


@app.get("/api/fairlead")
def api_fairlead(request: Request, run_id: int | None = Query(None)):
    uid, is_admin, _ = _st_ctx(request)
    if not is_admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    run = fairlead_store.get_run(uid, is_admin, run_id)
    if run is None:
        return JSONResponse({"error": "no Fairlead run saved yet" if run_id is None else "run not found"},
                            status_code=404)
    return run


@app.post("/api/fairlead/runs")
async def api_fairlead_save(request: Request):
    uid, is_admin, actor = _st_ctx(request)
    if not is_admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    b = await _st_body(request)
    try:
        rid = fairlead_store.save_run(uid, b.get("as_of"), b.get("records"), actor, b.get("title"),
                                      b.get("guide_text"), b.get("notes") if isinstance(b.get("notes"), dict) else None)
    except fairlead_store.FairleadError as e:
        return _st_err(e)
    return {"ok": True, "id": rid}


@app.post("/api/strategy/restore")
async def api_strategy_restore(request: Request):
    """Admin-only, one-shot: load Strategy plans + Fairlead runs exported from another DB.
    Refuses when this DB already has any plan or run, so it never overwrites or duplicates."""
    uid, is_admin, actor = _st_ctx(request)
    if not is_admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    try:
        counts = strategy_transfer.restore_all(await _st_body(request), uid, actor)
    except strategy_transfer.TransferError as e:
        return _st_err(e, 409 if "not empty" in str(e) else 400)
    return {"ok": True, "restored": counts}


@app.get("/api/strategy/plans")
def api_strategy_plans(request: Request):
    uid, is_admin, _ = _st_ctx(request)
    if not is_admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    return {"plans": strategy_store.list_plans(uid, is_admin)}


@app.post("/api/strategy/plans/import")
async def api_strategy_import(request: Request):
    uid, is_admin, actor = _st_ctx(request)
    if not is_admin:
        return JSONResponse({"error": "admin only"}, status_code=403)
    body = await _st_body(request)
    raw = body.get("plan") if isinstance(body.get("plan"), dict) else body
    try:
        pid = strategy_store.import_plan(uid, raw, actor, replace=bool(body.get("replace")))
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True, "id": pid}


@app.get("/api/strategy/plans/{plan_id}/reports")
def api_strategy_reports(plan_id: int, request: Request, report_id: int | None = Query(None)):
    """The plan's current analysis report (or one by id) plus the list of every report."""
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    return {"report": strategy_store.get_report(plan_id, report_id), "reports": strategy_store.list_reports(plan_id)}


@app.post("/api/strategy/plans/{plan_id}/reports")
async def api_strategy_report_save(plan_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    try:
        rid = strategy_store.add_report(plan_id, await _st_body(request), _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True, "id": rid}


@app.get("/api/strategy/plans/{plan_id}")
def api_strategy_plan(plan_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    return _st_view(plan)


@app.patch("/api/strategy/plans/{plan_id}")
async def api_strategy_patch(plan_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    try:
        strategy_store.patch_plan(plan_id, await _st_body(request), _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True}


@app.patch("/api/strategy/plans/{plan_id}/items/{item_id}")
async def api_strategy_item(plan_id: int, item_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    try:
        strategy_store.set_item_status(plan_id, item_id, str((await _st_body(request)).get("status") or ""),
                                       _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True}


@app.post("/api/strategy/plans/{plan_id}/sales")
async def api_strategy_add_sale(plan_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    try:
        sale = strategy_store.add_sale(plan_id, await _st_body(request), _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True, "sale": sale}


def _st_sale_plan(request: Request, sale_id: int):
    pid = strategy_store.sale_plan_id(sale_id)
    if pid is None:
        return None, JSONResponse({"error": "sale not found"}, status_code=404)
    return _st_plan(request, pid)


@app.patch("/api/strategy/sales/{sale_id}")
async def api_strategy_edit_sale(sale_id: int, request: Request):
    plan, err = _st_sale_plan(request, sale_id)
    if err:
        return err
    try:
        strategy_store.update_sale(plan["id"], sale_id, await _st_body(request), _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True}


@app.delete("/api/strategy/sales/{sale_id}")
def api_strategy_delete_sale(sale_id: int, request: Request):
    plan, err = _st_sale_plan(request, sale_id)
    if err:
        return err
    try:
        strategy_store.delete_sale(plan["id"], sale_id, _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True}


@app.post("/api/strategy/plans/{plan_id}/cash")
async def api_strategy_add_cash(plan_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    try:
        cid = strategy_store.add_cash(plan_id, await _st_body(request), _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True, "id": cid}


@app.delete("/api/strategy/plans/{plan_id}/cash/{cash_id}")
def api_strategy_delete_cash(plan_id: int, cash_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    try:
        strategy_store.delete_cash(plan_id, cash_id, _st_ctx(request)[2])
    except strategy_store.StrategyError as e:
        return _st_err(e)
    return {"ok": True}


def _st_recommendation(plan: dict) -> dict:
    if plan.get("kind") == "buy":
        b = strategy_store.bundle(plan["id"])
        budget = float((plan.get("targets") or {}).get("buy_budget") or 0)
        items = strategy_rules.buy_item_progress(b["items"], b["sales"], budget)
        market = _st_market()
        blocks = strategy_rules.wash_blocks(_st_loss_sales(plan))
        rec = strategy_rules.buy_recommend(plan, items, market, blocks)
        return {"recommendation": rec, "market": market, "triggers": plan.get("triggers") or {},
                "fairlead_stance": plan.get("fairlead_stance"), "kind": "buy"}
    b = strategy_store.bundle(plan["id"])
    items = strategy_rules.item_progress(b["items"], b["sales"])
    market = _st_market()
    rec = strategy_rules.recommend(plan, items, b["cash"], market, sales=b["sales"])
    return {"recommendation": rec, "market": market, "triggers": plan.get("triggers") or {},
            "fairlead_stance": plan.get("fairlead_stance")}


@app.get("/api/strategy/plans/{plan_id}/recommendation")
def api_strategy_recommendation(plan_id: int, request: Request):
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    return _st_recommendation(plan)


@app.post("/api/strategy/plans/{plan_id}/explain")
def api_strategy_explain(plan_id: int, request: Request):
    """Optional plain-English narrative of the rule result. It describes the decision;
    it never changes it (the action returned is the deterministic one)."""
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    r = _st_recommendation(plan)
    rec, mk = r["recommendation"], r["market"]
    facts = {"action": rec["action"], "rule": rec["rule"], "reason": rec["reason"],
             "next_trigger": rec.get("next_trigger"),
             ("items_to_buy" if plan.get("kind") == "buy" else "items_to_sell"): len(rec["items"]),
             "market": {k: mk.get(k) for k in ("as_of", "close", "ma50", "ma200", "rsi", "weekly_close")}
             if mk.get("available") else "unavailable",
             "triggers": r["triggers"], "fairlead_stance": r["fairlead_stance"]}
    prompt = (f"Explain this portfolio {'buy' if plan.get('kind') == 'buy' else 'sell'}-plan recommendation "
              "to the account owner in 3-4 plain sentences. "
              "Use ONLY these facts; do not change the recommendation, add new advice, or invent numbers.\n\n"
              + json.dumps(facts, default=str))
    akey, okey = _anthropic_key(), _openai_key()
    if not akey and not okey:
        return {"ok": False, "error": "no AI provider configured", "recommendation": rec}
    text, provider, e = _models.cascade(akey, okey,
        claude_fn=lambda k: _summarize_anthropic(prompt, k),
        gpt_fn=lambda k: _summarize_openai(prompt, k), task="summaries")
    if not text:
        return {"ok": False, "error": _err_detail(e) if e else "explanation failed", "recommendation": rec}
    return {"ok": True, "explanation": text, "provider": provider, "ai_generated": True, "recommendation": rec}


@app.get("/api/strategy/plans/{plan_id}/snapshot-diff")
def api_strategy_snapshot_diff(plan_id: int, request: Request):
    """Propose sales from broker snapshots: per account, the newest snapshot taken BEFORE
    the plan was imported is the baseline (falls back to the plan's own numbers); the
    newest snapshot AFTER it shows what's left. Proposals are never auto-applied."""
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    if plan.get("kind") == "buy":
        return {"proposals": [], "notes": ["Snapshot sync proposes sales for sell plans only. Log buys with "
                                           "'Log buy' — current positions above already read the newest snapshots."]}
    b = strategy_store.bundle(plan_id)
    items = strategy_rules.item_progress(b["items"], b["sales"])
    accounts = sorted({i["account"] for i in items})
    snaps = _st_snapshots(accounts)
    cutoff = plan.get("created_at") or ""
    keep_by = {}
    for k in b["keeps"]:
        keep_by[(k["account"], k["symbol"])] = keep_by.get((k["account"], k["symbol"]), 0.0) + k["keep_shares"]
    proposals, notes = [], []
    for acct in accounts:
        lst = snaps.get(acct) or []
        post = next((s for s in lst if (s["created_at"] or "") > cutoff), None)
        pre = next((s for s in lst if (s["created_at"] or "") <= cutoff), None)
        if not post:
            notes.append(f"{acct}: no snapshot since the plan was imported — take a fresh snapshot on the "
                         f"{'Schwab' if 'schwab' in acct.lower() else 'E*TRADE'} page.")
            continue
        by_sym: dict[str, list[dict]] = {}
        for i in items:
            if i["account"] == acct:
                by_sym.setdefault(i["symbol"], []).append(i)
        for sym, its in by_sym.items():
            planned_total = sum(float(i["planned_shares"]) for i in its)
            base = (pre["holdings"].get(sym) or {}).get("qty") if pre else None
            if base is None:
                base = planned_total + keep_by.get((acct, sym), 0.0)
            cur = (post["holdings"].get(sym) or {}).get("qty", 0.0)
            drop = max(base - cur, 0.0)
            logged = sum(float(i["sold_shares"]) for i in its)
            todo = min(drop, planned_total) - logged
            if todo <= _ST_SHARE_TOL:
                continue
            price = (post["holdings"].get(sym) or {}).get("price")
            if price is None and pre:
                price = (pre["holdings"].get(sym) or {}).get("price")
            for i in sorted(its, key=lambda x: strategy_rules.STEPS.index(x["step"])):
                if todo <= 1e-6:
                    break
                take = min(todo, float(i["remaining_shares"]))
                if take <= 1e-6:
                    continue
                proposals.append({"item_id": i["id"], "step": i["step"], "account": acct, "symbol": sym,
                                  "shares": round(take, 6), "price_hint": price,
                                  "snapshot_at": post["created_at"],
                                  "baseline": "snapshot" if pre else "plan"})
                todo -= take
    return {"proposals": proposals, "notes": notes}


_ST_SCORE_CACHE: dict = {}
_ST_SCORE_TTL = 6 * 3600
_ST_SCORE_BATCH = 25


@app.get("/api/strategy/plans/{plan_id}/scores")
def api_strategy_scores(plan_id: int, request: Request, symbols: str = Query("", description="comma-separated")):
    """Engine BUY/HOLD/SELL rows for plan symbols, in small batches (Yahoo throttles),
    cached 6 h. Only symbols that belong to the plan are scored; never calls a model."""
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    b = strategy_store.bundle(plan_id)
    allowed = {i["symbol"] for i in b["items"]} | {k["symbol"] for k in b["keeps"]}
    want = [s for s in dict.fromkeys(x.strip().upper() for x in symbols.split(",") if x.strip()) if s in allowed]
    want = want[:_ST_SCORE_BATCH]
    now = time.time()
    todo = [s for s in want if not (s in _ST_SCORE_CACHE and now - _ST_SCORE_CACHE[s]["at"] < _ST_SCORE_TTL)]
    if todo:
        with ThreadPoolExecutor(max_workers=3) as ex:
            for s, row in zip(todo, ex.map(lambda t: analyze_one(t, allow_llm=False), todo)):
                if row and row.get("score") is not None:          # don't cache failures — retry next time
                    _ST_SCORE_CACHE[s] = {"at": now, "row": row}
    out = {}
    for s in want:
        hit = _ST_SCORE_CACHE.get(s)
        out[s] = hit["row"] if hit else {"ticker": s, "error": "score unavailable right now"}
    return {"scores": out}


@app.get("/api/strategy/plans/{plan_id}/prices")
def api_strategy_prices(plan_id: int, request: Request):
    """Latest prices for the plan's symbols: Yahoo (cached 15 min) with the newest
    snapshot price as the fallback. Read-only."""
    plan, err = _st_plan(request, plan_id)
    if err:
        return err
    b = strategy_store.bundle(plan_id)
    syms = sorted({i["symbol"] for i in b["items"]} | {k["symbol"] for k in b["keeps"]})
    now = time.time()
    out: dict[str, dict] = {}
    need = [s for s in syms if not (s in _ST_PRICE_CACHE and now - _ST_PRICE_CACHE[s]["at"] < _ST_PRICE_TTL)]
    if need:
        ymap = {s: s.replace(".", "-") for s in need}
        try:
            df = yf.download(list(ymap.values()), period="5d", interval="1d", progress=False,
                             auto_adjust=False, threads=True, group_by="ticker")
            for s, y in ymap.items():
                try:
                    col = df[y]["Close"] if len(ymap) > 1 else df["Close"]
                    col = col.dropna()
                    if len(col):
                        _ST_PRICE_CACHE[s] = {"at": now, "price": float(col.iloc[-1]), "source": "yahoo",
                                              "as_of": str(col.index[-1].date())}
                except Exception:  # noqa: BLE001 — one bad ticker shouldn't sink the batch
                    pass
        except Exception as e:  # noqa: BLE001
            print(f"[strategy] price download failed: {type(e).__name__}: {e}")
    accts = {i["account"] for i in b["items"]} | {k["account"] for k in b["keeps"]}
    if plan.get("kind") == "buy":
        accts |= {m.get("label") for m in portfolio_store.list_snapshots() if m.get("label")}
    snaps = _st_snapshots(sorted(accts))
    snap_px: dict[str, tuple[float, str]] = {}
    for lst in snaps.values():
        if lst:
            for sym, v in lst[0]["holdings"].items():
                if v.get("price") and sym not in snap_px:
                    snap_px[sym] = (v["price"], lst[0]["created_at"])
    for s in syms:
        if s in _ST_PRICE_CACHE:
            out[s] = {k: _ST_PRICE_CACHE[s][k] for k in ("price", "source", "as_of")}
        elif s in snap_px:
            out[s] = {"price": snap_px[s][0], "source": "snapshot", "as_of": (snap_px[s][1] or "")[:10]}
    return {"prices": out}


@app.get("/")
def index():
    return FileResponse(HERE / "static" / "index.html")
