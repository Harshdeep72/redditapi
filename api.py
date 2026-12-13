import os
import re
import gzip
import hmac
import json
import time
import datetime
import random
import asyncio
from typing import Optional, Dict, Any, List
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from curl_cffi import requests as cffi_requests
from pydantic import BaseModel
from urllib.parse import urlparse, urlunparse

app = FastAPI()

@app.on_event("startup")
async def startup_event():
    try:
        import bot.db as db
        await db.init_db()
        print("[STARTUP] Database connection initialized successfully.")
    except Exception as e:
        print(f"[STARTUP] Error initializing database: {e}")

    # Verify each proxy can actually reach Reddit (a reachable TCP port is not
    # proof: free/socks lists routinely block Reddit at the exit node).
    async def _deferred_probe():
        await asyncio.sleep(5)
        try:
            await probe_proxies()
        except Exception as e:
            print(f"[STARTUP] Proxy probe failed: {e}")

    asyncio.create_task(_deferred_probe())

    # Load the verified cookie pool before any traffic: the pool is what makes
    # about.json reachable, and an empty pool means falling back to one session.
    try:
        COOKIE_POOL.load()
    except Exception as e:
        print(f"[STARTUP] Cookie pool load failed: {e}")

    async def _session_check():
        await asyncio.sleep(8)
        try:
            await reddit_session_state(force=True)
        except Exception as e:
            print(f"[STARTUP] Session check failed: {e}")

    asyncio.create_task(_session_check())

@app.on_event("shutdown")
async def shutdown_event():
    try:
        import bot.db as db
        await db.close()
        print("[SHUTDOWN] Database connection closed.")
    except Exception as e:
        print(f"[SHUTDOWN] Error closing database: {e}")


PROXY_FILE = "proxies.txt"
PROXIES: List[str] = []
PROXY_FAILURES: Dict[str, int] = {}
MAX_PROXY_FAILURES = 4  # Raised so a noisy proxy doesn't exhaust the pool too fast
# Statuses that mean "we never got the page": proxy plan/auth failures (402/407),
# Reddit network-security blocks (403), rate limits (429), legal blocks (451).
BLOCKED_STATUSES = (402, 403, 407, 429, 451)
FALLBACK_STATS = {"narrow_hit": 0, "fallback_fired": 0, "fallback_hit": 0, "total_miss": 0}

# Set PROXY_ENABLED=false in HF Space env vars to skip proxy entirely and go
# direct on every request.  Useful when the proxy port is firewalled by the
# hosting provider (e.g. port 823 is blocked from Hugging Face).
_PROXY_ENABLED = os.environ.get("PROXY_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on")
if not _PROXY_ENABLED:
    print("[PROXY] PROXY_ENABLED is false — all proxies disabled, requests will go direct.")

# -----------------------------------------------------------------------
# Two-tier concurrency control:
#
#  _PRIORITY_SEMAPHORE (3 slots):
#    Used by /check/comment, /check/post, /proxy/json — the endpoints
#    called by the automated liveness / hold-end checker.  These are
#    NEVER starved, even during a heavy Inspector bulk run.
#
#  _BULK_SEMAPHORE (3 slots):
#    Slow & Steady bulk fetches to mimic human browsing behavior.
#    Limits concurrency to 3 slots for bulk requests.
# -----------------------------------------------------------------------
_PRIORITY_SEMAPHORE = asyncio.Semaphore(3)
_BULK_SEMAPHORE     = asyncio.Semaphore(3)
_AUTHOR_SEMAPHORE   = asyncio.Semaphore(2)

IS_SINGLE_ROTATING_GATEWAY = False
PROXY_INDEX = 0

# In-memory caches (Key -> (Value, ExpiryTime))
SHORTLINK_CACHE: Dict[str, Any] = {}
POST_CACHE: Dict[str, Any] = {}
COMMENT_CACHE: Dict[str, Any] = {}
AUTHOR_CACHE: Dict[str, Any] = {}

# Last known-good karma per account. When Reddit is unreachable (dead proxy,
# expired cookie, IP block) we serve this instead of failing the whole sheet
# sync, flagged `stale: true`, and never as a fresh verification result.
KARMA_STALE: Dict[str, Any] = {}
KARMA_STALE_TTL = 7 * 24 * 3600


def remember_author(username: str, result: dict) -> None:
    if not username:
        return
    KARMA_STALE[username.lower()] = {"result": result, "saved_at": time.time()}


def recall_author(username: str) -> Optional[dict]:
    entry = KARMA_STALE.get((username or "").lower())
    if not entry:
        return None
    age = time.time() - entry["saved_at"]
    if age > KARMA_STALE_TTL:
        return None
    return {"result": entry["result"], "age_secs": int(age)}


# -----------------------------------------------------------------------
# Shared-secret gate for the bulk/karma service.
#
# The karma sheet sync asks for thousands of profiles. Running it against the
# same instance the bot uses for live verification starves the priority
# semaphore, so it gets its own deployment (`reddit-karma-api`) with
# KARMA_API_KEY set. When the variable is absent — the main OSINT service —
# nothing is gated and behaviour is byte-for-byte what it was.
# -----------------------------------------------------------------------
KARMA_API_KEY = os.environ.get("KARMA_API_KEY", "").strip()
KARMA_BATCH_MAX = max(1, min(100, int(os.environ.get("KARMA_BATCH_MAX", "30") or 30)))
COOKIE_AUDIT_MAX = int(os.environ.get("COOKIE_AUDIT_MAX", "30"))
KARMA_BATCH_CONCURRENCY = max(1, min(20, int(os.environ.get("KARMA_BATCH_CONCURRENCY", "5") or 5)))


def _key_ok(request: Optional[Request]) -> bool:
    if not KARMA_API_KEY:
        return True
    if request is None:
        return False
    provided = request.headers.get("x-api-key") or request.headers.get("x-karma-key") or ""
    return hmac.compare_digest(provided.strip(), KARMA_API_KEY)


def _unauthorized() -> Response:
    return Response(
        content=json.dumps({"success": False, "message": "Unauthorized"}),
        status_code=401,
        media_type="application/json",
    )


# -----------------------------------------------------------------------
# Dashboard metrics — what this deployment has actually done.
#
# Counters live in memory, so they reset on every deploy and describe "since
# this build started". The sheet-sync panel comes from outpost and survives
# restarts. Two honest clocks beat one number that lies about its window.
# -----------------------------------------------------------------------
_STARTED_AT = time.time()
SERVICE_NAME = os.environ.get("KARMA_SERVICE_NAME", "reddit-karma-api").strip()
METRICS: Dict[str, Any] = {
    "batches": 0,
    "accounts_requested": 0,
    "accounts_ok": 0,
    "accounts_missing": 0,
    "accounts_deleted": 0,
    "accounts_banned": 0,
    "accounts_suspended": 0,
    "accounts_failed": 0,
    "throttled_batches": 0,
    "unauthorized_calls": 0,
    "latency_ms_total": 0,
    "latency_samples": 0,
    "pool_bench_events": 0,
    "pool_retire_events": 0,
    "last_batch_at": None,
    "last_batch_accounts": 0,
    "last_batch_ms": 0,
    "last_batch_ok": 0,
    "last_batch_failed": 0,
    "last_provider_error": None,
    "days": {},
}


def _utc_day(ts: Optional[float] = None) -> str:
    return datetime.datetime.fromtimestamp(
        ts or time.time(), datetime.timezone.utc
    ).strftime("%Y-%m-%d")


def _day_bucket(day: Optional[str] = None) -> Dict[str, Any]:
    """Per-day counters, pruned to a rolling 90 days (older buckets are noise)."""
    key = day or _utc_day()
    bucket = METRICS["days"].get(key)
    if bucket is None:
        bucket = {
            "batches": 0,
            "accounts": 0,
            "ok": 0,
            "missing": 0,
            "deleted": 0,
            "banned": 0,
            "suspended": 0,
            "failed": 0,
            "throttled": 0,
            "latency_ms_total": 0,
            "latency_samples": 0,
        }
        METRICS["days"][key] = bucket
        for old in sorted(METRICS["days"])[: max(0, len(METRICS["days"]) - 90)]:
            METRICS["days"].pop(old, None)
    return bucket


def record_batch(
    results: Dict[str, Any],
    elapsed_ms: int,
    throttled: bool,
    provider_error: Optional[str],
) -> None:
    """Fold one finished batch into the all-time and per-day counters.

    Classification mirrors what the sheet sync does: a 200 with a username is
    a live account, `status: deleted` (or a "not found" message) is a name that
    no longer resolves, and anything else is a failure the caller must not
    read as "banned".
    """
    day = _day_bucket()
    METRICS["batches"] += 1
    day["batches"] += 1
    METRICS["latency_ms_total"] += elapsed_ms
    METRICS["latency_samples"] += 1
    day["latency_ms_total"] += elapsed_ms
    day["latency_samples"] += 1
    if throttled:
        METRICS["throttled_batches"] += 1
        day["throttled"] += 1
    if provider_error:
        METRICS["last_provider_error"] = provider_error

    ok = missing = deleted = banned = suspended = failed = 0
    for _name, body in (results or {}).items():
        body = body or {}
        data = body.get("data") or {}
        status = str(data.get("status") or "").lower()
        if body.get("success") and data.get("username"):
            ok += 1
            if status == "banned":
                banned += 1
            elif status == "suspended":
                suspended += 1
        elif status == "deleted":
            missing += 1
            deleted += 1
        elif status == "banned":
            # A 404 settled as a ban is still an unresolved live profile.
            missing += 1
            banned += 1
        elif "not found" in str(body.get("message") or "").lower():
            missing += 1
        else:
            failed += 1

    METRICS["accounts_requested"] += len(results or {})
    day["accounts"] += len(results or {})
    METRICS["accounts_ok"] += ok
    day["ok"] += ok
    METRICS["accounts_missing"] += missing
    day["missing"] += missing
    METRICS["accounts_deleted"] += deleted
    day["deleted"] += deleted
    METRICS["accounts_banned"] += banned
    day["banned"] += banned
    METRICS["accounts_suspended"] += suspended
    day["suspended"] += suspended
    METRICS["accounts_failed"] += failed
    day["failed"] += failed
    METRICS["last_batch_at"] = int(time.time())
    METRICS["last_batch_accounts"] = len(results or {})
    METRICS["last_batch_ms"] = elapsed_ms
    METRICS["last_batch_ok"] = ok
    METRICS["last_batch_failed"] = failed


def _rate(part: int, total: int) -> Optional[float]:
    return round(part / total * 100, 2) if total else None


def _metrics_snapshot() -> Dict[str, Any]:
    days = []
    for key in sorted(METRICS["days"], reverse=True):
        b = METRICS["days"][key]
        days.append({
            "day": key,
            **{k: v for k, v in b.items() if k not in ("latency_ms_total", "latency_samples")},
            "success_rate": _rate(b["ok"], b["accounts"]),
            "avg_latency_ms": int(b["latency_ms_total"] / b["latency_samples"]) if b["latency_samples"] else None,
        })
    return {
        "batches": METRICS["batches"],
        "accounts_requested": METRICS["accounts_requested"],
        "accounts_ok": METRICS["accounts_ok"],
        "accounts_missing": METRICS["accounts_missing"],
        "accounts_deleted": METRICS["accounts_deleted"],
        "accounts_banned": METRICS["accounts_banned"],
        "accounts_suspended": METRICS["accounts_suspended"],
        "accounts_failed": METRICS["accounts_failed"],
        "throttled_batches": METRICS["throttled_batches"],
        "unauthorized_calls": METRICS["unauthorized_calls"],
        "success_rate": _rate(METRICS["accounts_ok"], METRICS["accounts_requested"]),
        "avg_latency_ms": int(METRICS["latency_ms_total"] / METRICS["latency_samples"]) if METRICS["latency_samples"] else None,
        "pool_bench_events": METRICS["pool_bench_events"],
        "pool_retire_events": METRICS["pool_retire_events"],
        "last_batch_at": METRICS["last_batch_at"],
        "last_batch_accounts": METRICS["last_batch_accounts"],
        "last_batch_ms": METRICS["last_batch_ms"],
        "last_batch_ok": METRICS["last_batch_ok"],
        "last_batch_failed": METRICS["last_batch_failed"],
        "last_provider_error": METRICS["last_provider_error"],
        "today": _day_bucket(_utc_day()),
        "days": days,
    }


# The sheet-sync panel is read from outpost server-side: the dashboard never
# holds outpost's key, and a browser cannot call outpost cross-origin anyway.
SHEET_STATE_URL = os.environ.get(
    "KARMA_SHEET_STATE_URL",
    "https://outpost-api-l9bm.onrender.com/api/admin/karma-sheet/state",
).strip()
SHEET_STATE_KEY = os.environ.get("KARMA_SHEET_STATE_KEY", "").strip()
_SHEET_STATE_CACHE: Dict[str, Any] = {"at": 0.0, "data": None, "error": None}


async def fetch_sheet_state(force: bool = False) -> Dict[str, Any]:
    """Outpost's last sheet-sync summary, cached for a minute.

    Best-effort by design: a sleeping outpost instance must not blank the
    dashboard, so the last good read is served with its age.
    """
    if not SHEET_STATE_URL:
        return {"error": "KARMA_SHEET_STATE_URL not configured"}
    age = time.time() - float(_SHEET_STATE_CACHE.get("at") or 0)
    if not force and _SHEET_STATE_CACHE.get("data") is not None and age < 60:
        return {**_SHEET_STATE_CACHE["data"], "cache_age_secs": int(age)}
    headers = {"Accept": "application/json"}
    if SHEET_STATE_KEY:
        headers["x-api-key"] = SHEET_STATE_KEY
    try:
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            resp = await session.get(SHEET_STATE_URL, headers=headers, timeout=25)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        data = json.loads(resp.text or "{}")
        _SHEET_STATE_CACHE.update({"at": time.time(), "data": data, "error": None})
        return {**data, "cache_age_secs": 0}
    except Exception as e:
        _SHEET_STATE_CACHE["error"] = f"{type(e).__name__}: {e}"
        if _SHEET_STATE_CACHE.get("data") is not None:
            return {
                **_SHEET_STATE_CACHE["data"],
                "cache_age_secs": int(age),
                "stale": True,
                "error": _SHEET_STATE_CACHE["error"],
            }
        return {"error": _SHEET_STATE_CACHE["error"]}


# The dashboard's "Sync sheet now" button. Outpost has exposed
# POST /admin/karma-sheet/sync since the updater was written, but nothing in any
# UI called it — so a fresh sweep meant waiting out the schedule (24 h, see
# KARMA_SYNC_INTERVAL_MINUTES on Render).
SHEET_SYNC_URL = os.environ.get(
    "KARMA_SHEET_SYNC_URL",
    SHEET_STATE_URL.replace("/state", "/sync") if SHEET_STATE_URL else "",
).strip()


def _outpost_sheet_headers() -> Dict[str, str]:
    headers = {"Accept": "application/json"}
    if SHEET_STATE_KEY:
        headers["x-api-key"] = SHEET_STATE_KEY
    return headers


@app.get("/api/external/sheet/state")
async def sheet_state_endpoint(request: Request):
    """Live sync progress, uncached.

    The stats endpoint caches outpost for 60 s, which is right for a panel that
    polls twice a minute and wrong for a progress bar under a button an operator
    just pressed.
    """
    if not _key_ok(request):
        METRICS["unauthorized_calls"] += 1
        return _unauthorized()
    data = await fetch_sheet_state(force=True)
    return Response(
        content=json.dumps({"success": True, **data}),
        status_code=200,
        media_type="application/json",
    )


@app.post("/api/external/sheet/sync")
async def sheet_sync_endpoint(request: Request):
    """Start a karma-sheet sweep now and pass outpost's answer through.

    202 = started, 409 = one is already running, anything else = outpost said no
    (usually the Google account is disconnected). The browser never holds
    outpost's key; that is why this proxy exists.
    """
    if not _key_ok(request):
        METRICS["unauthorized_calls"] += 1
        return _unauthorized()
    if not SHEET_SYNC_URL:
        return Response(
            content=json.dumps({"success": False, "error": "KARMA_SHEET_SYNC_URL not configured"}),
            status_code=500, media_type="application/json",
        )
    headers = _outpost_sheet_headers()
    headers["content-type"] = "application/json"
    try:
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            resp = await session.post(SHEET_SYNC_URL, headers=headers, json={}, timeout=45)
    except Exception as e:
        return Response(
            content=json.dumps({"success": False, "error": f"{type(e).__name__}: {e}"}),
            status_code=502, media_type="application/json",
        )
    try:
        body = resp.json() if resp.text else {}
    except Exception:
        body = {"raw": (resp.text or "")[:400]}
    return Response(
        content=json.dumps({"success": resp.status_code in (200, 202), "upstream_status": resp.status_code, **body}),
        status_code=200,
        media_type="application/json",
    )


@app.get("/api/external/stats")
async def stats_endpoint(request: Request):
    """Everything the dashboard renders, in one key-gated response."""
    if not _key_ok(request):
        METRICS["unauthorized_calls"] += 1
        return _unauthorized()
    pool = COOKIE_POOL.stats()
    now = time.time()
    retired = sum(
        1 for e in COOKIE_POOL.entries
        if float(e.get("cooldown_until") or 0) - now > 3600
    )
    probe = PROXY_PROBE_CACHE
    sheet = await fetch_sheet_state()
    return Response(
        content=json.dumps({
            "service": {
                "name": SERVICE_NAME,
                "started_at": int(_STARTED_AT),
                "uptime_secs": int(now - _STARTED_AT),
                "now": int(now),
            },
            "status": "ok" if pool["pool_live"] > 0 else "degraded",
            # The search box needs outpost's lookup route; a host deployed
            # without KARMA_SHEET_* cannot serve it, so the UI hides it rather
            # than offering a button that can only fail.
            "sheet_lookup": bool(SEARCH_SHEET_URL),
            "pool": {**pool, "pool_retired": retired},
            "karma": {
                "gated": bool(KARMA_API_KEY),
                "batch_max": KARMA_BATCH_MAX,
                "batch_concurrency": KARMA_BATCH_CONCURRENCY,
                "primary": str(os.environ.get("COOKIE_POOL_PRIMARY", "true")).lower() == "true",
                "gap_ms": int(float(os.environ.get("COOKIE_POOL_GAP_MS", "60"))),
            },
            "proxies": {
                "enabled": _PROXY_ENABLED,
                "total": len(PROXIES),
                "reachable": probe["reachable"] if probe["at"] else None,
                "probed_at": int(probe["at"]) if probe["at"] else None,
                "provider_error": _provider_error_active(),
            },
            "session": {
                "authenticated": bool(_SESSION_STATE.get("authenticated")) or pool["pool_live"] > 0,
                "legacy_authenticated": bool(_SESSION_STATE.get("authenticated")),
                "detail": _SESSION_STATE.get("detail"),
            },
            "throttle": {
                "active": reddit_throttled(),
                "until": int(_REDDIT_429_UNTIL) or None,
            },
            "metrics": _metrics_snapshot(),
            "sheet_sync": sheet,
        }),
        status_code=200,
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Account search — the sheet's answer next to Reddit's answer.
#
# Operators get told "the sheet is wrong" and have no way to check a single
# account between daily sweeps. This pairs the stored row (read from outpost,
# which owns the Google credentials) with a live profile read, and states the
# difference instead of leaving two numbers side by side and calling it done.
# ---------------------------------------------------------------------------
SEARCH_SHEET_URL = os.environ.get(
    "KARMA_SHEET_LOOKUP_URL",
    SHEET_STATE_URL[:-len("/state")] + "/lookup" if SHEET_STATE_URL.endswith("/state") else "",
).strip()
_SHEET_MATCH_CACHE: Dict[str, Any] = {}


async def fetch_sheet_matches(username: str) -> Dict[str, Any]:
    if not SEARCH_SHEET_URL:
        return {"ok": False, "error": "KARMA_SHEET_LOOKUP_URL not configured", "matches": []}
    cache_key = username.strip().lower()
    cached = get_from_cache(_SHEET_MATCH_CACHE, cache_key)
    if cached is not None:
        return {**cached, "cache_age_secs": int(time.time() - float(cached.get("_at") or time.time()))}
    headers = {"Accept": "application/json"}
    if SHEET_STATE_KEY:
        headers["x-api-key"] = SHEET_STATE_KEY
    try:
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            resp = await session.get(
                SEARCH_SHEET_URL,
                params={"username": username},
                headers=headers,
                timeout=45,
            )
        body = json.loads(resp.text or "{}")
        if resp.status_code != 200:
            raise RuntimeError(body.get("error") or f"HTTP {resp.status_code}")
        body["_at"] = time.time()
        set_in_cache(_SHEET_MATCH_CACHE, cache_key, body, ttl=30)
        return {**body, "cache_age_secs": 0}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "matches": []}


def _norm_username(raw: str) -> str:
    name = (raw or "").strip()
    m = re.search(r"reddit\.com/user/([^/?#\s]+)", name)
    if m:
        name = m.group(1)
    else:
        name = re.sub(r"^/?u/", "", name, flags=re.IGNORECASE)
    return name.strip().rstrip("/")


