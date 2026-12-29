from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections import defaultdict
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import Dict, List, Tuple

_LOCK = threading.Lock()
_LOG_DIR = os.environ.get("YVRR_LOG_DIR", "/var/log/yvrr")
_sec_file_logger: logging.Logger | None = None


def _get_security_file_logger() -> logging.Logger | None:
    global _sec_file_logger
    if _sec_file_logger is not None:
        return _sec_file_logger
    try:
        if not os.path.isdir(_LOG_DIR) or not os.access(_LOG_DIR, os.W_OK):
            return None
        lg = logging.getLogger("yvrr.security.jsonl")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        if not lg.handlers:
            handler = RotatingFileHandler(
                os.path.join(_LOG_DIR, "security.jsonl"),
                maxBytes=10 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            lg.addHandler(handler)
        _sec_file_logger = lg
        return lg
    except Exception:
        return None


def log_security_jsonl(event: str, level: str = "info", **fields: object) -> None:
    """Emit structured JSONL security/auth event for Grafana Loki ingestion."""
    lg = _get_security_file_logger()
    if lg is None:
        return
    record: dict[str, object] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "event": event,
    }
    for k, v in fields.items():
        if v is not None:
            record[k] = v
    try:
        lg.info(json.dumps(record, ensure_ascii=False))
    except Exception:
        pass


_NUM_ID_RE = re.compile(r"/\d+(?=/|$)")
_MAX_HTTP_KEYS = 400

_http_requests: dict[tuple[str, str, str], int] = defaultdict(int)
_http_duration_sum: dict[tuple[str, str], float] = defaultdict(float)
_http_duration_count: dict[tuple[str, str], int] = defaultdict(int)

_login_attempts: dict[str, int] = {
    "success": 0,
    "invalid_credentials": 0,
    "locked": 0,
    "rate_limited": 0,
}

_security_events: dict[str, int] = {
    "ip_banned": 0,
    "banned_blocked": 0,
    "rate_limited": 0,
    "fuzz_error_hit": 0,
    "csrf_blocked": 0,
    "unauthorized_401": 0,
    "forbidden_403": 0,
    "bad_content_type": 0,
    "nul_byte_blocked": 0,
    "uri_too_long": 0,
    "payload_too_large": 0,
}


def _normalize_route(path: str) -> str:
    norm = _NUM_ID_RE.sub("/{id}", path or "/")
    allowed_prefixes = ("/api/", "/internal/")
    allowed_exact = ("/", "/login", "/logout", "/stats", "/status")
    if not norm.startswith(allowed_prefixes) and norm not in allowed_exact:
        return "/other"
    return norm[:80]


def _esc(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "")


def record_http_request(method: str, path: str, status_code: int, duration_sec: float) -> None:
    if path == "/internal/metrics":
        return
    route = _normalize_route(path)
    key = (method.upper(), route, str(status_code))
    dur_key = (method.upper(), route)
    with _LOCK:
        if len(_http_requests) < _MAX_HTTP_KEYS or key in _http_requests:
            _http_requests[key] += 1
        if len(_http_duration_count) < _MAX_HTTP_KEYS or dur_key in _http_duration_count:
            _http_duration_sum[dur_key] += max(0.0, duration_sec)
            _http_duration_count[dur_key] += 1
        if status_code == 401:
            _security_events["unauthorized_401"] += 1
        elif status_code == 403:
            _security_events["forbidden_403"] += 1


def record_login_attempt(outcome: str) -> None:
    with _LOCK:
        _login_attempts[outcome] = _login_attempts.get(outcome, 0) + 1


def record_security_event(event: str) -> None:
    with _LOCK:
        _security_events[event] = _security_events.get(event, 0) + 1


