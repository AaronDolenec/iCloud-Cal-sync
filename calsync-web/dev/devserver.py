"""Lokale Testumgebung für den Browser-Test (nur Entwicklung).

- Radicale (CalDAV, ohne Auth) auf Port 5232 mit den Kalendern „Arbeit“ (inkl. fremdem Termin) und „Hochschule“
- Beispiel-Feeds auf Port 8081:  /dienstplan.ics  /hochschule.ics  (Termine immer ab heute)
- Übersicht auf  http://localhost:8081/  – zeigt, was tatsächlich in den Kalendern steht (inkl. Erinnerungen)
- /dienstplan-aendern  verschiebt eine Schicht und streicht eine andere (zum Testen von Änderung/Löschung)
- /caldav-401/  CalDAV-Adresse, die jede Anmeldung ablehnt (simuliert ein widerrufenes iCloud-App-Passwort)
- Test-OIDC-Anbieter („Test-Authentik“) mit wählbaren Nutzern: max (Gruppe calsync-admins), erika, kind
"""
import html
import http.server
import json
import secrets
import urllib.parse
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta

import caldav
from authlib.jose import JsonWebKey, jwt

# ---------------------------------------------------------------- Test-OIDC
ISSUER = "http://devtools:8081"          # aus Sicht des calsync-Containers
BROWSER = "http://localhost:8081"        # aus Sicht des Browsers
KEY = JsonWebKey.generate_key("RSA", 2048, is_private=True)
KEY_ID = "dev"
OIDC_USERS = {
    "max": {"name": "Max Mustermann", "groups": ["calsync-admins"]},
    "erika": {"name": "Erika Mustermann", "groups": []},
    "kind": {"name": "Kind Mustermann", "groups": []},
}
CODES, TOKENS = {}, {}


def claims(user):
    u = OIDC_USERS[user]
    return {"sub": f"dev-{user}", "preferred_username": user, "name": u["name"],
            "email": f"{user}@example.org", "groups": u["groups"]}

DAV = "http://127.0.0.1:5232/"
USER = "test"
TZ = ("BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\nBEGIN:STANDARD\r\nDTSTART:19701025T030000\r\n"
      "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\nEND:STANDARD\r\n"
      "BEGIN:DAYLIGHT\r\nDTSTART:19700329T020000\r\nRRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
      "TZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\nEND:DAYLIGHT\r\nEND:VTIMEZONE\r\n")
WD = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
changed = False


def f(d):
    return d.strftime("%Y%m%dT%H%M%S")


def ev(uid, start, hours, summary, loc=""):
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20260101T000000Z\r\nDTSTART;TZID=Europe/Berlin:{f(start)}\r\n"
            f"DTEND;TZID=Europe/Berlin:{f(start + timedelta(hours=hours))}\r\nSUMMARY:{summary}\r\n"
            + (f"LOCATION:{loc}\r\n" if loc else "") + "END:VEVENT\r\n")


def wrap(events):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//dev//DE\r\n" + TZ + "".join(events)
            + "END:VCALENDAR\r\n").encode()


def dienstplan():
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    shifts = [("Frühdienst", 6, 8), ("Spätdienst", 13, 8), ("Nachtdienst", 21, 9)]
    people = ["Max M.", "Lena K.", "Erika M."]
    out = []
    for day in range(-3, 28):
        d = today + timedelta(days=day)
        for i, (name, h, dur) in enumerate(shifts):
            who = people[(day + i) % 3]
            if changed and who == "Max M." and day == 3:
                continue                       # gestrichene Schicht
            hh = h + 1 if changed and who == "Max M." and day == 5 else h  # verschobene Schicht
            out.append(ev(f"dienst-{day}-{i}", d + timedelta(hours=hh), dur, f"{WD[d.weekday()]} {name}", who))
    return wrap(out)


