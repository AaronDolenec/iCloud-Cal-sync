"""Freigaben: ganze Kalender als ICS-Link."""
import re
from datetime import datetime, timedelta

import pytest
from icalendar import Calendar

from app.db import Account, SessionLocal
from conftest import Session

S = {}


def _ev(uid, start, end, summary, extra=""):
    f = lambda d: d.strftime("%Y%m%dT%H%M%S")
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTAMP:20260101T000000Z\r\nDTSTART;TZID=Europe/Berlin:{f(start)}\r\n"
            f"DTEND;TZID=Europe/Berlin:{f(end)}\r\nSUMMARY:{summary}\r\n{extra}END:VEVENT\r\nEND:VCALENDAR\r\n")


@pytest.fixture(scope="module")
def privat(dav):
    cal = dav.make_calendar(name="Privat")
    d = datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=3)
    cal.save_event(_ev("arzt", d.replace(hour=9), d.replace(hour=10), "Arzttermin",
                       "LOCATION:Praxis\r\nDESCRIPTION:Geheim\r\n"
                       "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:x\r\nTRIGGER:-PT15M\r\nEND:VALARM\r\n"))
    cal.save_event(_ev("sport", d.replace(hour=18), d.replace(hour=19), "Sport", "RRULE:FREQ=WEEKLY\r\n"))
    alt = d - timedelta(days=400)
    cal.save_event(_ev("alt", alt.replace(hour=9), alt.replace(hour=10), "Uralt"))
    return cal


@pytest.fixture(scope="module")
def admin(client):
    return Session(client)


def ics_of(client, url):
    r = client.get(url)
    assert r.status_code == 200, r.text
    return Calendar.from_ical(r.content)


def test_freigabe_anlegen(admin, client, privat, dav):
    names = {c.get_display_name(): str(c.url) for c in dav.calendars()}
    r = admin.post("/shares", {"name": "Familie", "account_id": "1", "calendar_urls": [names["Privat"], names["Arbeit"]],
                               "past_days": "30", "future_days": "365", "interval_minutes": "30", "enabled": "on"})
    assert "Freigabe „Familie“ angelegt" in r.text
    S["url"] = re.search(r'value="http://testserver(/share/[^"]+\.ics)"', r.text).group(1)
    S["id"] = int(re.search(r'id="share-(\d+)"', r.text).group(1))


def test_ics_ohne_login_abrufbar(client):
    cal = ics_of(client, S["url"])
    events = {str(e["SUMMARY"]): e for e in cal.walk("VEVENT")}
    assert "Arzttermin" in events and "Sport" in events
    assert "Anderer Job" in events                     # auch fremde Termine aus „Arbeit“
    assert "Uralt" not in events                       # außerhalb des Zeitfensters
    assert "RRULE" in events["Sport"]                  # Serie bleibt Serie
    assert not list(cal.walk("VALARM"))                # keine Erinnerungen für Abonnenten
    assert str(events["Arzttermin"]["LOCATION"]) == "Praxis"
    assert str(cal["X-WR-CALNAME"]) == "Familie"


def test_nur_belegt(admin, client, dav):
    names = {c.get_display_name(): str(c.url) for c in dav.calendars()}
    admin.post(f"/shares/{S['id']}", {"name": "Familie", "account_id": "1", "calendar_urls": [names["Privat"]],
                                      "past_days": "30", "future_days": "365", "interval_minutes": "30",
                                      "hide_details": "on", "enabled": "on"})
    cal = ics_of(client, S["url"])
    events = list(cal.walk("VEVENT"))
    assert events and all(str(e["SUMMARY"]) == "Belegt" for e in events)
    assert all("LOCATION" not in e and "DESCRIPTION" not in e for e in events)
    assert any("RRULE" in e for e in events)


def test_icloud_stoerung_liefert_letzten_stand(admin, client, monkeypatch):
    import requests
    from app import sync
    before = client.get(S["url"]).content

    def down(*a, **kw):
        raise requests.ConnectionError("iCloud nicht erreichbar")

    real = sync._calendar
    monkeypatch.setattr(sync, "_calendar", down)
    r = admin.post(f"/shares/{S['id']}/refresh")
    assert "Aktualisierung fehlgeschlagen" in r.text
    assert "Der Link liefert weiter den Stand" in admin.get("/shares").text
    assert client.get(S["url"]).content == before
    monkeypatch.setattr(sync, "_calendar", real)
    assert "aktualisiert" in admin.post(f"/shares/{S['id']}/refresh").text


def test_neuer_link_und_deaktivieren(admin, client, dav):
    old = S["url"]
    admin.post(f"/shares/{S['id']}/token")
    assert client.get(old).status_code == 404
    new = re.search(r'value="http://testserver(/share/[^"]+\.ics)"', admin.get("/shares").text).group(1)
    assert client.get(new).status_code == 200
    names = {c.get_display_name(): str(c.url) for c in dav.calendars()}
    admin.post(f"/shares/{S['id']}", {"name": "Familie", "account_id": "1", "calendar_urls": [names["Privat"]],
                                      "enabled": ""})
    assert client.get(new).status_code == 404


def test_ohne_kalender_abgelehnt(admin):
    r = admin.post("/shares", {"name": "Leer", "account_id": "1"})
    assert "Mindestens einen Kalender" in r.text


def test_konto_mit_freigabe_nicht_loeschbar(admin):
    r = admin.post("/accounts/1/delete")
    assert "wird noch verwendet" in r.text and "Familie" in r.text


def test_freigabe_loeschen(admin, client):
    admin.post(f"/shares/{S['id']}/delete")
    assert f'id="share-{S["id"]}"' not in admin.get("/shares").text
