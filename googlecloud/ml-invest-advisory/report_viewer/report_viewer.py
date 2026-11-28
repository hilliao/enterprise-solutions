#!/usr/bin/env python3
"""
Report Viewer (beta): a web UI that shows the HTML portfolio reports in Cloud Storage in tabs.

Purpose:
  The report pipeline (portfolio_reports/ollama_report_pipeline/run-market-hours.sh) uploads the HTML reports to
  gs://$GCS_BUCKET/$GCS_PREFIX<portfolio>/, one folder per portfolio. This server shows them in one page: a tab per portfolio, a sub-tab per report
  (see report_catalog.py), each with a link to its authenticated storage.cloud.google.com URL.

Security model:
  - Visitors sign in with their Google account (google_sign_in.py). The server calls Cloud Storage with that
    visitor's own access token (cloud_storage.py) and has no credentials of its own, so Cloud Storage IAM decides
    access, the same check storage.cloud.google.com makes:
        not signed in (e.g. a private window)       -> 401, with a "Sign in with Google" prompt
        signed in, account has no access to bucket  -> 403 from Cloud Storage
        signed in, account can read the bucket      -> the reports
  - The page itself (/) holds no report data and is public; /api/reports and /reports/* need a session.
  - The server can't start without an OAuth client, so it never runs unauthenticated.
  - Reports are served with a restrictive Content-Security-Policy (no scripts, no outbound requests) into a
    sandboxed iframe.

Routes:
  GET  /                            the tab UI (static/index.html)
  GET  /favicon.svg                 the browser-tab icon (static/favicon.svg)
  GET  /api/reports                 JSON: signed-in user and the reports grouped into tabs
  GET  /api/debug                   JSON for the page's "Stats for nerds" panel: build, server, network and session
                                    details (signed-in users only; see debug_info)
  GET  /reports/<portfolio>/<file>  one report's HTML
  HEAD                              the same as GET without the body, except /auth/* (405: signing in has side effects)
Every response carries the version in the VERSION file twice: Server: ReportViewer/<version>, and
X-Report-Viewer-Version: <version>, which a reverse proxy such as nginx passes through (it replaces Server).
  GET  /auth/login                  starts Google sign-in; ?popup=1 for a popup window, whose callback page tells
                                    the viewer's tabs (BroadcastChannel) and closes instead of redirecting
  GET  /auth/callback               Google's redirect back (the OAuth client's authorized redirect URI)
  POST /auth/logout                 ends the session and revokes its token

Requirements:
  Python 3.10+, standard library only (no pip install). An OAuth 2.0 "Web application" client; see README.md.

Configuration (environment variables):
  OAUTH_CLIENT_FILE   OAuth client JSON downloaded from the Google Cloud console, or else
  OAUTH_CLIENT_ID / OAUTH_CLIENT_SECRET, or else the file google_sign_in.DEFAULT_OAUTH_CLIENT_FILE
  (/home/hil/Encfs/confidential/secrets/client_secret_603410815034-....json)
  PUBLIC_BASE_URL     optional; pins the one address sign-in works at. Unset (the default), sign-in works at
                      whatever address the browser used: the Host header (or X-Forwarded-Host from a reverse
                      proxy), with https when X-Forwarded-Proto is https. Either way, <address>/auth/callback must be
                      an authorized redirect URI of the OAuth client; Google allows plain http only for localhost.
  GCS_BUCKET          default hil-financial-services-smart-invest
  GCS_PREFIX          default reports/
  HOST                listen address, default 0.0.0.0 (all interfaces); 127.0.0.1 for this machine only
  PORT                listen port; unset: port 80, or 8080 if 80 can't be bound
  Shown in the "Stats for nerds" panel only, all optional:
  REPORT_VIEWER_COMMIT, REPORT_VIEWER_BUILD_TIME  set by the Dockerfile from its build args; from source, the commit
                      comes from git (with -dirty for uncommitted changes in this folder)
  IMAGE_DIGEST        the image's repo digest, e.g. passed by docker run (it only exists after the push)
  DEPLOYED_AT         when the container was deployed, e.g. $(date -u +%Y-%m-%dT%H:%M:%SZ) on docker run

Usage:
  python3 report_viewer.py                                   # OAuth client from the default file
  OAUTH_CLIENT_FILE=/path/to/client_secret.json python3 report_viewer.py
  python3 -m unittest -v test_report_viewer.py
"""
import base64
import hashlib
import http.cookies
import ipaddress
import json
import os
import platform
import re
import socket
import subprocess  # nosec B404: only runs git with fixed arguments (local_git_commit)
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cloud_storage import CloudStorage, CloudStorageError
from google_sign_in import REDIRECT_PATH, GoogleSignIn, OAuthClient, SessionStore, SignedInUser, SignInError
from report_catalog import group_reports, is_safe_report_path

