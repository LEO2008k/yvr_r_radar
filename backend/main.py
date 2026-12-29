from fastapi import FastAPI, Request, Form, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
import httpx
import os
import hmac
import html
import math
import secrets
import time as time_mod
import threading
from datetime import datetime, date, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo
from sqlalchemy import text, func
from database import SessionLocal, engine
from models import Event, ScrapeLog, ApiStatus, ScraperStatus, LocationHistory, Base
from starlette.middleware.sessions import SessionMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from run_scrapers import scrape_all
from contextlib import asynccontextmanager
from pydantic import BaseModel, Field
from metrics import (
    record_login_attempt,
    record_security_event,
    log_security_jsonl,
    render_prometheus_metrics,
)
from security import (
    SecurityHeadersMiddleware,
    anti_fuzz_guard,
    client_ip,
    rate_limiter,
)


class MobileLocation(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)
    device_type: Literal["mobile", "desktop"] = "mobile"


latest_mobile_location = {
    "lat": None,
    "lng": None,
    "updated_at": None,
    "device_type": "mobile",
}


def check_api_health():
    db = SessionLocal()
    try:
        db.query(ApiStatus).filter(ApiStatus.api_name == "Google Geocoding").delete()

        checks = {
            "OSM Nominatim (Free)": {
                "url": "https://nominatim.openstreetmap.org/status.php",
                "type": "http",
            },
            "Meetup": {
                "url": "https://www.meetup.com/find/?location=ca--bc--Vancouver&source=EVENTS",
                "type": "http",
            },
            "AllEvents": {
                "url": "https://allevents.in/vancouver/all",
                "type": "http",
            },
        }

        for name, info in checks.items():
            is_healthy = 1
            error_msg = None

            try:
                headers = {"User-Agent": "YVR-Rideshare-Radar/2.0 (self-hosted personal app)"}
                with httpx.Client(headers=headers, follow_redirects=True) as client:
                    resp = client.get(info["url"], timeout=15.0)
                    resp.raise_for_status()
            except Exception as e:
                is_healthy = 0
                error_msg = str(e)

            status_record = db.query(ApiStatus).filter(ApiStatus.api_name == name).first()
            now = datetime.utcnow()
            if status_record:
                if status_record.is_healthy != is_healthy:
                    status_record.last_status_change = now
                status_record.is_healthy = is_healthy
                status_record.last_checked = now
                status_record.error_message = error_msg
            else:
                new_status = ApiStatus(
                    api_name=name,
                    is_healthy=is_healthy,
                    last_checked=now,
                    last_status_change=now,
                    error_message=error_msg,
                )
                db.add(new_status)
        db.commit()
    except Exception as e:
        print(f"Health check failed: {e}")
    finally:
        db.close()


def _initial_background_sync():
    try:
        scrape_all()
    except Exception as e:
        print(f"Initial scrape failed: {e}")
    try:
        check_api_health()
    except Exception as e:
        print(f"Initial health check failed: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler = BackgroundScheduler()
    scheduler.add_job(scrape_all, "interval", hours=12)
    scheduler.add_job(check_api_health, "interval", minutes=60)
    scheduler.start()

    threading.Thread(target=_initial_background_sync, daemon=True).start()

    yield
    scheduler.shutdown()


Base.metadata.create_all(bind=engine)

ENABLE_API_DOCS = os.getenv("ENABLE_API_DOCS", "false").lower() == "true"
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() == "true"

app = FastAPI(
    title="YVR Radar",
    version="2.1.0",
    lifespan=lifespan,
    docs_url="/docs" if ENABLE_API_DOCS else None,
    redoc_url="/redoc" if ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_API_DOCS else None,
)

SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip()
if len(SESSION_SECRET) < 32:
    print("WARNING: SESSION_SECRET missing or too short; generating ephemeral runtime secret.")
    SESSION_SECRET = secrets.token_hex(32)

# Middleware execution order (outermost added last):
# SecurityHeadersMiddleware -> SessionMiddleware -> FastAPI routes
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="yvrr_session",
    max_age=7 * 24 * 3600,
    same_site="lax",
    https_only=COOKIE_SECURE,
)
app.add_middleware(SecurityHeadersMiddleware)

templates = Jinja2Templates(directory="templates")

