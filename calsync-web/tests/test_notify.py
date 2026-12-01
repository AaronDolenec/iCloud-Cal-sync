"""E-Mail-Benachrichtigungen bei dauerhaften Problemen."""
from datetime import datetime, timedelta, timezone

import pytest
import requests
from caldav.lib import error as caldav_error
from fastapi.testclient import TestClient

from app import engine, main, notify, sync
from app.crypto import encrypt
from app.db import Account, Alert, Feed, MailConfig, SessionLocal, User
from conftest import Session, tomorrow_6, vevent, write_feed

S = {}


# ---------------------------------------------------------------- Einordnung
def _http_error(code):
    r = requests.Response()
    r.status_code = code
    return requests.HTTPError(f"{code} Error", response=r)


@pytest.mark.parametrize("exc,stage,expected", [
    (_http_error(404), "source", "source_gone"),
    (_http_error(410), "source", "source_gone"),
    (_http_error(503), "source", "source_unreachable"),
    (requests.ConnectionError("weg"), "source", "source_unreachable"),
    (engine.FeedError("kein Kalender"), "source", "source_invalid"),
    (caldav_error.AuthorizationError("401 Unauthorized"), "caldav", "auth"),
    (caldav_error.NotFoundError("404"), "caldav", "calendar_missing"),
    (requests.ConnectionError("weg"), "caldav", "caldav"),
    (ValueError("Kein Zielkonto"), "source", None),
])
def test_classify(exc, stage, expected):
    assert notify.classify(exc, stage) == expected


# ---------------------------------------------------------------- Einrichtung
@pytest.fixture(scope="module")
def admin(client):
    return Session(client)


@pytest.fixture(scope="module")
def setup(admin, smtp, deny_server, feed_server):
    """Nutzerin mit E-Mail aus dem Login, einem Konto mit widerrufenem Passwort und zwei Quellen darauf."""
    r = admin.post("/admin/mail", {"enabled": "on", "host": "127.0.0.1", "port": str(smtp.server_address[1]),
                                   "security": "none", "from_addr": "calsync@example.org", "from_name": "calsync",
                                   "fail_threshold": "2", "reminder_days": "7", "send_recovery": "on"})
    assert "Mail-Einstellungen gespeichert" in r.text
    write_feed("notify.ics", [vevent("n1", tomorrow_6(), 8, "Frühdienst")])
    with SessionLocal() as db:
        u = User(username="erika", display_name="Erika", email="erika@example.org")
        db.add(u)
        db.flush()
        acc = Account(owner_id=u.id, name="iCloud Erika", url=deny_server + "/", username="erika@example.org",
                      password_enc=encrypt("widerrufen"))
        db.add(acc)
        db.flush()
        feeds = [Feed(owner_id=u.id, key=f"n{i}", name=f"Schichten {i}", url=f"{feed_server}/notify.ics",
                      account_id=acc.id, calendar_url=deny_server + "/cal/", calendar_name="Arbeit", enabled=True)
                 for i in (1, 2)]
        db.add_all(feeds)
        db.commit()
        S.update(user=u.id, acc=acc.id, f1=feeds[0].id, f2=feeds[1].id)
    smtp.outbox.clear()
    return smtp


def alerts():
    with SessionLocal() as db:
        return [(a.kind, a.category, a.fail_count) for a in db.query(Alert).filter_by(owner_id=S["user"])]


# ---------------------------------------------------------------- Ablauf
def test_erster_fehler_noch_keine_mail(setup):
    sync.run_feed(S["f1"])
    assert alerts() == [("account", "auth", 1)]
    assert setup.outbox == []


def test_ab_schwelle_eine_mail_fuer_das_konto(setup):
    sync.run_feed(S["f2"])          # andere Quelle, gleiches Konto → gleiches Problem
    assert alerts() == [("account", "auth", 2)]
    assert len(setup.outbox) == 1
    m = setup.outbox[0]
    assert m["to"] == ["erika@example.org"]
    assert "Anmeldung" in m["subject"]
    assert "Hallo Erika" in m["body"] and f"/accounts/{S['acc']}" in m["body"]
    assert "Schichten 1" in m["body"] and "Schichten 2" in m["body"]   # Betroffene aufgelistet


def test_keine_weitere_mail_vor_erinnerung(setup):
    sync.run_feed(S["f1"])
    sync.run_feed(S["f2"])
    assert len(setup.outbox) == 1


def test_erinnerung_nach_frist(setup):
    with SessionLocal() as db:
        a = db.query(Alert).filter_by(owner_id=S["user"]).one()
        a.notified_at = datetime.now(timezone.utc) - timedelta(days=8)
        db.commit()
    sync.run_feed(S["f1"])
    assert len(setup.outbox) == 2 and "(Erinnerung)" in setup.outbox[1]["subject"]


def test_hinweis_in_der_uebersicht():
    with SessionLocal() as db:
        items = main._alerts_for(db, db.get(User, S["user"]))
    assert items and "neues (App-)Passwort" in items[0]["text"] and items[0]["link"] == f"/accounts/{S['acc']}"


def test_passwort_korrigiert_entwarnung(setup, radicale_url, dav):
    cal = dav.make_calendar(name="Erika Arbeit")
    with SessionLocal() as db:
        acc = db.get(Account, S["acc"])
        acc.url, acc.username = radicale_url, "test"
        for fid in (S["f1"], S["f2"]):
            db.get(Feed, fid).calendar_url = str(cal.url)
        db.commit()
    sync.run_feed(S["f1"])
    assert alerts() == []
    assert len(setup.outbox) == 3
    assert setup.outbox[2]["subject"] == "calsync: Problem behoben"