HERE = Path(__file__).resolve().parent
INDEX_HTML = HERE / 'static' / 'index.html'
# The release version, e.g. 1.0.2: one line, bumped with each image tag. Sent in every response's Server header.
VERSION_FILE = HERE / 'VERSION'
# A reverse proxy such as nginx replaces the Server header with its own, so the version also travels in this one.
VERSION_HEADER = 'X-Report-Viewer-Version'
# The browser-tab icon. Public like the page; an SVG, so it gets a CSP that blocks any script in it.
FAVICON_SVG = INDEX_HTML.with_name('favicon.svg')
FAVICON_CSP = "default-src 'none'; style-src 'unsafe-inline'"
SESSION_COOKIE = 'report_viewer_session'
SIGN_IN_STATE_COOKIE = 'report_viewer_sign_in_state'
# Set by /auth/login?popup=1 to that sign-in's state, so its callback answers with SIGNED_IN_POPUP_PAGE instead of
# a redirect. Holding the state ties the flag to one sign-in, not to every sign-in of the browser.
SIGN_IN_POPUP_COOKIE = 'report_viewer_sign_in_popup'
# A popup sign-in tells the viewer's tabs on this BroadcastChannel that the browser now has a session. Google's sign-in
# pages send Cross-Origin-Opener-Policy, which cuts the popup off from window.opener, so postMessage isn't an option.
SIGN_IN_CHANNEL = 'report-viewer-sign-in'
# The pages the viewer's iframe shows when the session has ended carry this <meta> name; the page then shows its own
# sign-in card instead of a sign-in link inside the report frame.
SIGN_IN_REQUIRED_META = 'report-viewer-sign-in-required'

# Browser hardening for every response; the page and the reports add their own Content-Security-Policy.
COMMON_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',  # links leaving a report don't reveal report names
}
# The page's only script is its inline <script>, allowed by its SHA-256 hash (see index_csp), so injected markup
# can't run scripts.
INDEX_CSP_TEMPLATE = ("default-src 'self'; script-src {script_hashes}; style-src 'unsafe-inline'; frame-src 'self'; "
                      "form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
# The pandoc reports are static: inline CSS only; no scripts, fetches, forms or remote images; framed only by the
# viewer. Reports contain LLM output and news text, and pandoc passes raw HTML through, so this is what keeps
# injected markup inert.
REPORT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; "
              "frame-ancestors 'self'; base-uri 'none'")
# Sent over HTTPS only (an https:// PUBLIC_BASE_URL, or X-Forwarded-Proto: https from the proxy): browsers then
# refuse plain HTTP to this host for a year.
HSTS = 'max-age=31536000'
# A Host or X-Forwarded-Host value the viewer accepts: a DNS name, IPv4 or [IPv6] address, with an optional port.
SAFE_HOST = re.compile(r'^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$')
# Seconds a connection may sit idle or send a request slowly before it is closed. Without it, a client that never
# finishes its request (slowloris) holds a server thread forever.
REQUEST_TIMEOUT_SECONDS = 30
_SCRIPT = re.compile(rb'<script>(.*?)</script>', re.DOTALL)
# Header values a trusted proxy may send for the debug panel (X-Forwarded-TLS, X-Proxy-Software); others are dropped.
_SAFE_TLS = re.compile(r'^[A-Za-z0-9.]{1,16}$')
_SAFE_SOFTWARE = re.compile(r'^[A-Za-z0-9./ ()_-]{1,40}$')


