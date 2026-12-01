"""Familien-Login über Authentik (OIDC, hier simuliert): Auto-Redirect, Gruppen, Verknüpfung, Datentrennung."""
import pytest
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient

from app import main, settings
from app.db import CalendarShare, SessionLocal, User, app_config
from conftest import Session


class FakeOIDC:
    """Ersetzt Authlib: authorize_redirect springt direkt zum Callback, der die vorgegebenen Claims liefert."""

    def __init__(self):
        self.info = {}
        self.fail = False

    async def authorize_redirect(self, request, redirect_uri):
        return RedirectResponse("/auth/callback?code=x&state=y", 302)

    async def authorize_access_token(self, request):
        if self.fail:
            raise RuntimeError("Token-Abruf fehlgeschlagen")
        return {"userinfo": dict(self.info)}

    async def userinfo(self, token):
        return {}


class FakeOAuth:
    def __init__(self):
        self.oidc = FakeOIDC()


@pytest.fixture
def oidc(monkeypatch):
    fake = FakeOAuth()
    monkeypatch.setattr(main, "oauth", fake)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    monkeypatch.setattr(settings, "OIDC_AUTO_REDIRECT", True)
    monkeypatch.setattr(settings, "OIDC_ADMIN_USERNAME", "max")
    return fake.oidc


def login_as(oidc, sub, username, name="", groups=("calsync-users",)):
    oidc.info = {"sub": sub, "preferred_username": username, "name": name or username,
                 "email": f"{username}@example.org", "groups": list(groups)}
    c = TestClient(main.app)
    r = c.get("/login/oidc")
    return c, r


# ---------------------------------------------------------------- Auto-Redirect
def test_auto_redirect(oidc):
    c = TestClient(main.app)
    r = c.get("/", follow_redirects=False)
    assert r.headers["location"].endswith("/login")
    r = c.get("/login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("/login/oidc")


def test_lokaler_notzugang_und_abmelden_ohne_schleife(oidc):
    c = TestClient(main.app)
    r = c.get("/login?local=1")
    assert r.status_code == 200 and 'name="password"' in r.text
    r = c.get("/login?logged_out=1", follow_redirects=False)
    assert r.status_code == 200 and "abgemeldet" in r.text and 'name="password"' not in r.text
    assert "Lokaler Notzugang" in r.text


def _admin_group(name):
    with SessionLocal() as db:
        app_config(db).oidc_admin_group = name
        db.commit()


def test_ohne_gruppe_normaler_nutzer(oidc):
    """Keine Gruppenprüfung beim Login – Zugang regelt Authentik. Ohne Admin-Gruppe: normale Rechte."""
    _admin_group("calsync-admins")
    c, r = login_as(oidc, "sub-gast", "gast", groups=())
    assert r.url.path == "/" and "Abmelden" in r.text
    assert c.get("/admin").status_code == 404
    assert 'href="/admin"' not in r.text


def test_admin_gruppe_wird_bei_jedem_login_bestimmt(oidc):
    c, r = login_as(oidc, "sub-chef", "chef", groups=("calsync-admins", "andere"))
    assert c.get("/admin").status_code == 200 and 'href="/admin"' in r.text
    c, r = login_as(oidc, "sub-chef", "chef", groups=())        # aus der Gruppe entfernt
    assert c.get("/admin").status_code == 404
    _admin_group("")
    c, r = login_as(oidc, "sub-chef", "chef", groups=("calsync-admins",))   # keine Admin-Gruppe festgelegt
    assert c.get("/admin").status_code == 404


def test_admin_gruppe_im_admin_bereich_festlegen(client):
    web = Session(client)
    r = web.post("/admin/auth", {"oidc_admin_group": " calsync-admins "})
    assert "Gilt ab der nächsten Anmeldung" in r.text and 'value="calsync-admins"' in r.text
    _admin_group("")


def test_fehler_beim_callback(oidc):
    oidc.fail = True
    c, r = login_as(oidc, "x", "x")
    assert r.status_code == 200 and "fehlgeschlagen" in r.text


# ---------------------------------------------------------------- Konten
def test_admin_wird_verknuepft(oidc):
    c, r = login_as(oidc, "sub-max", "max", "Max Mustermann", groups=())
    assert c.get("/admin").status_code == 200   # lokales Admin-Konto bleibt Admin, auch ohne Gruppe
    assert r.url.path == "/" and "Dienstplan" in r.text       # Quellen des lokalen Admins
    assert "Max Mustermann" in r.text
    c2, r2 = login_as(oidc, "sub-max", "max", "Max Mustermann")  # zweiter Login → derselbe Nutzer
    with SessionLocal() as db:
        assert db.query(User).filter(User.oidc_sub == "sub-max").count() == 1
        assert db.query(User).filter(User.oidc_sub == "sub-max").one().username == "admin"


def test_familienmitglied_bekommt_eigenes_leeres_konto(oidc):
    c, r = login_as(oidc, "sub-partnerin", "partnerin", "Partnerin")
    assert r.url.path == "/" and "Lege zuerst ein Kalender-Konto an" in r.text
    assert "Dienstplan" not in r.text


def test_gleicher_benutzername_anderes_konto(oidc):
    c, r = login_as(oidc, "sub-andere", "partnerin")
    with SessionLocal() as db:
        assert db.query(User).filter(User.oidc_sub == "sub-andere").one().username == "partnerin-2"


def test_datentrennung(oidc):
    with SessionLocal() as db:
        admin = db.query(User).filter(User.username == "admin").one()
        share = CalendarShare(owner_id=admin.id, account_id=1, name="Privat", token="t" * 32,
                              calendars="[]", cached_ics="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
        db.add(share)
        db.commit()
        share_id = share.id
    c, _ = login_as(oidc, "sub-partnerin", "partnerin")
    web = Session(c, login=False)
    for url in ("/feeds/1", "/accounts/1", f"/shares/{share_id}"):
        assert c.get(url).status_code == 404, url
    assert web.hx_post("/feeds/1/sync").status_code == 404
    assert web.post("/feeds/1/delete").status_code == 404
    assert web.post(f"/shares/{share_id}/delete").status_code == 404
    assert "Dienstplan" not in c.get("/stats?feed_id=1").text
    assert "Dienstplan" not in c.get("/runs?feed_id=1").text
    assert "Privat" not in c.get("/shares").text
    assert c.get("/settings/export").json()["feeds"] == []
    # Eigene Daten: gleiches Kürzel wie der Admin ist erlaubt
    web.post("/accounts", {"name": "iCloud Partnerin", "url": "http://127.0.0.1:1/", "username": "p", "password": "x"})
    r = web.post("/feeds", {"name": "Dienstplan Partnerin", "url": "http://127.0.0.1:1/x.ics", "key": "dienstplan"})
    assert "Dienstplan Partnerin" in r.text
    # Eigener Sammel-ICS-Link, unabhängig vom Admin
    web.post("/settings/ics-token")
    with SessionLocal() as db:
        tokens = [u.ics_token for u in db.query(User).filter(User.username.in_(["admin", "partnerin"]))]
        db.delete(db.get(CalendarShare, share_id))
        db.commit()
    assert len(set(tokens)) == 2
