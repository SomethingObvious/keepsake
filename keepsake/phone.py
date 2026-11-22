"""The phone link: one page on the local network, for as long as it is on.

It works the way the ComfyUI studio's phone drop does. A phone already has a
camera that reads QR codes and a browser, so Keepsake serves one page on the
LAN with a box that sends links to the queue and the files it can save. There
is nothing to install and no account.

Plain HTTP, deliberately: a certificate for a machine on a home network is
either self-signed, which phone browsers answer with a full-page warning, or
bought for a name this machine does not have. The secret in the link is what
keeps others out, so every request has to carry it.
"""

import contextlib
import hashlib
import hmac
import html
import json
import mimetypes
import os
import re
import secrets
import socket
import threading
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, cast, override

import segno

PORTS = (8193, 8194, 8195, 0)
CODE_LENGTH = 10
ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"  # no l, o, 0 or 1, which are misread off a screen
LINKS_LIMIT = 64 * 1024  # bytes of pasted links, not a file
LATEST = 40  # downloads the page lists
CLOSE = {"Connection": "close"}

type Add = Callable[[str], int]  # pasted text in, links queued out
type Files = Callable[[], list[Path]]  # the downloads, newest first


def own_address() -> str:
    """Find this machine's address on the local network, from the routing table.

    Connecting a UDP socket sends nothing: it only asks which interface a
    packet would leave by, which skips loopback and virtual switches.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        try:
            probe.connect(("10.255.255.255", 1))
        except OSError:
            probe.connect(("8.8.8.8", 1))
        return str(probe.getsockname()[0])
    finally:
        probe.close()


def file_id(path: Path) -> str:
    """Return the name a file goes by in the page's links, without giving its path away."""
    return hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()[:16]


def qr_svg(url: str) -> str:
    """Return the link as an inline SVG QR code that scales with its box."""
    svg = segno.make(url, error="m").svg_inline(scale=6, dark="#0a0a0a", light="#ffffff", border=2)
    found = re.search(r'width="([\d.]+)"[^>]*?height="([\d.]+)"', svg)
    if not found:
        return svg
    svg = re.sub(r'\s(width|height)="[\d.]+"', "", svg, count=2)
    return svg.replace("<svg", f'<svg viewBox="0 0 {found[1]} {found[2]}"', 1)


class Server(ThreadingHTTPServer):
    """The listener, holding the link it serves."""

    # On Windows SO_REUSEADDR means "bind even if something already listens",
    # so two copies would share a port and the phone would reach either one.
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, port: int, link: "Link") -> None:
        """Listen on every interface, on this port."""
        super().__init__(("0.0.0.0", port), Handler)
        self.link = link


