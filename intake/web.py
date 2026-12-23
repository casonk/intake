"""Serve generated intake reports over localhost HTTP."""

from __future__ import annotations

import contextlib
import hmac
import ipaddress
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _portfolio_site():
    """Where the portfolio theme files come from (resolved per request, so a new link is seen)."""
    from intake.portfolio import site

    here = Path(__file__).resolve()
    return site.resolve(here.parents[1], vendored=here.parent / "portfolio")


def _is_loopback_bind(host: str) -> bool:
    from intake.portfolio import site

    return site.is_loopback_name(site.host_name(host))


# Fixed whitelist of packaged scripts (no path is ever built from the request).
_STATIC_ASSETS = {
    "/_vendor/marked.min.js": "vendor/marked/marked.min.js",
    "/_vendor/purify.min.js": "vendor/dompurify/purify.min.js",
    "/_vendor/render-md.js": "render-md.js",
    "/_vendor/upload.js": "upload.js",
}
CHROME_TAG = b'<script src="/_portfolio/chrome.js" defer></script>'
BENCHMARK_HEADER = "X-Tachometer-Safe-Mutation"
BENCHMARK_HEADER_VALUE = "synthetic-v1"
BENCHMARK_PATH = "/api/benchmark/mail-review"


class _Server(ThreadingHTTPServer):
    # The default backlog of 5 is smaller than the upload page's 10 simultaneous files.
    request_queue_size = 32


def with_chrome(document: bytes) -> bytes:
    """Add the portfolio top bar script to a generated report page, which may predate it."""
    if CHROME_TAG in document:
        return document
    lowered = document.lower()
    at = lowered.find(b"</head>")
    return document[:at] + CHROME_TAG + document[at:] if at >= 0 else CHROME_TAG + document


