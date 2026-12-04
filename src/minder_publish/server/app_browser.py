"""Isolate owner-authorized HTTP applications from the Publish cabinet."""

from __future__ import annotations

import hashlib
import html
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from minder_publish.errors import PublishError

from .app_deployments import IDENTIFIER
from .config import policy_section
from .content import document_navigation
from .gate_pages import gate_page, password_form, text, unavailable_page
from .http import problem, request_identifier
from .previews import is_preview_request, preview_page
from .publication_links import stable_url


COOKIE = "__Host-mp-app"
FORM_COOKIE = "__Host-mp-app-form"
EXCHANGE_PATH = "/__mp/app/session"
LANDING_PATH = "/__mp/app/landing"
SUBMIT_HANDOFF = "document.getElementById('app-handoff').submit();"
OPEN_ROOT = "location.replace('/');"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
OPEN = re.compile(r"/__mp/apps/([a-f0-9]{32})/open")
SHORT_LINK = re.compile(r"/p/([a-zA-Z0-9][a-zA-Z0-9_-]{0,127})")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"(?:{LABEL}\.)+[a-z]{{2,63}}")
HANDOFF_SECONDS = 60
SESSION_SECONDS = 1800
FORM_SECONDS = 600
HANDOFF_CAP = 64
SESSION_CAP = 128
OPENING_REDIRECT_LIMIT = 5
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
CONDITIONAL_HEADERS = ("range", "if-range", "if-match", "if-none-match", "if-modified-since", "if-unmodified-since")
LOGGER = logging.getLogger(__name__)
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "worker-src 'none'; form-action 'self'"
    ),
}


@dataclass(frozen=True)
class ViewerGrant:
    access: str
    access_version: str | int
    owner_session: str | None = None
    count_opening: bool = False
    statistics_owner_session: str | None = None
    address_name: str | None = None
    address_version: int | None = None


@dataclass(frozen=True)
class OpeningLanding:
    target: str
    redirects_left: int
    expires_at: float


@dataclass(frozen=True)
class AdmissionTicket:
    app_id: str
    grant: ViewerGrant
    expires_at: float
    landing: OpeningLanding | None = None
    bootstrap_expires_at: float | None = None


class BrowserTickets:
    """Short-lived tickets and app-scoped cookies backed only by session digests."""

    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.handoffs = OrderedDict()
        self.sessions = OrderedDict()

    @staticmethod
    def _digest(raw):
        return hashlib.sha256(raw.encode("ascii")).digest() if TOKEN.fullmatch(raw or "") else None

    def _add(self, store, cap, age, app_id, grant, *, landing=None, bootstrap_expires_at=None):
        now = self.clock()
        while store and (next(iter(store.values())).expires_at <= now or len(store) >= cap):
            store.popitem(last=False)
        raw = secrets.token_urlsafe(32)
        store[self._digest(raw)] = AdmissionTicket(app_id, grant, now + age, landing, bootstrap_expires_at)
        return raw

    def issue(self, app_id, grant):
        with self.lock:
            return self._add(self.handoffs, HANDOFF_CAP, HANDOFF_SECONDS, app_id, grant)

    def exchange(self, app_id, raw, *, count_opening=False):
        with self.lock:
            key = self._digest(raw)
            handoff = self.handoffs.get(key)
            if handoff is None or handoff.app_id != app_id or handoff.expires_at <= self.clock():
                return None, None
            del self.handoffs[key]
            deadline = self.clock() + HANDOFF_SECONDS
            landing = (OpeningLanding("/", OPENING_REDIRECT_LIMIT, deadline)
                       if count_opening and handoff.grant.count_opening else None)
            return (
                self._add(self.sessions, SESSION_CAP, SESSION_SECONDS, app_id, handoff.grant,
                          landing=landing, bootstrap_expires_at=deadline),
                handoff.grant,
            )

    def take_bootstrap(self, app_id, raw):
        with self.lock:
            key = self._digest(raw)
            session = self.sessions.get(key)
            if (not session or session.app_id != app_id or session.bootstrap_expires_at is None
                    or session.bootstrap_expires_at <= self.clock()):
                return False
            self.sessions[key] = replace(session, bootstrap_expires_at=None)
            return True

    def claim_landing(self, app_id, raw, target):
        with self.lock:
            key = self._digest(raw)
            session = self.sessions.get(key)
            if not session or session.app_id != app_id or not session.landing:
                return None
            landing = session.landing
            if landing.expires_at <= self.clock() or landing.target != target:
                return None
            self.sessions[key] = replace(session, landing=None)
            return landing

    def continue_landing(self, app_id, raw, landing, target):
        with self.lock:
            key = self._digest(raw)
            session = self.sessions.get(key)
            if session and session.app_id == app_id and landing.expires_at > self.clock():
                self.sessions[key] = replace(session, landing=replace(
                    landing, target=target, redirects_left=landing.redirects_left - 1,
                ))

    def grant(self, app_id, raw):
        with self.lock:
            ticket = self.sessions.get(self._digest(raw))
            if ticket and ticket.app_id == app_id and ticket.expires_at > self.clock():
                return ticket.grant
        return None