def hochschule():
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for day in range(0, 28):
        d = today + timedelta(days=day)
        if d.weekday() == 1:
            out.append(ev(f"hs-{day}-a", d + timedelta(hours=9, minutes=45), 1.5, "Mathematik II", "Raum A 1.03"))
        if d.weekday() == 3:
            out.append(ev(f"hs-{day}-b", d + timedelta(hours=14), 3, "Labor Elektrotechnik", "Gebäude L"))
    return wrap(out)


def principals():
    return [caldav.DAVClient(DAV, username=u, password="x").principal() for u in ("test", "erika")]


def overview():
    parts = ["<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
             "<title>Dev-Kalender</title><style>body{font:15px system-ui;margin:1rem;max-width:900px}"
             "td,th{padding:.25rem .5rem;text-align:left;vertical-align:top;border-bottom:1px solid #ddd}"
             ".own{color:#1a7f4b}.foreign{color:#888}</style>",
             "<h1>Kalender in Radicale</h1><p>Feeds: <a href=/dienstplan.ics>/dienstplan.ics</a> · "
             "<a href=/hochschule.ics>/hochschule.ics</a> · "
             f"<a href=/dienstplan-aendern>Dienstplan-Feed {'zurücksetzen' if changed else 'ändern'}</a> "
             f"(aktuell: {'geändert' if changed else 'original'})</p>"]
    for cal in [c for p in principals() for c in p.calendars()]:
        rows = []
        for e in cal.events():
            c = e.icalendar_component
            start = c["DTSTART"].dt
            alarms = [a for a in c.subcomponents if a.name == "VALARM"]
            al = ", ".join((start + a["TRIGGER"].dt).strftime("%a %d.%m. %H:%M") if isinstance(start, datetime)
                           else str(a["TRIGGER"].dt) for a in alarms)
            uid = str(c["UID"])
            rows.append((str(start), f"<tr class={'own' if uid.startswith('calsync-') else 'foreign'}>"
                         f"<td>{start:%a %d.%m. %H:%M}</td><td>{html.escape(str(c.get('SUMMARY', '')))}</td>"
                         f"<td>{html.escape(str(c.get('LOCATION', '')))}</td><td>{al}</td>"
                         f"<td><small>{html.escape(uid[:32])}</small></td></tr>"))
        owner = str(cal.url).rstrip("/").split("/")[-2]
        parts.append(f"<h2>{html.escape(cal.get_display_name())} <small>(CalDAV-Benutzer {owner})</small>"
                     f" – {len(rows)}</h2><table>"
                     "<tr><th>Beginn</th><th>Titel</th><th>Ort</th><th>Erinnerung</th><th>UID</th></tr>"
                     + "".join(r for _, r in sorted(rows)) + "</table>")
    return "".join(parts).encode()