def render_prometheus_metrics(
    active_banned_ips: int,
    db_up: int,
    events_by_source: Dict[str, int],
    events_today: int,
    location_points: int,
    scraper_health: List[Tuple[str, int, int]],
    distance_today_km: float = 0.0,
    distance_7d_km: float = 0.0,
) -> str:
    lines: list[str] = []
    with _LOCK:
        http_req_snap = list(_http_requests.items())
        http_dur_sum_snap = dict(_http_duration_sum)
        http_dur_cnt_snap = dict(_http_duration_count)
        login_snap = list(_login_attempts.items())
        sec_snap = list(_security_events.items())

    lines.append("# HELP yvrr_http_requests_total Total HTTP requests processed by YVR Radar backend.")
    lines.append("# TYPE yvrr_http_requests_total counter")
    for (method, route, code), val in sorted(http_req_snap):
        lines.append(
            f'yvrr_http_requests_total{{method="{_esc(method)}",route="{_esc(route)}",status="{_esc(code)}"}} {val}'
        )

    lines.append("# HELP yvrr_http_request_duration_seconds_sum Total HTTP request duration in seconds.")
    lines.append("# TYPE yvrr_http_request_duration_seconds_sum counter")
    for (method, route), val in sorted(http_dur_sum_snap.items()):
        lines.append(
            f'yvrr_http_request_duration_seconds_sum{{method="{_esc(method)}",route="{_esc(route)}"}} {val:.6f}'
        )

    lines.append("# HELP yvrr_http_request_duration_seconds_count Total timed HTTP requests.")
    lines.append("# TYPE yvrr_http_request_duration_seconds_count counter")
    for (method, route), val in sorted(http_dur_cnt_snap.items()):
        lines.append(
            f'yvrr_http_request_duration_seconds_count{{method="{_esc(method)}",route="{_esc(route)}"}} {val}'
        )

    lines.append("# HELP yvrr_auth_login_attempts_total Total login attempts by outcome.")
    lines.append("# TYPE yvrr_auth_login_attempts_total counter")
    for outcome, val in sorted(login_snap):
        lines.append(f'yvrr_auth_login_attempts_total{{outcome="{_esc(outcome)}"}} {val}')

    lines.append("# HELP yvrr_security_events_total Total security events recorded by YVR Radar.")
    lines.append("# TYPE yvrr_security_events_total counter")
    for ev, val in sorted(sec_snap):
        lines.append(f'yvrr_security_events_total{{event="{_esc(ev)}"}} {val}')

    lines.append("# HELP yvrr_security_active_banned_ips Currently active banned IPs.")
    lines.append("# TYPE yvrr_security_active_banned_ips gauge")
    lines.append(f"yvrr_security_active_banned_ips {active_banned_ips}")

    lines.append("# HELP yvrr_db_up Database connectivity status (1=up, 0=down).")
    lines.append("# TYPE yvrr_db_up gauge")
    lines.append(f"yvrr_db_up {db_up}")

    lines.append("# HELP yvrr_events_total Current events stored in database by source.")
    lines.append("# TYPE yvrr_events_total gauge")
    for source, count in sorted(events_by_source.items()):
        lines.append(f'yvrr_events_total{{source="{_esc(source)}"}} {count}')

    lines.append("# HELP yvrr_events_today Events scheduled for today.")
    lines.append("# TYPE yvrr_events_today gauge")
    lines.append(f"yvrr_events_today {events_today}")

    lines.append("# HELP yvrr_location_history_points_total Stored GPS history points.")
    lines.append("# TYPE yvrr_location_history_points_total gauge")
    lines.append(f"yvrr_location_history_points_total {location_points}")

    lines.append("# HELP yvrr_distance_today_km Distance driven today (America/Vancouver) in kilometers.")
    lines.append("# TYPE yvrr_distance_today_km gauge")
    lines.append(f"yvrr_distance_today_km {distance_today_km:.1f}")

    lines.append("# HELP yvrr_distance_7d_km Distance driven in the last 7 days in kilometers.")
    lines.append("# TYPE yvrr_distance_7d_km gauge")
    lines.append(f"yvrr_distance_7d_km {distance_7d_km:.1f}")

    lines.append("# HELP yvrr_scraper_healthy Latest scraper run health (1=SUCCESS, 0=ERROR).")
    lines.append("# TYPE yvrr_scraper_healthy gauge")
    for name, ok, _ in sorted(scraper_health):
        lines.append(f'yvrr_scraper_healthy{{scraper="{_esc(name)}"}} {ok}')

    lines.append("# HELP yvrr_scraper_events_found Events found in latest scraper run.")
    lines.append("# TYPE yvrr_scraper_events_found gauge")
    for name, _, found in sorted(scraper_health):
        lines.append(f'yvrr_scraper_events_found{{scraper="{_esc(name)}"}} {found}')

    lines.append("")
    return "\n".join(lines)