def _sheet_row_verdict(sheet_status: Any, sheet_karma: Any, live: Dict[str, Any]) -> Dict[str, Any]:
    """Compare one stored row with the live read.

    Returns a verdict rather than a diff: `match`, `stale_karma`, `stale_status`,
    `karma_missing`, or `unverifiable` (live read failed — nothing to compare
    against, so the sheet is neither confirmed nor accused).
    """
    live_status = str(live.get("status") or "").lower()
    live_karma = live.get("total_karma")
    stored = str(sheet_status or "").strip()
    stored_l = stored.lower()
    try:
        stored_karma = int(float(str(sheet_karma).replace(",", ""))) if sheet_karma not in (None, "") else None
    except Exception:
        stored_karma = None

    if live_status not in ("active", "banned", "deleted"):
        return {"verdict": "unverifiable", "detail": live.get("message") or "live read failed"}
    if live_status in ("banned", "deleted") and stored_l != live_status:
        return {
            "verdict": "stale_status",
            "detail": f"sheet says '{stored or 'blank'}', Reddit says {live_status}",
            "expected_status": live_status.capitalize(),
        }
    if live_status == "active" and stored_l in ("banned", "deleted"):
        return {
            "verdict": "stale_status",
            "detail": f"sheet says '{stored}', Reddit says active",
            "expected_status": "",
        }
    if live_status == "active":
        if stored_karma is None:
            return {"verdict": "karma_missing", "detail": "no karma stored in the sheet"}
        delta = int(live_karma or 0) - stored_karma
        if abs(delta) > max(2, int(0.05 * max(abs(int(live_karma or 0)), 1))):
            return {"verdict": "stale_karma", "detail": f"sheet {stored_karma} → live {live_karma} ({delta:+d})", "delta": delta}
    return {"verdict": "match", "detail": "sheet and Reddit agree"}


@app.get("/api/external/search")
async def search_endpoint(request: Request):
    """One username in, the sheet row and the live profile out, side by side."""
    if not _key_ok(request):
        METRICS["unauthorized_calls"] += 1
        return _unauthorized()
    raw = (request.query_params.get("username") or "").strip()
    fresh = str(request.query_params.get("fresh") or "").lower() in ("1", "true", "yes")
    username = _norm_username(raw)
    if len(username) < 2:
        return Response(
            content=json.dumps({"success": False, "message": "username is required"}),
            status_code=400,
            media_type="application/json",
        )

    if fresh:
        AUTHOR_CACHE.pop(username.lower(), None)
        _SHEET_MATCH_CACHE.pop(username.lower(), None)

    live_payload: Dict[str, Any] = {}
    try:
        res = await check_user_endpoint(username)
        live_payload = json.loads(res.body.decode("utf-8"))
    except Exception as exc:
        live_payload = {"success": False, "message": f"{type(exc).__name__}: {exc}", "data": None}

    live_data = live_payload.get("data") or {}
    live = {
        "status": str(live_data.get("status") or "").lower() or None,
        "total_karma": live_data.get("total_karma"),
        "link_karma": live_data.get("link_karma"),
        "comment_karma": live_data.get("comment_karma"),
        "account_age_days": live_data.get("account_age_days"),
        "karma_source": live_data.get("karma_source"),
        "verified": live_data.get("verified"),
        "message": live_payload.get("message"),
    }

    sheet = await fetch_sheet_matches(username)
    matches = sheet.get("matches") or []
    comparisons = []
    for m in matches:
        comparisons.append({
            "tab": m.get("tab"),
            "row": m.get("row"),
            "raw_username": m.get("rawUsername"),
            "username": m.get("username"),
            **_sheet_row_verdict(m.get("status"), m.get("totalKarma"), live),
        })

    summary = {"match": 0, "stale_karma": 0, "stale_status": 0, "karma_missing": 0, "unverifiable": 0}
    for c in comparisons:
        summary[c["verdict"]] = summary.get(c["verdict"], 0) + 1

    return Response(
        content=json.dumps({
            "success": True,
            "username": username,
            "live": live,
            "sheet": {
                "ok": bool(sheet.get("ok")),
                "error": sheet.get("error"),
                "matches": matches,
                "cache_age_secs": sheet.get("cache_age_secs"),
            },
            "comparisons": comparisons,
            "summary": summary,
            "checked_at": int(time.time()),
        }),
        status_code=200,
        media_type="application/json",
    )


@app.post("/api/external/search/refresh")
async def search_refresh_endpoint(request: Request):
    """Re-resolve one sheet row live and write it with the sync's own guards."""
    if not _key_ok(request):
        METRICS["unauthorized_calls"] += 1
        return _unauthorized()
    try:
        body = await request.json()
    except Exception:
        body = {}
    tab = str((body or {}).get("tab") or "").strip()
    row = (body or {}).get("row")
    clear_status = (body or {}).get("clearStatus") is True
    if not tab or row in (None, ""):
        return Response(
            content=json.dumps({"success": False, "message": "tab and row are required"}),
            status_code=400,
            media_type="application/json",
        )
    if not SEARCH_SHEET_URL:
        return Response(
            content=json.dumps({"success": False, "message": "KARMA_SHEET_LOOKUP_URL not configured"}),
            status_code=500,
            media_type="application/json",
        )
    refresh_url = SEARCH_SHEET_URL[:-len("/lookup")] + "/refresh-row"
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if SHEET_STATE_KEY:
        headers["x-api-key"] = SHEET_STATE_KEY
    try:
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            resp = await session.post(
                refresh_url,
                data=json.dumps({"tab": tab, "row": int(row), "clearStatus": clear_status}),
                headers=headers,
                timeout=90,
            )
        payload = json.loads(resp.text or "{}")
        _SHEET_MATCH_CACHE.clear()
        return Response(
            content=json.dumps({"success": resp.status_code == 200 and bool(payload.get("ok", True)), **payload}),
            status_code=200,
            media_type="application/json",
        )
    except Exception as exc:
        return Response(
            content=json.dumps({"success": False, "message": f"{type(exc).__name__}: {exc}"}),
            status_code=502,
            media_type="application/json",
        )


