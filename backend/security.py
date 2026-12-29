from __future__ import annotations

import ipaddress
import os
import time
from collections import OrderedDict, deque
from urllib.parse import unquote, urlparse

from fastapi import HTTPException, Request, status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from metrics import log_security_jsonl, record_http_request, record_security_event

ALLOWED_WRITE_CONTENT_TYPES = (
    "application/json",
    "application/x-www-form-urlencoded",
)
FUZZ_SUSPICIOUS_STATUSES = {400, 404, 405, 413, 414, 415, 422}

MAX_URI_BYTES = 2048
MAX_BODY_BYTES = 64 * 1024  # 64 KB cap for JSON/form payloads
API_RATE_LIMIT_PER_MIN = int(os.getenv("API_RATE_LIMIT_PER_MIN", "180"))
FUZZ_WINDOW_SECONDS = 60
FUZZ_ERROR_THRESHOLD = 15
FUZZ_BASE_BAN_SECONDS = 300

OWASP_DEFAULT_HEADERS: list[tuple[bytes, bytes]] = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=(self), payment=(), usb=()"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


def normalize_ip_subnet(raw_ip: str | None) -> str:
    """Normalize IPv4 to host IP and IPv6 to /64 subnet to prevent IPv6 rotation bypasses."""
    if not raw_ip:
        return "unknown"
    ip_str = raw_ip.strip().split(",")[0].strip()
    if ip_str.startswith("[") and "]" in ip_str:
        ip_str = ip_str[1 : ip_str.index("]")]
    try:
        addr = ipaddress.ip_address(ip_str)
        if isinstance(addr, ipaddress.IPv6Address):
            if addr.ipv4_mapped:
                return str(addr.ipv4_mapped)
            net = ipaddress.IPv6Network(f"{addr}/64", strict=False)
            return str(net)
        return str(addr)
    except ValueError:
        return ip_str[:64] or "unknown"


def client_ip(request: Request) -> str:
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return normalize_ip_subnet(real_ip)
    return normalize_ip_subnet(request.client.host if request.client else None)


def _scope_client_ip(scope: Scope, headers_map: dict[str, str]) -> str:
    real_ip = headers_map.get("x-real-ip")
    if real_ip:
        return normalize_ip_subnet(real_ip)
    client = scope.get("client")
    return normalize_ip_subnet(client[0] if client else None)


class SlidingWindowRateLimiter:
    """Memory-bounded per-subnet sliding window rate limiter (OWASP API4)."""

    def __init__(self, max_keys: int = 10_000) -> None:
        self._max_keys = max_keys
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str, max_requests: int, window_seconds: int) -> None:
        now = time.monotonic()
        q = self._buckets.get(key)
        if q is None:
            while len(self._buckets) >= self._max_keys:
                self._buckets.popitem(last=False)
            q = deque()
            self._buckets[key] = q
        else:
            self._buckets.move_to_end(key)

        cutoff = now - window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= max_requests:
            retry_after = max(1, int(window_seconds - (now - q[0])))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": str(retry_after)},
            )
        q.append(now)


class AntiFuzzGuard:
    """
    Memory-bounded anti-fuzzing & scanner guard (OWASP API4 / Automated Threats):
    Tracks bursts of 4xx probe errors per IPv4 or IPv6 /64 subnet and applies
    exponential backoff bans.
    """

    def __init__(self, max_keys: int = 10_000) -> None:
        self._max_keys = max_keys
        self._errors: OrderedDict[str, deque[float]] = OrderedDict()
        self._bans: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def active_ban_count(self) -> int:
        now = time.monotonic()
        return sum(1 for ban_until, _ in self._bans.values() if ban_until > now)

    def check_banned(self, ip_key: str) -> int | None:
        now = time.monotonic()
        entry = self._bans.get(ip_key)
        if not entry:
            return None
        ban_until, _ = entry
        if ban_until <= now:
            return None
        return max(1, int(ban_until - now))

    def record_error(self, ip_key: str, status_code: int, path: str) -> None:
        now = time.monotonic()
        q = self._errors.get(ip_key)
        if q is None:
            while len(self._errors) >= self._max_keys:
                self._errors.popitem(last=False)
            q = deque()
            self._errors[ip_key] = q
        else:
            self._errors.move_to_end(ip_key)

        cutoff = now - FUZZ_WINDOW_SECONDS
        while q and q[0] < cutoff:
            q.popleft()
        q.append(now)
        record_security_event("fuzz_error_hit")

        if len(q) >= FUZZ_ERROR_THRESHOLD:
            prev = self._bans.get(ip_key)
            strikes = min(4, (prev[1] + 1) if prev else 1)
            duration = FUZZ_BASE_BAN_SECONDS * (2 ** (strikes - 1))
            while len(self._bans) >= self._max_keys:
                self._bans.popitem(last=False)
            self._bans[ip_key] = (now + duration, strikes)
            q.clear()
            record_security_event("ip_banned")
            log_security_jsonl(
                "ip_banned",
                level="warning",
                subnet=ip_key,
                strikes=strikes,
                duration_sec=duration,
                last_status=status_code,
                last_path=path[:120],
            )