# Subnet-based brute-force protection: 12 failed attempts -> 1 hour ban
_AUTH_LOCK = threading.Lock()
failed_attempts: dict[str, int] = {}
banned_until: dict[str, float] = {}
MAX_FAILED_ATTEMPTS = 12
BAN_DURATION_SECONDS = 3600

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
CAPTCHA_SECRET = os.getenv("CAPTCHA_SECRET", "")
CAPTCHA_SITE_KEY = os.getenv("CAPTCHA_SITE_KEY", "")


def _get_or_create_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token or not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


def _verify_csrf_token(request: Request, submitted: str | None) -> None:
    expected = request.session.get("csrf_token")
    if not expected or not submitted or not hmac.compare_digest(str(expected), str(submitted)):
        ip = client_ip(request)
        record_security_event("csrf_blocked")
        log_security_jsonl("csrf_token_invalid", level="warning", subnet=ip, path=request.url.path)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or missing CSRF token")


def _active_login_ban_count() -> int:
    now = time_mod.monotonic()
    with _AUTH_LOCK:
        expired = [ip for ip, ts in banned_until.items() if ts <= now]
        for ip in expired:
            banned_until.pop(ip, None)
            failed_attempts.pop(ip, None)
        return len(banned_until)


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _vancouver_today_start_utc() -> datetime:
    """Returns start of today (00:00 America/Vancouver) as naive UTC datetime for DB filtering."""
    vtz = ZoneInfo("America/Vancouver")
    now_local = datetime.now(vtz)
    start_local = datetime.combine(now_local.date(), time.min, tzinfo=vtz)
    return start_local.astimezone(timezone.utc).replace(tzinfo=None)


def _format_km_comma(km: float) -> str:
    return f"{km:.1f}".replace(".", ",")


def _filter_track_and_distance(rows: list[LocationHistory]) -> tuple[list[dict], float]:
    """
    Filters parked GPS noise (<35m) and unrealistic teleportation jumps (>200 km/h),
    returning (filtered_points, total_distance_km_rounded_to_0_1).
    """
    filtered: list[dict] = []
    total_meters = 0.0
    last_row: LocationHistory | None = None

    for row in rows:
        if last_row is None:
            filtered.append({
                "lat": row.lat,
                "lng": row.lng,
                "timestamp": row.timestamp.replace(tzinfo=timezone.utc).isoformat(),
            })
            last_row = row
            continue

        dist = _haversine_m(last_row.lat, last_row.lng, row.lat, row.lng)
        if dist < 35.0:
            continue

        dt_sec = max(0.0, (row.timestamp - last_row.timestamp).total_seconds())
        # Ignore GPS/cell-tower teleportation glitches (e.g. > 200 km/h over > 500m)
        if dt_sec > 0 and dist > 500.0 and (dist / dt_sec) > 55.6:
            continue
        if dt_sec < 60.0 and dist > 10000.0:
            continue

        total_meters += dist
        filtered.append({
            "lat": row.lat,
            "lng": row.lng,
            "timestamp": row.timestamp.replace(tzinfo=timezone.utc).isoformat(),
        })
        last_row = row

    distance_km = round(total_meters / 1000.0, 1)
    return filtered, distance_km