class _ReportHandler(SimpleHTTPRequestHandler):
    """Static file handler that prefers the generated HTML report as the root page."""

    def __init__(
        self,
        *args,
        directory: str,
        index_name: str = "intake-report.html",
        enforce_host: bool = True,
        mail_app=None,
        upload_app=None,
        **kwargs,
    ):
        self._index_name = index_name
        self._enforce_host = enforce_host
        self._mail_app = mail_app
        self._upload_app = upload_app
        super().__init__(*args, directory=directory, **kwargs)

    def _host_refused(self) -> bool:
        """DNS-rebinding guard: answer 403 unless Host is loopback or a name this site has.

        A page on an attacker's hostname that resolves to this machine could otherwise read the
        generated reports (receipts, spending) as "same origin". The header is not echoed.
        """
        if not self._enforce_host or _portfolio_site().host_allowed(self.headers.get("Host", "")):
            return False
        self.send_error(403, "Forbidden: unexpected Host header")
        return True

    def _redirect_to_index(self) -> None:
        self.send_response(302)
        self.send_header("Location", f"/{self._index_name}")
        self.end_headers()

    def _send_portfolio(self) -> None:
        asset = _portfolio_site().response(self.path)
        if asset is None:
            self.send_error(404, "not found")
            return
        body, content_type = asset
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, relative: str) -> None:
        body = (Path(__file__).parent / "static" / relative).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _is_mail_path(self) -> bool:
        return self._mail_app is not None and (
            self.path == "/mail" or self.path.startswith(("/mail/", "/mail?"))
        )

    def _send_mail(self, response) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        for name, value in response.headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(response.body)

    def _benchmark_access(self) -> bool:
        try:
            loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            loopback = False
        return loopback and hmac.compare_digest(
            self.headers.get(BENCHMARK_HEADER, ""), BENCHMARK_HEADER_VALUE
        )

    def do_PUT(self) -> None:  # noqa: N802
        """Only the upload page's file transfers use PUT."""
        if self._host_refused():
            return
        if self._upload_app is None or self.path.split("?", 1)[0] != "/upload/file":
            self.send_error(405, "Method not allowed")
            return
        from intake.upload_web import IDLE_TIMEOUT_SECONDS  # noqa: PLC0415

        self.connection.settimeout(IDLE_TIMEOUT_SECONDS)
        status, body = self._upload_app.receive(self.path, self.rfile, headers=self.headers)
        # The sender may have gone; the outcome on disk is already settled either way.
        with contextlib.suppress(OSError):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    def _send_upload_page(self) -> None:
        body, headers = self._upload_app.page(
            secure=self.headers.get("X-Forwarded-Proto", "").lower() == "https"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        """Only the mail review actions accept POST."""
        if self._host_refused():
            return
        if self.path == BENCHMARK_PATH and self._mail_app is not None:
            if not self._benchmark_access():
                self.send_error(403, "Benchmark access required")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > 16 * 1024:
                self.send_error(413, "Request too large")
                return
            self._send_mail(self._mail_app.benchmark_review(self.rfile.read(length)))
            return
        if not self._is_mail_path():
            self.send_error(405, "Method not allowed")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > 16 * 1024:
            self.send_error(413, "Request too large")
            return
        body = self.rfile.read(length) if length else b""
        self._send_mail(
            self._mail_app.post(
                self.path, body, headers=self.headers, cookie_header=self.headers.get("Cookie", "")
            )
        )

    def do_GET(self) -> None:  # noqa: N802
        if self._host_refused():
            return
        if self.path.startswith(f"{BENCHMARK_PATH}/") and self._mail_app is not None:
            nonce = self.path.removeprefix(f"{BENCHMARK_PATH}/")
            self._send_mail(self._mail_app.benchmark_review_state(nonce))
            return
        if self._is_mail_path():
            self._send_mail(
                self._mail_app.get(
                    self.path,
                    secure=self.headers.get("X-Forwarded-Proto", "").lower() == "https",
                )
            )
            return
        if self._upload_app is not None and self.path.split("?", 1)[0] in ("/upload", "/upload/"):
            self._send_upload_page()
            return
        if self.path.startswith("/_portfolio/"):
            self._send_portfolio()
            return
        if self.path.split("?", 1)[0] in _STATIC_ASSETS:
            self._send_static(_STATIC_ASSETS[self.path.split("?", 1)[0]])
            return
        if self.path in ("", "/") and Path(self.directory, self._index_name).exists():
            self._redirect_to_index()
            return
        target = Path(self.translate_path(self.path.split("?", 1)[0].split("#", 1)[0]))
        if target.suffix == ".html" and target.is_file():
            body = with_chrome(target.read_bytes())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def do_HEAD(self) -> None:  # noqa: N802
        if self._host_refused():
            return
        if self.path in ("", "/") and Path(self.directory, self._index_name).exists():
            self._redirect_to_index()
            return
        super().do_HEAD()

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        """Suppress the default per-request access log noise."""
        return


def serve_reports(
    output_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 5200,
    mail_db: Path | None = None,
    mail_actions=None,
    upload_dir: Path | None = None,
) -> None:
    """Serve *output_dir* over HTTP until interrupted (and the mail review pages, if indexed)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    # A server bound beyond loopback cannot know the names it is reached by, so it is only
    # checked once the site has a registered hostname (or PORTFOLIO_ALLOWED_HOSTS lists some).
    site = _portfolio_site()
    enforce = _is_loopback_bind(host) or bool(site.allowed_hosts())
    mail_app = None
    if mail_db is not None and Path(mail_db).exists():
        from intake.review_web import MailApp  # noqa: PLC0415

        mail_app = MailApp(mail_db, actions=mail_actions)
    upload_app = None
    # Without the Host guard anyone on the network could load the page and use its token.
    if upload_dir is not None and enforce:
        from intake.upload_web import UploadApp  # noqa: PLC0415

        upload_app = UploadApp(upload_dir)
    handler = partial(
        _ReportHandler,
        directory=str(output_dir),
        enforce_host=enforce,
        mail_app=mail_app,
        upload_app=upload_app,
    )
    httpd = _Server((host, port), handler)
    print(f"intake web : http://{host}:{port}/")
    print(f"report dir : {output_dir}")
    if mail_app:
        print(f"mail review: /mail ({'with' if mail_actions else 'without'} mailbox actions)")
    else:
        print("mail review: off (run: intake mail sync)")
    if upload_app:
        print(f"uploads    : /upload -> {upload_app.inbox}")
    else:
        print("uploads    : off")
    if (output_dir / "intake-report.html").exists():
        print("landing    : /intake-report.html")
    else:
        print("landing    : directory listing (generate a report to add intake-report.html)")
    print("Press Ctrl-C to stop.")
    with contextlib.suppress(KeyboardInterrupt):
        httpd.serve_forever()