@app.get("/dashboard")
async def dashboard_page():
    """The operator dashboard: one HTML file, no build step, same origin as the API."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
    if not os.path.exists(path):
        return Response(content="dashboard.html missing from the image", status_code=500, media_type="text/plain")
    with open(path, "r", encoding="utf-8") as fh:
        return Response(content=fh.read(), media_type="text/html")


def get_from_cache(cache: dict, key: str) -> Optional[Any]:
    if key in cache:
        val, expiry = cache[key]
        if time.time() < expiry:
            return val
        else:
            del cache[key]
    return None

def set_in_cache(cache: dict, key: str, value: Any, ttl: float = 3600.0):
    cache[key] = (value, time.time() + ttl)

class StealthResponse:
    def __init__(self, status_code: int, text: str, headers: Dict[str, str], url: str):
        self.status_code = status_code
        self.text = text
        self.headers = headers
        self.url = url

    def json(self) -> Any:
        return json.loads(self.text)

async def read_stream_limit(resp, limit_bytes: int = 8192) -> bytes:
    chunks = []
    bytes_read = 0
    try:
        async for chunk in resp.aiter_content(chunk_size=1024):
            chunks.append(chunk)
            bytes_read += len(chunk)
            if bytes_read >= limit_bytes:
                break
    finally:
        await resp.aclose()
    return b"".join(chunks)

# -----------------------------------------------------------------------
# Proxy circuit breaker
#
# When every proxy attempt in a single stealth_fetch call times out we
# increment _PROXY_CONSECUTIVE_TIMEOUTS.  After CIRCUIT_BREAKER_THRESHOLD
# consecutive all-timeout cycles the circuit "opens": subsequent calls
# skip the proxy phase entirely and go straight to the direct fallback.
# The circuit resets after CIRCUIT_RESET_SECS seconds so we keep retrying
# the proxy periodically rather than giving up forever.
#
# This turns the 74-second worst-case (6 × 10s + 14s direct) into
# ~14 seconds (direct only) whenever the DataImpulse gateway is down.
# -----------------------------------------------------------------------
CIRCUIT_BREAKER_THRESHOLD = 2   # consecutive all-timeout cycles before opening
CIRCUIT_RESET_SECS = 300        # 5 minutes
_PROXY_CONSECUTIVE_TIMEOUTS = 0
_PROXY_CIRCUIT_OPEN_UNTIL   = 0.0  # epoch seconds; 0 = closed

# Maximum bytes to read per Reddit response (400 KB).
# Reddit JSON is gzip-compressed, so 400 KB covers every realistic payload
# while protecting against accidentally downloading a huge thread.
MAX_RESPONSE_BYTES = 400 * 1024


# A proxy *provider* can fail pool-wide and permanently for reasons that are
# nothing to do with Reddit: exhausted bandwidth (HTTP 402), revoked
# credentials (407), an account suspension. Those must never be read as
# "Reddit blocked us" and never as "the account is banned" — and retrying five
# times per URL only wastes the circuit breaker. Latch the reason so /health
# and the karma sheet sync can say what is actually wrong.
_PROXY_PROVIDER_ERROR: Dict[str, any] = {}
PROVIDER_ERROR_TTL = 900  # 15 min; a top-up or credential fix clears it


def _note_provider_error(reason: str) -> None:
    global _PROXY_PROVIDER_ERROR
    _PROXY_PROVIDER_ERROR = {"reason": reason, "at": time.time()}


def _provider_error_active() -> Optional[dict]:
    if not _PROXY_PROVIDER_ERROR:
        return None
    age = time.time() - float(_PROXY_PROVIDER_ERROR.get("at", 0))
    if age > PROVIDER_ERROR_TTL:
        return None
    return {**_PROXY_PROVIDER_ERROR, "age_secs": int(age)}


_TUNNEL_REFUSAL_HITS = 0


def _looks_like_tunnel_refusal(err: str) -> bool:
    e = (err or "").lower()
    return any(
        k in e
        for k in (
            "connect aborted", "connect tunnel failed", "tunnel connection failed",
            "proxyerror", "proxy error", "connection reset", "connection refused",
            "broken pipe", "errno 104", "errno 111",
        )
    )


def _provider_error_from_error_text(err: str) -> Optional[str]:
    """curl-cffi surfaces the proxy's status inside the exception text
    (`CONNECT tunnel failed, response 402`) — there is no response object to
    inspect, so the status is recovered from the message."""
    e = (err or "").lower()
    if "response 402" in e or "402 payment required" in e or "bandwidthlimit" in e:
        return "proxy plan out of bandwidth (HTTP 402 on CONNECT)"
    if "response 407" in e or "proxy authentication" in e or "407 proxy" in e:
        return "proxy authentication rejected (HTTP 407)"
    return None


def _note_tunnel_refusal() -> bool:
    """Count consecutive tunnel refusals; True once the pool looks dead."""
    global _TUNNEL_REFUSAL_HITS
    _TUNNEL_REFUSAL_HITS += 1
    if _TUNNEL_REFUSAL_HITS >= 3:
        _TUNNEL_REFUSAL_HITS = 0
        return True
    return False


def _is_provider_error(status_code: int, headers: dict, body: str) -> Optional[str]:
    """Detect a proxy-provider refusal in a response that came *through* a proxy."""
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    if h.get("x-webshare-error"):
        return f"webshare {h.get('x-webshare-reason') or h.get('x-webshare-error')}"
    if h.get("proxy-authenticate") or h.get("proxy-connection") == "close" and status_code in (402, 407):
        return f"proxy authentication rejected (HTTP {status_code})"
    if status_code == 402:
        return "proxy plan out of bandwidth (HTTP 402)"
    if status_code == 407:
        return "proxy authentication required (HTTP 407)"
    lowered = (body or "")[:800].lower()
    for marker in ("bandwidthlimit", "bandwidth limit", "x-webshare", "payment required",
                   "proxy authentication", "quota exceeded for proxy"):
        if marker in lowered:
            return f"proxy provider error: {marker}"
    return None


def _is_circuit_open() -> bool:
    """Return True if the proxy circuit breaker is open (skip proxy)."""
    global _PROXY_CIRCUIT_OPEN_UNTIL
    if _PROXY_CIRCUIT_OPEN_UNTIL and time.time() < _PROXY_CIRCUIT_OPEN_UNTIL:
        return True
    if _PROXY_CIRCUIT_OPEN_UNTIL:
        # Timer expired — reset so we try proxy again
        _PROXY_CIRCUIT_OPEN_UNTIL = 0.0
    return False


def _record_proxy_all_timeout() -> None:
    """Called when every proxy attempt in one stealth_fetch cycle timed out."""
    global _PROXY_CONSECUTIVE_TIMEOUTS, _PROXY_CIRCUIT_OPEN_UNTIL
    _PROXY_CONSECUTIVE_TIMEOUTS += 1
    if _PROXY_CONSECUTIVE_TIMEOUTS >= CIRCUIT_BREAKER_THRESHOLD:
        _PROXY_CIRCUIT_OPEN_UNTIL = time.time() + CIRCUIT_RESET_SECS
        print(f"[CIRCUIT] Proxy circuit OPEN — skipping proxy for {CIRCUIT_RESET_SECS}s "
              f"({_PROXY_CONSECUTIVE_TIMEOUTS} consecutive all-timeout cycles)")
        _PROXY_CONSECUTIVE_TIMEOUTS = 0


def _record_proxy_success() -> None:
    """Called on a successful proxy fetch — resets the circuit breaker counter."""
    global _PROXY_CONSECUTIVE_TIMEOUTS, _TUNNEL_REFUSAL_HITS
    _PROXY_CONSECUTIVE_TIMEOUTS = 0
    _TUNNEL_REFUSAL_HITS = 0


def _parse_proxy_lines(lines: list) -> list:
    """Parse raw proxy strings into normalised URLs.

    For DataImpulse port expansions (added internally), we store tuples of
    (scheme, credentials, host, port) so we can apply the correct scheme.
    Regular strings are handled as before.
    """
    formatted = []
    for line in lines:
        if isinstance(line, tuple):
            # Internal expansion tuple: (scheme, creds, host, port)
            scheme, creds, host, port = line
            if creds:
                formatted.append(f"{scheme}://{creds}@{host}:{port}")
            else:
                formatted.append(f"{scheme}://{host}:{port}")
            continue

        line = line.strip()
        if not line or line.startswith("#"):
            continue

        # If the user provides a full URL with scheme, keep it.
        # socks4/socks4a are supported by curl_cffi too, and free proxy lists
        # are almost entirely socks4 — parsing those as http:// silently
        # breaks every request through them.
        if re.match(r"^(?:https?|socks4a?|socks5h?)://", line, re.I):
            formatted.append(line)
            continue

        # Otherwise, assume http:// and format
        if "@" in line:
            formatted.append(f"http://{line}")
            continue
        parts = line.split(":")
        if len(parts) >= 4:
            host, port, user, pw = parts[:4]
            formatted.append(f"http://{user}:{pw}@{host}:{port}")
        else:
            formatted.append(f"http://{line}")
    return formatted


def _expand_dataimpulse(raw: str, lines: list) -> None:
    """Expand a DataImpulse proxy string into one entry per supported port/scheme.

    DataImpulse port mapping (SOCKS5 dashboard config, port 824):
      824  → socks5h:// (SOCKS5 with remote DNS — required for DataImpulse)
    We also keep 823 as an http:// fallback in case the account supports it.
    """
    import re as _re
    stripped = raw.strip()
    # Remove scheme if present
    for pfx in ("socks5h://", "socks5://", "http://", "https://"):
        if stripped.lower().startswith(pfx):
            stripped = stripped[len(pfx):]
            break
    # Remove trailing :port
    stripped = _re.sub(r':\d+$', '', stripped)
    # stripped is now:  user:pass@gw.dataimpulse.com
    if "@" in stripped:
        creds, host = stripped.rsplit("@", 1)
    else:
        creds, host = "", stripped

    port_map = {
        "824":  "socks5h",   # DataImpulse SOCKS5 (remote DNS)
        "823":  "http",      # fallback HTTP proxy
    }
    for port, scheme in port_map.items():
        lines.append((scheme, creds, host, port))


def load_proxies():
    """Load proxies with DataImpulse multi-gateway support."""
    global PROXIES, IS_SINGLE_ROTATING_GATEWAY
    if not _PROXY_ENABLED:
        PROXIES = []
        IS_SINGLE_ROTATING_GATEWAY = False
        print("[PROXY] Proxies disabled (_PROXY_ENABLED=false) — skipping proxy pool load.")
        return
    lines = []

    _is_di = lambda s: "dataimpulse" in s.lower()

    # Source 0: PROXIES env — newline/comma separated. Lets the outpost API
    # push the proxy pool it keeps in its database (dashboard → Settings →
    # Proxies) into this service at boot, so operators configure proxies once.
    injected = os.environ.get("PROXIES", "").strip()
    if injected:
        for part in re.split(r"[\n,]+", injected):
            part = part.strip()
            if not part or part.startswith("#"):
                continue
            if _is_di(part):
                _expand_dataimpulse(part, lines)
            else:
                lines.append(part)
        print(f"[PROXY] {len(lines)} proxies injected via PROXIES env.")

    # Source 1: local proxies.txt
    if os.path.exists(PROXY_FILE):
        with open(PROXY_FILE, "r", encoding="utf-8") as f:
            for l in f:
                stripped = l.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if _is_di(stripped):
                    _expand_dataimpulse(stripped, lines)
                else:
                    lines.append(stripped)

    # Source 2: PROXY_LIST_URL — fetches one proxy per line from a remote URL
    proxy_list_url = os.environ.get("PROXY_LIST_URL", "").strip()
    if proxy_list_url:
        try:
            import urllib.request
            with urllib.request.urlopen(proxy_list_url, timeout=10) as resp:
                remote_lines = resp.read().decode("utf-8").splitlines()
            for l in remote_lines:
                stripped = l.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if _is_di(stripped):
                    _expand_dataimpulse(stripped, lines)
                else:
                    lines.append(stripped)
            print(f"[PROXY] Fetched {len(remote_lines)} lines from PROXY_LIST_URL.")
        except Exception as e:
            print(f"[PROXY] WARNING: Could not fetch PROXY_LIST_URL: {e}")

    # Source 3: PROXY_STRING — a direct rotating proxy string (e.g., DataImpulse gateway)
    proxy_string = os.environ.get("PROXY_STRING", "").strip()
    if proxy_string:
        if _is_di(proxy_string):
            IS_SINGLE_ROTATING_GATEWAY = True
            _expand_dataimpulse(proxy_string, lines)
            print("[PROXY] Loaded DataImpulse gateway from PROXY_STRING — expanded to ports 823/824.")
        else:
            lines.append(proxy_string)
            print("[PROXY] Loaded single rotating gateway from PROXY_STRING.")

    PROXIES = _parse_proxy_lines(lines)

    # Enable single gateway mode if we only have 1 proxy or if any proxy is DataImpulse
    if len(PROXIES) == 1 or any("dataimpulse" in p for p in PROXIES):
        IS_SINGLE_ROTATING_GATEWAY = True

    if not IS_SINGLE_ROTATING_GATEWAY and len(PROXIES) > 1:
        random.shuffle(PROXIES)
    print(f"Loaded {len(PROXIES)} proxies total. IS_SINGLE_ROTATING_GATEWAY={IS_SINGLE_ROTATING_GATEWAY}")
    for p in PROXIES:
        print(f"  [PROXY] {p}")

load_proxies()


def get_healthy_proxy() -> Optional[str]:
    """Get next proxy in round-robin fashion (for multi-proxy) or the only one."""
    global PROXY_INDEX
    if not PROXIES:
        return None
    
    if IS_SINGLE_ROTATING_GATEWAY and len(PROXIES) == 1:
        return PROXIES[0]
        
    for _ in range(len(PROXIES)):
        proxy = PROXIES[PROXY_INDEX % len(PROXIES)]
        PROXY_INDEX += 1
        if PROXY_FAILURES.get(proxy, 0) < MAX_PROXY_FAILURES:
            return proxy
            
    PROXY_FAILURES.clear()
    proxy = PROXIES[PROXY_INDEX % len(PROXIES)]
    PROXY_INDEX += 1
    return proxy


_WARMUP_DONE = False
_CURRENT_COOKIE: Optional[str] = None

def get_raw_reddit_cookie() -> str:
    global _CURRENT_COOKIE
    if _CURRENT_COOKIE:
        return _CURRENT_COOKIE
    cookie_file = os.path.join(os.path.dirname(__file__), "cookie.txt")
    if os.path.exists(cookie_file):
        try:
            with open(cookie_file, "r") as f:
                c = f.read().strip()
                if c:
                    _CURRENT_COOKIE = c
                    return c
        except Exception:
            pass
    return os.environ.get("REDDIT_SESSION_COOKIE") or os.environ.get("REDDIT_SESSION") or ""

def format_reddit_cookie(cookie: Optional[str] = None) -> str:
    """Format and normalize Reddit cookie string.

    Handles:
      - Full cookie strings: 'csv=2; reddit_session=...; edgebucket=...'
      - Raw session strings: 'reddit_session=...' or 'eyJhbGci...'
      - Missing cookies: defaults to 'csv=2; over18=1'
    """
    if cookie is None:
        cookie = get_raw_reddit_cookie()
    cookie = cookie.strip()
    if not cookie:
        return "csv=2; over18=1"

    if "=" in cookie:
        cookie_str = cookie
    else:
        cookie_str = f"reddit_session={cookie}"

    if "csv=" not in cookie_str:
        cookie_str += "; csv=2"
    if "over18=" not in cookie_str:
        cookie_str += "; over18=1"
    return cookie_str


async def warmup_proxy() -> bool:
    """
    Force DataImpulse to give us a fresh egress IP by making a request
    to a neutral site that returns our IP. If the IP is blacklisted,
    we retry with a different proxy configuration.
    """
    proxy = get_healthy_proxy()
    if not proxy:
        return False

    proxies_config = {"http": proxy, "https": proxy}
    _cookie_str = format_reddit_cookie()

    # Try different impersonations to force a new egress IP
    for impersonation in ["chrome131", "firefox", "safari"]:
        try:
            async with cffi_requests.AsyncSession(
                impersonate=impersonation,
                proxies=proxies_config,
                verify=False,
                timeout=20.0,
            ) as session:
                # Check our current egress IP
                resp = await session.get(
                    "https://api.ipify.org?format=json",
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=20.0,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    current_ip = data.get("ip", "unknown")
                    print(f"[WARMUP] Current egress IP: {current_ip}")

                    # Test if this IP is unblocked by Reddit (with session cookie)
                    test_resp = await session.get(
                        "https://old.reddit.com/r/all/.json?limit=0",
                        headers={
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                            "Accept": "application/json, text/html, */*;q=0.9",
                            "Referer": "https://www.reddit.com/",
                            "Cookie": _cookie_str,
                        },
                        timeout=20.0,
                    )

                    if test_resp.status_code == 200:
                        print(f"[WARMUP] ✅ Proxy IP {current_ip} works with Reddit")
                        return True
                    elif test_resp.status_code == 403:
                        print(f"[WARMUP] ❌ Proxy IP {current_ip} is blocked by Reddit, forcing rotation...")
                        continue
        except Exception as e:
            print(f"[WARMUP] Error: {e}")
            continue

    return False

async def stealth_fetch(url: str, method: str = "GET", allow_redirects: bool = True) -> cffi_requests.Response:
    """
    Fetch a URL with rotating residential proxies.

    Strategy (proxy-first):
      - Skip the direct (no-proxy) attempt entirely; Hugging Face egress IPs are
        permanently blocked by Reddit / Cloudflare.
      - Try up to MAX_RETRIES proxy attempts.
      - Cycle through Chrome131, Firefox, and Safari to bypass browser-specific blocks.
      - Direct fallback is only used as a last resort, also cycling through browser signatures.
    """
    global _PROXY_CIRCUIT_OPEN_UNTIL
    async with _PRIORITY_SEMAPHORE:
        MAX_RETRIES = 5 if IS_SINGLE_ROTATING_GATEWAY else 3
        PROXY_TIMEOUT = 25.0
        last_err = None
        all_timed_out = True

        # Phase 1 — Proxy-first attempts (skip if circuit breaker is open)
        if _PROXY_ENABLED and PROXIES and not _is_circuit_open():
            for attempt in range(MAX_RETRIES):
                if PROXIES and sum(1 for p in PROXIES if PROXY_FAILURES.get(p, 0) >= MAX_PROXY_FAILURES) > len(PROXIES) // 2:
                    print(f"[PROXY] Majority of proxies unhealthy — resetting failure counters (attempt {attempt+1})")
                    PROXY_FAILURES.clear()

                proxy = get_healthy_proxy()
                proxies_config = {"http": proxy, "https": proxy} if proxy else None

                if attempt > 0 and len(PROXIES) > 1:
                    sleep_s = min(0.3 * (2 ** (attempt - 1)), 2.0) + random.uniform(0, 0.3)
                    await asyncio.sleep(sleep_s)

                impersonate_target = ["chrome131", "firefox", "safari"][attempt % 3]

                # Build headers dynamically
                headers = {
                    "Accept": "application/json",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate, br",
                    "Connection": "keep-alive",
                    "Referer": "https://www.reddit.com/",
                }

                # Try without stale session cookie on odd attempts so an expired
                # cookie.txt doesn't cause 403s on clean rotating proxy IPs.
                if attempt % 2 == 0:
                    headers["Cookie"] = format_reddit_cookie()

                if impersonate_target == "chrome131":
                    headers.update({
                        "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
                        "Sec-Ch-Ua-Mobile": "?0",
                        "Sec-Ch-Ua-Platform": '"Windows"',
                        "Sec-Fetch-Dest": "empty",
                        "Sec-Fetch-Mode": "cors",
                        "Sec-Fetch-Site": "same-origin",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    })

                try:
                    async with cffi_requests.AsyncSession(impersonate=impersonate_target, proxies=proxies_config, verify=False) as session:
                        resp = await session.request(
                            method=method,
                            url=url,
                            headers=headers,
                            allow_redirects=allow_redirects,
                            timeout=PROXY_TIMEOUT,
                        )

                    body_lower = resp.text[:2000].lower() if resp.text else ""

                    # A provider-side refusal is not a Reddit block: quarantine
                    # the whole pool, stop retrying, and let the caller fall
                    # through to whatever direct path exists.
                    try:
                        _hdrs = {str(k): str(v) for k, v in (resp.headers or {}).items()}
                    except Exception:
                        _hdrs = {}
                    provider_err = _is_provider_error(resp.status_code, _hdrs, resp.text or "")
                    if provider_err:
                        _note_provider_error(provider_err)
                        _PROXY_CIRCUIT_OPEN_UNTIL = time.time() + CIRCUIT_RESET_SECS
                        print(f"[PROXY] Provider refused service ({provider_err}) — pool quarantined, no retries")
                        last_err = f"proxy provider error: {provider_err}"
                        all_timed_out = False
                        break

                    is_blocked = (
                        resp.status_code in BLOCKED_STATUSES + (503, 520, 521, 522, 523, 524)
                        or "challenge platform" in body_lower
                        or "just a moment" in body_lower
                        or "access denied" in body_lower
                        or "enable javascript" in body_lower
                    )

                    if is_blocked:
                        if proxy:
                            PROXY_FAILURES[proxy] = PROXY_FAILURES.get(proxy, 0) + 1
                        last_err = f"Proxy blocked (HTTP {resp.status_code}) under {impersonate_target}"
                        print(f"[PROXY] attempt {attempt+1}/{MAX_RETRIES} blocked via {proxy}: HTTP {resp.status_code}")
                        all_timed_out = False
                        continue

                    # Success
                    if proxy:
                        PROXY_FAILURES[proxy] = max(0, PROXY_FAILURES.get(proxy, 0) - 1)
                    _record_proxy_success()
                    return resp

                except Exception as e:
                    err_str = str(e)
                    is_timeout = "timeout" in err_str.lower() or "timed out" in err_str.lower() or "28" in err_str
                    if not is_timeout:
                        all_timed_out = False
                    if proxy:
                        PROXY_FAILURES[proxy] = PROXY_FAILURES.get(proxy, 0) + 1
                    last_err = f"Proxy error under {impersonate_target}: {type(e).__name__}: {e}"
                    print(f"[PROXY] attempt {attempt+1}/{MAX_RETRIES} error via {proxy}: {last_err}")

                    # The provider can refuse the tunnel without ever answering:
                    # Webshare closes CONNECT with a reset once the plan is out
                    # of bandwidth. That is a pool failure, not a Reddit block.
                    hard_reason = _provider_error_from_error_text(err_str)
                    if hard_reason:
                        _note_provider_error(hard_reason)
                        _PROXY_CIRCUIT_OPEN_UNTIL = time.time() + CIRCUIT_RESET_SECS
                        print(f"[PROXY] Provider refused service ({hard_reason}) — pool quarantined, no retries")
                        last_err = f"proxy provider error: {hard_reason}"
                        break
                    if _looks_like_tunnel_refusal(err_str):
                        if _note_tunnel_refusal():
                            _note_provider_error(
                                "proxy refused the tunnel (CONNECT aborted/reset) — provider plan or credentials"
                            )
                            _PROXY_CIRCUIT_OPEN_UNTIL = time.time() + CIRCUIT_RESET_SECS
                            print("[PROXY] Tunnel refused on every attempt — pool quarantined, no more retries")
                            break

            if all_timed_out:
                _record_proxy_all_timeout()
        else:
            if _is_circuit_open():
                print(f"[CIRCUIT] Proxy circuit open — skipping proxy, going direct immediately")

        # Phase 2 — Last-resort direct attempt (no proxy)
        for impersonate_target in ["chrome131", "firefox", "safari"]:
            try:
                print(f"[PROXY] Trying direct fetch with {impersonate_target}.")
                headers = {
                    "Accept": "application/json",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate, br",
                    "Connection": "keep-alive",
                    "Referer": "https://www.reddit.com/",
                }
                headers["Cookie"] = format_reddit_cookie()

                if impersonate_target == "chrome131":
                    headers.update({
                        "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
                        "Sec-Ch-Ua-Mobile": "?0",
                        "Sec-Ch-Ua-Platform": '"Windows"',
                        "Sec-Fetch-Dest": "empty",
                        "Sec-Fetch-Mode": "cors",
                        "Sec-Fetch-Site": "same-origin",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    })

                async with cffi_requests.AsyncSession(impersonate=impersonate_target) as session:
                    resp = await session.request(
                        method=method,
                        url=url,
                        headers=headers,
                        allow_redirects=allow_redirects,
                        timeout=20.0,
                    )
                body_lower = resp.text[:2000].lower() if resp.text else ""
                if resp.status_code not in BLOCKED_STATUSES + (503, 520, 521, 522) and "just a moment" not in body_lower:
                    return resp
                last_err = f"Direct also blocked (HTTP {resp.status_code})"
                if resp.status_code in BLOCKED_STATUSES:
                    # Do not loop to firefox/safari on rate-limit or IP block — that multiplies requests 3x against Reddit
                    break
            except Exception as e:
                last_err = f"Direct error: {type(e).__name__}: {e}"

        raise Exception(f"All fetch attempts failed. Last error: {last_err}")


async def bulk_stealth_fetch(url: str, method: str = "GET", allow_redirects: bool = True) -> StealthResponse:
    """
    Slow & Steady bulk fetch with residential proxy, strict rate limit backing-off,
    bandwidth optimization (HEAD / streaming first 8KB), and no direct fallback.
    """
    async with _BULK_SEMAPHORE:
        if _is_circuit_open():
            raise Exception("Proxy circuit breaker is open: proxy unavailable")

        proxy = get_healthy_proxy()
        proxies_config = {"http": proxy, "https": proxy} if proxy else None

        def _build_reddit_headers(impersonate_target: str) -> dict:
                """Build Reddit-compatible headers, always injecting the session cookie."""
                cookie_str = format_reddit_cookie()
                h = {
                    "Accept": "application/json, text/html, */*;q=0.9",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate, br",
                    "Connection": "keep-alive",
                    "Referer": "https://www.reddit.com/",
                    "Cookie": cookie_str,
                }
                if impersonate_target == "chrome131":
                    h.update({
                        "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
                        "Sec-Ch-Ua-Mobile": "?0",
                        "Sec-Ch-Ua-Platform": '"Windows"',
                        "Sec-Fetch-Dest": "empty",
                        "Sec-Fetch-Mode": "cors",
                        "Sec-Fetch-Site": "same-origin",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    })
                return h

        async def _do_one_fetch(proxies_cfg: Optional[dict], label: str) -> StealthResponse:
            """Attempt fetch with a given proxy config (or None for direct)."""
            targets = ["chrome131", "firefox", "safari"]
            last_fetch_err = None

            for impersonate_target in targets:
                req_headers = _build_reddit_headers(impersonate_target)
                try:
                    async with cffi_requests.AsyncSession(
                        impersonate=impersonate_target,
                        proxies=proxies_cfg,
                        verify=False,
                    ) as session:
                        resp = await session.request(
                            method=method,
                            url=url,
                            headers=req_headers,
                            allow_redirects=allow_redirects,
                            timeout=20.0,
                            stream=(method != "HEAD"),
                        )

                        # Handle 429 with a 60s back-off then one retry
                        if resp.status_code == 429:
                            await resp.aclose()
                            print(f"[BULK] 429 on {label}/{impersonate_target}, waiting 60s…")
                            await asyncio.sleep(60.0)
                            async with cffi_requests.AsyncSession(
                                impersonate=impersonate_target,
                                proxies=proxies_cfg,
                                verify=False,
                            ) as rs:
                                resp = await rs.request(
                                    method=method,
                                    url=url,
                                    headers=req_headers,
                                    allow_redirects=allow_redirects,
                                    timeout=20.0,
                                    stream=(method != "HEAD"),
                                )

                        if resp.status_code == 429:
                            await resp.aclose()
                            raise Exception(f"{label} rate-limited after retry (HTTP 429)")

                        text_content = ""
                        body_lower = ""
                        if method != "HEAD":
                            raw_body = await read_stream_limit(resp, limit_bytes=MAX_RESPONSE_BYTES)
                            text_content = raw_body.decode("utf-8", errors="ignore")
                            body_lower = text_content[:2000].lower()
                        else:
                            await resp.aclose()

                        is_blocked = (
                            resp.status_code in BLOCKED_STATUSES + (503, 520, 521, 522, 523, 524)
                            or "challenge platform" in body_lower
                            or "just a moment" in body_lower
                        )
                        if is_blocked:
                            raise Exception(f"Blocked (HTTP {resp.status_code}) via {label}")

                        return StealthResponse(
                            resp.status_code, text_content, dict(resp.headers), str(resp.url)
                        )

                except Exception as e:
                    last_fetch_err = e
                    print(f"[BULK DEBUG] {label}/{impersonate_target} failed: {e}. Trying next…")
                    continue

            raise Exception(f"All impersonations failed via {label}. Last: {last_fetch_err}")

        # --- Phase 1: proxy attempt (skip if circuit open or no proxy) ---
        proxy_err: Optional[str] = None
        if _PROXY_ENABLED and proxies_config and not _is_circuit_open():
            try:
                res = await _do_one_fetch(proxies_config, "proxy")
                if proxy and not IS_SINGLE_ROTATING_GATEWAY:
                    PROXY_FAILURES[proxy] = max(0, PROXY_FAILURES.get(proxy, 0) - 1)
                _record_proxy_success()
                return res
            except Exception as e:
                proxy_err = str(e)
                is_timeout = "timeout" in proxy_err.lower() or "timed out" in proxy_err.lower() or "28" in proxy_err
                if is_timeout:
                    _record_proxy_all_timeout()
                if proxy and not IS_SINGLE_ROTATING_GATEWAY:
                    PROXY_FAILURES[proxy] = PROXY_FAILURES.get(proxy, 0) + 1
                print(f"[PROXY DEBUG] Bulk proxy fetch failed: {proxy_err}.")
        
        if _PROXY_ENABLED:
            raise Exception(
                f"Bulk fetch failed: Proxy attempt failed/skipped ({proxy_err or 'no proxies or circuit open'}). Direct fallback is disabled for bulk checks."
            )

        # --- Phase 2: direct fallback (always uses session cookie) ---
        try:
            print(f"[BULK] Using direct (no-proxy) fallback for {url}")
            res = await _do_one_fetch(None, "direct")
            return res
        except Exception as e:
            final_err = str(e)
            raise Exception(
                f"Bulk fetch failed (proxy: skipped; direct: {final_err})"
            )




# ---------------------------------------------------------------------------
# Helpers used by the bulk endpoint
# ---------------------------------------------------------------------------

def _detect_url_type(url: str) -> str:
    """Return 'comment' or 'post' based on URL shape."""
    clean = url.split("?")[0].rstrip("/")
    if "/comment/" in clean:
        return "comment"
    if "/comments/" not in clean:
        return "post"
    after = clean.split("/comments/")[1]
    segs = [s for s in after.split("/") if s]
    # segs: [postId, title?, commentId?]
    if len(segs) >= 3 and re.match(r'^[a-z0-9]{4,}$', segs[2], re.I):
        return "comment"
    return "post"


async def _bulk_check_single(url: str) -> dict:
    """Check one URL (comment or post) and return a flat result dict with bandwidth & cache optimization."""
    start = time.time()
    try:
        # Resolve share links using HEAD only and caching
        resolved = get_from_cache(SHORTLINK_CACHE, url)
        if not resolved:
            resolved = url
            if "redd.it" in url or "/s/" in url:
                try:
                    r = await bulk_stealth_fetch(url, method="HEAD", allow_redirects=True)
                    if r.url and str(r.url) != url:
                        resolved = str(r.url)
                        set_in_cache(SHORTLINK_CACHE, url, resolved)
                    else:
                        return {"url": url, "type": "unknown", "error": "Failed to resolve shortlink: Link did not redirect", "data": None}
                except Exception as e:
                    return {"url": url, "type": "unknown", "error": f"Failed to resolve shortlink: {str(e)}", "data": None}

        # Strip query string + trailing slash
        clean = resolved.split("?")[0].rstrip("/")
        url_type = _detect_url_type(clean)

        # Check in-memory cache
        cached_res = get_from_cache(COMMENT_CACHE if url_type == "comment" else POST_CACHE, clean)
        if cached_res:
            elapsed = int((time.time() - start) * 1000)
            print(f"[BULK:CACHE_HIT] {clean} ({elapsed}ms)")
            res_copy = dict(cached_res)
            res_copy["url"] = url
            return res_copy

        if url_type == "comment":
            match = re.search(r'/comments/([^/]+)/[^/]+/([^/]+)', clean)
            if not match:
                return {"url": url, "type": "comment", "error": "Cannot parse comment URL", "data": None}
            post_id, comment_id = match.groups()
            sub_match = re.search(r'/r/([^/]+)', clean)
            subreddit = sub_match.group(1) if sub_match else "all"

            # 1. HEAD request check
            head_url = f"https://old.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}/"
            try:
                h_resp = await bulk_stealth_fetch(head_url, method="HEAD")
                if h_resp.status_code == 404:
                    res = {"url": url, "type": "comment", "error": None, "data": {
                        "status": "not_found", "author": None, "subreddit": subreddit,
                        "body_preview": None, "score": 0, "created_utc": None, "post_status": "deleted"
                    }}
                    set_in_cache(COMMENT_CACHE, clean, res)
                    return res
            except Exception as e:
                return {"url": url, "type": "comment", "error": f"HEAD failed: {str(e)}", "data": None}

            # 2. Narrow GET request with limit=0&context=0
            fetch_url = f"https://old.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}.json?raw_json=1&context=0&limit=0"
            try:
                resp = await bulk_stealth_fetch(fetch_url)
            except Exception as e:
                return {"url": url, "type": "comment", "error": str(e), "data": None}

            if resp.status_code == 404:
                res = {"url": url, "type": "comment", "error": None, "data": {
                    "status": "not_found", "author": None, "subreddit": subreddit,
                    "body_preview": None, "score": 0, "created_utc": None, "post_status": "deleted"
                }}
                set_in_cache(COMMENT_CACHE, clean, res)
                return res

            try:
                data = resp.json()
            except Exception:
                return {"url": url, "type": "comment", "error": "Invalid JSON from Reddit", "data": None}

            post_data = data[0]["data"]["children"][0]["data"]
            post_status = "deleted" if post_data.get("author") == "[deleted]" else (
                "removed" if post_data.get("removed_by_category") else "active"
            )
            comment_data = walk_comment_tree(data[1]["data"]["children"], comment_id)

            if not comment_data:
                res = {"url": url, "type": "comment", "error": None, "data": {
                    "status": "not_found", "author": None, "subreddit": subreddit,
                    "body_preview": None, "score": 0, "created_utc": None, "post_status": post_status
                }}
                set_in_cache(COMMENT_CACHE, clean, res)
                return res

            body = comment_data.get("body", "")
            author = comment_data.get("author")
            status = "live"
            if body == "[removed]":
                status = "removed"
            elif body == "[deleted]" and author == "[deleted]":
                status = "deleted"

            elapsed = int((time.time() - start) * 1000)
            print(f"[BULK:COMMENT] {comment_id} -> {status} ({elapsed}ms)")
            res = {"url": url, "type": "comment", "error": None, "data": {
                "status": status, "liveness": status,
                "author": author, "subreddit": comment_data.get("subreddit") or subreddit,
                "body_preview": body[:100] if body else None,
                "score": comment_data.get("score", 0),
                "upvotes": comment_data.get("score", 0),
                "depth": comment_data.get("depth", 0),
                "created_utc": comment_data.get("created_utc"),
                "createdAt": comment_data.get("created_utc"),
                "post_status": post_status, "error": None
            }}
            set_in_cache(COMMENT_CACHE, clean, res)
            return res

        else:  # post
            match = re.search(r'/comments/([^/]+)', clean)
            if not match:
                return {"url": url, "type": "post", "error": "Cannot parse post URL", "data": None}
            post_id = match.group(1)
            sub_match = re.search(r'/r/([^/]+)', clean)
            subreddit = sub_match.group(1) if sub_match else "all"

            # 1. HEAD request check
            head_url = f"https://old.reddit.com/r/{subreddit}/comments/{post_id}/"
            try:
                h_resp = await bulk_stealth_fetch(head_url, method="HEAD")
                if h_resp.status_code == 404:
                    res = {"url": url, "type": "post", "error": None, "data": {
                        "status": "not_found", "author": None, "subreddit": subreddit,
                        "title": None, "score": 0, "created_utc": None
                    }}
                    set_in_cache(POST_CACHE, clean, res)
                    return res
            except Exception as e:
                return {"url": url, "type": "post", "error": f"HEAD failed: {str(e)}", "data": None}

            # 2. Narrow GET request with limit=0
            fetch_url = f"https://old.reddit.com/r/{subreddit}/comments/{post_id}/.json?limit=0&raw_json=1"
            try:
                resp = await bulk_stealth_fetch(fetch_url)
            except Exception as e:
                return {"url": url, "type": "post", "error": str(e), "data": None}

            if resp.status_code == 404:
                res = {"url": url, "type": "post", "error": None, "data": {
                    "status": "not_found", "author": None, "subreddit": subreddit,
                    "title": None, "score": 0, "created_utc": None
                }}
                set_in_cache(POST_CACHE, clean, res)
                return res

            try:
                data = resp.json()
                post_data = data[0]["data"]["children"][0]["data"]
            except Exception:
                return {"url": url, "type": "post", "error": "Invalid JSON from Reddit", "data": None}

            removed_by = post_data.get("removed_by_category")
            author = post_data.get("author")
            selftext = post_data.get("selftext", "")
            status = "active"
            if removed_by == "spam":
                status = "spam"
            elif removed_by:
                status = "removed"
            elif selftext == "[removed]":
                status = "removed"
            elif author == "[deleted]":
                status = "deleted"

            elapsed = int((time.time() - start) * 1000)
            print(f"[BULK:POST] {post_id} -> {status} ({elapsed}ms)")
            res = {"url": url, "type": "post", "error": None, "data": {
                "status": status, "liveness": "live" if status == "active" else status,
                "author": author, "subreddit": post_data.get("subreddit") or subreddit,
                "title": post_data.get("title"),
                "score": post_data.get("score", 0),
                "upvotes": post_data.get("score", 0),
                "num_comments": post_data.get("num_comments", 0),
                "removed_by_category": removed_by,
                "created_utc": post_data.get("created_utc"),
                "createdAt": post_data.get("created_utc"),
                "error": None
            }}
            set_in_cache(POST_CACHE, clean, res)
            return res

    except Exception as e:
        return {"url": url, "type": "unknown", "error": str(e), "data": None}


async def _bulk_check_account(username: str) -> dict:
    """Check one Reddit account. Returns dict with account data."""
    try:
        fetch_url = f"https://old.reddit.com/user/{username}/about.json?raw_json=1"
        resp = await bulk_stealth_fetch(fetch_url)
        if resp.status_code == 200:
            data = resp.json().get("data", {})
            return {
                "username": data.get("name", username),
                "status": "suspended" if data.get("is_suspended") else "active",
                "total_karma": data.get("total_karma", 0),
                "created_utc": data.get("created_utc"),
                "avatar_url": data.get("icon_img"),
                "last_active_utc": None,
                "error": None
            }
        elif resp.status_code == 404:
            # Could be deleted or shadowbanned — check HTML
            try:
                html_resp = await bulk_stealth_fetch(f"https://old.reddit.com/user/{username}/")
                status = "shadowbanned" if html_resp.status_code == 200 else "deleted"
            except Exception:
                status = "deleted"
            return {"username": username, "status": status, "total_karma": 0,
                    "created_utc": None, "avatar_url": None, "last_active_utc": None, "error": None}
        else:
            return {"username": username, "status": "error", "total_karma": 0,
                    "created_utc": None, "avatar_url": None, "last_active_utc": None,
                    "error": f"HTTP {resp.status_code}"}
    except Exception as e:
        return {"username": username, "status": "error", "total_karma": 0,
                "created_utc": None, "avatar_url": None, "last_active_utc": None, "error": str(e)}


@app.post("/api/external/bulk/check")
async def bulk_check(request: Request):
    """
    Batch endpoint for the Reddit Inspector.

    Accepts: {"urls": ["...", ...], "include_author": true}
    Returns: {"results": [{url, type, data, author, error}, ...]}

    Throttles checks: chunking (20 URLs/chunk), 10s delay between chunks,
    caches resolved links and statuses, and rate-limits author fetches.
    """
    body = await request.json()
    raw_urls: list = body.get("urls", [])
    include_author: bool = body.get("include_author", True)
    urls = [u.strip() for u in raw_urls if isinstance(u, str) and u.strip()][:245]  # Max 245 URLs

    if not urls:
        return Response(content=json.dumps({"error": "No URLs provided"}), status_code=400, media_type="application/json")

    # Warm up proxies once per process to acquire a working egress IP for Reddit
    global _WARMUP_DONE
    if not _WARMUP_DONE:
        print("[BULK] Warming up proxy to find working egress IP...")
        _WARMUP_DONE = await warmup_proxy()

    # Run checks sequentially in chunks of 20
    chunk_size = 20
    results = []
    for i in range(0, len(urls), chunk_size):
        chunk = urls[i:i+chunk_size]
        url_tasks = [_bulk_check_single(u) for u in chunk]
        chunk_results = await asyncio.gather(*url_tasks, return_exceptions=False)
        results.extend(chunk_results)
        
        if i + chunk_size < len(urls):
            print(f"[BULK] Chunk {i//chunk_size + 1} processed. Cool down for 10s...")
            await asyncio.sleep(10.0)

    # Throttled & Cached Author Fetching
    if include_author:
        from collections import Counter
        author_counts = Counter(
            r["data"]["author"]
            for r in results
            if r.get("data") and r["data"].get("author")
            and r["data"]["author"] not in ("[deleted]", None)
        )

        author_map = {}
        authors_to_query = []

        for author, count in author_counts.items():
            cached_author = get_from_cache(AUTHOR_CACHE, author)
            if cached_author:
                author_map[author] = cached_author
            elif count > 3:
                authors_to_query.append(author)
            else:
                # Skip fetch for low-frequency author, use placeholder
                placeholder = {
                    "username": author,
                    "status": "active",
                    "total_karma": 0,
                    "created_utc": None,
                    "avatar_url": None,
                    "last_active_utc": None,
                    "error": "Skipped fetch (low frequency)"
                }
                author_map[author] = placeholder

        # Fetch remaining authors in batches of 5 with 2s delay and a concurrency of 2
        async def check_author_with_semaphore(a: str) -> dict:
            async with _AUTHOR_SEMAPHORE:
                res = await _bulk_check_account(a)
                if res.get("status") != "error":
                    set_in_cache(AUTHOR_CACHE, a, res)
                return res

        for j in range(0, len(authors_to_query), 5):
            batch = authors_to_query[j:j+5]
            tasks = [check_author_with_semaphore(a) for a in batch]
            batch_results = await asyncio.gather(*tasks, return_exceptions=False)
            for d in batch_results:
                if d.get("username"):
                    author_map[d["username"]] = d
            if j + 5 < len(authors_to_query):
                await asyncio.sleep(2.0)

        for r in results:
            author = r.get("data", {}) and r["data"].get("author")
            if not author:
                r["author"] = None
            elif author == "[deleted]":
                r["author"] = {"username": "[deleted]", "status": "deleted",
                               "total_karma": 0, "created_utc": None, "avatar_url": None,
                               "last_active_utc": None, "error": None}
            else:
                r["author"] = author_map.get(author)
    else:
        for r in results:
            r["author"] = None

    return Response(content=json.dumps({"results": results}), status_code=200, media_type="application/json")

async def resolve_url(url: str) -> str:
    """Resolve shortlinks and normalize reddit URLs."""
    try:
        from urllib.parse import urljoin
        parsed = urlparse(url)
        
        # If it's a share link or redd.it link, resolve it
        if "redd.it" in url or "/s/" in url:
            resolved = False
            _cookie_header = format_reddit_cookie()
            req_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": "https://www.reddit.com/",
                "Cookie": _cookie_header,
            }
            
            # Step 1: Try HEAD with allow_redirects=False (read 301/302 location header directly)
            try:
                async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                    resp = await session.request("HEAD", url, headers=req_headers, allow_redirects=False, timeout=10)
                loc = resp.headers.get("location") or resp.headers.get("Location")
                if loc and "redd.it" not in loc and "/s/" not in loc:
                    url = loc if loc.startswith("http") else urljoin(url, loc)
                    resolved = True
            except Exception:
                pass
                
            # Step 2: Try GET with allow_redirects=False
            if not resolved:
                try:
                    async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                        resp = await session.request("GET", url, headers=req_headers, allow_redirects=False, timeout=10)
                    loc = resp.headers.get("location") or resp.headers.get("Location")
                    if loc and "redd.it" not in loc and "/s/" not in loc:
                        url = loc if loc.startswith("http") else urljoin(url, loc)
                        resolved = True
                except Exception:
                    pass

            # Step 3: Try GET with allow_redirects=True
            if not resolved:
                try:
                    async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                        resp = await session.request("GET", url, headers=req_headers, allow_redirects=True, timeout=10)
                    if resp.url and str(resp.url) != url and "redd.it" not in str(resp.url) and "/s/" not in str(resp.url):
                        url = str(resp.url)
                        resolved = True
                    elif resp.status_code == 200:
                        # Parse body for canonical URL or JS redirects
                        import re
                        patterns = [
                            r'<link\s+rel=["\']canonical["\']\s+href=["\']([^"\']+)["\']',
                            r'sh-location=["\']([^"\']+)["\']',
                            r'window\.location\.replace\([\'"]([^\'"]+)[\'"]\)',
                            r'window\.location\s*=\s*[\'"]([^\'"]+)[\'"]'
                        ]
                        for pat in patterns:
                            match = re.search(pat, resp.text)
                            if match:
                                url = match.group(1).replace("&amp;", "&")
                                resolved = True
                                break
                except Exception:
                    pass
            
            if not resolved:
                raise ValueError("Share link could not be resolved")
                
            if "/s/" in url and "/comments/" not in url:
                raise ValueError("Share link resolved to invalid URL (no /comments/ path found)")
                
        # Strip query params like js_challenge, token, etc.
        # Keep canonical host (e.g. www.reddit.com) — do NOT force old.reddit.com to prevent login walls (reason=lor2)
        parsed = urlparse(url)
        clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
        return clean_url
    except ValueError as e:
        raise e
    except Exception:
        return url


def walk_comment_tree(tree_list: List[Any], target_id: str) -> Optional[Dict]:
    for item in tree_list:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind == "more":
            continue
            
        data = item.get("data", {})
        if data.get("id") == target_id:
            return data
            
        replies = data.get("replies")
        if isinstance(replies, dict) and "data" in replies and "children" in replies["data"]:
            found = walk_comment_tree(replies["data"]["children"], target_id)
            if found:
                return found
    return None


@app.get("/api/external/check/comment")
async def check_comment(url: str):
    start_time = time.time()
    try:
        try:
            resolved_url = await resolve_url(url)
        except ValueError as ve:
            return Response(content=json.dumps({"status": "error", "error": str(ve)}), status_code=400, media_type="application/json")
        
        # Extract post_id and comment_id
        # Strip query parameters before extracting IDs
        parsed_res = urlparse(resolved_url)
        clean_path = parsed_res.path.rstrip("/")
        match = re.search(r'/comments/([^/]+)/[^/]+/([^/]+)', clean_path)
        if not match:
            return Response(
                content=json.dumps({"status": "error", "error": "Invalid comment URL format"}), 
                status_code=400, media_type="application/json"
            )
            
        post_id = re.sub(r'[^a-zA-Z0-9_]', '', match.group(1))
        comment_id = re.sub(r'[^a-zA-Z0-9_]', '', match.group(2))
        
        # Check cache to avoid burning Reddit rate limits on repeated checks
        cached_res = get_from_cache(COMMENT_CACHE, comment_id)
        if cached_res:
            print(f"[COMMENT] {comment_id} -> CACHE HIT")
            return Response(content=json.dumps(cached_res), status_code=200, media_type="application/json")

        # Subreddit extraction
        sub_match = re.search(r'/r/([^/]+)', clean_path)
        subreddit = sub_match.group(1) if sub_match else "all"
        
        # Initial Fetch (Use www.reddit.com with context=3 to guarantee target comment context)
        fetch_url = f"https://www.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}.json?raw_json=1&context=3"
        resp = None
        # Pool first. The legacy single cookie is what reports 429 here.
        try:
            resp = await pool_fetch(fetch_url)
        except Exception as e:
            print(f"[COMMENT] pool fetch failed ({e})")
        if resp is None or resp.status_code in BLOCKED_STATUSES:
            try:
                resp = await stealth_fetch(fetch_url)
            except Exception as e:
                print(f"[COMMENT] JSON fetch failed ({e}) — falling back to modern Shreddit web endpoint")
            
        # If JSON fetch failed or was blocked by Reddit network security (HTTP 403 / 429),
        # use Reddit's official modern Shreddit frontend endpoint which is NOT blocked on datacenter IPs!
        if resp is None or resp.status_code in BLOCKED_STATUSES:
            try:
                shreddit_url = f"https://www.reddit.com/svc/shreddit/comments/r/{subreddit}/{post_id}?comment={comment_id}&render-mode=partial"
                shreddit_headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://www.reddit.com/",
                    "Cookie": pool_cookie_or_legacy()
                }
                async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                    s_resp = await session.get(shreddit_url, headers=shreddit_headers, timeout=12)
                
                if s_resp.status_code == 200:
                    html_text = s_resp.text
                    pattern = rf"<shreddit-comment[^>]*thingId=\"t1_{comment_id}\"[^>]*>"
                    m = re.search(pattern, html_text, re.IGNORECASE)
                    if not m:
                        pattern = rf"<shreddit-comment[^>]*thingId=\"[^\"]*{comment_id}\"[^>]*>"
                        m = re.search(pattern, html_text, re.IGNORECASE)
                    
                    if m:
                        tag = m.group(0)
                        author_m = re.search(r'author="([^"]+)"', tag, re.IGNORECASE)
                        score_m = re.search(r'score="([^"]+)"', tag, re.IGNORECASE)
                        created_m = re.search(r'created="([^"]+)"', tag, re.IGNORECASE)
                        
                        author_val = author_m.group(1) if author_m else None
                        score_val = int(score_m.group(1)) if score_m else 0
                        created_val = created_m.group(1) if created_m else None
                        
                        created_utc = None
                        if created_val:
                            try:
                                from datetime import datetime, timezone
                                dt = datetime.fromisoformat(created_val.replace("Z", "+00:00"))
                                created_utc = int(dt.timestamp())
                            except Exception:
                                pass
                        
                        is_removed = (
                            author_val in ("[deleted]", "[removed]") 
                            or "removed=\"true\"" in tag.lower() 
                            or "deleted=\"true\"" in tag.lower()
                        )
                        c_status = "removed" if is_removed else "live"
                        
                        body_snippet = None
                        after_tag = html_text[m.end():m.end() + 4000]
                        body_m = re.search(r'<div[^>]*slot="comment"[^>]*>(.*?)</div>', after_tag, re.DOTALL)
                        if body_m:
                            import html as html_lib
                            raw_text = re.sub(r'<[^>]+>', ' ', body_m.group(1))
                            body_snippet = html_lib.unescape(re.sub(r'\s+', ' ', raw_text).strip())
                        
                        body_display = body_snippet or "(Verified via modern Shreddit web endpoint)"

                        result = {
                            "status": c_status,
                            "liveness": c_status,
                            "author": author_val,
                            "subreddit": subreddit,
                            "body_preview": body_display,
                            "body_snippet": body_display,
                            "score": score_val,
                            "upvotes": score_val,
                            "created_utc": created_utc,
                            "createdAt": created_utc,
                            "post_status": "active",
                            "error": None
                        }
                        final_response = {"success": True, "data": result}
                        set_in_cache(COMMENT_CACHE, comment_id, final_response, ttl=300)
                        print(f"[SHREDDIT_COMMENT] {comment_id} -> {c_status} (SUCCESS)")
                        return Response(content=json.dumps(final_response), status_code=200, media_type="application/json")
                    elif f"comment={comment_id}" in html_text or "comment-tree-content-anchor" in html_text:
                        # Thread loaded successfully but target comment is absent from tree -> removed/deleted
                        result = {
                            "status": "not_found",
                            "liveness": "not_found",
                            "author": None,
                            "subreddit": subreddit,
                            "post_status": "active",
                            "error": "Comment not found in tree (deleted or removed)",
                        }
                        final_response = {"success": True, "data": result}
                        set_in_cache(COMMENT_CACHE, comment_id, final_response, ttl=300)
                        print(f"[SHREDDIT_COMMENT] {comment_id} -> not_found (Comment removed)")
                        return Response(content=json.dumps(final_response), status_code=200, media_type="application/json")
            except Exception as se:
                print(f"[SHREDDIT_FALLBACK_ERROR] {se}")

        if resp is None:
            return Response(
                content=json.dumps({"status": "error", "error": "Reddit API unreachable"}), 
                status_code=403, media_type="application/json"
            )
            
        if resp.status_code == 404:
            # Fallback to old.reddit.com
            try:
                fetch_url_old = f"https://old.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}.json?raw_json=1&context=3"
                resp_old = await stealth_fetch(fetch_url_old)
                if resp_old.status_code == 200:
                    resp = resp_old
            except Exception:
                pass

        if resp.status_code == 404:
            return Response(
                content=json.dumps({"status": "not_found", "error": "Thread not found", "post_status": "deleted"}), 
                status_code=404, media_type="application/json"
            )
            
        try:
            data = resp.json()
        except:
            # Fallback if www returned non-JSON
            try:
                fetch_url_old = f"https://old.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}.json?raw_json=1&context=3"
                resp_old = await pool_fetch(fetch_url_old)
                if resp_old is None or resp_old.status_code != 200:
                    resp_old = await stealth_fetch(fetch_url_old)
                data = resp_old.json()
                resp = resp_old
            except Exception:
                return Response(content=json.dumps({"status": "error", "error": "Invalid JSON"}), status_code=403, media_type="application/json")
            
        post_data = data[0]["data"]["children"][0]["data"]
        post_status = "active"
        if post_data.get("author") == "[deleted]":
            post_status = "deleted"
        elif post_data.get("removed_by_category"):
            post_status = "removed"
            
        comment_tree = data[1]["data"]["children"]
        comment_data = walk_comment_tree(comment_tree, comment_id)
        
        if comment_data:
            FALLBACK_STATS["narrow_hit"] += 1
        else:
            FALLBACK_STATS["fallback_fired"] += 1
            print(f"[FALLBACK_FIRED] {comment_id} — narrow fetch missed target, retrying wide")
            
            # Fallback (Wide). This retry used to go through stealth_fetch, so
            # with the legacy cookie dead it could never run: a comment deeper
            # than the narrow window was reported not_found even while live.
            fetch_url_ctx = f"https://www.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}.json?raw_json=1&context=5"
            try:
                resp2 = await pool_fetch(fetch_url_ctx)
                if resp2 is None or resp2.status_code != 200:
                    resp2 = await stealth_fetch(fetch_url_ctx)
                if resp2.status_code == 200:
                    data2 = resp2.json()
                    comment_data = walk_comment_tree(data2[1]["data"]["children"], comment_id)
                    if comment_data:
                        FALLBACK_STATS["fallback_hit"] += 1
                    else:
                        FALLBACK_STATS["total_miss"] += 1
            except Exception:
                FALLBACK_STATS["total_miss"] += 1

            # Last look: the whole thread, no context window. `context=N` only
            # returns the target plus N ancestors, so a comment under a deep
            # chain misses any fixed window and gets reported not_found — a
            # rejection on a comment that is perfectly live.
            if not comment_data:
                try:
                    full_url = (
                        f"https://www.reddit.com/r/{subreddit}/comments/{post_id}.json"
                        f"?raw_json=1&limit=500&depth=10&sort=top"
                    )
                    resp3 = await pool_fetch(full_url)
                    if resp3 is not None and resp3.status_code == 200:
                        data3 = resp3.json()
                        comment_data = walk_comment_tree(data3[1]["data"]["children"], comment_id)
                        if comment_data:
                            FALLBACK_STATS["fallback_hit"] += 1
                except Exception as e:
                    print(f"[COMMENT] full-thread lookup failed: {type(e).__name__}: {e}")
                
        if not comment_data:
            result = {
                "status": "not_found",
                "liveness": "not_found",
                "author": None,
                "subreddit": subreddit,
                "post_status": post_status,
                "error": "Comment not found in tree (deleted or removed)",
            }
            return Response(
                content=json.dumps({"success": True, "data": result}), 
                status_code=200, media_type="application/json"
            )
            
        body = comment_data.get("body", "")
        author = comment_data.get("author")
        
        status = "live"
        if body == "[removed]":
            status = "removed"
        elif body == "[deleted]" and author == "[deleted]":
            status = "deleted"
            
        result = {
            "status": status,
            "author": author,
            "subreddit": comment_data.get("subreddit") or subreddit,
            "body_preview": body[:100] if body else None,
            "score": comment_data.get("score", 0),
            "upvotes": comment_data.get("score", 0),
            "depth": comment_data.get("depth", 0),
            "created_utc": comment_data.get("created_utc"),
            "createdAt": comment_data.get("created_utc"),
            "post_status": post_status,
            "error": None
        }
        
        # Backward compatibility aliases for the Node.js bot
        result["liveness"] = status if status != "live" else "live"
        
        # Return 200 for successful check resolution (the status field indicates live/removed/deleted)
        http_status = 200
        
        print(f"[COMMENT] {comment_id} -> {status} ({int((time.time() - start_time)*1000)}ms)")
        
        # Wrap in success/data to maintain backward compatibility with older Node.js parser
        final_response = {"success": True, "data": result}
        set_in_cache(COMMENT_CACHE, comment_id, final_response, ttl=300)
        return Response(content=json.dumps(final_response), status_code=http_status, media_type="application/json")

    except Exception as e:
        return Response(content=json.dumps({"status": "error", "error": str(e)}), status_code=500, media_type="application/json")


@app.get("/api/external/check/post")
async def check_post(url: str):
    start_time = time.time()
    try:
        try:
            resolved_url = await resolve_url(url)
        except ValueError as ve:
            return Response(content=json.dumps({"status": "error", "error": str(ve)}), status_code=400, media_type="application/json")
        
        match = re.search(r'/comments/([^/]+)', resolved_url)
        if not match:
            return Response(content=json.dumps({"status": "error", "error": "Invalid post URL"}), status_code=400, media_type="application/json")
        post_id = match.group(1)
        
        sub_match = re.search(r'/r/([^/]+)', resolved_url)
        subreddit = sub_match.group(1) if sub_match else "all"

        cached_post = get_from_cache(COMMENT_CACHE, f"post:{post_id}")
        if cached_post:
            print(f"[POST] {post_id} -> CACHE HIT")
            return Response(content=json.dumps(cached_post), status_code=200, media_type="application/json")

        fetch_url = f"https://www.reddit.com/r/{subreddit}/comments/{post_id}/.json?limit=1&raw_json=1"
        resp = None
        last_err = None
        try:
            resp = await pool_fetch(fetch_url)
        except Exception as e:
            last_err = str(e)
            print(f"[POST] pool fetch failed ({e})")
        if resp is None or resp.status_code in BLOCKED_STATUSES:
            try:
                resp = await stealth_fetch(fetch_url)
            except Exception as e:
                last_err = str(e)
                print(f"[POST] www JSON fetch failed ({e}) — falling back to old.reddit.com HTML")

        if resp is None or resp.status_code in BLOCKED_STATUSES:
            try:
                old_html_url = f"https://old.reddit.com/r/{subreddit}/comments/{post_id}/"
                old_headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://old.reddit.com/",
                    "Cookie": pool_cookie_or_legacy(),
                }
                h_resp = None
                for h_attempt in range(2):
                    async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                        h_resp = await session.get(old_html_url, headers=old_headers, timeout=15)
                    if h_resp.status_code in (200, 404):
                        break
                    if h_resp.status_code in (429, 403) and h_attempt == 0:
                        await asyncio.sleep(1.5)

                if h_resp.status_code == 404:
                    return Response(content=json.dumps({"status": "not_found", "error": "Post not found"}), status_code=404, media_type="application/json")

                if h_resp.status_code == 200 and "<html" in h_resp.text[:1000].lower():
                    import html as html_lib
                    html_text = h_resp.text
                    thing_m = re.search(rf'<div[^>]*id="thing_t3_{post_id}"[^>]*>', html_text) or re.search(r'<div[^>]*id="thing_t3_[^"]*"[^>]*>', html_text)
                    tag = thing_m.group(0) if thing_m else ""
                    author_m = re.search(r'data-author="([^"]+)"', tag) or re.search(r'data-author="([^"]+)"', html_text)
                    sub_m = re.search(r'data-subreddit="([^"]+)"', tag) or re.search(r'data-subreddit="([^"]+)"', html_text)
                    score_m = re.search(r'data-score="(\d+)"', tag)
                    ts_m = re.search(r'data-timestamp="(\d+)"', tag)
                    title_m = re.search(r'<title>(.*?)</title>', html_text, re.S)

                    author_val = author_m.group(1) if author_m else None
                    sub_val = sub_m.group(1) if sub_m else subreddit
                    score_val = int(score_m.group(1)) if score_m else 0
                    created_utc = int(ts_m.group(1)) // 1000 if ts_m else None
                    title_val = html_lib.unescape(title_m.group(1).strip()) if title_m else None

                    if title_val and "page not found" in title_val.lower():
                        return Response(content=json.dumps({"status": "not_found", "error": "Post not found"}), status_code=404, media_type="application/json")

                    is_removed = (
                        "[removed]" in html_text[:30000]
                        or "Sorry, this post was removed by Reddit" in html_text
                        or "Sorry, this post has been removed by the moderators" in html_text
                    )
                    is_deleted = (
                        author_val == "[deleted]"
                        or "Sorry, this post was deleted by the person who originally posted it" in html_text
                    )

                    status = "deleted" if is_deleted else ("removed" if is_removed else "active")
                    liveness = "deleted" if is_deleted else ("removed" if is_removed else "live")

                    if author_val or (title_val and "reddit" not in title_val.lower()):
                        result = {
                            "status": status,
                            "liveness": liveness,
                            "author": author_val,
                            "subreddit": sub_val,
                            "title": title_val,
                            "score": score_val,
                            "upvotes": score_val,
                            "num_comments": 0,
                            "removed_by_category": "moderator" if is_removed else None,
                            "created_utc": created_utc,
                            "createdAt": created_utc,
                            "error": None,
                        }
                        print(f"[POST_HTML] {post_id} -> {status} ({int((time.time() - start_time)*1000)}ms)")
                        final_resp = {"success": True, "data": result}
                        set_in_cache(COMMENT_CACHE, f"post:{post_id}", final_resp, ttl=300)
                        return Response(content=json.dumps(final_resp), status_code=200, media_type="application/json")
            except Exception as he:
                print(f"[POST_HTML_FALLBACK_ERROR] {he}")

        if resp is None:
            return Response(content=json.dumps({"status": "error", "error": last_err or "Reddit API unreachable"}), status_code=403, media_type="application/json")
            
        if resp.status_code == 404:
            return Response(content=json.dumps({"status": "not_found", "error": "Post not found"}), status_code=404, media_type="application/json")
            
        data = resp.json()
        post_data = data[0]["data"]["children"][0]["data"]
        
        removed_by = post_data.get("removed_by_category")
        author = post_data.get("author")
        selftext = post_data.get("selftext", "")
        
        status = "active"
        if removed_by == "spam":
            status = "spam"
        elif removed_by:
            status = "removed"
        elif selftext == "[removed]":
            status = "removed"
        elif author == "[deleted]":
            status = "deleted"
            
        result = {
            "status": status,
            "author": author,
            "subreddit": post_data.get("subreddit") or subreddit,
            "title": post_data.get("title"),
            "score": post_data.get("score", 0),
            "upvotes": post_data.get("score", 0),
            "num_comments": post_data.get("num_comments", 0),
            "removed_by_category": removed_by,
            "created_utc": post_data.get("created_utc"),
            "createdAt": post_data.get("created_utc"),
            "error": None
        }
        
        # Backward compatibility aliases for the Node.js bot
        if status in ("active"):
            result["liveness"] = "live"
        elif status in ("spam", "removed"):
            result["liveness"] = "removed"
        else:
            result["liveness"] = status
        
        http_status = 200
        print(f"[POST] {post_id} -> {status} ({int((time.time() - start_time)*1000)}ms)")
        
        # Wrap in success/data to maintain backward compatibility
        final_response = {"success": True, "data": result}
        set_in_cache(COMMENT_CACHE, f"post:{post_id}", final_response, ttl=300)
        return Response(content=json.dumps(final_response), status_code=http_status, media_type="application/json")

    except Exception as e:
        return Response(content=json.dumps({"status": "error", "error": str(e)}), status_code=500, media_type="application/json")


# ---------------------------------------------------------------------------
# Cookie pool — one verified Reddit session per worker, rotated per request.
#
# A live session unlocks what an anonymous client cannot reach:
#
#   GET /user/<name>/about.json?raw_json=1  ->  200
#     {"data": {"name": ..., "total_karma": 941469, "link_karma": 184836,
#               "comment_karma": 756633, "created_utc": 1118030400.0,
#               "is_suspended": false}}
#
# The same URL answers 403 to a scraped-and-expired session from a datacenter
# IP. So the pool is not about reading accounts we own — it is about having a
# session for every request, which is the only way 1 300 lookups do not all
# share one rate-limit bucket. Each cookie is used round-robin, so a sweep of
# the whole workbook touches each session about once.
_POOL_PATH = os.environ.get("COOKIE_POOL_PATH", os.path.join(os.path.dirname(__file__), "cookies_pool.json.gz"))
_POOL_GAP_S = max(0.0, float(os.environ.get("COOKIE_POOL_GAP_MS", "150")) / 1000.0)
_POOL_COOLDOWN_S = int(os.environ.get("COOKIE_POOL_COOLDOWN_SECS", "900"))
_POOL_MAX_STRIKES = int(os.environ.get("COOKIE_POOL_MAX_STRIKES", "3"))


class CookiePool:
    """Round-robin Reddit sessions with per-cookie health.

    Every entry is a dict from the pool file plus mutable health: ``strikes``
    counts refusals, ``cooldown_until`` holds the epoch it may be used again,
    ``uses`` is how many lookups it has served. A cookie that strikes out is
    skipped for good; a 429 only benches it.
    """

    def __init__(self) -> None:
        self.entries: List[Dict[str, Any]] = []
        self.cursor = 0
        self.loaded_at = 0.0
        self.source: Optional[str] = None
        self._lock: Optional[asyncio.Lock] = None
        self._pace: Optional[asyncio.Lock] = None
        self._last_start = 0.0

    # -- lifecycle ---------------------------------------------------------

    def load(self, path: Optional[str] = None) -> int:
        path = path or _POOL_PATH
        try:
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rb") as fh:
                payload = json.loads(fh.read())
        except FileNotFoundError:
            self.source = path
            self.entries = []
            print(f"[POOL] no cookie pool at {path} — falling back to the configured session")
            return 0
        except Exception as e:
            print(f"[POOL] could not read {path}: {type(e).__name__}: {e}")
            return 0

        now = time.time()
        entries = []
        for raw in payload.get("cookies") or []:
            cookie = (raw.get("cookie") or "").strip()
            user = (raw.get("user") or "").strip()
            if not cookie or not user:
                continue
            expires = float(raw.get("expires_at") or 0)
            if expires and expires < now:
                continue
            entry = dict(raw)
            entry.update({"strikes": 0, "cooldown_until": 0.0, "uses": 0})
            entries.append(entry)
        self.entries = entries
        self.cursor = 0
        self.loaded_at = now
        self.source = path
        print(
            f"[POOL] loaded {len(entries)} session cookies from {path} "
            f"(built {int(payload.get('built_at') or 0)})"
        )
        return len(entries)

    def replace(self, cookies: List[Dict[str, Any]]) -> int:
        """Swap the pool at runtime (the dashboard/db remains the single source)."""
        now = time.time()
        entries = []
        for raw in cookies:
            cookie = (raw.get("cookie") or "").strip()
            user = (raw.get("user") or "").strip()
            if not cookie or not user:
                continue
            entry = dict(raw)
            entry.update({"strikes": 0, "cooldown_until": 0.0, "uses": 0})
            entries.append(entry)
        self.entries = entries
        self.cursor = 0
        self.loaded_at = now
        return len(entries)

    # -- selection ---------------------------------------------------------

    def _lock_handle(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def pick(self) -> Optional[Dict[str, Any]]:
        """Next usable cookie, or None when every session is benched."""
        if not self.entries:
            return None
        now = time.time()
        total = len(self.entries)
        for _ in range(total):
            entry = self.entries[self.cursor % total]
            self.cursor = (self.cursor + 1) % total
            if entry["cooldown_until"] > now:
                continue
            entry["uses"] += 1
            return entry
        return None

    def penalise(self, entry: Dict[str, Any], reason: str) -> None:
        """Bench a cookie on 429, retire it on repeated or hard refusals."""
        entry["strikes"] = int(entry.get("strikes") or 0) + 1
        hard = reason in ("403", "401", "session dead")
        if entry["strikes"] >= _POOL_MAX_STRIKES or hard:
            entry["cooldown_until"] = time.time() + 86400 * 30
        else:
            entry["cooldown_until"] = time.time() + _POOL_COOLDOWN_S

    def bench(self, entry: Dict[str, Any], seconds: Optional[float] = None) -> None:
        """Cool a cookie without a strike.

        A 429 on a read that is not the caller's own lookup is Reddit pacing,
        not a dead session. Striking those counts three unlucky reads in a row
        as a dead cookie and retires it for 30 days — which is how a bulk
        read-only sweep can quietly shrink the pool by dozens of entries.
        """
        until = time.time() + float(seconds if seconds is not None else _POOL_COOLDOWN_S)
        if until > entry["cooldown_until"]:
            entry["cooldown_until"] = until

    def reward(self, entry: Dict[str, Any]) -> None:
        entry["strikes"] = 0
        entry["cooldown_until"] = 0.0

    async def pace(self) -> None:
        """Keep request starts spread out: the cookies are separate buckets,
        the egress IP is not."""
        if self._pace is None:
            self._pace = asyncio.Lock()
        if _POOL_GAP_S <= 0:
            return
        async with self._pace:
            wait = (self._last_start + _POOL_GAP_S) - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_start = time.time()

    def stats(self) -> Dict[str, Any]:
        now = time.time()
        live = [e for e in self.entries if e["cooldown_until"] <= now]
        return {
            "pool_size": len(self.entries),
            "pool_live": len(live),
            "pool_benched": len(self.entries) - len(live),
            "pool_loaded_at": int(self.loaded_at) or None,
            "pool_source": self.source,
        }


COOKIE_POOL = CookiePool()


async def fetch_about_json(username: str, cookie: str) -> Dict[str, Any]:
    """The cheapest real-time record there is: one JSON, one session.

    Returns ``{"http": status}`` when the session or the account refused, and
    the parsed record otherwise. Distinguishing the two is what lets the caller
    bench a bad cookie instead of writing "banned" over a live account.
    """
    url = f"https://www.reddit.com/user/{username}/about.json?raw_json=1"
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": _PROFILE_UA,
        "Referer": "https://www.reddit.com/",
        "Cookie": cookie,
    }
    timeout = float(os.environ.get("ABOUT_JSON_TIMEOUT", "15"))
    await COOKIE_POOL.pace()
    async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
        resp = await session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    if resp.status_code != 200:
        return {"http": resp.status_code}
    try:
        payload = resp.json() or {}
    except Exception:
        return {"http": 200, "error": "not json"}
    data = payload.get("data") or {}
    if not data.get("name"):
        return {"http": 200, "error": "empty data"}
    return {
        "http": 200,
        "username": data.get("name"),
        "status": "suspended" if data.get("is_suspended") else "active",
        "is_suspended": bool(data.get("is_suspended")),
        "total_karma": int(data.get("total_karma") or 0),
        "link_karma": int(data.get("link_karma") or 0),
        "comment_karma": int(data.get("comment_karma") or 0),
        "created_utc": float(data.get("created_utc") or 0),
        "verified": bool(data.get("verified")),
    }


class PoolFetchResult:
    """The slice of a cffi response the comment/post checks actually use."""

    def __init__(self, status_code: int, text: str, headers: Dict[str, str], url: str) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.url = url

    def json(self) -> Any:
        return json.loads(self.text)


_POOL_FETCH_ENABLED = str(os.environ.get("COOKIE_POOL_FETCH", "true")).lower() != "false"
_POOL_FETCH_TRIES = int(os.environ.get("POOL_FETCH_TRIES", "3"))


async def pool_fetch(
    url: str,
    accept: str = "application/json",
    timeout: float = 20.0,
) -> Optional[PoolFetchResult]:
    """One read of a Reddit URL through a rotating pool session.

    `check/user` has always gone through the pool. `check/comment` and
    `check/post` did not — they called `stealth_fetch`, which carries the single
    legacy session cookie and (on this deployment) no proxies. When that one
    cookie began answering 429, verification started reporting "Reddit API
    unreachable" while user lookups stayed perfectly healthy, which is exactly
    the shape of the bug that reached the bot: submissions failing to validate
    on accounts the API could still see.

    Same pool, same pacing, one more caller. Returns None when the pool is empty
    or every session it tried was rate-limited, so callers can fall back.
    """
    if not _POOL_FETCH_ENABLED or not COOKIE_POOL.entries:
        return None
    for _ in range(max(1, _POOL_FETCH_TRIES)):
        entry = COOKIE_POOL.pick()
        if entry is None:
            return None
        headers = {
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": _PROFILE_UA,
            "Referer": "https://www.reddit.com/",
            "Cookie": entry["cookie"],
        }
        try:
            await COOKIE_POOL.pace()
            async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                resp = await session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
        except Exception as e:
            # A timeout says something about the network, not about this cookie.
            print(f"[POOL] fetch failed for {url}: {type(e).__name__}: {e}")
            continue
        if resp.status_code in (429, 403):
            COOKIE_POOL.bench(entry)
            continue
        if resp.status_code >= 500:
            COOKIE_POOL.bench(entry)
            continue
        COOKIE_POOL.reward(entry)
        return PoolFetchResult(resp.status_code, resp.text, dict(resp.headers or {}), url)
    return None


def pool_cookie_or_legacy() -> str:
    """A pool session when there is one, the configured cookie otherwise."""
    entry = COOKIE_POOL.pick()
    return entry["cookie"] if entry else format_reddit_cookie()


async def classify_missing_account(username: str) -> Optional[Dict[str, Any]]:
    """A 404 needs one page load to name the reason.

    about.json cannot tell a ban from a name that never existed, and the two
    belong in different columns of the sheet. The www page states it in the
    markup: "This account has been banned" or "nobody on Reddit goes by that
    name". One request, not the three the general page path would spend.
    """
    for _ in range(3):
        entry = COOKIE_POOL.pick()
        if entry is None:
            return None
        headers = dict(_PROFILE_HTML_HEADERS)
        headers["User-Agent"] = _PROFILE_UA
        headers["Cookie"] = entry["cookie"]
        try:
            await COOKIE_POOL.pace()
            async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                resp = await session.get(
                    _PROFILE_HTML_URL.format(username),
                    headers=headers,
                    timeout=float(os.environ.get("PROFILE_HTML_TIMEOUT", "20")),
                    allow_redirects=True,
                )
        except Exception as e:
            print(f"[POOL] classify {username} failed: {type(e).__name__}: {e}")
            COOKIE_POOL.penalise(entry, "error")
            continue

        if resp.status_code in (401, 403, 429):
            COOKIE_POOL.penalise(entry, str(resp.status_code))
            continue
        COOKIE_POOL.reward(entry)
        state = _state_from_html(resp.text or "")
        if state == "suspended":
            state = "banned"
        if state:
            return {"status": state}
        # Roughly one page in three comes back as a client-rendered shell with
        # no verdict in the markup. That is not evidence of anything, so try
        # again on a different session before calling it unknown.
        continue
    # Three shells in a row: the account is 404 but we cannot name why. The
    # caller leaves the row untouched rather than guessing a status.
    return {"status": "unknown"}


async def fetch_karma_from_pool(username: str) -> Optional[Dict[str, Any]]:
    """Try up to three pooled sessions. A refused cookie is benched, not fatal."""
    for _ in range(3):
        entry = COOKIE_POOL.pick()
        if entry is None:
            return None
        try:
            result = await fetch_about_json(username, entry["cookie"])
        except Exception as e:
            print(f"[POOL] {entry['user']} -> {username} raised {type(e).__name__}: {e}")
            COOKIE_POOL.penalise(entry, "error")
            continue

        code = result.get("http")
        if code == 200 and result.get("username"):
            COOKIE_POOL.reward(entry)
            return result
        if code == 404:
            # The session is fine; the account is not. about.json cannot tell a
            # ban from a deleted name — both are 404 — so say "missing" and let
            # the caller settle it with one page load instead of three.
            COOKIE_POOL.reward(entry)
            return {"http": 404, "status": "missing"}
        COOKIE_POOL.penalise(entry, str(code))
        print(f"[POOL] benched {entry['user']} after HTTP {code} for {username}")
    return None


# ---------------------------------------------------------------------------
# Live profile page — the real-time karma source that needs no proxy.
#
# /user/<name>/about.json answers HTTP 403 to a scraped session from a
# datacenter IP (the body is a 190 KB block page), while /user/<name>/ itself
# answers 200 to the same cookie and cffi impersonation. The page is Reddit's
# own shreddit render, so the karma and the join date are the live values:
#
#   <span data-testid="karma-number"> 941,469 </span>
#   <span> 184836 post karma, 756633 comment karma </span>
#   <time datetime="2026-08-02T00:00:00.000Z" data-testid="cake-day"> 4 m </time>
#
# Parsing markup is brittle by nature, so every field is optional and a miss is
# reported as such — never as a zero.
# Reddit rate-limits the session, not the IP: a burst of profile loads is fine
# for ~200 requests and then everything is 429 for a while. Pace the page loads
# with a global gap and latch the throttle so a batch can stop instead of
# burning the next hour of requests on refusals.
# The gap between profile loads is not a constant because nobody can state
# Reddit's anonymous allowance: it depends on the IP's history and on whether
# the session cookie is still authenticated. So it is learned — widen on a 429,
# narrow on a success — and it settles wherever this egress stops being refused.
_PROFILE_GAP_FLOOR_S = max(0.0, float(os.environ.get("PROFILE_MIN_GAP_MS", "3000")) / 1000.0)
_PROFILE_GAP_CEIL_S = max(
    _PROFILE_GAP_FLOOR_S,
    float(os.environ.get("PROFILE_MAX_GAP_MS", "45000")) / 1000.0,
)
_PROFILE_GAP_S = _PROFILE_GAP_FLOOR_S
_PROFILE_429_COOLDOWN = int(os.environ.get("PROFILE_429_COOLDOWN_SECS", "300"))
_LAST_PROFILE_TS = 0.0
_REDDIT_429_UNTIL = 0.0
_PROFILE_PACE_LOCK: Optional[asyncio.Lock] = None


def _profile_pace_lock() -> asyncio.Lock:
    global _PROFILE_PACE_LOCK
    if _PROFILE_PACE_LOCK is None:
        _PROFILE_PACE_LOCK = asyncio.Lock()
    return _PROFILE_PACE_LOCK


def reddit_throttled() -> bool:
    return time.time() < _REDDIT_429_UNTIL


def _gap_widen() -> None:
    global _PROFILE_GAP_S
    _PROFILE_GAP_S = min(_PROFILE_GAP_CEIL_S, max(_PROFILE_GAP_S, 0.5) * 2)


def _gap_narrow() -> None:
    global _PROFILE_GAP_S
    _PROFILE_GAP_S = max(_PROFILE_GAP_FLOOR_S, _PROFILE_GAP_S * 0.97)


async def _pace_profile() -> None:
    """Serialise the gap between profile loads across every worker."""
    global _LAST_PROFILE_TS
    async with _profile_pace_lock():
        now = time.time()
        wait = (_LAST_PROFILE_TS + _PROFILE_GAP_S) - now
        if wait > 0:
            await asyncio.sleep(wait)
        _LAST_PROFILE_TS = time.time()


_PROFILE_HTML_URL = "https://www.reddit.com/user/{}/"
_OLD_PROFILE_URL = "https://old.reddit.com/user/{}/"
_PROFILE_HTML_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.reddit.com/",
}
_PROFILE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _to_int(raw: str) -> int:
    digits = re.sub(r"[^0-9]", "", raw or "")
    return int(digits) if digits else 0


def _state_from_html(html: str) -> Optional[str]:
    """The only three verdicts a profile page can give us."""
    low = (html or "").lower()
    if "this account has been banned" in low:
        return "banned"
    if "account has been suspended" in low or "user has been suspended" in low:
        return "suspended"
    if "nobody on reddit goes by that name" in low or "page not found" in low:
        return "deleted"
    return None


def parse_old_profile_html(html: str) -> Dict[str, Any]:
    """old.reddit.com is server-rendered, so karma and the join date are in the
    markup with no script involved:

        <span class="karma">41</span>                  ← post/link karma
        <span class="karma comment-karma">13</span>    ← comment karma
        <span class="age">redditor for <time datetime="2026-08-02T11:49:57+00:00">
    """
    out: Dict[str, Any] = {}
    state = _state_from_html(html)
    if state:
        out["status"] = state
        return out

    m = re.search(r'<span class="karma">([\d,]+)</span>', html)
    if m:
        out["link_karma"] = _to_int(m.group(1))
    m = re.search(r'<span class="karma comment-karma">([\d,]+)</span>', html)
    if m:
        out["comment_karma"] = _to_int(m.group(1))
    if "link_karma" in out and "comment_karma" in out:
        out["total_karma"] = out["link_karma"] + out["comment_karma"]
        out["status"] = "active"

    age = re.search(r'class="age">[\s\S]{0,200}?datetime="([^"]+)"', html)
    if age:
        try:
            created = datetime.datetime.fromisoformat(age.group(1).replace("Z", "+00:00"))
            out["created_utc"] = created.timestamp()
        except Exception:
            pass
    return out


def parse_profile_html(html: str) -> Dict[str, Any]:
    """New-style shreddit profile page, used when the old layout is not served:

        <span data-testid="karma-number"> 941,469 </span>
        <span> 184836 post karma, 756633 comment karma </span>
        <time datetime="2026-08-02T00:00:00.000Z" data-testid="cake-day">
    """
    out: Dict[str, Any] = {}
    if not html:
        return out
    state = _state_from_html(html)
    if state:
        out["status"] = state
        return out

    m = re.search(r'data-testid="karma-number"[^>]*>\s*([\d.,]+)', html)
    if m:
        out["total_karma"] = _to_int(m.group(1))

    m = re.search(r'([\d,]+)\s*post karma,\s*([\d,]+)\s*comment karma', html, re.I)
    if m:
        out["link_karma"] = _to_int(m.group(1))
        out["comment_karma"] = _to_int(m.group(2))
        out.setdefault("total_karma", out["link_karma"] + out["comment_karma"])

    tag = re.search(r'<time[^>]*data-testid="cake-day"[^>]*>', html)
    if tag:
        dt = re.search(r'datetime="([^"]+)"', tag.group(0))
        if dt:
            try:
                created = datetime.datetime.fromisoformat(dt.group(1).replace("Z", "+00:00"))
                out["created_utc"] = created.timestamp()
            except Exception:
                pass

    if out.get("total_karma") is not None:
        out["status"] = "active"
    return out


async def _profile_page(url: str):
    """One page load at the currently-learned pace, with one retry on 429.

    The pause before the retry is the learned gap, which doubles each time
    Reddit refuses and decays on every success, so the service finds its own
    ceiling instead of trusting a number I guessed. If the retry is refused
    too, the batch stops: burning the remaining budget on refusals only digs
    the hole deeper.
    """
    global _REDDIT_429_UNTIL
    headers = dict(_PROFILE_HTML_HEADERS)
    headers["User-Agent"] = _PROFILE_UA
    # Prefer a pooled session: the configured cookie may be anonymous, and an
    # authenticated client is not metered the same way.
    pooled_entry = COOKIE_POOL.pick()
    if pooled_entry:
        headers["Cookie"] = pooled_entry["cookie"]
    elif get_raw_reddit_cookie():
        headers["Cookie"] = format_reddit_cookie()

    proxy = get_healthy_proxy() if (_PROXY_ENABLED and not _is_circuit_open()) else None
    proxies_cfg = {"http": proxy, "https": proxy} if proxy else None
    timeout = float(os.environ.get("PROFILE_HTML_TIMEOUT", "20"))
    backoff = float(os.environ.get("PROFILE_429_BACKOFF_SECS", "25"))
    retries = int(os.environ.get("PROFILE_429_RETRIES", "2"))

    resp = None
    for attempt in range(retries + 1):
        await _pace_profile()
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            resp = await session.get(
                url, headers=headers, proxies=proxies_cfg, timeout=timeout, allow_redirects=True,
            )
        if resp.status_code != 429:
            _gap_narrow()
            if pooled_entry:
                if resp.status_code == 200:
                    COOKIE_POOL.reward(pooled_entry)
                elif resp.status_code in (401, 403):
                    COOKIE_POOL.penalise(pooled_entry, str(resp.status_code))
            return resp
        _gap_widen()
        if pooled_entry:
            COOKIE_POOL.penalise(pooled_entry, "429")
        if attempt < retries:
            pause = backoff * (attempt + 1) + random.uniform(0, 5)
            print(f"[PROFILE] 429 from Reddit — waiting {pause:.0f}s and retrying ({attempt + 1}/{retries})")
            await asyncio.sleep(pause)

    _REDDIT_429_UNTIL = time.time() + _PROFILE_429_COOLDOWN
    print(
        f"[PROFILE] Reddit rate-limited the session after {retries + 1} attempts — "
        f"pausing profile loads for {_PROFILE_429_COOLDOWN}s"
    )
    return resp


# A stale reddit_session still renders public profile pages, so karma keeps
# arriving while the session is in fact anonymous — and anonymous is what
# Reddit rate-limits to a trickle. One /api/v1/me probe tells the difference:
# an authenticated session returns a username, an anonymous one returns only
# feature flags.
_SESSION_STATE: Dict[str, Any] = {"checked_at": 0.0}
_SESSION_TTL = 300


async def reddit_session_state(force: bool = False) -> Dict[str, Any]:
    global _SESSION_STATE
    now = time.time()
    if not force and now - float(_SESSION_STATE.get("checked_at") or 0) < _SESSION_TTL:
        return _SESSION_STATE

    headers = {"Accept": "application/json", "User-Agent": _PROFILE_UA}
    cookie = get_raw_reddit_cookie()
    authenticated, identity, error = False, None, None
    if not cookie:
        error = "no session cookie configured"
    else:
        headers["Cookie"] = format_reddit_cookie()
        try:
            async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                resp = await session.get(
                    "https://www.reddit.com/api/v1/me", headers=headers, timeout=15,
                )
            if resp.status_code == 200:
                data = resp.json() if resp.text else {}
                identity = data.get("name")
                authenticated = bool(identity)
                if not authenticated:
                    error = "cookie present but the session is anonymous — it expired"
            else:
                error = f"HTTP {resp.status_code} from /api/v1/me"
        except Exception as e:
            error = f"{type(e).__name__}: {e}"

    _SESSION_STATE = {
        "checked_at": now,
        "authenticated": authenticated,
        "reddit_user": identity,
        "detail": error,
    }
    if not authenticated:
        print(f"[AUTH] Reddit session is not authenticated ({error}) — anonymous limits apply")
    return _SESSION_STATE


async def fetch_profile_html(username: str) -> Optional[Dict[str, Any]]:
    """Real-time karma from the profile page: cookie + browser fingerprint, no
    proxy required.

    old.reddit is tried first because it is server-rendered and its markup is
    stable; the current www page is the fallback. A 404 from old.reddit is not
    conclusive on its own (banned and deleted both 404), so the www page is
    consulted to tell "banned" from "deleted".
    """
    if reddit_throttled():
        return None

    try:
        old = await _profile_page(_OLD_PROFILE_URL.format(username))
    except Exception as e:
        print(f"[PROFILE] old.reddit fetch failed for {username}: {type(e).__name__}: {e}")
        old = None

    if old is not None and old.status_code == 200:
        fields = parse_old_profile_html(old.text or "")
        if fields.get("total_karma") is not None or fields.get("status") in ("banned", "suspended"):
            return fields

    # A throttled old.reddit means every following request is throttled too —
    # asking www would just spend the retry budget on the same 429.
    if old is not None and old.status_code == 429:
        return None

    try:
        www = await _profile_page(_PROFILE_HTML_URL.format(username))
    except Exception as e:
        print(f"[PROFILE] www fetch failed for {username}: {type(e).__name__}: {e}")
        www = None

    if www is not None:
        if www.status_code == 404:
            state = _state_from_html(www.text or "") or "deleted"
            return {"status": state}
        if www.status_code == 200:
            fields = parse_profile_html(www.text or "")
            if fields.get("total_karma") is not None or fields.get("status"):
                return fields

    # old.reddit 404 with no usable www page: the account is gone or banned.
    if old is not None and old.status_code == 404:
        return {"status": "deleted"}
    return None


@app.get("/api/external/check/user/{username}")
async def check_user_endpoint(username: str):
    start_time = time.time()
    try:
        username = username.strip()
        url_match = re.search(r"reddit\.com/user/([^/?#\s]+)", username)
        if url_match:
            username = url_match.group(1).rstrip("/")
        else:
            username = re.sub(r'^/?u/', '', username, flags=re.IGNORECASE).strip().rstrip("/")
        
        if not username:
            return Response(content=json.dumps({"success": False, "message": "Username is required."}), status_code=400, media_type="application/json")
        
        # Check cache to prevent rate-limit loops on repeated claim checks
        cached_user = get_from_cache(AUTHOR_CACHE, username.lower())
        if cached_user:
            return Response(content=json.dumps(cached_user), status_code=200, media_type="application/json")

        # ── Pooled session + about.json first ──────────────────────────────
        # One JSON, one session, the whole record: total/post/comment karma,
        # join date, suspended flag. Rotating a different cookie per lookup is
        # what keeps 1 300 accounts inside Reddit's per-session allowance.
        if os.environ.get("COOKIE_POOL_PRIMARY", "true").lower() != "false" and COOKIE_POOL.entries:
            pooled = await fetch_karma_from_pool(username)
            if pooled:
                pooled_status = pooled.get("status")
                if pooled_status == "missing":
                    settled = await classify_missing_account(username)
                    settled_status = (settled or {}).get("status")
                    if settled_status in ("banned", "deleted"):
                        payload = {
                            "success": False,
                            "message": "User banned" if settled_status == "banned" else "User not found",
                            "data": {"username": username, "status": settled_status},
                        }
                        return Response(content=json.dumps(payload), status_code=404, media_type="application/json")
                    # Could not name it: leave the row alone rather than guess.
                    payload = {
                        "success": False,
                        "message": "Reddit API unreachable",
                        "data": {"username": username, "status": "unknown"},
                    }
                    return Response(content=json.dumps(payload), status_code=200, media_type="application/json")
                if pooled_status == "deleted":
                    payload = {
                        "success": False,
                        "message": "User not found",
                        "data": {"username": username, "status": "deleted"},
                    }
                    return Response(content=json.dumps(payload), status_code=404, media_type="application/json")
                if pooled_status in ("suspended", "banned"):
                    payload = {
                        "success": False,
                        "message": "User suspended",
                        "data": {"username": username, "status": "banned"},
                    }
                    return Response(content=json.dumps(payload), status_code=404, media_type="application/json")
                if pooled_status == "active":
                    created_utc = pooled.get("created_utc") or 0
                    age_days = int((time.time() - created_utc) / 86400) if created_utc else 0
                    payload = {
                        "success": True,
                        "data": {
                            "username": pooled.get("username") or username,
                            "status": "active",
                            "total_karma": pooled.get("total_karma", 0),
                            "link_karma": pooled.get("link_karma", 0),
                            "comment_karma": pooled.get("comment_karma", 0),
                            "account_age_days": age_days,
                            "karma_source": "about_json",
                            "verified": bool(pooled.get("verified")),
                            "discord_id": None,
                        },
                    }
                    set_in_cache(AUTHOR_CACHE, username.lower(), payload, ttl=600)
                    remember_author(username, payload)
                    print(
                        f"[CHECK USER] {username} -> active (json) karma={payload['data']['total_karma']} "
                        f"age={age_days}d ({int((time.time() - start_time) * 1000)}ms)"
                    )
                    return Response(content=json.dumps(payload), status_code=200, media_type="application/json")

        # ── Live profile page first ─────────────────────────────────────────
        # about.json is 403 for a scraped session from a datacenter IP, but the
        # profile page is 200 to the same cookie. One page load gives karma,
        # post/comment split, join date and the suspended/deleted verdict.
        if get_raw_reddit_cookie() and os.environ.get("PROFILE_HTML_PRIMARY", "true").lower() != "false":
            try:
                fields = await fetch_profile_html(username)
            except Exception as e:
                fields = None
                print(f"[CHECK USER] profile page error for {username}: {type(e).__name__}: {e}")

            if fields:
                state = fields.get("status")
                if state in ("deleted", "suspended", "banned"):
                    messages = {"deleted": "User not found", "suspended": "User suspended", "banned": "User banned"}
                    payload = {
                        "success": False,
                        "message": messages[state],
                        "data": {"username": username, "status": state},
                    }
                    return Response(content=json.dumps(payload), status_code=404, media_type="application/json")

                if fields.get("total_karma") is not None:
                    created_utc = fields.get("created_utc") or 0
                    age_days = int((time.time() - created_utc) / 86400) if created_utc else 0
                    payload = {
                        "success": True,
                        "data": {
                            "username": username,
                            "status": "active",
                            "total_karma": fields.get("total_karma", 0),
                            "link_karma": fields.get("link_karma", 0),
                            "comment_karma": fields.get("comment_karma", 0),
                            "account_age_days": age_days,
                            "karma_source": "profile_html",
                            "verified": False,
                            "discord_id": None,
                        },
                    }
                    set_in_cache(AUTHOR_CACHE, username.lower(), payload, ttl=600)
                    remember_author(username, payload)
                    print(
                        f"[CHECK USER] {username} -> active (html) karma={payload['data']['total_karma']} "
                        f"age={age_days}d ({int((time.time() - start_time) * 1000)}ms)"
                    )
                    return Response(content=json.dumps(payload), status_code=200, media_type="application/json")

                # The page loaded but carried no karma block: a private, empty
                # or new account whose numbers are not on the page. Do not fall
                # through to about.json — that endpoint is 403 to us and the
                # stealth chain behind it fires a dozen un-paced requests,
                # which is exactly what trips Reddit's rate limit.
                payload = {
                    "success": False,
                    "message": "Reddit API unreachable",
                    "data": {"username": username, "status": "unknown"},
                }
                return Response(content=json.dumps(payload), status_code=200, media_type="application/json")

            # The profile page could not be read at all (throttled, network,
            # unexpected markup). about.json is 403 to this egress, so the only
            # honest answer is that this account is unknown right now.
            payload = {
                "success": False,
                "message": "Reddit API unreachable",
                "data": {"username": username, "status": "unknown"},
            }
            return Response(content=json.dumps(payload), status_code=200, media_type="application/json")

        fetch_url = f"https://www.reddit.com/user/{username}/about.json?raw_json=1"
        resp = None
        try:
            resp = await stealth_fetch(fetch_url)
        except Exception as e:
            print(f"[CHECK USER] www JSON fetch failed ({e}) — trying old.reddit.com")

        if resp is None or resp.status_code in BLOCKED_STATUSES:
            try:
                old_resp = await stealth_fetch(f"https://old.reddit.com/user/{username}/about.json?raw_json=1")
                if old_resp is not None and old_resp.status_code not in BLOCKED_STATUSES:
                    resp = old_resp
            except Exception as e:
                print(f"[CHECK USER] old JSON fetch failed ({e})")

        # If JSON failed or was blocked with 403 / 429, only detect explicit deleted/suspended pages
        # (never fabricate karma/age from a challenge/block HTML page)
        if resp is None or resp.status_code in BLOCKED_STATUSES:
            try:
                p_url = f"https://www.reddit.com/user/{username}/"
                p_headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://www.reddit.com/",
                }
                proxy = get_healthy_proxy() if _PROXY_ENABLED else None
                proxies_cfg = {"http": proxy, "https": proxy} if proxy else None
                async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                    p_resp = await session.get(p_url, headers=p_headers, proxies=proxies_cfg, timeout=10)
                
                if p_resp.status_code == 200:
                    p_text = p_resp.text.lower()
                    if "nobody on reddit goes by that name" in p_text:
                        p_res = {
                            "success": False,
                            "message": "User not found",
                            "data": {"username": username, "status": "deleted"},
                        }
                        return Response(content=json.dumps(p_res), status_code=404, media_type="application/json")
                    if "account has been suspended" in p_text or "user has been suspended" in p_text:
                        p_res = {
                            "success": False,
                            "message": "User suspended",
                            "data": {"username": username, "status": "suspended"},
                        }
                        return Response(content=json.dumps(p_res), status_code=404, media_type="application/json")
            except Exception as pe:
                print(f"[CHECK USER WEB ERROR] {pe}")

        if resp is None or resp.status_code in BLOCKED_STATUSES:
            stale = recall_author(username)
            body: Dict[str, Any] = {"success": False, "message": "Reddit API unreachable"}
            if stale:
                body["stale"] = stale["result"]
                body["stale_age_secs"] = stale["age_secs"]
            return Response(content=json.dumps(body), status_code=403, media_type="application/json")
            
        if resp.status_code == 200:
            data = resp.json()
            user_data = data.get("data", {})
            is_suspended = user_data.get("is_suspended", False)
            status = "suspended" if is_suspended else "active"
            
            # Check if linked in database
            linked = None
            try:
                import bot.db as db
                linked = await db.get_user_by_reddit(username)
            except Exception as dbe:
                print(f"[DB ERROR] Failed to fetch linked user: {dbe}")
                
            # Account age in days calculation
            created_utc = user_data.get("created_utc", 0)
            account_age_days = 0
            if created_utc:
                account_age_days = int((time.time() - created_utc) / (24 * 3600))
            
            result = {
                "success": True,
                "data": {
                    "username": user_data.get("name", username),
                    "status": status,
                    "total_karma": user_data.get("total_karma", 0),
                    "link_karma": user_data.get("link_karma", 0),
                    "comment_karma": user_data.get("comment_karma", 0),
                    "account_age_days": account_age_days,
                    "verified": bool(linked),
                    "discord_id": linked["discord_id"] if linked else None
                }
            }
            set_in_cache(AUTHOR_CACHE, username.lower(), result, ttl=600)
            remember_author(username, result)
            print(f"[CHECK USER] {username} -> {status} ({int((time.time() - start_time)*1000)}ms)")
            return Response(content=json.dumps(result), status_code=200, media_type="application/json")
            
        elif resp.status_code == 404:
            # Check shadowbanned vs deleted
            html_url = f"https://old.reddit.com/user/{username}/"
            try:
                html_resp = await stealth_fetch(html_url)
                if html_resp.status_code == 200:
                    status = "shadowbanned"
                else:
                    status = "deleted"
            except Exception:
                status = "deleted"
                
            result = {
                "success": False,
                "message": "Reddit user not found.",
                "data": {
                    "username": username,
                    "status": status,
                    "total_karma": 0,
                    "account_age_days": 0,
                    "verified": False,
                    "discord_id": None
                }
            }
            remember_author(username, result)
            return Response(content=json.dumps(result), status_code=404, media_type="application/json")
            
        else:
            return Response(content=json.dumps({"success": False, "message": f"Reddit API returned HTTP {resp.status_code}"}), status_code=resp.status_code, media_type="application/json")
            
    except Exception as e:
        return Response(content=json.dumps({"success": False, "message": str(e)}), status_code=500, media_type="application/json")


class VerifyRequest(BaseModel):
    discord_id: str
    reddit_username: str

@app.post("/api/external/verify")
async def external_verify_endpoint(payload: VerifyRequest):
    try:
        discord_id = str(payload.discord_id).strip()
        raw_username = payload.reddit_username.strip()
        
        url_match = re.search(r"reddit\.com/user/([^/?#\s]+)", raw_username)
        if url_match:
            reddit_username = url_match.group(1).rstrip("/")
        else:
            reddit_username = re.sub(r'^/?u/', '', raw_username, flags=re.IGNORECASE).strip().rstrip("/")
            
        if not discord_id or not reddit_username:
            return Response(content=json.dumps({"success": False, "message": "Both discord_id and reddit_username are required."}), status_code=400, media_type="application/json")
            
        # 1. Database validation checks
        import bot.db as db
        try:
            user = await db.get_user(discord_id)
            if user and user.get("verified"):
                return Response(content=json.dumps({"success": False, "message": "User is already verified."}), status_code=400, media_type="application/json")
                
            if user and user.get("is_flagged"):
                return Response(content=json.dumps({"success": False, "message": f"Verification blocked: user is flagged. Reason: {user.get('flag_reason')}"}), status_code=400, media_type="application/json")
                
            existing = await db.get_user_by_reddit(reddit_username)
            if existing and existing["discord_id"] != discord_id:
                return Response(content=json.dumps({"success": False, "message": f"Reddit account u/{reddit_username} is already linked to another Discord user."}), status_code=400, media_type="application/json")
        except Exception as dbe:
            print(f"[DB ERROR] Verification DB check failed: {dbe}")
            
        # 2. Fetch Reddit metrics
        fetch_url = f"https://old.reddit.com/user/{reddit_username}/about.json?raw_json=1"
        try:
            resp = await stealth_fetch(fetch_url)
        except Exception as e:
            return Response(content=json.dumps({"success": False, "message": f"Reddit profile is unreachable or does not exist: {str(e)}"}), status_code=403, media_type="application/json")
            
        if resp.status_code != 200:
            return Response(content=json.dumps({"success": False, "message": "Reddit profile is unreachable or does not exist."}), status_code=404, media_type="application/json")
            
        data = resp.json()
        user_data = data.get("data", {})
        
        # Min Requirements
        total_karma = user_data.get("total_karma", 0)
        if total_karma < 100:
            return Response(content=json.dumps({
                "success": False, 
                "message": f"Verification failed: u/{reddit_username} has {total_karma} karma (min 100 required)."
            }), status_code=400, media_type="application/json")
            
        created_utc = user_data.get("created_utc", 0)
        account_age_days = 0
        if created_utc:
            account_age_days = int((time.time() - created_utc) / (24 * 3600))
            
        if account_age_days < 30:
            return Response(content=json.dumps({
                "success": False, 
                "message": f"Verification failed: u/{reddit_username} is {account_age_days} days old (min 30 required)."
            }), status_code=400, media_type="application/json")
            
        # 3. Save link to DB
        try:
            await db.update_user_reddit(discord_id, reddit_username, verified=True)
            
            # Check for referrals
            ref_row = await db.fetchrow(
                "SELECT * FROM referrals WHERE referee_id = ? AND credited = 0;", discord_id
            )
            if ref_row:
                referrer_id = ref_row["referrer_id"]
                await db.execute(
                    "UPDATE users SET balance_available = balance_available + 50.0 WHERE discord_id = ?;",
                    referrer_id
                )
                await db.execute(
                    "UPDATE referrals SET credited = 1 WHERE referee_id = ?;", discord_id
                )
        except Exception as dbe:
            print(f"[DB ERROR] Verification DB save/referral failed: {dbe}")
            
        # 4. Success Response
        return Response(content=json.dumps({
            "success": True,
            "message": "Account verification and linking successful.",
            "data": {
                "discord_id": discord_id,
                "reddit_username": reddit_username,
                "karma": total_karma,
                "age_days": account_age_days
            }
        }), status_code=200, media_type="application/json")
        
    except Exception as e:
        return Response(content=json.dumps({"success": False, "message": str(e)}), status_code=500, media_type="application/json")



@app.get("/api/external/check/account")
async def check_account(username: str, include_activity: bool = False):
    start_time = time.time()
    try:
        username = username.strip()
        url_match = re.search(r"reddit\.com/user/([^/?#\s]+)", username)
        if url_match:
            username = url_match.group(1).rstrip("/")
        else:
            username = re.sub(r'^/?u/', '', username, flags=re.IGNORECASE).strip().rstrip("/")
        
        fetch_url = f"https://www.reddit.com/user/{username}/about.json?raw_json=1"
        resp = None
        try:
            resp = await stealth_fetch(fetch_url)
        except Exception as e:
            print(f"[ACCOUNT] www about.json failed ({e}) — falling back to check_user_endpoint")
            return await check_user_endpoint(username)
            
        if resp.status_code == 200:
            data = resp.json()
            user_data = data.get("data", {})
            is_suspended = user_data.get("is_suspended", False)
            status = "suspended" if is_suspended else "active"
            
            last_active_utc = None
            if include_activity and status == "active":
                try:
                    overview_url = f"https://old.reddit.com/user/{username}/.json?limit=1&raw_json=1"
                    overview_resp = await stealth_fetch(overview_url)
                    if overview_resp.status_code == 200:
                        overview_data = overview_resp.json()
                        children = overview_data.get("data", {}).get("children", [])
                        if children:
                            last_active_utc = children[0].get("data", {}).get("created_utc")
                except Exception:
                    pass
            
            result = {
                "status": status,
                "username": user_data.get("name", username),
                "total_karma": user_data.get("total_karma", 0),
                "created_utc": user_data.get("created_utc"),
                "avatar_url": user_data.get("icon_img"),
                "last_active_utc": last_active_utc,
                "error": None
            }
            print(f"[ACCOUNT] {username} -> {status} ({int((time.time() - start_time)*1000)}ms)")
            return Response(content=json.dumps(result), status_code=200, media_type="application/json")
            
        elif resp.status_code == 404:
            # Check shadowbanned vs deleted
            html_url = f"https://old.reddit.com/user/{username}/"
            try:
                html_resp = await stealth_fetch(html_url)
                if html_resp.status_code == 200:
                    status = "shadowbanned"
                else:
                    status = "deleted"
            except Exception:
                status = "deleted"
                
            result = {
                "status": status,
                "username": username,
                "total_karma": 0,
                "created_utc": None,
                "avatar_url": None,
                "last_active_utc": None,
                "error": None
            }
            
            # Backwards compat for node bot calling new endpoint? Node bot doesn't call this yet.
            # But we will return 404 for deleted/shadowbanned so standard semantics apply
            print(f"[ACCOUNT] {username} -> {status} ({int((time.time() - start_time)*1000)}ms)")
            return Response(content=json.dumps(result), status_code=404, media_type="application/json")
            
        else:
            return Response(content=json.dumps({"status": "error", "error": f"HTTP {resp.status_code}"}), status_code=403, media_type="application/json")

    except Exception as e:
        return Response(content=json.dumps({"status": "error", "error": str(e)}), status_code=500, media_type="application/json")



@app.get("/api/external/proxy/json")
async def proxy_json(url: str):
    start_time = time.time()
    try:
        # Route old.reddit.com requests to www.reddit.com to prevent 429 datacenter IP blocks
        target_url = url.replace("https://old.reddit.com/", "https://www.reddit.com/")
        resp = await stealth_fetch(target_url)
        if resp.status_code == 200:
            print(f"[PROXY_JSON] 200 OK ({int((time.time() - start_time)*1000)}ms)")
            return Response(content=resp.text, status_code=200, media_type="application/json")
        else:
            print(f"[PROXY_JSON] {resp.status_code} ({int((time.time() - start_time)*1000)}ms)")
            return Response(content=resp.text, status_code=resp.status_code, media_type="application/json")
    except Exception as e:
        print(f"[PROXY_JSON] ERROR: {str(e)}")
        return Response(content=json.dumps({"status": "error", "error": str(e)}), status_code=403, media_type="application/json")


@app.get("/api/external/stats/fallback")
async def fallback_stats():
    total = FALLBACK_STATS["narrow_hit"] + FALLBACK_STATS["fallback_fired"]
    rate = (FALLBACK_STATS["fallback_fired"] / total * 100) if total else 0
    return Response(
        content=json.dumps({**FALLBACK_STATS, "total_requests": total, "fallback_rate_pct": round(rate, 2)}),
        status_code=200, media_type="application/json"
    )


@app.get("/api/external/admin/reload-proxies")
async def reload_proxies_endpoint(request: Request):
    if not _key_ok(request):
        return _unauthorized()
    """Hot-reload proxies.txt without restarting the Space."""
    old_count = len(PROXIES)
    load_proxies()
    PROXY_FAILURES.clear()
    return Response(
        content=json.dumps({
            "status": "ok",
            "old_proxy_count": old_count,
            "new_proxy_count": len(PROXIES),
            "message": "Proxies reloaded and failure counters reset."
        }),
        status_code=200, media_type="application/json"
    )


@app.get("/api/external/debug/fetch")
async def debug_fetch(request: Request):
    """Ask the service itself what Reddit answers it.

    Being able to see the status code this host gets, for one URL at a time,
    is the difference between "our parser is wrong" and "this egress IP is
    throttled" — the two have very different fixes.
    """
    if not _key_ok(request):
        return _unauthorized()
    url = (request.query_params.get("url") or "").strip()
    if not url.startswith("https://"):
        return Response(
            content=json.dumps({"success": False, "message": "https url required"}),
            status_code=400, media_type="application/json",
        )
    use_cookie = (request.query_params.get("cookie") or "1") == "1"
    # ?cookie=<header> tests ONE cookie — how a candidate from a dump gets
    # probed before it is trusted. The pool is used when this is absent.
    explicit_cookie = (request.query_params.get("cookie_header") or "").strip()
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": _PROFILE_UA,
        "Referer": "https://www.reddit.com/",
    }
    started = time.time()
    resp = None
    if explicit_cookie:
        headers["Cookie"] = explicit_cookie
        try:
            async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                resp = await session.get(url, headers=headers, timeout=25, allow_redirects=True)
        except Exception as e:
            return Response(
                content=json.dumps({"success": False, "error": f"{type(e).__name__}: {e}"}),
                status_code=200, media_type="application/json",
            )
    elif use_cookie:
        # Same session the checks use, so a forensic read answers the question
        # "what does the verification path get", not "what does the dead legacy
        # cookie get".
        try:
            resp = await pool_fetch(url, accept=headers["Accept"], timeout=25)
        except Exception as e:
            print(f"[DEBUG_FETCH] pool failed: {type(e).__name__}: {e}")
    if resp is None:
        if use_cookie and get_raw_reddit_cookie():
            headers["Cookie"] = format_reddit_cookie()
        try:
            async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                resp = await session.get(url, headers=headers, timeout=25, allow_redirects=True)
        except Exception as e:
            return Response(
                content=json.dumps({"success": False, "error": f"{type(e).__name__}: {e}"}),
                status_code=200, media_type="application/json",
            )
    text = resp.text or ""
    # full=1 returns the body (capped) so a parser can be tested against the
    # exact bytes this host receives instead of guessing from a snippet.
    want_full = (request.query_params.get("full") or "") in ("1", "true", "yes")
    body: Dict[str, Any] = {
        "success": True,
        "url": url,
        "final_url": str(resp.url),
        "status": resp.status_code,
        "bytes": len(text),
        "ms": int((time.time() - started) * 1000),
        "has_karma_class": 'class="karma"' in text,
        "has_karma_testid": 'data-testid="karma-number"' in text,
        "snippet": re.sub(r"\s+", " ", text[:220]),
    }
    if want_full:
        cap = int(os.environ.get("DEBUG_FETCH_MAX_BYTES", "60000"))
        body["body"] = text[:cap]
        body["truncated"] = len(text) > cap
    return Response(content=json.dumps(body), status_code=200, media_type="application/json")


@app.get("/health")
async def health():
    """Quick health check — confirms the API is up and reports proxy pool size."""
    healthy = [p for p in PROXIES if PROXY_FAILURES.get(p, 0) < MAX_PROXY_FAILURES]
    circuit_open = _is_circuit_open()
    circuit_resets_in = max(0, int(_PROXY_CIRCUIT_OPEN_UNTIL - time.time())) if circuit_open else 0
    last_probe = PROXY_PROBE_CACHE
    return Response(
        content=json.dumps({
            "status": "degraded" if last_probe["at"] and last_probe["reachable"] == 0 else "ok",
            "proxy_enabled": _PROXY_ENABLED,
            "session_cookie_set": bool(get_raw_reddit_cookie()),
            **COOKIE_POOL.stats(),
            # "authenticated" now means "we have a session that Reddit answers
            # 200 to" — the pool counts, the legacy single cookie may not.
            "session_authenticated": bool(_SESSION_STATE.get("authenticated")) or COOKIE_POOL.stats()["pool_live"] > 0,
            "legacy_session_authenticated": bool(_SESSION_STATE.get("authenticated")),
            "session_reddit_user": _SESSION_STATE.get("reddit_user"),
            "session_detail": _SESSION_STATE.get("detail"),
            "proxy_list_url_set": bool(os.environ.get("PROXY_LIST_URL", "").strip()),
            "proxy_total": len(PROXIES),
            "proxy_healthy": len(healthy),
            "proxy_failures": {k: v for k, v in PROXY_FAILURES.items() if v > 0},
            "proxy_circuit_open": circuit_open,
            "proxy_circuit_resets_in_secs": circuit_resets_in,
            "proxy_consecutive_timeouts": _PROXY_CONSECUTIVE_TIMEOUTS,
        "proxy_provider_error": _provider_error_active(),
        "profile_gap_ms": int(_PROFILE_GAP_S * 1000),
        "reddit_throttled_until": _REDDIT_429_UNTIL or None,
            "reddit_reachable": last_probe["reachable"] > 0 if last_probe["at"] else None,
            "proxy_probe_at": int(last_probe["at"]) if last_probe["at"] else None,
            "proxy_probe": last_probe["results"],
            "fallback_stats": FALLBACK_STATS,
            "karma_gated": bool(KARMA_API_KEY),
            "karma_batch_max": KARMA_BATCH_MAX,
            "karma_batch_concurrency": KARMA_BATCH_CONCURRENCY,
        }),
        status_code=200, media_type="application/json"
    )


PROXY_PROBE_CACHE: Dict[str, Any] = {"at": 0.0, "results": {}, "reachable": 0}
PROXY_PROBE_URL = os.environ.get("PROXY_PROBE_URL", "https://www.reddit.com/robots.txt")
_PROBE_SEMAPHORE = asyncio.Semaphore(10)


async def _probe_one_proxy(proxy: str) -> tuple:
    async with _PROBE_SEMAPHORE:
        started = time.time()
        try:
            async with cffi_requests.AsyncSession(
                impersonate="chrome131", proxies={"http": proxy, "https": proxy}, verify=False
            ) as session:
                resp = await session.get(PROXY_PROBE_URL, timeout=12)
            return proxy, {
                "status": resp.status_code,
                "ms": int((time.time() - started) * 1000),
                "ok": resp.status_code < 400,
            }
        except Exception as e:
            return proxy, {"status": 0, "ms": int((time.time() - started) * 1000), "ok": False, "error": type(e).__name__}


async def probe_proxies() -> Dict[str, Any]:
    """Actually request Reddit through every proxy. `proxy_healthy` in /health
    only counts local failure counters, which says nothing about whether the
    exit IP is blocked — this is the check that does."""
    results = {}
    if PROXIES:
        pairs = await asyncio.gather(*(_probe_one_proxy(p) for p in PROXIES))
        results = dict(pairs)
    reachable = sum(1 for r in results.values() if r.get("ok"))
    PROXY_PROBE_CACHE.update({"at": time.time(), "results": results, "reachable": reachable})
    print(f"[PROBE] {reachable}/{len(results)} proxies can reach {PROXY_PROBE_URL}")
    return PROXY_PROBE_CACHE


class SetProxiesRequest(BaseModel):
    proxies: List[str] = []
    enabled: Optional[bool] = None


class PoolCookie(BaseModel):
    user: str
    cookie: str
    expires_at: Optional[int] = None


class SetCookiePoolRequest(BaseModel):
    cookies: List[PoolCookie] = []


class CookieAuditItem(BaseModel):
    id: str
    """Caller-side identifier — a hash, a filename, anything. Echoed back."""
    cookie: str
    """A full Cookie request header (name=value; name=value), not a file path."""


class CookieAuditRequest(BaseModel):
    items: List[CookieAuditItem] = []
    # "full" runs every check. "quick" stops after identity + suspension, which
    # costs ONE request per cookie and no pool session — the right tool for
    # triaging a 5 000-cookie dump before spending pool reads on the survivors.
    mode: str = "full"


_BANNED_HTML_MARKERS = (
    "this account has been banned",
    "account has been permanently banned",
)
_SUSPENDED_HTML_MARKERS = (
    "this account has been suspended",
    "account has been suspended",
)
_DELETED_HTML_MARKERS = (
    "nobody on reddit goes by that name",
    "page not found",
)


def _html_verdict(html: str) -> Optional[str]:
    low = (html or "").lower()
    for m in _BANNED_HTML_MARKERS:
        if m in low:
            return "banned"
    for m in _SUSPENDED_HTML_MARKERS:
        if m in low:
            return "suspended"
    for m in _DELETED_HTML_MARKERS:
        if m in low:
            return "deleted"
    return None


async def _audit_one(item: CookieAuditItem, mode: str = "full") -> Dict[str, Any]:
    """One cookie, four questions: is the session alive, is the account able to
    be seen, is it banned/suspended, and can anyone but the owner see its posts.

    Identity comes from `/user/me/about.json` — NOT `/api/v1/me`, which answers
    200 with an anonymous feature blob on a cookie session and would mark every
    live account "expired". One call then carries the name, the suspension flag,
    the karma and the creation date.

    The shadowban question needs two views of the same profile: the owner's
    (their own listing still returns their posts) and a stranger's (the pool's
    view returns nothing). One view alone cannot tell a shadowban from an empty
    account, so a zero-post account reports `no_public_content`, not a guess.
    """
    out: Dict[str, Any] = {
        "id": item.id,
        "verdict": "unreachable",
        "username": None,
        "karma": None,
        "account_age_days": None,
        "public_visible": False,
        "public_items": None,
        "own_items": None,
        "detail": None,
    }
    cookie = (item.cookie or "").strip()
    if not cookie:
        out.update(verdict="invalid", detail="empty cookie")
        return out

    base_headers = {
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": _PROFILE_UA,
        "Referer": "https://www.reddit.com/",
        "Cookie": cookie,
    }

    # ── 1. Identity, suspension, karma, age — one request ──────────────────
    #
    # `/user/me/about.json` used to be the identity read. As of 2026-12-13 it
    # answers 403 with a 190 KB HTML block page for EVERY cookie, including
    # pool sessions that load /user/<name>/about.json fine a second later — so
    # the endpoint was refusing us, not the sessions, and every audit reported
    # "blocked" for perfectly live accounts. `/api/me.json` (no v1) carries the
    # same t2 object with name/karma/created_utc/is_suspended and still answers
    # 200. Keep the old path as a fallback in case Reddit flips them back.
    me = None
    for me_url in ("https://www.reddit.com/api/me.json",
                   "https://www.reddit.com/user/me/about.json?raw_json=1"):
        try:
            await COOKIE_POOL.pace()
            async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
                me = await session.get(me_url, headers=base_headers, timeout=20, allow_redirects=True)
        except Exception as e:
            out["detail"] = f"identity request failed: {type(e).__name__}: {e}"
            return out
        if me.status_code == 200:
            break
        if me.status_code == 403 and "api/me.json" not in me_url:
            break          # a real refusal from the authoritative path
    if me is None:
        out.update(verdict="blocked", detail="identity read produced no response")
        return out

    if me.status_code == 429:
        out.update(verdict="unreachable", detail="HTTP 429 on the identity read")
        return out
    if me.status_code == 403:
        out.update(verdict="blocked", detail="HTTP 403 — Reddit refuses this session")
        return out
    if me.status_code == 404:
        out.update(verdict="deleted", detail="identity read 404")
        return out
    if me.status_code != 200:
        out.update(verdict="unreachable", detail=f"HTTP {me.status_code} on the identity read")
        return out
    try:
        body = me.json() or {}
        d = body.get("data") or {}
        # /api/me.json -> {"kind":"t2","data":{...}}
        # /user/me/about.json -> {"kind":"t2","data":{"data":{...}}}
        if isinstance(d.get("data"), dict):
            d = d["data"]
    except Exception:
        d = {}
    username = (d.get("name") or "").strip()
    if not username:
        out.update(verdict="invalid", detail="anonymous session — cookie expired")
        return out
    out["username"] = username

    karma_total = int(d.get("total_karma") or 0)
    created = float(d.get("created_utc") or 0)
    out["karma"] = {
        "total": karma_total,
        "link": int(d.get("link_karma") or 0),
        "comment": int(d.get("comment_karma") or 0),
    }
    out["account_age_days"] = int((time.time() - created) / 86400) if created else None
    if d.get("is_suspended"):
        out.update(verdict="suspended", detail="about.json is_suspended")
        return out

    if mode == "quick":
        # Identity, karma and suspension are settled; the public checks cost
        # pool reads and are left to the caller's second pass.
        out.update(verdict="alive", detail="identity ok — public checks not run")
        return out

    # ── 1b. Public existence — the deterministic test ─────────────────────
    #
    # `www.reddit.com/user/<name>/about.json` is the one read that answers
    # "can a stranger see this account": 200 with a t2 object for a normal
    # account, a 404 JSON body for a shadowbanned one. Checked against spez and
    # u/reddit (200) and against three accounts whose old.reddit HTML flipped
    # 404/200 between reads but whose JSON 404'd every time. The HTML path
    # stays only as a fallback for a non-404, non-200 answer.
    pub_json = await pool_fetch(
        f"https://www.reddit.com/user/{username}/about.json?raw_json=1", timeout=20
    )
    if pub_json is not None and pub_json.status_code == 404:
        # Identity says the account exists and is not suspended; the public
        # read says it does not exist. That is the shadowban signature.
        out.update(verdict="shadowbanned", detail="public about.json 404 for a live account")
        return out
    if pub_json is not None and pub_json.status_code == 200:
        out["public_visible"] = True

    # ── 2. Public view: can a stranger load the profile at all? ───────────
    #
    # A single "deleted" read is not evidence. old.reddit serves the same
    # "page not found" shell when the pool session it rotated in is itself
    # logged out, throttled, or reading from a bad edge — so a genuinely live
    # account flipped deleted -> usable between two audits a minute apart. A
    # negative verdict is now only accepted when two independent reads agree;
    # any 200 without a marker wins immediately.
    profile_visible = False
    negative_votes: List[str] = []
    saw_profile = False
    for _attempt in range(3):
        profile_html = await pool_fetch(
            f"https://old.reddit.com/user/{username}/",
            accept="text/html,application/xhtml+xml,*/*;q=0.8",
            timeout=20,
        )
        if profile_html is None:
            break
        verdict = _html_verdict(profile_html.text)
        if verdict in ("banned", "suspended"):
            out.update(verdict=verdict, detail="public profile says so")
            return out
        if verdict == "deleted" or (profile_html.status_code == 404 and not verdict):
            negative_votes.append("deleted")
            continue
        if profile_html.status_code == 200:
            profile_visible = True
            saw_profile = True
            break
        if profile_html.status_code == 403:
            negative_votes.append("403")
            continue
        # 429 / 5xx: no opinion, try another session.
    if not profile_visible and out["public_visible"]:
        profile_visible = True
    if not profile_visible and negative_votes.count("deleted") >= 2:
        out.update(verdict="deleted", detail="public profile says so (2 reads agreed)")
        return out
    if not profile_visible and not saw_profile and negative_votes.count("403") >= 2:
        out.update(verdict="blocked", detail="public profile answered 403 to a stranger (2 reads)")
        return out
    if profile_visible:
        out["public_visible"] = True
    elif not negative_votes:
        # No pool session to act as the stranger; do not claim the profile is
        # fine on the strength of the owner's own view alone.
        out.update(verdict="partial", detail="no pool session available for the public view")

    # ── 3. Public listing — the shadowban test ────────────────────────────
    list_url = f"https://www.reddit.com/user/{username}/.json?limit=10&sort=new&raw_json=1"
    public_listing = await pool_fetch(list_url, timeout=20)
    public_items = None
    if public_listing is not None and public_listing.status_code == 200:
        try:
            public_items = len((public_listing.json() or {}).get("data", {}).get("children") or [])
        except Exception:
            public_items = None
    out["public_items"] = public_items

    if public_items:
        out.update(verdict="usable", detail=f"{public_items} public posts visible")
        return out

    # Empty public view: shadowban, or an account that has not posted. The
    # owner's own view settles it — their listing still shows their own posts.
    own_headers = dict(base_headers)
    try:
        await COOKIE_POOL.pace()
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            own = await session.get(list_url, headers=own_headers, timeout=20)
        own_items = len((own.json() or {}).get("data", {}).get("children") or []) if own.status_code == 200 else None
    except Exception:
        own_items = None
    out["own_items"] = own_items

    if public_items == 0 and own_items and own_items > 0:
        out.update(
            verdict="shadowbanned",
            detail=f"owner sees {own_items} posts, public view sees 0",
        )
        return out
    if public_items is None:
        out.update(verdict="usable", detail="public listing unavailable — profile itself loads")
        return out
    out.update(verdict="usable", detail="no posts to judge visibility; profile is public")
    return out


@app.post("/api/external/admin/cookie-audit")
async def cookie_audit_endpoint(payload: CookieAuditRequest, request: Request):
    """Score a batch of session cookies without touching the pool.

    Reads only: /api/v1/me, about.json, the public profile, and the public
    listing — plus the owner's own listing when the public one is empty, which
    is the only way to tell a shadowban from an account that never posted.
    Nothing here is added to the pool; the caller decides what to keep.
    """
    if not _key_ok(request):
        METRICS["unauthorized_calls"] += 1
        return _unauthorized()
    items = payload.items or []
    if not items:
        return Response(
            content=json.dumps({"success": False, "message": "items list is required"}),
            status_code=400,
            media_type="application/json",
        )
    if len(items) > COOKIE_AUDIT_MAX:
        items = items[:COOKIE_AUDIT_MAX]

    sem = asyncio.Semaphore(int(os.environ.get("COOKIE_AUDIT_CONCURRENCY", "6")))

    mode = (payload.mode or "full").strip().lower()
    if mode not in ("full", "quick"):
        mode = "full"

    async def _guarded(it: CookieAuditItem) -> Dict[str, Any]:
        async with sem:
            try:
                return await _audit_one(it, mode)
            except Exception as e:
                return {
                    "id": it.id, "verdict": "unreachable", "username": None,
                    "detail": f"{type(e).__name__}: {e}",
                }

    started = time.time()
    results = await asyncio.gather(*[_guarded(it) for it in items])
    counts: Dict[str, int] = {}
    for r in results:
        counts[r.get("verdict") or "unknown"] = counts.get(r.get("verdict") or "unknown", 0) + 1
    return Response(
        content=json.dumps({
            "success": True,
            "count": len(results),
            "mode": mode,
            "verdicts": counts,
            "ms": int((time.time() - started) * 1000),
            "results": results,
        }),
        status_code=200,
        media_type="application/json",
    )


class SubCommentsRequest(BaseModel):
    sub: str
    ids: List[str] = []
    sort: str = "top"


def _comment_authors(node: Any, out: Dict[str, int], depth_left: int,
                     stats: Optional[Dict[str, int]] = None) -> None:
    """Walk a comment tree and tally authors.

    `replies` is either an empty string, a listing Thing, or missing entirely —
    which is why this cannot just index into a list. Tallying instead of
    collecting a set keeps the count useful: someone who replied five times in a
    thread is a stronger participant than a one-off, and the same information
    collapses to a set at the caller when only membership matters.
    """
    if stats is None:
        stats = {}
    if depth_left <= 0 or not isinstance(node, dict):
        return
    data = node.get("data") or {}
    if node.get("kind") == "more":
        stats["more"] = stats.get("more", 0) + 1
    if node.get("kind") == "t1":
        stats["t1"] = stats.get("t1", 0) + 1
    author = data.get("author")
    if isinstance(author, str) and author and author not in ("[deleted]", "AutoModerator"):
        out[author] = out.get(author, 0) + 1
    for child in data.get("children") or []:
        _comment_authors(child, out, depth_left - 1, stats)
    replies = data.get("replies")
    if isinstance(replies, dict):
        for child in (replies.get("data") or {}).get("children") or []:
            _comment_authors(child, out, depth_left - 1, stats)


@app.get("/api/external/admin/sub/list")
async def sub_list_endpoint(request: Request):
    """One listing page of a subreddit: post ids, authors, and the next cursor.

    Reddit publishes no member or joiner list for a subreddit — /about.json has
    subscriber_count, not subscribers. The only readable population is the set of
    accounts that actually posted or commented, so harvesting starts on the
    listings and then walks each post's comment tree.

    One page per call on purpose: a Vercel function will time out long before a
    whole subreddit crawl finishes, so pagination belongs to the caller.
    """
    if not _key_ok(request):
        return _unauthorized()
    sub = (request.query_params.get("sub") or "").strip().removeprefix("r/")
    if not sub or not sub.replace("_", "").replace("-", "").isalnum():
        return Response(
            content=json.dumps({"success": False, "message": "valid sub name required"}),
            status_code=400, media_type="application/json",
        )
    sort = (request.query_params.get("sort") or "new").strip()
    if sort not in ("new", "hot", "top", "controversial", "rising"):
        sort = "new"
    window = (request.query_params.get("t") or "").strip()
    after = (request.query_params.get("after") or "").strip()
    limit = max(1, min(100, int(request.query_params.get("limit") or 100)))

    url = f"https://www.reddit.com/r/{sub}/{sort}.json?limit={limit}&raw_json=1"
    if window and sort in ("top", "controversial"):
        url += f"&t={window}"
    if after:
        url += f"&after={after}"

    started = time.time()
    resp = await pool_fetch(url, timeout=25)
    if resp is None:
        return Response(
            content=json.dumps({"success": False, "error": "pool fetch returned nothing"}),
            status_code=200, media_type="application/json",
        )
    if resp.status_code != 200:
        return Response(
            content=json.dumps({
                "success": False, "status": resp.status_code,
                "error": f"HTTP {resp.status_code}",
            }),
            status_code=200, media_type="application/json",
        )
    try:
        payload = resp.json() or {}
    except Exception:
        return Response(
            content=json.dumps({"success": False, "error": "listing was not JSON"}),
            status_code=200, media_type="application/json",
        )
    page = payload.get("data") or {}
    posts = []
    for child in page.get("children") or []:
        d = child.get("data") or {}
        posts.append({
            "id": d.get("id"),
            "author": d.get("author"),
            "title": (d.get("title") or "")[:160],
            "score": d.get("score"),
            "num_comments": d.get("num_comments"),
            "created_utc": d.get("created_utc"),
            "permalink": d.get("permalink"),
        })
    return Response(
        content=json.dumps({
            "success": True,
            "sub": sub,
            "sort": sort,
            "t": window or None,
            "count": len(posts),
            "after": page.get("after"),
            "ms": int((time.time() - started) * 1000),
            "posts": posts,
        }),
        status_code=200, media_type="application/json",
    )


@app.post("/api/external/admin/sub/comments")
async def sub_comments_endpoint(payload: SubCommentsRequest, request: Request):
    """Tally comment authors for a batch of posts.

    Each post needs its own request — a comment tree is not a listing and cannot
    be paged across posts. Twenty ids per call keeps the slowest batch inside the
    function's window; the caller queues the rest.
    """
    if not _key_ok(request):
        return _unauthorized()
    sub = (payload.sub or "").strip().removeprefix("r/")
    ids = [i.strip() for i in (payload.ids or []) if i and i.strip().isalnum()][:20]
    if not sub or not ids:
        return Response(
            content=json.dumps({"success": False, "message": "sub and ids are required"}),
            status_code=400, media_type="application/json",
        )
    sort = payload.sort if payload.sort in ("top", "new", "controversial", "old", "qa") else "top"

    async def _one(post_id: str) -> Dict[str, Any]:
        url = (
            f"https://www.reddit.com/r/{sub}/comments/{post_id}.json"
            f"?limit=500&depth=10&sort={sort}&raw_json=1"
        )
        resp = await pool_fetch(url, timeout=25)
        if resp is None:
            return {"id": post_id, "error": "pool fetch returned nothing", "authors": {}}
        if resp.status_code != 200:
            return {"id": post_id, "error": f"HTTP {resp.status_code}", "authors": {}}
        try:
            tree = resp.json() or []
        except Exception:
            return {"id": post_id, "error": "comments were not JSON", "authors": {}}
        authors: Dict[str, int] = {}
        stats: Dict[str, int] = {}
        # tree[0] is the post itself (t3), tree[1] is the comment listing.
        if isinstance(tree, list) and len(tree) > 1:
            listing = (tree[1] or {}).get("data") or {}
            for child in listing.get("children") or []:
                _comment_authors(child, authors, 10, stats)
        # seen/more is how the caller knows whether it captured the thread or
        # hit Reddit's reply cut: `more` nodes are replies this one request
        # did not expand. Deleted comments also vanish without a `more` node.
        return {
            "id": post_id,
            "authors": authors,
            "count": len(authors),
            "seen": stats.get("t1", 0),
            "more": stats.get("more", 0),
        }

    started = time.time()
    results = await asyncio.gather(*[_one(pid) for pid in ids])
    merged: Dict[str, int] = {}
    for r in results:
        for name, n in (r.get("authors") or {}).items():
            merged[name] = merged.get(name, 0) + n
    return Response(
        content=json.dumps({
            "success": True,
            "sub": sub,
            "posts": len(ids),
            "commenters": len(merged),
            "ms": int((time.time() - started) * 1000),
            "authors": merged,
            # Per-post author maps: a merged tally cannot be attributed back to
            # a post, and the caller may want commenters-of-one-thread only.
            "maps": {r["id"]: r.get("authors") or {} for r in results if r.get("id")},
            "detail": [
                {"id": r.get("id"), "seen": r.get("seen"), "more": r.get("more"),
                 "authors": r.get("count"), "error": r.get("error")}
                for r in results
            ],
            "errors": [r for r in results if r.get("error")],
        }),
        status_code=200, media_type="application/json",
    )


@app.post("/api/external/admin/set-cookie-pool")
async def set_cookie_pool_endpoint(payload: SetCookiePoolRequest, request: Request):
    """Replace the session pool from the caller.

    The service has no database, so the verified pool lives either in the file
    baked into the image or here, pushed by whoever holds the fresher export.
    Replacing resets every cookie's health, which is correct: a new pool has
    not earned the old pool's strikes.
    """
    if not _key_ok(request):
        return _unauthorized()
    cookies = [c.model_dump() for c in payload.cookies]
    count = COOKIE_POOL.replace(cookies)
    print(f"[POOL] replaced at runtime: {count} session cookies")
    return Response(
        content=json.dumps({
            "success": True,
            "pool_size": count,
            **COOKIE_POOL.stats(),
        }),
        status_code=200,
        media_type="application/json",
    )


@app.post("/api/external/admin/set-proxies")
async def set_proxies_endpoint(payload: SetProxiesRequest, request: Request):
    """Replace the in-memory proxy pool from the caller (the outpost API keeps
    the operator-facing pool in Postgres and pushes it here before a karma
    run). No restart, no redeploy, no second place to edit proxy settings."""
    if not _key_ok(request):
        return _unauthorized()
    global PROXIES, _PROXY_ENABLED, IS_SINGLE_ROTATING_GATEWAY, PROXY_INDEX

    cleaned: List[str] = []
    for raw in payload.proxies:
        line = (raw or "").strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([a-z0-9]+)://(.+)$", line, re.I)
        if m:
            scheme = m.group(1).lower()
            cleaned.append(line if scheme in ("http", "https", "socks4", "socks4a", "socks5", "socks5h") else f"http://{m.group(2)}")
        else:
            parts = line.split(":")
            if len(parts) == 4:
                host, port, user, pw = parts
                cleaned.append(f"http://{user}:{pw}@{host}:{port}")
            else:
                cleaned.append(f"http://{line}")

    if payload.enabled is not None:
        _PROXY_ENABLED = bool(payload.enabled)

    PROXIES = cleaned if _PROXY_ENABLED else []
    PROXY_FAILURES.clear()
    PROXY_INDEX = 0
    # The operator just replaced the pool: whatever the old one was refused for
    # no longer describes the service. Drop the latched reason so /health and
    # the sheet sync do not report a fixed problem.
    global _PROXY_PROVIDER_ERROR, _TUNNEL_REFUSAL_HITS, _PROXY_CIRCUIT_OPEN_UNTIL
    _PROXY_PROVIDER_ERROR = {}
    _TUNNEL_REFUSAL_HITS = 0
    # A fresh pool must be tried immediately, not after the 10 min cooldown the
    # dead pool earned. Otherwise a topped-up plan looks broken for 10 minutes.
    _PROXY_CIRCUIT_OPEN_UNTIL = 0.0
    IS_SINGLE_ROTATING_GATEWAY = len(PROXIES) == 1
    print(f"[PROXY] Pool replaced at runtime: {len(PROXIES)} proxies, enabled={_PROXY_ENABLED}")
    return Response(
        content=json.dumps({
            "success": True,
            "proxy_total": len(PROXIES),
            "proxy_enabled": _PROXY_ENABLED,
            "single_rotating_gateway": IS_SINGLE_ROTATING_GATEWAY,
        }),
        status_code=200,
        media_type="application/json",
    )


@app.post("/api/external/admin/probe-proxies")
async def probe_proxies_endpoint(request: Request):
    if not _key_ok(request):
        return _unauthorized()
    cache = await probe_proxies()
    return Response(
        content=json.dumps({
            "probe_url": PROXY_PROBE_URL,
            "proxy_total": len(cache["results"]),
            "reachable": cache["reachable"],
            "results": cache["results"],
        }),
        status_code=200, media_type="application/json",
    )


@app.post("/reload-proxies")
async def reload_proxies_legacy_endpoint(request: Request):
    """Reload proxy list from proxies.txt + PROXY_LIST_URL without restarting."""
    if not _key_ok(request):
        return _unauthorized()
    old_count = len(PROXIES)
    PROXY_FAILURES.clear()
    load_proxies()
    return Response(
        content=json.dumps({
            "status": "reloaded",
            "proxies_before": old_count,
            "proxies_after": len(PROXIES),
        }),
        status_code=200, media_type="application/json"
    )


@app.get("/api/external/resolve")
async def resolve_endpoint(url: str):
    """Resolve share links using the proxy-based resolve_url logic."""
    try:
        resolved_url = await resolve_url(url)
        return Response(
            content=json.dumps({"success": True, "url": resolved_url}),
            status_code=200,
            media_type="application/json"
        )
    except Exception as e:
        return Response(
            content=json.dumps({"success": False, "message": str(e)}),
            status_code=400,
            media_type="application/json"
        )


@app.get("/api/external/debug-proxy")
async def debug_proxy_endpoint():
    """Diagnose proxy status by making requests to httpbin.org from inside Hugging Face."""
    results = []
    # 1. Direct connection
    try:
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            resp = await session.request("GET", "https://httpbin.org/ip", timeout=10)
            results.append({"type": "direct", "status": resp.status_code, "text": resp.text.strip()})
    except Exception as e:
        results.append({"type": "direct", "error": f"{type(e).__name__}: {str(e)}"})

    # 2. Try all proxies
    for i, p in enumerate(PROXIES):
        proxies_config = {"http": p, "https": p}
        try:
            async with cffi_requests.AsyncSession(impersonate="chrome131", proxies=proxies_config) as session:
                resp = await session.request("GET", "https://httpbin.org/ip", timeout=10)
                results.append({"type": f"proxy_{i}", "proxy": p, "status": resp.status_code, "text": resp.text.strip()})
        except Exception as e:
            results.append({"type": f"proxy_{i}", "proxy": p, "error": f"{type(e).__name__}: {str(e)}"})

    return Response(
        content=json.dumps({
            "results": results,
            "proxy_enabled_env": os.environ.get("PROXY_ENABLED"),
            "proxy_enabled_global": _PROXY_ENABLED,
            "proxy_string_exists": bool(os.environ.get("PROXY_STRING")),
            "proxy_list_url_exists": bool(os.environ.get("PROXY_LIST_URL")),
            "proxy_total": len(PROXIES)
        }),
        status_code=200,
        media_type="application/json"
    )


@app.get("/api/external/test-cookie")
async def test_cookie():
    """Test whether the configured Reddit session cookie is valid and accepted by Reddit."""
    cookie = get_raw_reddit_cookie()
    masked = (cookie[:15] + "..." + cookie[-15:]) if len(cookie) > 30 else (cookie[:5] + "..." if cookie else "NONE")
    formatted = format_reddit_cookie(cookie)
    has_session = "reddit_session=" in formatted

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Referer": "https://www.reddit.com/",
        "Cookie": formatted,
    }

    fetch_result = {}
    try:
        async with cffi_requests.AsyncSession(impersonate="chrome131") as session:
            r = await session.get("https://www.reddit.com/api/v1/me", headers=headers, timeout=12)
            fetch_result["status"] = r.status_code
            if r.status_code == 200:
                me_data = r.json()
                fetch_result["username"] = me_data.get("name")
                fetch_result["is_gold"] = me_data.get("is_gold")
                fetch_result["authenticated"] = True
            elif r.status_code == 403:
                fetch_result["error"] = "Forbidden (403) — cookie may be invalid or expired"
            elif r.status_code == 401:
                fetch_result["error"] = "Unauthorized (401) — invalid session cookie"
            elif r.status_code == 429:
                fetch_result["error"] = "Rate limited (429) — Reddit blocking datacenter IP without valid session"
            else:
                fetch_result["text_preview"] = r.text[:200]
    except Exception as e:
        fetch_result["exception"] = f"{type(e).__name__}: {str(e)}"

    return Response(
        content=json.dumps({
            "cookie_configured": bool(cookie),
            "cookie_length": len(cookie),
            "cookie_preview": masked,
            "has_reddit_session_key": has_session,
            "reddit_test": fetch_result
        }),
        status_code=200,
        media_type="application/json"
    )


@app.post("/api/external/update-cookie")
async def update_cookie(request: Request):
    """Update Reddit session cookie dynamically."""
    global _CURRENT_COOKIE
    try:
        body = await request.json()
        new_cookie = body.get("cookie", "").strip()
        if not new_cookie:
            return Response(content=json.dumps({"error": "No cookie provided"}), status_code=400, media_type="application/json")
        _CURRENT_COOKIE = new_cookie
        cookie_file = os.path.join(os.path.dirname(__file__), "cookie.txt")
        with open(cookie_file, "w") as f:
            f.write(new_cookie)
        return Response(content=json.dumps({"success": True, "message": "Cookie updated successfully", "length": len(new_cookie)}), status_code=200, media_type="application/json")
    except Exception as e:
        return Response(content=json.dumps({"error": str(e)}), status_code=500, media_type="application/json")


class BatchKarmaRequest(BaseModel):
    usernames: List[str]


@app.post("/api/external/batch/karma")
async def batch_karma_endpoint(payload: BatchKarmaRequest, request: Request):
    """Fetch karma, age, and status for a batch of Reddit accounts concurrently.

    This is the endpoint the karma sheet sync owns. The cap and the per-batch
    concurrency are env-tunable so the dedicated karma deployment can be sized
    independently of the main OSINT service.
    """
    started = time.time()
    if not _key_ok(request):
        METRICS["unauthorized_calls"] += 1
        return _unauthorized()
    raw_list = [u.strip() for u in (payload.usernames or []) if u and u.strip()]
    if not raw_list:
        return Response(content=json.dumps({"success": False, "message": "usernames list is required"}), status_code=400, media_type="application/json")

    unique_inputs = list(dict.fromkeys(raw_list))[:KARMA_BATCH_MAX]
    session_state = await reddit_session_state()
    sem = asyncio.Semaphore(KARMA_BATCH_CONCURRENCY)

    async def _one(raw_name: str):
        async with sem:
            if reddit_throttled():
                # Do not spend the remaining budget on refusals: the caller
                # keeps the rest for the next run.
                return raw_name, {"success": False, "message": "Reddit API unreachable", "throttled": True}
            try:
                res = await check_user_endpoint(raw_name)
                body = json.loads(res.body.decode("utf-8"))
                # Upstream could not reach Reddit: serve the last known-good
                # snapshot instead of failing the whole sheet sync.
                if not body.get("success") and "unreachable" in str(body.get("message", "")).lower():
                    stale = recall_author(raw_name)
                    if stale and stale["result"].get("success"):
                        live = dict(stale["result"])
                        live["stale"] = True
                        live["stale_age_secs"] = stale["age_secs"]
                        return raw_name, live
                return raw_name, body
            except Exception as exc:
                return raw_name, {"success": False, "message": str(exc), "data": None}

    pairs = await asyncio.gather(*(_one(u) for u in unique_inputs))
    provider = _provider_error_active()
    record_batch(
        dict(pairs),
        int((time.time() - started) * 1000),
        reddit_throttled(),
        provider["reason"] if provider else None,
    )
    return Response(
        content=json.dumps({
            "success": True,
            "count": len(pairs),
            "results": dict(pairs),
            # Present only when the pool itself is broken — the caller should
            # surface "proxy plan out of bandwidth", not "Reddit unreachable".
            "provider_error": provider["reason"] if provider else None,
            "throttled": reddit_throttled(),
            # Anonymous sessions are the reason a batch crawls: Reddit gives a
            # logged-in session far more requests. Surfaced per batch so the
            # sync can say "renew the cookie" instead of "Reddit unreachable".
            # A batch authenticates through the pool, not through the one
            # legacy cookie: 1 600 live sessions are exactly why it no longer
            # crawls, so the pool decides the answer.
            "session_authenticated": bool(session_state.get("authenticated"))
            or COOKIE_POOL.stats()["pool_live"] > 0,
            "legacy_session_authenticated": bool(session_state.get("authenticated")),
            "session_detail": session_state.get("detail"),
        }),
        status_code=200,
        media_type="application/json",
    )


@app.api_route("/api/discord-proxy/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def discord_rest_proxy(path: str, request: Request):
    """Fast Discord REST relay to bypass Render shared-IP Cloudflare 429s."""
    import aiohttp
    auth = request.headers.get("authorization", "")
    if not auth and "/interactions/" not in path and "/webhooks/" not in path:
        return Response(content=json.dumps({"error": "Unauthorized"}), status_code=401, media_type="application/json")

    target_url = f"https://discord.com/api/{path}"
    if request.url.query:
        target_url += f"?{request.url.query}"

    fwd_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-vercel-id", "x-vercel-deployment-url", "x-vercel-forwarded-for", "x-real-ip")
    }
    body = await request.body()

    async with aiohttp.ClientSession() as session:
        async with session.request(
            method=request.method,
            url=target_url,
            headers=fwd_headers,
            data=body if body else None,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            resp_body = await resp.read()
            resp_headers = {
                k: v for k, v in resp.headers.items()
                if k.lower() in ("content-type", "retry-after", "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "x-ratelimit-reset-after", "x-ratelimit-bucket", "x-ratelimit-global", "x-ratelimit-scope")
            }
            return Response(content=resp_body, status_code=resp.status, headers=resp_headers)