def test_quelle_ungueltig_eigene_mail(setup, feed_server):
    with SessionLocal() as db:
        db.get(Feed, S["f2"]).url = f"{feed_server}/abgelaufen.ics"
        db.commit()
    sync.run_feed(S["f2"])
    sync.run_feed(S["f2"])
    assert alerts() == [("feed", "source_gone", 2)]
    m = setup.outbox[-1]
    assert "Kalender-Link funktioniert nicht mehr" in m["subject"]
    assert f"/feeds/{S['f2']}" in m["body"] and "Schichten 2" in m["body"]


def test_abgeschaltet_oder_ohne_adresse_keine_mail(setup):
    n = len(setup.outbox)
    with SessionLocal() as db:
        db.query(Alert).delete()
        db.get(User, S["user"]).notify_enabled = False
        db.commit()
    sync.run_feed(S["f2"])
    sync.run_feed(S["f2"])
    assert len(setup.outbox) == n and alerts() == [("feed", "source_gone", 2)]   # Problem trotzdem erfasst
    with SessionLocal() as db:
        db.query(Alert).delete()
        u = db.get(User, S["user"])
        u.notify_enabled, u.email = True, ""
        db.commit()
    sync.run_feed(S["f2"])
    sync.run_feed(S["f2"])
    assert len(setup.outbox) == n


def test_eigene_adresse_hat_vorrang(setup):
    with SessionLocal() as db:
        db.query(Alert).delete()
        db.get(User, S["user"]).notify_email = "privat@example.org"
        db.commit()
    sync.run_feed(S["f2"])
    sync.run_feed(S["f2"])
    assert setup.outbox[-1]["to"] == ["privat@example.org"]


def test_mailserver_kaputt_bricht_sync_nicht_ab(setup):
    with SessionLocal() as db:
        db.query(Alert).delete()
        db.get(MailConfig, 1).port = 1      # nichts hört dort
        db.commit()
    sync.run_feed(S["f2"])
    sync.run_feed(S["f2"])                  # Versand scheitert → nur Log, kein Fehler nach außen
    with SessionLocal() as db:
        assert db.query(Alert).one().notified_at is None   # beim nächsten Mal erneut versuchen
        db.get(MailConfig, 1).port = setup.server_address[1]
        db.commit()


# ---------------------------------------------------------------- Texte
def test_icloud_anleitung():
    with SessionLocal() as db:
        u = db.get(User, S["user"])
        acc = Account(owner_id=u.id, name="iCloud", url="https://caldav.icloud.com/", username="x@icloud.com",
                      password_enc="")
        db.add(acc)
        db.flush()
        a = Alert(owner_id=u.id, kind="account", ref_id=acc.id, category="auth", fail_count=2,
                  first_failed_at=datetime.now(timezone.utc), last_error="AuthorizationError: 401")
        subject, body = notify.compose(db, a, u)
        db.rollback()
    assert "account.apple.com" in body and "App-spezifische Passwörter" in body
    assert "Apple-ID-Passwort funktioniert hier nicht" in body


# ---------------------------------------------------------------- Oberfläche
def test_admin_seite_nur_fuer_admins(admin, monkeypatch):
    assert "Nutzer (" in admin.get("/admin").text and "Erika" in admin.get("/admin").text
    with SessionLocal() as db:
        db.get(User, S["user"]).is_admin = False
        db.commit()
    c = TestClient(main.app)
    with c:
        pass
    from test_family import FakeOAuth, login_as
    from app import settings
    fake = FakeOAuth()
    monkeypatch.setattr(main, "oauth", fake)
    monkeypatch.setattr(settings, "OIDC_ENABLED", True)
    c, _ = login_as(fake.oidc, "sub-nicht-admin", "nichtadmin")
    assert c.get("/admin").status_code == 404
    assert 'href="/admin"' not in c.get("/").text


def test_testmail_und_benachrichtigungs_einstellungen(admin, setup):
    r = admin.post("/admin/mail/test", {"to": "test@example.org"})
    assert "Test-E-Mail an test@example.org verschickt" in r.text
    assert setup.outbox[-1]["to"] == ["test@example.org"]
    r = admin.post("/settings/notifications", {"notify_email": "kaputt", "notify_enabled": "on"})
    assert "Ungültige E-Mail-Adresse" in r.text
    r = admin.post("/settings/notifications", {"notify_email": "admin@example.org", "notify_enabled": "on"})
    assert "gespeichert" in r.text
    r = admin.post("/settings/notifications/test")
    assert setup.outbox[-1]["to"] == ["admin@example.org"]


def test_passwortaenderung_loest_sofortigen_neuversuch_aus(admin):
    with SessionLocal() as db:   # eigenes Konto + Quelle des Admins, damit andere Tests unberührt bleiben
        owner = db.query(User).filter_by(username="admin").one().id
        acc = Account(owner_id=owner, name="Retry", url="http://127.0.0.1:1/", username="u", password_enc=encrypt("x"))
        db.add(acc)
        db.flush()
        f = Feed(owner_id=owner, key="retry", name="Retry", url="http://127.0.0.1:1/x.ics", account_id=acc.id,
                 calendar_url="http://127.0.0.1:1/cal/", fail_count=3, last_sync_at=datetime.now(timezone.utc))
        db.add(f)
        db.commit()
        acc_id, fid = acc.id, f.id
    r = admin.post(f"/accounts/{acc_id}", {"name": "Retry", "url": "http://127.0.0.1:1/", "username": "u",
                                           "password": "neu"})
    assert "in Kürze neu synchronisiert" in r.text
    with SessionLocal() as db:
        f = db.get(Feed, fid)
        assert f.fail_count == 0 and f.last_sync_at is None
        db.delete(f)
        db.delete(db.get(Account, acc_id))
        db.commit()
