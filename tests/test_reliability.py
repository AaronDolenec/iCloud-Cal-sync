"""Zuverlässigkeit: Feed-Prüfung, Backoff, Watchdog, Neustart-Aufräumen, Fehlerseiten."""
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import engine, main, settings, sync
from app.db import Feed, SessionLocal, SyncRun
from conftest import FEED_DIR, Session

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


# ---------------------------------------------------------------- Feed-Prüfung
def test_html_statt_kalender_wird_abgelehnt():
    with pytest.raises(engine.FeedError, match="kein Kalender"):
        engine.parse(b"<!doctype html><html>Login</html>")
    assert engine.parse(b"\xef\xbb\xbf\r\nBEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n") is not None


def test_zu_grosser_feed(feed_server):
    (FEED_DIR / "gross.ics").write_bytes(b"BEGIN:VCALENDAR\r\n" + b"X" * 200_000)
    with pytest.raises(engine.FeedError, match="größer"):
        engine.download(f"{feed_server}/gross.ics", max_bytes=100_000)


def test_ungueltiges_schema():
    with pytest.raises(engine.FeedError):
        engine.download("file:///etc/passwd")


# ---------------------------------------------------------------- Backoff
def test_next_due_backoff():
    assert sync.next_due(None, 30, 0) is None
    assert sync.next_due(NOW, 30, 0) == NOW + timedelta(minutes=30)
    assert [sync.next_due(NOW, 30, n) - NOW for n in (1, 2, 3, 4, 10)] == \
        [timedelta(minutes=m) for m in (60, 120, 240, 360, 360)]
    assert sync.next_due(NOW, 720, 3) == NOW + timedelta(minutes=720)   # langes Intervall bleibt
    assert sync.next_due(NOW, 1, 0) == NOW + timedelta(minutes=5)        # Minimum 5 Min.


def test_fehler_zaehlen_hoch_und_erfolg_setzt_zurueck(feed_server):
    with SessionLocal() as db:
        f = db.get(Feed, 1)
        good_url, f.url = f.url, f"{feed_server}/gibtsnicht.ics"
        f.fail_count = 0
        db.commit()
    sync.run_feed(1)
    sync.run_feed(1)
    with SessionLocal() as db:
        f = db.get(Feed, 1)
        assert f.fail_count == 2 and f.last_status == "error"
        f.url = good_url
        db.commit()
    sync.run_feed(1)
    with SessionLocal() as db:
        assert db.get(Feed, 1).fail_count == 0


def test_geloeschte_quelle():
    assert sync.run_feed(999999) is None


# ---------------------------------------------------------------- Watchdog
@pytest.fixture
def sched(monkeypatch):
    exits = []
    s = sync.Scheduler(exit_fn=exits.append)
    monkeypatch.setattr(s, "tick", lambda: None)   # keine echten Syncs im Test
    s.exits = exits
    yield s
    s.shutdown()


def test_watchdog_startet_gestorbene_schleife_neu(sched):
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    sched.loop_thread = dead
    sched.check()
    assert sched.restarts == 1 and sched.loop_thread.is_alive() and not sched.exits


def test_watchdog_beendet_prozess_bei_haengendem_sync(sched, monkeypatch):
    sched._start_loop()
    monkeypatch.setattr(settings, "SYNC_HUNG_MINUTES", 5)
    sched.inflight[("feed", 1)] = (Future(), time.monotonic() - 6 * 60)
    sched.check()
    assert sched.exits == [70]
    assert sched.health()[0] is False


def test_watchdog_beendet_prozess_bei_stehender_schleife(sched):
    sched._start_loop()
    sched.heartbeat = time.monotonic() - sched.STALE_SECONDS - 1
    sched.check()
    assert sched.exits == [70]


def test_job_wird_nicht_doppelt_gestartet(sched):
    started = threading.Event()
    release = threading.Event()

    def job():
        started.set()
        release.wait(5)

    assert sched.submit(("feed", 1), job) is True
    started.wait(5)
    assert sched.submit(("feed", 1), job) is False
    release.set()
    sched.inflight[("feed", 1)][0].result(5)
    sched._reap()
    assert ("feed", 1) not in sched.inflight


def test_fehler_im_job_bleibt_im_job(sched):
    def boom():
        raise RuntimeError("kaputt")
    sched.submit(("feed", 2), boom)
    sched.inflight[("feed", 2)][0].result(5)   # kein Fehler nach außen


def test_abgebrochene_laeufe_nach_neustart():
    with SessionLocal() as db:
        db.add(SyncRun(feed_id=1, status="running"))
        db.commit()
    sync.mark_interrupted_runs()
    with SessionLocal() as db:
        assert db.query(SyncRun).filter(SyncRun.status == "running").count() == 0


# ---------------------------------------------------------------- Web
def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_unerwarteter_fehler_zeigt_fehlerseite(monkeypatch, client):
    c = TestClient(main.app, raise_server_exceptions=False)
    Session(c)
    monkeypatch.setattr(engine, "shift_stats", lambda *a, **k: 1 / 0)
    r = c.get("/stats")
    assert r.status_code == 500 and "Interner Fehler" in r.text
    monkeypatch.undo()
    assert c.get("/").status_code == 200      # Dienst läuft weiter


# ---------------------------------------------------------------- CalDAV auf anderem Host (iCloud: pXX-caldav)
def test_kalender_auf_anderem_host(radicale_url, dav):
    """iCloud: Konto-URL caldav.icloud.com, Kalender liegen auf pXX-caldav.icloud.com."""
    import caldav
    cal = dav.make_calendar(name="Anderer Host")
    cal.save_event("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:host-1\r\n"
                   "DTSTAMP:20260101T000000Z\r\nDTSTART:20261201T100000Z\r\nDTEND:20261201T110000Z\r\n"
                   "SUMMARY:x\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    other = radicale_url.replace("127.0.0.1", "localhost")      # gleicher Server, anderer Hostname
    client = caldav.DAVClient(other, username="test", password="x")
    assert len(sync._calendar(client, str(cal.url)).events()) == 1


# ---------------------------------------------------------------- Doppelt abgeschicktes Formular
def test_quelle_doppelt_abgeschickt(client, monkeypatch):
    """Zweite Anfrage legt in der Zwischenzeit (Kalendername wird bei iCloud abgefragt) dieselbe Quelle an."""
    web = Session(client)
    real = main._resolve_calendar

    def parallel_request(db, user, account_id, calendar_url):
        with SessionLocal() as other:
            other.add(Feed(owner_id=user.id, key="doppelt", name="Doppelt", url="http://x/doppelt.ics"))
            other.commit()
        return real(db, user, account_id, calendar_url)

    monkeypatch.setattr(main, "_resolve_calendar", parallel_request)
    r = web.post("/feeds", {"name": "Doppelt", "url": "http://x/doppelt.ics"})
    assert r.status_code == 200 and "Doppelt" in r.text
    with SessionLocal() as db:
        assert db.query(Feed).filter(Feed.key.like("doppelt%")).count() == 1