class Handler(http.server.BaseHTTPRequestHandler):
    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def _redirect(self, url):
        self.send_response(302)
        self.send_header("Location", url)
        self.end_headers()
        return True

    def oidc_get(self, path, q):
        if path == "/.well-known/openid-configuration":
            return self._json({
                "issuer": ISSUER, "authorization_endpoint": f"{BROWSER}/authorize",
                "token_endpoint": f"{ISSUER}/token", "userinfo_endpoint": f"{ISSUER}/userinfo",
                "jwks_uri": f"{ISSUER}/jwks", "response_types_supported": ["code"],
                "subject_types_supported": ["public"], "id_token_signing_alg_values_supported": ["RS256"],
                "scopes_supported": ["openid", "email", "profile"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"]})
        if path == "/jwks":
            return self._json({"keys": [dict(KEY.as_dict(is_private=False), kid=KEY_ID, use="sig", alg="RS256")]})
        if path == "/authorize":
            if "user" in q:
                code = secrets.token_urlsafe(16)
                CODES[code] = (q["user"], q.get("nonce"), q.get("client_id"))
                sep = "&" if "?" in q["redirect_uri"] else "?"
                return self._redirect(q["redirect_uri"] + sep + urllib.parse.urlencode(
                    {"code": code, "state": q.get("state", "")}))
            links = "".join(
                f'<p><a href="/authorize?{urllib.parse.urlencode(dict(q, user=u))}">{html.escape(v["name"])}</a>'
                f' <small>({u}{", Gruppe " + ", ".join(v["groups"]) if v["groups"] else ""})</small></p>'
                for u, v in OIDC_USERS.items())
            body = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                    "<title>Test-Authentik</title><body style='font:16px system-ui;margin:2rem'>"
                    "<h1>Test-Authentik</h1><p>Als wer anmelden?</p>" + links).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return True
        if path == "/userinfo":
            tok = self.headers.get("Authorization", "").removeprefix("Bearer ")
            return self._json(claims(TOKENS[tok])) if tok in TOKENS else self._json({}, 401)
        return None

    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="dev"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_PROPFIND = do_REPORT = do_PUT = do_DELETE = do_OPTIONS = _deny

    def do_POST(self):
        if self.path != "/token":
            return self.send_error(404)
        n = int(self.headers.get("Content-Length") or 0)
        form = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
        if form.get("code") not in CODES:
            return self._json({"error": "invalid_grant"}, 400)
        user, nonce, client_id = CODES.pop(form["code"])
        now = int(time.time())
        idt = jwt.encode({"alg": "RS256", "kid": KEY_ID},
                         dict(claims(user), iss=ISSUER, aud=client_id or "calsync", iat=now, exp=now + 300,
                              **({"nonce": nonce} if nonce else {})), KEY).decode()
        access = secrets.token_urlsafe(16)
        TOKENS[access] = user
        self._json({"access_token": access, "token_type": "Bearer", "expires_in": 300, "id_token": idt})

    def do_GET(self):
        global changed
        url = urllib.parse.urlsplit(self.path)
        if url.path.startswith("/caldav-401"):
            return self._deny()
        if self.oidc_get(url.path, dict(urllib.parse.parse_qsl(url.query))) is not None:
            return
        if self.path == "/dienstplan-aendern":
            changed = not changed
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        routes = {"/dienstplan.ics": (dienstplan, "text/calendar"), "/hochschule.ics": (hochschule, "text/calendar"),
                  "/": (overview, "text/html; charset=utf-8")}
        if self.path not in routes:
            self.send_error(404)
            return
        fn, ctype = routes[self.path]
        body = fn()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    subprocess.Popen([sys.executable, "-m", "radicale", "--auth-type", "none",
                      "--storage-filesystem-folder", "/tmp/radicale", "--server-hosts", "0.0.0.0:5232"])
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", 5232), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    principal = caldav.DAVClient(DAV, username=USER, password="x").principal()
    names = {c.get_display_name() for c in principal.calendars()}
    if "Arbeit" not in names:
        arbeit = principal.make_calendar(name="Arbeit")
        d = (datetime.now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        arbeit.save_event(wrap([ev("fremd-1", d, 2, "Anderer Job (darf nicht verändert werden)")]).decode())
    if "Hochschule" not in names:
        principal.make_calendar(name="Hochschule")
    # Zweiter CalDAV-Benutzer für Familien-Tests: eigener „Privat“-Kalender mit ein paar Terminen
    partner = caldav.DAVClient(DAV, username="erika", password="x").principal()
    if "Privat" not in {c.get_display_name() for c in partner.calendars()}:
        privat = partner.make_calendar(name="Privat")
        d = datetime.now().replace(minute=0, second=0, microsecond=0)
        privat.save_event(wrap([ev("p-yoga", d + timedelta(days=1, hours=19 - d.hour), 1, "Yoga")]).decode())
        privat.save_event(wrap([ev("p-arzt", d + timedelta(days=4, hours=9 - d.hour), 1, "Arzttermin", "Praxis")]).decode())
    print("Dev-Server: Feeds + Übersicht auf :8081, CalDAV auf :5232", flush=True)
    http.server.ThreadingHTTPServer(("0.0.0.0", 8081), Handler).serve_forever()


if __name__ == "__main__":
    main()