def valid_app_domain(domain, control_host, profile=None):
    """Accept the exact control suffix or an operator-selected separate site."""
    if (not isinstance(domain, str) or not isinstance(control_host, str)
            or len(domain) > 218 or not DOMAIN.fullmatch(domain)):
        return False
    if profile is None:
        profile = "wildcard" if domain == control_host else "independent"
    if profile == "wildcard":
        return domain == control_host
    return profile == "independent" and domain.count(".") == 1 and not (
        control_host == domain or control_host.endswith("." + domain)
    )


class AppBrowserGateway:
    """Resolve application links on control and serve authorized app origins.

    Pause and expiry apply to owner and guest browser grants.
    """

    def __init__(self, app, *, domain, control_origin, auth, respond, route, has_route=None, access=None, profile=None,
                 record_opening=None, owner_auto_open=None):
        control = urlsplit(control_origin)
        if (control.scheme != "https" or control.path or control.query or control.fragment or control.username
                or not valid_app_domain(domain, control.hostname, profile)):
            raise ValueError("Use a configured application origin on HTTPS")
        self.app = app
        self.wildcard = domain == control.hostname
        self.authority_suffix = domain + (f":{control.port}" if self.wildcard and control.port is not None else "")
        self.control_origin = control_origin
        self.control_authority = control.netloc.lower()
        self.auth, self.respond, self.route, self.access = auth, respond, route, access
        self.has_route = has_route or route
        self.record_opening = record_opening
        self.owner_auto_open = owner_auto_open or (lambda: auth.config.defaults["owner_auto_open"])
        self.tickets = BrowserTickets()
        self.request_limit = policy_section("app_hosting")["transport"]["request_limit"]
        self.host_pattern = re.compile(r"a-(" + IDENTIFIER.pattern + r")\." + re.escape(self.authority_suffix))

    def _app_origin(self, app_id):
        return f"https://a-{app_id}.{self.authority_suffix}"

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        hosts = [value.decode("latin1").lower() for name, value in scope["headers"] if name.lower() == b"host"]
        if scope["type"] == "websocket":
            if any(self.host_pattern.fullmatch(host) for host in hosts):
                return await send({"type": "websocket.close", "code": 1008})
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        target_app = self.host_pattern.fullmatch(hosts[0]) if len(hosts) == 1 else None
        control = hosts == [self.control_authority]
        owner_open = OPEN.fullmatch(scope["path"]) if control else None
        short_link = SHORT_LINK.fullmatch(scope["path"]) if control and self.access else None
        try:
            if target_app:
                self._check_headers(request)
                response = await self._use(request, target_app[1])
            elif owner_open:
                self._check_headers(request)
                self._document(request)
                response = await self._open(request, owner_open[1])
            elif short_link and (record := await run_in_threadpool(self.access.lookup, short_link[1])):
                self._check_headers(request)
                if not is_preview_request(request):
                    self._document(request)
                response = await self._short(request, record)
            else:
                return await self.app(scope, receive, send)
        except PublishError as error:
            response = await self._failure(request, error, control=control, share_link=bool(short_link))
        if control:
            response.headers.setdefault("X-Request-ID", request_identifier(request.headers.get("x-request-id", "")))
        for name, value in HEADERS.items():
            response.headers.setdefault(name, value)
        return await response(scope, receive, send)

    @staticmethod
    def _check_headers(request):
        for name in ("origin", "cookie", "content-length", "content-type", "sec-fetch-site", "sec-fetch-mode",
                     "sec-fetch-dest", "referer"):
            if len(request.headers.getlist(name)) > 1:
                raise PublishError("ambiguous_header", 400)

    @staticmethod
    def _document(request):
        if (request.headers.get("sec-fetch-mode", "navigate") != "navigate"
                or request.headers.get("sec-fetch-dest", "document") != "document"):
            raise PublishError("app_navigation_required", 403)

    @staticmethod
    def _browser_document(request, *, share_link=False):
        mode = request.headers.get("sec-fetch-mode")
        destination = request.headers.get("sec-fetch-dest")
        if mode is not None or destination is not None:
            return mode == "navigate" and destination in (None, "document")
        return document_navigation(request, allow_unspecified_accept=share_link)

    async def _failure(self, request, error, *, control, share_link):
        crawler = is_preview_request(request)
        if share_link and error.status == 404 and crawler:
            return unavailable_page(self.auth.config, request)
        if (
            error.code == "ambiguous_header" or crawler
            or not self._browser_document(request, share_link=share_link)
        ):
            return problem(error)
        if error.status == 429:
            response = self._page(
                request, "Too many attempts. Try again later.",
                status=429, include_metadata=False, attribution=True,
            )
        else:
            if control:
                await self._principal(request)
            status = 404 if share_link and error.status in (404, 503) else error.status
            response = unavailable_page(self.auth.config, request, control_origin=control, status=status)
        if error.retry_after is not None:
            response.headers["Retry-After"] = str(error.retry_after)
        return response

    async def _principal(self, request):
        if not hasattr(request.state, "principal"):
            request.state.principal = await run_in_threadpool(
                self.auth.session, request.cookies.get(self.auth.config.owner_cookie),
            )
        return request.state.principal

    @staticmethod
    def _prefetch(request):
        return any(purpose in request.headers.get(header, "").lower()
                   for header in ("purpose", "sec-purpose") for purpose in ("prefetch", "prerender"))

    @classmethod
    def _countable(cls, request):
        return (
            not is_preview_request(request)
            and not any(header in request.headers for header in CONDITIONAL_HEADERS)
            and not cls._prefetch(request)
        )

    async def _open(self, request, app_id):
        if request.method != "GET":
            raise PublishError("method_not_allowed", 405)
        principal = await self._principal(request)
        if not principal or not principal.owner:
            if self._browser_document(request):
                return unavailable_page(self.auth.config, request, status=401)
            raise PublishError("authentication_required", 401)
        record = await run_in_threadpool(self.access.lookup_app, app_id) if self.access else {
            "id": app_id, "access": "private", "access_version": 0,
        }
        if not self._available(record):
            raise PublishError("app_unavailable", 503)
        return await self._opening(request, record, principal.id)

    async def _short(self, request, record):
        await run_in_threadpool(self.access.admit_opening, request.client.host if request.client else "unknown")
        if request.method not in ("GET", "HEAD", "POST"):
            raise PublishError("method_not_allowed", 405)
        if record.get("retired"):
            raise PublishError("app_not_found", 404)
        if is_preview_request(request):
            if not await run_in_threadpool(self.access.preview_enabled, record["name"]):
                return Response(status_code=204, headers={"Vary": "User-Agent"})
            config = self.auth.config
            return preview_page(
                config, canonical=stable_url(config.base_url, record["name"]), gate=True, open_label="Open application",
            )
        if not self._available(record):
            raise PublishError("app_unavailable", 503)
        mode = record["access"]
        if mode == "private":
            if request.method == "POST":
                raise PublishError("method_not_allowed", 405)
            principal = await self._principal(request)
            if not principal or not principal.owner:
                return unavailable_page(self.auth.config, request)
            return await self._opening(request, record, principal.id, named=True)
        if mode == "link":
            if request.method == "POST":
                raise PublishError("method_not_allowed", 405)
            return await self._opening(request, record, named=True)
        if mode != "password":
            raise PublishError("app_not_found", 404)
        if not await run_in_threadpool(self.has_route, record["id"]):
            raise PublishError("app_unavailable", 503)
        if request.method == "HEAD":
            return Response(status_code=200)
        nonce = request.cookies.get(FORM_COOKIE)
        if request.method == "GET":
            principal = await self._principal(request)
            if principal and principal.owner and await run_in_threadpool(self.owner_auto_open):
                return await self._opening(request, record, principal.id, named=True)
            return self._password_page(request, record,
                                       nonce if TOKEN.fullmatch(nonce or "") else secrets.token_urlsafe(32))
        if (not TOKEN.fullmatch(nonce or "") or request.headers.get("origin") != self.control_origin
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
            raise PublishError("csrf_rejected", 403)
        values = await self._form(request, ("csrf", "password"), 8192)
        if not self.auth.validate_csrf(self._password_context(record, nonce), values["csrf"]):
            raise PublishError("csrf_rejected", 403)
        verified = await run_in_threadpool(
            self.access.verify_password, record["name"], values["password"], request.client.host if request.client else "unknown",
        )
        if verified is None:
            return self._password_page(request, record, nonce, incorrect=True)
        if (verified["id"] != record["id"] or verified["access_version"] != record["access_version"]
                or verified["address_version"] != record["address_version"]
                or verified["access"] != "password" or not self._available(verified)):
            raise PublishError("app_unavailable", 503)
        return await self._opening(request, verified, named=True)

    @staticmethod
    def _available(record):
        return bool(record and not record.get("retired") and not record.get("paused")
                    and (record.get("expires_at") is None or record["expires_at"] > time.time()))

    @staticmethod
    def _password_context(record, nonce):
        return f'app-password:{record["id"]}:{record["access_version"]}:{record["name"]}:{record["address_version"]}:{nonce}'

    def _password_page(self, request, record, nonce, *, incorrect=False):
        csrf = self.auth.csrf(self._password_context(record, nonce))
        config = self.auth.config
        response = self._page(
            request, "Password-protected",
            password_form(request, csrf, hint=record.get("password_hint"), wrong_password=incorrect),
            status=401 if incorrect else 200,
            canonical=stable_url(config.base_url, record["name"]),
            controls_enabled=True, enhance=True, binary_theme=True, attribution=True,
        )
        response.set_cookie(FORM_COOKIE, nonce, max_age=FORM_SECONDS, secure=True, httponly=True, samesite="lax")
        return response

    def _page(self, request, title, content="", *, status=200, controls_enabled=False, preview_enabled=False, **options):
        return gate_page(
            self.auth.config, request, title, status, content,
            controls_enabled=controls_enabled, preview_enabled=preview_enabled, **options,
        )

    async def _opening(self, request, record, owner_session=None, *, named=False):
        if self._prefetch(request) or is_preview_request(request):
            return Response(status_code=204)
        app_id = record["id"]
        count_opening = self.record_opening is not None and self._countable(request)
        statistics_owner = owner_session
        if count_opening and statistics_owner is None:
            principal = await self._principal(request)
            if principal and principal.owner:
                statistics_owner = principal.id
        grant = ViewerGrant(
            record["access"], record["access_version"], owner_session, count_opening, statistics_owner,
            address_name=record["name"] if named else None,
            address_version=record["address_version"] if named else None,
        )
        if not await self._authorized(app_id, grant) or not await run_in_threadpool(self.route, app_id):
            raise PublishError("app_unavailable", 503)
        if request.method == "HEAD":
            return Response(status_code=200)
        ticket = self.tickets.issue(app_id, grant)
        destination = self._app_origin(app_id)
        return self._page(request, "Loading…", (
            f'<form id="app-handoff" action="{destination}{EXCHANGE_PATH}" method="post">'
            f'<input type="hidden" name="ticket" value="{html.escape(ticket, quote=True)}">'
            f'<noscript><button class="system-action" type="submit">{text(request, "Open")}</button></noscript>'
            '</form>'
        ), attribution=True, form_action=destination, referrer_policy="origin", script=SUBMIT_HANDOFF)

    async def _use(self, request, app_id):
        origin = request.headers.get("origin")
        app_origin = self._app_origin(app_id)
        if request.url.path == EXCHANGE_PATH:
            if request.method != "POST" or origin != self.control_origin:
                raise PublishError("app_handoff_denied", 403)
            self._document(request)
            values = await self._form(request, ("ticket",), 128)
            cookie, grant = self.tickets.exchange(app_id, values["ticket"], count_opening=self._countable(request))
            if not await self._authorized(app_id, grant) or not await run_in_threadpool(self.route, app_id):
                raise PublishError("app_handoff_denied", 403)
            response = RedirectResponse(LANDING_PATH, status_code=303)
            response.set_cookie(COOKIE, cookie, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="lax")
            return response
        if request.url.path == LANDING_PATH:
            if request.method != "GET" or request.url.query:
                raise PublishError("not_found", 404)
            self._document(request)
            cookie = request.cookies.get(COOKIE)
            grant = self.tickets.grant(app_id, cookie)
            if not await self._authorized(app_id, grant) or not self.tickets.take_bootstrap(app_id, cookie):
                raise PublishError("app_handoff_denied", 403)
            # Commit a document on the app origin before navigating to the runner.
            # HTTP redirects alone retain the initiating origin in Fetch Metadata.
            return self._page(request, "Loading…", (
                f'<noscript><a class="system-action" href="/">{text(request, "Open")}</a></noscript>'
            ), attribution=True, include_metadata=False, form_action="'none'", script=OPEN_ROOT)
        if request.url.path == "/__mp" or request.url.path.startswith("/__mp/"):
            raise PublishError("not_found", 404)
        if request.headers.get("service-worker") or request.headers.get("sec-fetch-dest") == "serviceworker":
            raise PublishError("service_workers_disabled", 403)
        cookie = request.cookies.get(COOKIE)
        grant = self.tickets.grant(app_id, cookie)
        if not await self._authorized(app_id, grant):
            raise PublishError("authentication_required", 401)
        if request.method not in ("GET", "HEAD", "POST"):
            raise PublishError("method_not_allowed", 405)
        if origin != app_origin and (origin is not None or request.method == "POST"):
            raise PublishError("csrf_rejected", 403)
        if self.wildcard and request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
            raise PublishError("app_cross_origin_denied", 403)
        target = self._target(request)
        landing = None
        if grant.count_opening and request.method == "GET" and self._countable(request) and document_navigation(request):
            if request.headers.get("sec-fetch-dest", "document") == "document":
                landing = self.tickets.claim_landing(app_id, cookie, target)
        route_ticket = await run_in_threadpool(self.route, app_id)
        if not route_ticket:
            raise PublishError("app_unavailable", 503)
        body = await self._read(request, self.request_limit)
        if request.method in ("GET", "HEAD") and body:
            raise PublishError("unexpected_body", 400)
        if not await self._authorized(app_id, grant):
            raise PublishError("authentication_required", 401)
        status, headers, payload = await run_in_threadpool(
            self.respond, route_ticket, "GET" if request.method == "HEAD" else request.method, target,
            request.headers.get("content-type"), body,
        )
        if not await self._authorized(app_id, grant):
            raise PublishError("authentication_required", 401)
        forwarded = {}
        for key, value in headers.items():
            key = key.lower()
            if key == "content-type" or key == "location" and self._local_redirect(value):
                forwarded[key] = value
        if request.method == "HEAD":
            forwarded["content-length"] = str(len(payload))
        if landing:
            await self._finish_landing(app_id, cookie, grant, landing, status, forwarded)
        return Response(payload if request.method != "HEAD" else b"", status_code=status, headers=forwarded)

    async def _finish_landing(self, app_id, cookie, grant, landing, status, headers):
        location = headers.get("location")
        if status in REDIRECT_STATUSES and location and landing.redirects_left:
            destination = location.split("#", 1)[0]
            if destination != landing.target:
                self.tickets.continue_landing(app_id, cookie, landing, destination)
        media = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if status == 200 and media in ("text/html", "application/xhtml+xml"):
            try:
                await run_in_threadpool(self.record_opening, app_id, grant)
            except sqlite3.Error:
                LOGGER.exception("Could not record application opening", extra={"app_id": app_id})

    async def _authorized(self, app_id, grant):
        if grant is None:
            return False
        if self.access:
            if grant.owner_session is None:
                return await run_in_threadpool(
                    self.access.recheck, app_id, grant.access_version, access=grant.access,
                    name=grant.address_name, address_version=grant.address_version,
                )
            if grant.address_name is None:
                record = await run_in_threadpool(self.access.lookup_app, app_id)
            else:
                record = await run_in_threadpool(self.access.lookup, grant.address_name)
            if (not self._available(record) or record["id"] != app_id or record["access"] != grant.access
                    or record["access_version"] != grant.access_version
                    or (grant.address_name is not None and record["address_version"] != grant.address_version)):
                return False
        return bool(grant.owner_session and await run_in_threadpool(self.auth.subject_active, "owner", grant.owner_session, {}))

    async def _form(self, request, names, limit):
        if request.headers.get("content-type") != "application/x-www-form-urlencoded":
            raise PublishError("invalid_app_form", 400)
        encoded = await self._read(request, limit)
        try:
            values = parse_qs(encoded.decode("ascii"), strict_parsing=True, max_num_fields=len(names),
                              keep_blank_values=True, errors="strict")
        except (UnicodeError, ValueError):
            raise PublishError("invalid_app_form", 400) from None
        if set(values) != set(names) or any(len(values[name]) != 1 for name in names):
            raise PublishError("invalid_app_form", 400)
        return {name: values[name][0] for name in names}

    @staticmethod
    def _target(request):
        try:
            path = request.scope["raw_path"].decode("ascii")
            query = request.scope.get("query_string", b"").decode("ascii")
        except (KeyError, UnicodeError):
            raise PublishError("invalid_app_request_target", 400) from None
        if not AppBrowserGateway._local_redirect(path) or not all(32 < ord(c) < 127 for c in query) or len(query) > 8192:
            raise PublishError("invalid_app_request_target", 400)
        return path + ("?" + query if query else "")

    @staticmethod
    def _local_redirect(value):
        return (
            value.startswith("/") and not value.startswith("//") and "\\" not in value
            and all(32 < ord(c) < 127 for c in value) and not re.match(r"/%(?:2f|5c)", value, re.IGNORECASE)
        )

    @staticmethod
    async def _read(request, limit):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise PublishError("body_too_large", 413, limit=limit)
            body.extend(chunk)
        return bytes(body)