def read_version() -> str:
    """The version in VERSION_FILE, or 'dev' if it is missing or empty."""
    try:
        return VERSION_FILE.read_text(encoding='utf-8').strip() or 'dev'
    except OSError:
        return 'dev'


VERSION = read_version()


def local_git_commit() -> str:
    """This folder's short git commit, with -dirty if it has uncommitted changes; '' without git (e.g. the image)."""
    def git(*args: str) -> str:
        return subprocess.run(['git', *args], cwd=HERE, capture_output=True, text=True, timeout=5,  # nosec B603 B607
                              check=True).stdout.strip()
    try:
        commit = git('rev-parse', '--short', 'HEAD')
        return commit + ('-dirty' if git('status', '--porcelain', '--', '.') else '') if commit else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def iso_utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def is_trusted_proxy(address: str) -> bool:
    """
    True for a loopback or private address: nginx on the same host, reaching the container through Docker's bridge.
    Only the debug panel reads the headers such a peer adds (X-Real-IP, X-Forwarded-TLS, ...); no access decision does,
    so a forged value can at worst mislabel the visitor's own panel.
    """
    try:
        return ipaddress.ip_address(address).is_private
    except ValueError:
        return False


def valid_ip(value: str) -> str | None:
    """value as a normalized IP address, or None if it isn't one."""
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


@dataclass(frozen=True)
class ServerInfo:
    """Build and deployment details for the debug panel, read once at startup (see the module docstring)."""
    version: str
    commit: str
    build_time: str
    image_digest: str
    deployed_at: str
    hostname: str
    started_at: float

    @classmethod
    def from_env(cls) -> 'ServerInfo':
        return cls(version=VERSION,
                   commit=os.environ.get('REPORT_VIEWER_COMMIT', '') or local_git_commit() or 'unknown',
                   build_time=os.environ.get('REPORT_VIEWER_BUILD_TIME', ''),
                   image_digest=os.environ.get('IMAGE_DIGEST', ''),
                   deployed_at=os.environ.get('DEPLOYED_AT', ''),
                   hostname=socket.gethostname(),
                   started_at=time.time())


def script_hashes(page: bytes) -> str:
    """The CSP source list of the SHA-256 hashes of every inline <script> in page, or 'none' if it has none."""
    hashes = [f"'sha256-{base64.b64encode(hashlib.sha256(script).digest()).decode()}'"
              for script in _SCRIPT.findall(page)]
    return ' '.join(hashes) or "'none'"


def index_csp(page: bytes) -> str:
    """INDEX_CSP_TEMPLATE with the SHA-256 hash of every inline <script> in page."""
    return INDEX_CSP_TEMPLATE.format(script_hashes=script_hashes(page))


# The script of the page a popup sign-in ends on: it tells the viewer's tabs (SIGN_IN_CHANNEL) and closes the popup.
# It is fixed text, so the CSP can allow it by hash; the page's only variable part, the email, is escaped HTML.
SIGNED_IN_POPUP_SCRIPT = (
    "<script>try { new BroadcastChannel('" + SIGN_IN_CHANNEL + "').postMessage('signed-in'); } "
    "catch (error) { /* no BroadcastChannel: the viewer rechecks when its tab regains focus */ }\n"
    "window.close();</script>")
SIGNED_IN_POPUP_CSP = (f"default-src 'none'; script-src {script_hashes(SIGNED_IN_POPUP_SCRIPT.encode())}; "
                       "style-src 'unsafe-inline'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")