def require_auth(request: Request):
    if not request.session.get("authenticated"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")


def require_csrf(request: Request):
    submitted = request.headers.get("x-csrf-token")
    _verify_csrf_token(request, submitted)


@app.get("/api/health", include_in_schema=False)
async def health_check():
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        return JSONResponse(
            content={
                "status": "ok",
                "service": "yvr-radar",
                "version": "2.1.0",
                "security": "owasp-hardened+csrf+antifuzz",
                "db": "ok",
            }
        )
    except Exception as e:
        print(f"Health check DB error: {e}")
        return JSONResponse(
            content={"status": "degraded", "service": "yvr-radar", "db": "unavailable"},
            status_code=503,
        )
    finally:
        db.close()


@app.get("/internal/metrics", include_in_schema=False)
async def internal_metrics():
    db = SessionLocal()
    db_up = 0
    events_by_source: dict[str, int] = {}
    events_today = 0
    location_points = 0
    distance_today_km = 0.0
    distance_7d_km = 0.0
    scraper_health: list[tuple[str, int, int]] = []
    try:
        db.execute(text("SELECT 1"))
        db_up = 1

        rows = db.query(Event.source, func.count(Event.id)).group_by(Event.source).all()
        for src, cnt in rows:
            events_by_source[src or "unknown"] = int(cnt)

        today = date.today()
        start_of_day = datetime.combine(today, time.min)
        end_of_day = datetime.combine(today, time.max)
        events_today = db.query(Event).filter(Event.time >= start_of_day, Event.time <= end_of_day).count()
        location_points = db.query(LocationHistory).count()

        today_cutoff = _vancouver_today_start_utc()
        week_cutoff = datetime.utcnow() - timedelta(days=7)
        week_rows = (
            db.query(LocationHistory)
            .filter(LocationHistory.timestamp >= week_cutoff)
            .order_by(LocationHistory.timestamp.asc())
            .all()
        )
        _, distance_7d_km = _filter_track_and_distance(week_rows)
        today_rows = [r for r in week_rows if r.timestamp >= today_cutoff]
        _, distance_today_km = _filter_track_and_distance(today_rows)

        scraper_rows = (
            db.query(ScraperStatus)
            .order_by(ScraperStatus.scraper_name, ScraperStatus.last_run.desc())
            .all()
        )
        seen = set()
        for st in scraper_rows:
            if st.scraper_name not in seen:
                seen.add(st.scraper_name)
                scraper_health.append(
                    (st.scraper_name, 1 if st.status == "SUCCESS" else 0, int(st.events_found or 0))
                )
    except Exception as e:
        print(f"Metrics DB query error: {e}")
    finally:
        db.close()

    total_banned = anti_fuzz_guard.active_ban_count() + _active_login_ban_count()
    content = render_prometheus_metrics(
        active_banned_ips=total_banned,
        db_up=db_up,
        events_by_source=events_by_source,
        events_today=events_today,
        location_points=location_points,
        scraper_health=scraper_health,
        distance_today_km=distance_today_km,
        distance_7d_km=distance_7d_km,
    )
    return PlainTextResponse(content=content, media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request):
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    csrf_token = _get_or_create_csrf_token(request)
    return templates.TemplateResponse(request=request, name="index.html", context={"csrf_token": csrf_token})


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str | None = None):
    if request.session.get("authenticated"):
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    csrf_token = _get_or_create_csrf_token(request)
    turnstile_script = ""
    turnstile_widget = ""
    if CAPTCHA_SITE_KEY and CAPTCHA_SECRET and CAPTCHA_SECRET != "your_turnstile_secret_key":
        turnstile_script = '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
        turnstile_widget = f'<div class="cf-turnstile mb-6" data-sitekey="{html.escape(CAPTCHA_SITE_KEY, quote=True)}"></div>'

    error_banner = ""
    if error:
        error_banner = (
            '<div class="mb-4 p-3 rounded-lg bg-red-900/50 border border-red-700 text-red-200 text-sm text-center">'
            f"{html.escape(error)}"
            "</div>"
        )

    return f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Login - YVR Radar</title>
        <script src="https://cdn.tailwindcss.com"></script>
        {turnstile_script}
    </head>
    <body class="bg-gray-900 text-white flex items-center justify-center min-h-screen p-4">
        <form method="post" action="/login" class="bg-gray-800 p-8 rounded-xl shadow-2xl border border-gray-700 w-full max-w-sm">
            <h2 class="text-2xl font-bold mb-2 text-center text-emerald-400">YVR Radar Login</h2>
            <p class="text-xs text-center text-gray-400 mb-6">Self-Hosted OpenStreetMap Edition</p>
            {error_banner}
            <input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}">
            <div class="mb-4">
                <label class="block text-gray-400 text-sm mb-2">Username</label>
                <input type="text" name="username" autocomplete="username" maxlength="64" required class="w-full p-2.5 rounded-lg bg-gray-700 border border-gray-600 focus:border-emerald-500 outline-none text-white">
            </div>
            <div class="mb-6">
                <label class="block text-gray-400 text-sm mb-2">Password</label>
                <input type="password" name="password" autocomplete="current-password" maxlength="128" required class="w-full p-2.5 rounded-lg bg-gray-700 border border-gray-600 focus:border-emerald-500 outline-none text-white">
            </div>
            {turnstile_widget}
            <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-500 text-white font-bold py-2.5 px-4 rounded-lg transition-colors">Sign In</button>
        </form>
    </body>
    </html>
    """


@app.post("/login")
async def do_login(
    request: Request,
    username: str = Form(..., max_length=64),
    password: str = Form(..., max_length=128),
    csrf_token: str = Form(None),
    cf_turnstile_response: str = Form(None, alias="cf-turnstile-response"),
):
    subnet = client_ip(request)
    now = time_mod.monotonic()

    # Enforce per-subnet login sliding window rate limit (15 requests / 10 min)
    try:
        rate_limiter.check(f"login:{subnet}", max_requests=15, window_seconds=600)
    except HTTPException:
        record_login_attempt("rate_limited")
        record_security_event("rate_limited")
        log_security_jsonl("login_rate_limited", level="warning", subnet=subnet, username=username[:32])
        raise

    # Verify CSRF token bound to login session
    _verify_csrf_token(request, csrf_token)

    with _AUTH_LOCK:
        ban_exp = banned_until.get(subnet)
        if ban_exp and ban_exp > now:
            record_login_attempt("locked")
            record_security_event("banned_blocked")
            log_security_jsonl("login_blocked", level="warning", subnet=subnet, username=username[:32])
            raise HTTPException(status_code=403, detail="Too many failed attempts. Your IP is temporarily blocked.")
        elif ban_exp and ban_exp <= now:
            banned_until.pop(subnet, None)
            failed_attempts.pop(subnet, None)

    if CAPTCHA_SECRET and CAPTCHA_SECRET != "your_turnstile_secret_key" and CAPTCHA_SITE_KEY:
        if not cf_turnstile_response:
            record_login_attempt("invalid_credentials")
            raise HTTPException(status_code=400, detail="CAPTCHA verification required.")
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                verify_resp = await client.post(
                    "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                    data={
                        "secret": CAPTCHA_SECRET,
                        "response": cf_turnstile_response,
                        "remoteip": subnet,
                    },
                )
                verify_data = verify_resp.json()
                if not verify_data.get("success"):
                    record_login_attempt("invalid_credentials")
                    log_security_jsonl("captcha_failed", level="warning", subnet=subnet)
                    raise HTTPException(status_code=403, detail="CAPTCHA verification failed.")
        except HTTPException:
            raise
        except Exception as e:
            print(f"Turnstile verify error: {e}")
            raise HTTPException(status_code=503, detail="CAPTCHA verification service unavailable.")

    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=503, detail="Server authentication not configured.")

    user_ok = hmac.compare_digest(username.encode("utf-8"), ADMIN_USERNAME.encode("utf-8"))
    pass_ok = hmac.compare_digest(password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))

    if user_ok and pass_ok:
        with _AUTH_LOCK:
            failed_attempts.pop(subnet, None)
            banned_until.pop(subnet, None)
        # Rotate session state & CSRF token on privilege escalation (prevents session fixation)
        request.session.clear()
        request.session["authenticated"] = True
        request.session["csrf_token"] = secrets.token_urlsafe(32)
        record_login_attempt("success")
        log_security_jsonl("login_success", level="info", subnet=subnet, username=username[:32])
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    with _AUTH_LOCK:
        attempts = failed_attempts.get(subnet, 0) + 1
        failed_attempts[subnet] = attempts
        if attempts >= MAX_FAILED_ATTEMPTS:
            banned_until[subnet] = now + BAN_DURATION_SECONDS
            record_security_event("ip_banned")
            log_security_jsonl("ip_banned", level="error", subnet=subnet, username=username[:32], attempts=attempts)

    record_login_attempt("invalid_credentials")
    log_security_jsonl("login_failed", level="warning", subnet=subnet, username=username[:32], attempts=attempts)
    raise HTTPException(status_code=401, detail="Invalid credentials")


@app.post("/logout", dependencies=[Depends(require_auth)])
async def logout(request: Request, csrf_token: str = Form(None)):
    _verify_csrf_token(request, csrf_token or request.headers.get("x-csrf-token"))
    log_security_jsonl("logout", level="info", subnet=client_ip(request))
    request.session.clear()
    return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)


@app.get("/api/events", dependencies=[Depends(require_auth)])
async def get_events():
    db = SessionLocal()
    try:
        events = db.query(Event).all()
        results = []
        for ev in events:
            time_str = ev.time.isoformat()
            end_time_str = ev.end_time.isoformat() if ev.end_time else None
            results.append({
                "id": ev.id,
                "title": ev.title,
                "time": time_str,
                "end_time": end_time_str,
                "lat": ev.lat,
                "lng": ev.lng,
                "address": ev.address,
                "source": ev.source,
                "attendees_count": ev.attendees_count,
                "event_url": ev.event_url,
                "delay_minutes": ev.delay_minutes,
            })
        return JSONResponse(content=results)
    finally:
        db.close()


@app.post("/api/location", dependencies=[Depends(require_auth), Depends(require_csrf)])
async def update_location(loc: MobileLocation):
    latest_mobile_location["lat"] = loc.lat
    latest_mobile_location["lng"] = loc.lng
    latest_mobile_location["device_type"] = loc.device_type
    now = datetime.utcnow()
    latest_mobile_location["updated_at"] = now.replace(tzinfo=timezone.utc).isoformat()

    db = SessionLocal()
    try:
        new_loc = LocationHistory(lat=loc.lat, lng=loc.lng, timestamp=now)
        db.add(new_loc)
        cutoff = now - timedelta(days=365)
        db.query(LocationHistory).filter(LocationHistory.timestamp < cutoff).delete()
        db.commit()
    finally:
        db.close()

    return {"status": "ok"}


@app.get("/api/location", dependencies=[Depends(require_auth)])
async def get_location():
    return JSONResponse(content=latest_mobile_location)


@app.get("/api/location/summary", dependencies=[Depends(require_auth)])
async def get_location_summary():
    """Returns driven distance in km (comma-formatted to 0,1 km) for today, 7 days, and 30 days."""
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        today_cutoff = _vancouver_today_start_utc()
        week_cutoff = now - timedelta(days=7)
        month_cutoff = now - timedelta(days=30)

        month_rows = (
            db.query(LocationHistory)
            .filter(LocationHistory.timestamp >= month_cutoff)
            .order_by(LocationHistory.timestamp.asc())
            .all()
        )
        week_rows = [r for r in month_rows if r.timestamp >= week_cutoff]
        today_rows = [r for r in week_rows if r.timestamp >= today_cutoff]

        today_pts, today_km = _filter_track_and_distance(today_rows)
        week_pts, week_km = _filter_track_and_distance(week_rows)
        _, month_km = _filter_track_and_distance(month_rows)

        return JSONResponse(content={
            "today_km": today_km,
            "today_km_formatted": _format_km_comma(today_km),
            "week_km": week_km,
            "week_km_formatted": _format_km_comma(week_km),
            "month_km": month_km,
            "month_km_formatted": _format_km_comma(month_km),
            "today_points": len(today_pts),
            "week_points": len(week_pts),
        })
    finally:
        db.close()


@app.get("/api/location/history", dependencies=[Depends(require_auth)])
async def get_location_history(
    range_type: Literal["today", "day", "week", "month", "year"] = Query("today"),
):
    """Returns distance-filtered GPS location history and total distance in km (100% local, zero paid APIs)."""
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        if range_type == "today":
            cutoff = _vancouver_today_start_utc()
        elif range_type == "week":
            cutoff = now - timedelta(days=7)
        elif range_type == "month":
            cutoff = now - timedelta(days=30)
        elif range_type == "year":
            cutoff = now - timedelta(days=365)
        else:
            cutoff = now - timedelta(hours=24)

        history = (
            db.query(LocationHistory)
            .filter(LocationHistory.timestamp >= cutoff)
            .order_by(LocationHistory.timestamp.asc())
            .all()
        )

        filtered, distance_km = _filter_track_and_distance(history)

        return JSONResponse(content={
            "points": filtered,
            "distance_km": distance_km,
            "distance_km_formatted": _format_km_comma(distance_km),
        })
    finally:
        db.close()


@app.get("/stats", response_class=HTMLResponse)
async def read_stats(request: Request):
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    return templates.TemplateResponse(request=request, name="stats.html", context={})


@app.get("/api/stats", dependencies=[Depends(require_auth)])
async def get_stats():
    db = SessionLocal()
    try:
        logs = db.query(ScrapeLog).order_by(ScrapeLog.timestamp.desc()).limit(10).all()
        today = date.today()
        start_of_day = datetime.combine(today, time.min)
        end_of_day = datetime.combine(today, time.max)
        events_today = db.query(Event).filter(Event.time >= start_of_day, Event.time <= end_of_day).count()

        return JSONResponse(content={
            "events_today": events_today,
            "logs": [
                {
                    "timestamp": log.timestamp.isoformat(),
                    "total_found": log.total_found,
                    "online_filtered": log.online_filtered,
                    "saved_to_db": log.saved_to_db,
                }
                for log in logs
            ],
        })
    finally:
        db.close()


@app.get("/status", response_class=HTMLResponse)
async def read_status(request: Request):
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    db = SessionLocal()
    try:
        scraper_statuses = (
            db.query(ScraperStatus)
            .order_by(ScraperStatus.scraper_name, ScraperStatus.last_run.desc())
            .all()
        )
        latest_statuses = {}
        for st in scraper_statuses:
            if st.scraper_name not in latest_statuses:
                latest_statuses[st.scraper_name] = st

        return templates.TemplateResponse(
            request=request,
            name="status.html",
            context={"scraper_statuses": list(latest_statuses.values())},
        )
    finally:
        db.close()


@app.get("/api/status", dependencies=[Depends(require_auth)])
async def get_status():
    db = SessionLocal()
    try:
        db_status = True
        last_log = db.query(ScrapeLog).order_by(ScrapeLog.timestamp.desc()).first()
        last_sync_time = last_log.timestamp.isoformat() if last_log else None

        cron_status = False
        if last_log:
            time_diff = datetime.utcnow() - last_log.timestamp
            cron_status = time_diff.total_seconds() < 86400

        apis = db.query(ApiStatus).all()
        api_list = [
            {
                "api_name": api.api_name,
                "is_healthy": bool(api.is_healthy),
                "last_checked": api.last_checked.isoformat() if api.last_checked else None,
                "last_status_change": api.last_status_change.isoformat() if api.last_status_change else None,
                "error_message": api.error_message,
            }
            for api in apis
        ]

        scraper_statuses = (
            db.query(ScraperStatus)
            .order_by(ScraperStatus.scraper_name, ScraperStatus.last_run.desc())
            .all()
        )
        latest_statuses = {}
        for st in scraper_statuses:
            if st.scraper_name not in latest_statuses:
                latest_statuses[st.scraper_name] = {
                    "scraper_name": st.scraper_name,
                    "status": st.status,
                    "last_run": st.last_run.isoformat() if st.last_run else None,
                    "events_found": st.events_found,
                    "error_message": st.error_message,
                }

        return JSONResponse(content={
            "db_status": db_status,
            "cron_status": cron_status,
            "last_sync_time": last_sync_time,
            "api_statuses": api_list,
            "scraper_statuses": list(latest_statuses.values()),
        })
    except Exception as e:
        print(f"Error in /api/status: {e}")
        return JSONResponse(content={"error": "Internal status query failed"}, status_code=500)
    finally:
        db.close()


def _check_scrape_rate_limit(request: Request) -> None:
    rate_limiter.check(f"scrape:{client_ip(request)}", max_requests=6, window_seconds=60)


@app.post("/api/scrape/ferries", dependencies=[Depends(require_auth), Depends(require_csrf)])
async def scrape_ferries(request: Request):
    _check_scrape_rate_limit(request)
    from scrapers.bcferries import BCFerriesScraper

    db = SessionLocal()
    scraper_name = "BCFerriesScraper"
    try:
        scraper = BCFerriesScraper()
        ferry_events = scraper.scrape()
        db.query(Event).filter(Event.source == "BCFerries").delete()

        saved_count = 0
        for ev in ferry_events:
            time_dt = datetime.strptime(ev["time"], "%Y-%m-%d %H:%M")
            end_time_dt = datetime.strptime(ev["end_time"], "%Y-%m-%d %H:%M") if ev.get("end_time") else None
            db.add(Event(
                title=ev["title"],
                time=time_dt,
                end_time=end_time_dt,
                lat=ev["lat"],
                lng=ev["lng"],
                address=ev["address"],
                source=ev["source"],
                attendees_count=ev.get("attendees_count", 0),
                event_url=ev.get("event_url", ""),
            ))
            saved_count += 1

        db.add(ScraperStatus(scraper_name=scraper_name, status="SUCCESS", events_found=saved_count, error_message=None))
        db.commit()
        return {"status": "success", "message": f"Scraped and saved {saved_count} ferry events."}
    except Exception as e:
        print(f"BCFerries scrape failed: {e}")
        db.rollback()
        db.add(ScraperStatus(scraper_name=scraper_name, status="ERROR", events_found=0, error_message=str(e)[:500]))
        db.commit()
        return JSONResponse(content={"status": "error", "message": "Ferry sync failed. Check system health logs."}, status_code=500)
    finally:
        db.close()


@app.post("/api/scrape/trains", dependencies=[Depends(require_auth), Depends(require_csrf)])
async def scrape_trains(request: Request):
    _check_scrape_rate_limit(request)
    from scrapers.trains import TrainsScraper

    db = SessionLocal()
    scraper_name = "TrainsScraper"
    try:
        scraper = TrainsScraper()
        train_events = scraper.scrape()
        db.query(Event).filter(Event.source == "Train").delete()

        saved_count = 0
        for ev in train_events:
            time_dt = datetime.strptime(ev["time"], "%Y-%m-%d %H:%M")
            end_time_dt = datetime.strptime(ev["end_time"], "%Y-%m-%d %H:%M") if ev.get("end_time") else None
            db.add(Event(
                title=ev["title"],
                time=time_dt,
                end_time=end_time_dt,
                lat=ev["lat"],
                lng=ev["lng"],
                address=ev["address"],
                source=ev["source"],
                attendees_count=ev.get("attendees_count", 0),
                event_url=ev.get("event_url", ""),
                delay_minutes=ev.get("delay_minutes", 0),
            ))
            saved_count += 1

        db.add(ScraperStatus(scraper_name=scraper_name, status="SUCCESS", events_found=saved_count, error_message=None))
        db.commit()
        return {"status": "success", "message": f"Scraped and saved {saved_count} train events."}
    except Exception as e:
        print(f"Trains scrape failed: {e}")
        db.rollback()
        db.add(ScraperStatus(scraper_name=scraper_name, status="ERROR", events_found=0, error_message=str(e)[:500]))
        db.commit()
        return JSONResponse(content={"status": "error", "message": "Train sync failed. Check system health logs."}, status_code=500)
    finally:
        db.close()


@app.post("/api/scrape/afterparties", dependencies=[Depends(require_auth), Depends(require_csrf)])
async def scrape_afterparties(request: Request):
    _check_scrape_rate_limit(request)
    from scrapers.afterparties import AfterpartiesScraper

    db = SessionLocal()
    scraper_name = "AfterpartiesScraper"
    try:
        scraper = AfterpartiesScraper()
        events = scraper.scrape()
        db.query(Event).filter(Event.source == "Afterparty").delete()

        saved_count = 0
        for ev in events:
            time_dt = datetime.strptime(ev["time"], "%Y-%m-%d %H:%M")
            end_time_dt = datetime.strptime(ev["end_time"], "%Y-%m-%d %H:%M") if ev.get("end_time") else None
            db.add(Event(
                title=ev["title"],
                time=time_dt,
                end_time=end_time_dt,
                lat=ev["lat"],
                lng=ev["lng"],
                address=ev["address"],
                source=ev["source"],
                attendees_count=ev.get("attendees_count", 0),
                event_url=ev.get("event_url", ""),
            ))
            saved_count += 1

        db.add(ScraperStatus(scraper_name=scraper_name, status="SUCCESS", events_found=saved_count, error_message=None))
        db.commit()
        return {"status": "success", "message": f"Scraped and saved {saved_count} afterparty events."}
    except Exception as e:
        print(f"Afterparties scrape failed: {e}")
        db.rollback()
        db.add(ScraperStatus(scraper_name=scraper_name, status="ERROR", events_found=0, error_message=str(e)[:500]))
        db.commit()
        return JSONResponse(content={"status": "error", "message": "Afterparty sync failed. Check system health logs."}, status_code=500)
    finally:
        db.close()