class Handler(BaseHTTPRequestHandler):
    """The phone's page, its files and the links it sends, behind the code."""

    server_version = "Keepsake"
    protocol_version = "HTTP/1.1"

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep quiet: there is no console to log to."""

    @property
    def link(self) -> "Link":
        """Return the link this request arrived on."""
        return cast("Server", self.server).link

    def _code_ok(self, given: str) -> bool:
        code = self.link.code
        # compare_digest refuses non-ASCII, and the request line is decoded as latin-1.
        return bool(code) and given.isascii() and hmac.compare_digest(given, code)

    def _send(
        self, status: int, kind: str, body: bytes, extra: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def _page(self, body: str) -> None:
        self._send(200, "text/html; charset=utf-8", body.encode())

    def _deny(self) -> None:
        # Closed, so a body nobody read is not parsed as the next request.
        self._send(404, "text/plain; charset=utf-8", b"not found", CLOSE)

    def _parts(self) -> tuple[str, str] | None:
        """Return the code and the rest of the path, or None for a request not meant for us."""
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if host not in {self.link.ip, "localhost", "127.0.0.1"}:
            return None
        code, _, rest = self.path.split("?")[0].strip("/").partition("/")
        return (code, rest) if self._code_ok(code) else None

    def _send_file(self, path: Path) -> None:
        try:
            handle: BinaryIO = path.open("rb")
        except OSError:
            self._deny()
            return
        with handle:
            name = path.name
            plain = re.sub(r"[^\x20-\x7e]", "_", name).replace('"', "'")
            self.send_response(200)
            self.send_header(
                "Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream"
            )
            self.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(name)}",
            )
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                while chunk := handle.read(1 << 20):
                    self.wfile.write(chunk)

    def do_GET(self) -> None:
        """Serve the page or one of its files."""
        parts = self._parts()
        if parts is None:
            self._deny()
            return
        code, rest = parts
        if not rest:
            self._page(home(self.link, code))
        elif rest.startswith("f/"):
            wanted = rest.removeprefix("f/")
            match = next((p for p in self.link.offered() if file_id(p) == wanted), None)
            if match is None or not match.is_file():
                self._deny()
            else:
                self._send_file(match)
        else:
            self._deny()

    def do_POST(self) -> None:
        """Take links sent from the phone and queue them."""
        parts = self._parts()
        if parts is None or parts[1] != "add":
            self._deny()
            return
        if self.headers.get("Sec-Fetch-Site") not in {None, "same-origin", "none"}:
            self._deny()
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if not 0 < length <= LINKS_LIMIT:
            self._send(413, "text/plain; charset=utf-8", b"too long", CLOSE)
            return
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        added = self.link.add("\n".join(form.get("links", [])))
        said = f"Added {added} to the queue." if added else "There was no link in that."
        self._page(home(self.link, parts[0], said))


CSS = Path(__file__).with_name("phone.css").read_text(encoding="utf-8")


def rows(code: str, files: list[Path]) -> str:
    """Return a list of files to save, one link each."""
    found: list[str] = []
    for path in files:
        try:
            size = path.stat().st_size / 1e6
        except OSError:
            continue
        found.append(
            f"<li><a href='/{code}/f/{file_id(path)}' download>"
            f"<span>{html.escape(path.name)}</span><span>{size:.1f} MB</span></a></li>"
        )
    return f"<ul>{''.join(found)}</ul>"


def save_all(code: str, files: list[Path]) -> str:
    """Return a button that saves files one after another.

    One at a time with a gap: a phone browser handed a dozen downloads at
    once quietly drops most of them.
    """
    ids = json.dumps([file_id(path) for path in files])
    return (
        f"<button type=button id=all>Save All {len(files)}</button>"
        f"<script>const F={ids},C={json.dumps(code)};"
        "document.getElementById('all').onclick=async function(){"
        "for(let i=0;i<F.length;i++){this.textContent='Saving '+(i+1)+' of '+F.length;"
        "const a=document.createElement('a');a.href='/'+C+'/f/'+F[i];a.download='';"
        "document.body.append(a);a.click();a.remove();"
        "await new Promise(r=>setTimeout(r,700));}this.textContent='All saved';};</script>"
    )


def home(link: "Link", code: str, said: str = "") -> str:
    """Return the phone's page."""
    sent = [path for path in link.sent if path.is_file()]
    latest = link.latest()
    sent_part = (
        f"<h2>From the Computer</h2>{save_all(code, sent) if len(sent) > 1 else ''}"
        f"{rows(code, sent)}"
        if sent
        else ""
    )
    latest_part = (
        f"<h2>Latest Downloads</h2>{rows(code, latest)}"
        if latest
        else "<h2>Latest Downloads</h2><p class=dim>Nothing downloaded yet.</p>"
    )
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Keepsake</title><style>{CSS}</style></head><body><div class=wrap>"
        "<h1>Keepsake</h1>"
        f"<form method=post action='/{code}/add'>"
        "<label for=links class=dim>Paste a link and the computer downloads it.</label>"
        "<textarea id=links name=links placeholder='https://' autocapitalize=off "
        "autocorrect=off spellcheck=false></textarea>"
        "<button type=submit>Download on the Computer</button></form>"
        f"{f'<p class=said>{html.escape(said)}</p>' if said else ''}"
        f"{sent_part}{latest_part}"
        f"<a class=btn href='/{code}/'>Refresh</a>"
        "<p class=note>Plain HTTP on your own network. The code in this page's address "
        "keeps others out, so don't share it. The page stops working when you turn "
        "the phone link off in Keepsake.</p>"
        "</div></body></html>"
    )


class Link:
    """The phone link: off until started, and off again when Keepsake closes."""

    def __init__(self, add: Add, files: Files) -> None:
        """Queue links with `add` and list downloads with `files` once it is on."""
        self.add = add
        self.files = files
        self.server: Server | None = None
        self.code = ""
        self.ip = ""
        self.sent: list[Path] = []
        self.lock = threading.Lock()

    def latest(self) -> list[Path]:
        """Return the newest downloads still on disk."""
        return self.files()[:LATEST]

    def offered(self) -> list[Path]:
        """Return every file the phone may fetch: what was sent, then the latest downloads."""
        return [*self.sent, *self.latest()]

    def url(self) -> str:
        """Return the link the phone opens, or "" while it is off."""
        if self.server is None:
            return ""
        return f"http://{self.ip}:{self.server.server_address[1]}/{self.code}/"

    def status(self) -> dict[str, object]:
        """Return what the window shows: the link, its QR code and what was sent."""
        url = self.url()
        sent = [{"name": p.name, "path": str(p)} for p in self.sent if p.is_file()]
        return {"on": bool(url), "url": url, "qr": qr_svg(url) if url else "", "sent": sent}

    def start(self) -> dict[str, object]:
        """Turn the link on, keeping the code if it already is, so a saved page still works."""
        with self.lock:
            if self.server is None:
                self.ip = own_address()
                for port in PORTS:
                    try:
                        self.server = Server(port, self)
                        break
                    except OSError:
                        continue
                if self.server is None:
                    msg = "no port could be opened"
                    raise OSError(msg)
                self.code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
                threading.Thread(
                    target=self.server.serve_forever, daemon=True, name="phone-link"
                ).start()
        return self.status()

    def stop(self) -> dict[str, object]:
        """Turn the link off. Clearing the code also stops connections already open."""
        with self.lock:
            server, self.server, self.code = self.server, None, ""
        if server is not None:
            server.shutdown()
            server.server_close()
        return self.status()

    def send(self, files: list[Path]) -> dict[str, object]:
        """Offer files to the phone, newest first, each once."""
        fresh = [p for p in files if p.is_file() and p not in self.sent]
        self.sent = [*reversed(fresh), *self.sent]
        return self.status()

    def unsend(self) -> dict[str, object]:
        """Stop offering what was sent, leaving the files where they are."""
        self.sent = []
        return self.status()
