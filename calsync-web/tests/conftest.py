"""Test-Umgebung: Radicale (CalDAV) + lokaler Feed-Server + calsync-web über TestClient.

Alles läuft lokal in einem temporären Ordner – keine echten iCloud-Zugriffe.
"""
import email
import email.policy
import functools
import http.server
import os
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TMP = Path(tempfile.mkdtemp(prefix="calsync-test-"))
# Muss vor dem Import von app.* gesetzt sein
os.environ.update(DATABASE_URL=f"sqlite:///{TMP}/test.db", SECRET_KEY="test", ADMIN_USER="admin",
                  ADMIN_PASSWORD="test", SCHEDULER_ENABLED="false", LOCAL_LOGIN="true",
                  BASE_URL="http://testserver", APP_TIMEZONE="Europe/Berlin")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FEED_DIR = TMP / "feeds"
FEED_DIR.mkdir()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- ICS-Bausteine
TZ_BERLIN = ("BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\nBEGIN:STANDARD\r\nDTSTART:19701025T030000\r\n"
             "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\nEND:STANDARD\r\n"
             "BEGIN:DAYLIGHT\r\nDTSTART:19700329T020000\r\nRRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
             "TZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\nEND:DAYLIGHT\r\nEND:VTIMEZONE\r\n")


def _f(d):
    return d.strftime("%Y%m%dT%H%M%S")


def vevent(uid, start, hours, summary, location="", extra=""):
    """Event mit lokaler Zeit (Europe/Berlin)."""
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:{_f(datetime.now(timezone.utc))}Z\r\n"
            f"DTSTART;TZID=Europe/Berlin:{_f(start)}\r\nDTEND;TZID=Europe/Berlin:{_f(start + timedelta(hours=hours))}\r\n"
            f"SUMMARY:{summary}\r\n" + (f"LOCATION:{location}\r\n" if location else "") + extra + "END:VEVENT\r\n")


def write_feed(name, events):
    (FEED_DIR / name).write_text("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//DE\r\n" + TZ_BERLIN
                                 + "".join(events) + "END:VCALENDAR\r\n")


def tomorrow_6():
    """Morgen 06:00 (naiv, gilt als Europe/Berlin)."""
    return (datetime.now() + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)


# ---------------------------------------------------------------- Server
@pytest.fixture(scope="session")
def feed_server():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FEED_DIR))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), handler)
    srv.handle_error = lambda *a: None   # abgebrochene Downloads (Größenlimit-Test) nicht ausgeben
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture(scope="session")
def radicale_url():
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-m", "radicale", "--auth-type", "none",
                             "--storage-filesystem-folder", str(TMP / "radicale"),
                             "--server-hosts", f"127.0.0.1:{port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("Radicale startet nicht")
    yield f"http://127.0.0.1:{port}/"
    proc.terminate()


@pytest.fixture(scope="session")
def dav(radicale_url):
    import caldav
    principal = caldav.DAVClient(radicale_url, username="test", password="x").principal()
    return principal


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


class Session:
    """Eingeloggter Browser mit CSRF-Token."""

    def __init__(self, client, login=True):
        self.c = client
        if login:
            page = client.get("/login?local=1").text
            token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
            r = client.post("/login", data={"username": "admin", "password": "test", "csrf_token": token})
            assert "Quellen" in r.text, "Login fehlgeschlagen"
        self.refresh_token()

    def refresh_token(self):
        """Nach dem Login wird die Session erneuert → neues CSRF-Token."""
        page = self.c.get("/").text
        self.token = re.search(r'"X-CSRF-Token": "([^"]+)"', page).group(1)
        self.hx = {"X-CSRF-Token": self.token, "HX-Request": "true"}

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, data=None):
        return self.c.post(url, data={**(data or {}), "csrf_token": self.token})

    def hx_post(self, url, data=None):
        return self.c.post(url, data=data or {}, headers=self.hx)

    def hx_get(self, url):
        return self.c.get(url, headers=self.hx)


@pytest.fixture(scope="session")
def web(client):
    return Session(client)


# ---------------------------------------------------------------- Test-Mailserver (minimales SMTP)
class _SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        w = lambda line: self.wfile.write((line + "\r\n").encode())
        w("220 test ESMTP")
        rcpt, data = [], None
        while True:
            line = self.rfile.readline().decode(errors="replace").rstrip("\r\n")
            if not line:
                return
            cmd = line.split(" ", 1)[0].upper()
            if cmd in ("EHLO", "HELO"):
                w("250 test")
            elif cmd in ("MAIL", "RSET", "NOOP"):
                w("250 OK")
            elif cmd == "RCPT":
                rcpt.append(line.split(":", 1)[1].strip(" <>"))
                w("250 OK")
            elif cmd == "DATA":
                w("354 go")
                lines = []
                while True:
                    l = self.rfile.readline().decode(errors="replace")
                    if l.rstrip("\r\n") == ".":
                        break
                    lines.append(l)
                msg = email.message_from_string("".join(lines), policy=email.policy.default)
                self.server.outbox.append({"to": rcpt[:], "subject": str(msg["Subject"]),
                                           "body": msg.get_body(("plain",)).get_content()})
                rcpt.clear()
                w("250 queued")
            elif cmd == "QUIT":
                w("221 bye")
                return
            else:
                w("502 unsupported")


@pytest.fixture(scope="session")
def smtp():
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", free_port()), _SMTPHandler)
    srv.daemon_threads = True
    srv.outbox = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


# ---------------------------------------------------------------- CalDAV, das jede Anmeldung ablehnt
class _Deny401(http.server.BaseHTTPRequestHandler):
    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="test"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_PROPFIND = do_PUT = do_REPORT = do_DELETE = do_OPTIONS = _deny

    def log_message(self, *a):
        pass


@pytest.fixture(scope="session")
def deny_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), _Deny401)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