@dataclass(frozen=True)
class Config:
    bucket: str
    prefix: str
    host: str
    ports: tuple[int, ...]
    public_base_url: str | None  # None: the address of each request

    @classmethod
    def from_env(cls) -> 'Config':
        return cls(
            bucket=os.environ.get('GCS_BUCKET', 'hil-financial-services-smart-invest'),
            prefix=os.environ.get('GCS_PREFIX', 'reports/'),
            host=os.environ.get('HOST', '0.0.0.0'),
            # Port 80 needs root or CAP_NET_BIND_SERVICE on Linux; see README.md.
            ports=(int(os.environ['PORT']),) if os.environ.get('PORT') else (80, 8080),
            public_base_url=os.environ.get('PUBLIC_BASE_URL', '').rstrip('/') or None,
        )


@dataclass
class App:
    """What the request handler needs; set on ReportViewerHandler.app before serving."""
    bucket: str
    prefix: str
    public_base_url: str | None  # None: the address of each request (see ReportViewerHandler._base_url)
    storage: CloudStorage
    sign_in: GoogleSignIn
    sessions: SessionStore
    info: ServerInfo = field(default_factory=ServerInfo.from_env)


class ReportViewerHandler(BaseHTTPRequestHandler):
    app: App = None
    server_version = f'ReportViewer/{VERSION}'
    timeout = REQUEST_TIMEOUT_SECONDS  # socket timeout of each connection (BaseHTTPRequestHandler)
    _head_only = False  # True while answering a HEAD request: headers (with the GET's Content-Length) but no body

    def version_string(self) -> str:
        """The Server header of every response, including to visitors who aren't signed in: ReportViewer/<version>."""
        return self.server_version

    def send_response(self, code, message=None):
        """
        Also sends X-Report-Viewer-Version on every response, error pages included. Behind nginx the Server header is
        nginx's own (it replaces the app's), so this is the header that still shows the version to every visitor.
        """
        super().send_response(code, message)
        self.send_header(VERSION_HEADER, VERSION)

    # ---- routing ---------------------------------------------------------------------------------------------

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path in ('/', '/index.html'):
            page = INDEX_HTML.read_bytes()
            self._send(HTTPStatus.OK, 'text/html; charset=utf-8', page, {'Content-Security-Policy': index_csp(page)})
        elif url.path == '/favicon.svg':
            self._send(HTTPStatus.OK, 'image/svg+xml', FAVICON_SVG.read_bytes(), {'Content-Security-Policy': FAVICON_CSP})
        elif url.path == '/api/reports':
            self._get_report_list()
        elif url.path == '/api/debug':
            self._get_debug_info()
        elif url.path.startswith('/reports/'):
            self._get_report(urllib.parse.unquote(url.path.removeprefix('/reports/')))
        elif url.path == '/auth/login':
            self._start_sign_in(popup=urllib.parse.parse_qs(url.query).get('popup') == ['1'])
        elif url.path == REDIRECT_PATH:
            self._finish_sign_in(urllib.parse.parse_qs(url.query))
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {'error': f'Not found: {url.path}'})

    def do_HEAD(self):
        """GET without the body (for curl -I, uptime monitors). Sign-in routes refuse it, as they start sign-ins."""
        if urllib.parse.urlsplit(self.path).path.startswith('/auth/'):
            self._send(HTTPStatus.METHOD_NOT_ALLOWED, 'application/json',
                       json.dumps({'error': 'Use GET or POST for /auth/*'}).encode(), {'Allow': 'GET, POST'})
            return
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path == '/auth/logout':
            self._sign_out()
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {'error': 'Not found'})

    # ---- reports (signed-in users only) ----------------------------------------------------------------------

    def _get_report_list(self):
        user = self._signed_in_user()
        if not user:
            self._send_json(HTTPStatus.UNAUTHORIZED,
                            {'error': 'Sign in with Google to view the reports.', 'sign_in_url': '/auth/login'})
            return
        try:
            objects = self.app.storage.list_html_objects(user.access_token)
        except CloudStorageError as error:
            self._send_storage_error_json(error, user)
            return
        self._send_json(HTTPStatus.OK, {'bucket': self.app.bucket, 'prefix': self.app.prefix, 'user': user.email,
                                        'groups': group_reports(objects, self.app.bucket, self.app.prefix)})

    def _get_report(self, path: str):
        """path is <portfolio>/<file>.html under the bucket prefix."""
        user = self._signed_in_user()
        if not user:
            self._send_message_page(HTTPStatus.UNAUTHORIZED, 'Sign in required',
                                    'Your session has ended or you are not signed in.', sign_in_link=True)
            return
        if not is_safe_report_path(path):
            self._send_message_page(HTTPStatus.BAD_REQUEST, 'Invalid report name', path)
            return
        try:
            content = self.app.storage.download(path, user.access_token)
        except CloudStorageError as error:
            status, message = self._storage_error_message(error, user)
            self._send_message_page(status, 'Report unavailable', message,
                                    sign_in_link=status == HTTPStatus.UNAUTHORIZED)
            return
        self._send(HTTPStatus.OK, 'text/html; charset=utf-8', content, {'Content-Security-Policy': REPORT_CSP})

    # ---- debug panel (signed-in users only) ------------------------------------------------------------------

    def _get_debug_info(self):
        user = self._signed_in_user()
        if not user:
            self._send_json(HTTPStatus.UNAUTHORIZED, {'error': 'Sign in with Google to see the debug information.',
                                                      'sign_in_url': '/auth/login'})
            return
        self._send_json(HTTPStatus.OK, self.debug_info(user))

    def debug_info(self, user: SignedInUser) -> dict:
        """
        What the "Stats for nerds" panel shows. Never secrets: no tokens, cookies or OAuth client details. With nginx
        in front (a trusted peer, see is_trusted_proxy), its headers give the client's IP (X-Real-IP), the TLS
        version (X-Forwarded-TLS) and its own name (X-Proxy-Software); see README.md.
        """
        info = self.app.info
        proxy = self._proxy_header
        client_ip = valid_ip(proxy('X-Real-IP'))
        tls = proxy('X-Forwarded-TLS')
        software = proxy('X-Proxy-Software')
        behind_proxy = any(proxy(name) for name in ('X-Real-IP', 'X-Forwarded-Host', 'X-Forwarded-Proto',
                                                    'X-Proxy-Software'))
        return {
            'build': {'version': info.version, 'commit': info.commit, 'build_time': info.build_time},
            'deployment': {'image_digest': info.image_digest, 'deployed_at': info.deployed_at,
                           'server_started': iso_utc(info.started_at), 'server_time': iso_utc(time.time())},
            'server': {'software': f'Python {platform.python_version()} http.server',
                       'proxy': (software if _SAFE_SOFTWARE.match(software) else 'reverse proxy') if behind_proxy
                                else 'none',
                       'hostname': info.hostname},
            'client': {'ip': client_ip or self.client_address[0],
                       'ip_source': 'X-Real-IP' if client_ip else 'TCP peer'},
            'request': {'address': self._base_url() or '', 'tls': tls if _SAFE_TLS.match(tls) else ''},
            'storage': f'gs://{self.app.bucket}/{self.app.prefix}',
            'session': {'user': user.email, 'expires_at': iso_utc(user.expires_at)},
        }

    def _proxy_header(self, name: str) -> str:
        """First value of header name when the request comes from a trusted proxy (is_trusted_proxy); else ''."""
        return self._first_header_value(name) if is_trusted_proxy(self.client_address[0]) else ''

    def _send_storage_error_json(self, error: CloudStorageError, user: SignedInUser):
        status, message = self._storage_error_message(error, user)
        self._send_json(status, {'error': message, 'user': user.email,
                                 **({'sign_in_url': '/auth/login'} if status == HTTPStatus.UNAUTHORIZED else {})})

    def _storage_error_message(self, error: CloudStorageError, user: SignedInUser) -> tuple[int, str]:
        """Maps a Cloud Storage failure to the status and message shown to the user."""
        location = f'gs://{self.app.bucket}/{self.app.prefix}'
        if error.status == HTTPStatus.UNAUTHORIZED:  # token revoked or expired early
            self.app.sessions.delete(self._cookie(SESSION_COOKIE))
            return HTTPStatus.UNAUTHORIZED, 'Your Google session is no longer valid. Sign in again.'
        if error.status == HTTPStatus.FORBIDDEN:
            return HTTPStatus.FORBIDDEN, f'{user.email} has no read access to {location}.'
        if error.status == HTTPStatus.NOT_FOUND:
            return HTTPStatus.NOT_FOUND, f'Not found in {location}.'
        self.log_error('Cloud Storage error: %s', error)
        return HTTPStatus.BAD_GATEWAY, f'Cloud Storage error: {error}'

    # ---- Google sign-in --------------------------------------------------------------------------------------

    def _base_url(self) -> str | None:
        """
        The address the browser used, e.g. https://services.example: PUBLIC_BASE_URL when set, else the request's
        X-Forwarded-Host or Host, with the scheme from X-Forwarded-Proto (http without it). None for a malformed host.
        A forged header can't redirect a sign-in elsewhere: Google only returns to authorized redirect URIs, and the
        sign-in's state cookie stays on the host the browser really used.
        """
        if self.app.public_base_url:
            return self.app.public_base_url
        host = self._first_header_value('X-Forwarded-Host') or self.headers.get('Host', '').strip()
        if not SAFE_HOST.match(host):
            return None
        scheme = 'https' if self._first_header_value('X-Forwarded-Proto').lower() == 'https' else 'http'
        return f'{scheme}://{host}'

    def _first_header_value(self, name: str) -> str:
        """First entry of a comma-separated header such as X-Forwarded-Host (one per proxy hop); '' if absent."""
        return self.headers.get(name, '').split(',')[0].strip()

    def _is_https(self) -> bool:
        return (self._base_url() or '').startswith('https://')

    def _start_sign_in(self, popup: bool = False):
        """popup: the sign-in runs in a popup window (/auth/login?popup=1); see SIGN_IN_POPUP_COOKIE."""
        base_url = self._base_url()
        if base_url is None:
            self._send_message_page(HTTPStatus.BAD_REQUEST, 'Sign-in failed', 'The request has no valid Host header.')
            return
        # With PUBLIC_BASE_URL set, the state cookie must land on that host, where Google's redirect returns.
        public_host = urllib.parse.urlsplit(base_url).netloc
        if self.app.public_base_url and self.headers.get('Host', '') != public_host:
            self._send_message_page(
                HTTPStatus.BAD_REQUEST, 'Open the viewer at its sign-in address',
                f'Google sign-in only works at {base_url} (PUBLIC_BASE_URL). Open that address, or unset '
                'PUBLIC_BASE_URL to allow any address.', link=(base_url + '/', 'Open the viewer'))
            return
        consent_url, state = self.app.sign_in.start(redirect_uri=base_url + REDIRECT_PATH)
        cookies = [self._cookie_header(SIGN_IN_STATE_COOKIE, state, path='/auth', max_age=10 * 60)]
        if popup:
            cookies.append(self._cookie_header(SIGN_IN_POPUP_COOKIE, state, path='/auth', max_age=10 * 60))
        self._redirect(consent_url, cookies=cookies)

    def _finish_sign_in(self, query: dict[str, list[str]]):
        query_state = query.get('state', [''])[0]
        popup = bool(query_state) and self._cookie(SIGN_IN_POPUP_COOKIE) == query_state
        clear_state = [self._cookie_header(SIGN_IN_STATE_COOKIE, '', path='/auth', max_age=0),
                       self._cookie_header(SIGN_IN_POPUP_COOKIE, '', path='/auth', max_age=0)]
        # In a popup, "Sign in with Google" on an error page starts another popup sign-in in the same window.
        retry_link = ('/auth/login?popup=1' if popup else '/auth/login', 'Sign in with Google')
        if 'error' in query:  # e.g. access_denied when the user cancels
            self._send_message_page(HTTPStatus.UNAUTHORIZED, 'Sign-in cancelled',
                                    f'Google returned: {query["error"][0]}', link=retry_link, cookies=clear_state)
            return
        try:
            user = self.app.sign_in.finish(query_state=query_state,
                                           cookie_state=self._cookie(SIGN_IN_STATE_COOKIE),
                                           code=query.get('code', [''])[0])
        except SignInError as error:
            self._send_message_page(HTTPStatus.BAD_REQUEST, 'Sign-in failed', str(error), link=retry_link,
                                    cookies=clear_state)
            return
        self.app.sessions.delete(self._cookie(SESSION_COOKIE))  # never reuse a session ID across sign-ins
        session_id = self.app.sessions.create(user)
        self.log_message('signed in: %s', user.email)
        cookies = [*clear_state, self._cookie_header(SESSION_COOKIE, session_id)]
        if popup:
            self._send_signed_in_popup_page(user.email, cookies)
        else:
            self._redirect('/', cookies=cookies)

    def _send_signed_in_popup_page(self, email: str, cookies: list[str]):
        """The page a popup sign-in ends on: it sets the session cookie, tells the viewer's tabs and closes itself."""
        body = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Signed in</title>'
                '<meta name="viewport" content="width=device-width, initial-scale=1"><style>'
                'body{font:15px/1.5 system-ui,sans-serif;margin:48px auto;max-width:36em;padding:0 16px;'
                'color:#1d2330;background:#fff}a{color:#1a5fb4}'
                '@media (prefers-color-scheme:dark){body{color:#e4e7ec;background:#1c2027}a{color:#7fb0ff}}'
                f'</style></head><body><h1>Signed in</h1><p>Signed in as {escape(email)}. This window closes by '
                'itself; if it stays open, close it and go back to the viewer.</p>'
                f'<p><a href="/">Open the viewer in this window instead</a></p>{SIGNED_IN_POPUP_SCRIPT}</body></html>')
        self._send(HTTPStatus.OK, 'text/html; charset=utf-8', body.encode(),
                   {'Content-Security-Policy': SIGNED_IN_POPUP_CSP}, cookies)

    def _sign_out(self):
        # SameSite=Lax keeps the session cookie off cross-site POSTs, so other sites can't sign the user out.
        user = self.app.sessions.delete(self._cookie(SESSION_COOKIE))
        if user:
            self.app.sign_in.revoke(user.access_token)
        self._redirect('/', status=HTTPStatus.SEE_OTHER,
                       cookies=[self._cookie_header(SESSION_COOKIE, '', max_age=0)])

    def _signed_in_user(self) -> SignedInUser | None:
        return self.app.sessions.get(self._cookie(SESSION_COOKIE))

    # ---- cookies and responses -------------------------------------------------------------------------------

    def _cookie(self, name: str) -> str | None:
        cookies = http.cookies.SimpleCookie()
        try:
            cookies.load(self.headers.get('Cookie', ''))
        except http.cookies.CookieError:
            return None
        return cookies[name].value if name in cookies else None

    def _cookie_header(self, name: str, value: str, path: str = '/', max_age: int | None = None) -> str:
        attributes = [f'{name}={value}', f'Path={path}', 'HttpOnly', 'SameSite=Lax']
        if max_age is not None:
            attributes.append(f'Max-Age={max_age}')
        if self._is_https():
            attributes.append('Secure')
        return '; '.join(attributes)

    def _redirect(self, location: str, status: int = HTTPStatus.FOUND, cookies: list[str] = ()):
        self.send_response(status)
        self.send_header('Location', location)
        for cookie in cookies:
            self.send_header('Set-Cookie', cookie)
        self._send_common_headers()
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _send_message_page(self, status: int, title: str, message: str, sign_in_link: bool = False,
                           link: tuple[str, str] | None = None, cookies: list[str] = ()):
        """A small HTML page for errors; it may show inside the viewer's iframe, so links target the top window."""
        if sign_in_link:
            link = ('/auth/login', 'Sign in with Google')
        link_html = f'<p><a href="{escape(link[0])}" target="_top">{escape(link[1])}</a></p>' if link else ''
        # Lets the viewer page tell a frame whose session ended from a report, and show its own sign-in card.
        marker = f'<meta name="{SIGN_IN_REQUIRED_META}">' if status == HTTPStatus.UNAUTHORIZED else ''
        body = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">{marker}<title>{escape(title)}</title>'
                '<meta name="viewport" content="width=device-width, initial-scale=1"><style>'
                'body{font:15px/1.5 system-ui,sans-serif;margin:48px auto;max-width:36em;padding:0 16px;'
                'color:#1d2330;background:#fff}a{color:#1a5fb4}'
                '@media (prefers-color-scheme:dark){body{color:#e4e7ec;background:#1c2027}a{color:#7fb0ff}}'
                f'</style></head><body><h1>{escape(title)}</h1><p>{escape(message)}</p>{link_html}</body></html>')
        self._send(status, 'text/html; charset=utf-8', body.encode(), {'Content-Security-Policy': REPORT_CSP},
                   cookies)

    def _send_common_headers(self):
        for name, value in COMMON_HEADERS.items():
            self.send_header(name, value)
        if self._is_https():
            self.send_header('Strict-Transport-Security', HSTS)

    def _send_json(self, status: int, payload: dict):
        self._send(status, 'application/json', json.dumps(payload).encode())

    def _send(self, status: int, content_type: str, body: bytes, headers: dict | None = None,
              cookies: list[str] = ()):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self._send_common_headers()
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        for cookie in cookies:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        if not self._head_only:
            self.wfile.write(body)