rate_limiter = SlidingWindowRateLimiter()
anti_fuzz_guard = AntiFuzzGuard()


def _inject_headers(headers: list[tuple[bytes, bytes]], path: str) -> list[tuple[bytes, bytes]]:
    existing = {k.lower() for k, _ in headers}
    out = list(headers)
    for k, v in OWASP_DEFAULT_HEADERS:
        if k not in existing:
            out.append((k, v))
    if path.startswith("/api/") or path in ("/", "/login", "/stats", "/status"):
        if b"cache-control" not in existing:
            out.append((b"cache-control", b"no-store, max-age=0"))
    return out


class SecurityHeadersMiddleware:
    """
    Pure ASGI defense-in-depth OWASP middleware:
    - Anti-fuzzing subnet ban check
    - Global sliding-window rate limiting
    - URI length & NUL-byte validation
    - Strict Content-Type, 64 KB body cap & NUL-byte body guard on writes
    - Same-origin verification for cross-site write protection (CSRF Layer 1)
    - Security response headers & Prometheus HTTP metrics
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def _reject(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        status_code: int,
        detail: str,
        path: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        resp = JSONResponse({"detail": detail}, status_code=status_code, headers=extra_headers or {})

        async def wrapped_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": _inject_headers(list(message.get("headers") or ()), path),
                }
            await send(message)

        await resp(scope, receive, wrapped_send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started_at = time.monotonic()
        method = (scope.get("method") or "GET").upper()
        path = scope.get("path") or "/"
        raw_qs = (scope.get("query_string") or b"").decode("latin-1", errors="ignore")
        headers_map = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or ())
        }
        ip = _scope_client_ip(scope, headers_map)
        is_internal_probe = path in ("/api/health", "/internal/metrics")
        effective_receive = receive

        if not is_internal_probe:
            # 1. Active anti-fuzzing subnet ban check
            ban_retry = anti_fuzz_guard.check_banned(ip)
            if ban_retry is not None:
                record_security_event("banned_blocked")
                record_http_request(method, path, 403, time.monotonic() - started_at)
                await self._reject(
                    scope,
                    receive,
                    send,
                    403,
                    "Access temporarily blocked due to suspicious activity.",
                    path,
                    extra_headers={"Retry-After": str(ban_retry)},
                )
                return

            # 2. Global per-subnet API rate limit
            try:
                rate_limiter.check(f"global:{ip}", max_requests=API_RATE_LIMIT_PER_MIN, window_seconds=60)
            except HTTPException as exc:
                record_security_event("rate_limited")
                log_security_jsonl("rate_limited", level="warning", subnet=ip, path=path[:120])
                record_http_request(method, path, 429, time.monotonic() - started_at)
                await self._reject(
                    scope,
                    receive,
                    send,
                    429,
                    exc.detail,
                    path,
                    extra_headers=exc.headers,
                )
                return

            # 3. URI length cap & NUL-byte guard
            full_uri = f"{path}?{raw_qs}" if raw_qs else path
            if len(full_uri) > MAX_URI_BYTES:
                anti_fuzz_guard.record_error(ip, 414, path)
                record_security_event("uri_too_long")
                record_http_request(method, path, 414, time.monotonic() - started_at)
                await self._reject(scope, receive, send, 414, "Request URI too long", path)
                return

            decoded_uri = unquote(full_uri)
            if "\x00" in decoded_uri or "%00" in full_uri.lower():
                anti_fuzz_guard.record_error(ip, 400, path)
                record_security_event("nul_byte_blocked")
                record_http_request(method, path, 400, time.monotonic() - started_at)
                await self._reject(scope, receive, send, 400, "Invalid characters in request URI", path)
                return

            # 4. Write method guards: Origin check, Content-Type allowlist, 64 KB cap, NUL-byte guard
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                origin = headers_map.get("origin")
                host = headers_map.get("host", "").split(":")[0].lower()
                if origin:
                    origin_host = (urlparse(origin).hostname or "").lower()
                    if not origin_host or (host and origin_host != host):
                        record_security_event("csrf_blocked")
                        log_security_jsonl(
                            "csrf_origin_mismatch",
                            level="warning",
                            subnet=ip,
                            path=path[:120],
                            origin=origin[:120],
                        )
                        record_http_request(method, path, 403, time.monotonic() - started_at)
                        await self._reject(scope, receive, send, 403, "Cross-origin request blocked", path)
                        return

                ct_raw = headers_map.get("content-type", "").split(";", 1)[0].strip().lower()
                cl_hdr = headers_map.get("content-length")

                if ct_raw and ct_raw not in ALLOWED_WRITE_CONTENT_TYPES:
                    anti_fuzz_guard.record_error(ip, 415, path)
                    record_security_event("bad_content_type")
                    record_http_request(method, path, 415, time.monotonic() - started_at)
                    await self._reject(scope, receive, send, 415, "Unsupported Media Type", path)
                    return

                if not ct_raw and cl_hdr not in (None, "", "0"):
                    anti_fuzz_guard.record_error(ip, 415, path)
                    record_security_event("bad_content_type")
                    record_http_request(method, path, 415, time.monotonic() - started_at)
                    await self._reject(scope, receive, send, 415, "Content-Type header is required", path)
                    return

                if cl_hdr:
                    try:
                        declared = int(cl_hdr)
                    except ValueError:
                        anti_fuzz_guard.record_error(ip, 400, path)
                        record_http_request(method, path, 400, time.monotonic() - started_at)
                        await self._reject(scope, receive, send, 400, "Invalid Content-Length", path)
                        return
                    if declared > MAX_BODY_BYTES:
                        anti_fuzz_guard.record_error(ip, 413, path)
                        record_security_event("payload_too_large")
                        record_http_request(method, path, 413, time.monotonic() - started_at)
                        await self._reject(scope, receive, send, 413, "Payload too large (max 64 KB)", path)
                        return

                chunks: list[bytes] = []
                total = 0
                while True:
                    msg = await receive()
                    if msg["type"] == "http.disconnect":
                        return
                    if msg["type"] == "http.request":
                        chunk = msg.get("body", b"")
                        total += len(chunk)
                        if total > MAX_BODY_BYTES:
                            anti_fuzz_guard.record_error(ip, 413, path)
                            record_security_event("payload_too_large")
                            record_http_request(method, path, 413, time.monotonic() - started_at)
                            await self._reject(scope, receive, send, 413, "Payload too large (max 64 KB)", path)
                            return
                        chunks.append(chunk)
                        if not msg.get("more_body", False):
                            break

                body_bytes = b"".join(chunks)
                if b"\x00" in body_bytes or b"\\u0000" in body_bytes.lower():
                    anti_fuzz_guard.record_error(ip, 400, path)
                    record_security_event("nul_byte_blocked")
                    record_http_request(method, path, 400, time.monotonic() - started_at)
                    await self._reject(scope, receive, send, 400, "Invalid null byte in request body", path)
                    return

                sent_once = False

                async def replay_receive() -> Message:
                    nonlocal sent_once
                    if not sent_once:
                        sent_once = True
                        return {"type": "http.request", "body": body_bytes, "more_body": False}
                    return await receive()

                effective_receive = replay_receive

        async def wrapped_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_code = message.get("status", 200)
                record_http_request(method, path, status_code, time.monotonic() - started_at)
                if not is_internal_probe and status_code in FUZZ_SUSPICIOUS_STATUSES:
                    anti_fuzz_guard.record_error(ip, status_code, path)
                message = {
                    **message,
                    "headers": _inject_headers(list(message.get("headers") or ()), path),
                }
            await send(message)

        await self.app(scope, effective_receive, wrapped_send)