def bind_server(host: str, ports: tuple[int, ...]) -> ThreadingHTTPServer:
    """A server bound to the first of ports that can be bound; raises the last port's OSError if none can."""
    for index, port in enumerate(ports):
        try:
            return ThreadingHTTPServer((host, port), ReportViewerHandler)
        except OSError as error:  # PermissionError for a privileged port, EADDRINUSE if it's taken
            if index == len(ports) - 1:
                raise
            print(f'Cannot listen on {host}:{port} ({error.strerror}); trying port {ports[index + 1]}',
                  file=sys.stderr)
    raise ValueError('no port to bind')


def main():
    config = Config.from_env()
    try:
        oauth_client = OAuthClient.from_env()
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f'ERROR: {error}. The viewer only runs with Google sign-in.')
    try:
        server = bind_server(config.host, config.ports)
    except OSError as error:
        sys.exit(f'ERROR: cannot listen on {config.host}:{config.ports[-1]} ({error.strerror}). Stop the process '
                 'using it (`ss -ltnp | grep <port>`) or pick another one with PORT=<port>.')

    port = server.server_address[1]
    ReportViewerHandler.app = App(
        bucket=config.bucket, prefix=config.prefix, public_base_url=config.public_base_url,
        storage=CloudStorage(config.bucket, config.prefix), sign_in=GoogleSignIn(oauth_client),
        sessions=SessionStore())

    local_url = f'http://localhost{"" if port == 80 else f":{port}"}'
    open_url = config.public_base_url or local_url
    redirect_uris = (f'{config.public_base_url}{REDIRECT_PATH}' if config.public_base_url else
                     f'<address in the browser>{REDIRECT_PATH}, e.g. {local_url}{REDIRECT_PATH}')
    info = ReportViewerHandler.app.info
    print(f'Report Viewer {info.version} ({info.commit}) for gs://{config.bucket}/{config.prefix}<portfolio>/*.html\n'
          f'  listening on {config.host}:{port}; open {open_url}/\n'
          f'  OAuth redirect URI (must be authorized on the client): {redirect_uris}',
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
