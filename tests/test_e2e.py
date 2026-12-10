"""End-to-End: Dienstplan-Szenario gegen Radicale.

Die Tests bauen aufeinander auf (Reihenfolge = Dateireihenfolge) und spielen den kompletten Ablauf
durch: Konto → Quelle → Filter/Erinnerung → Vorschau → Probelauf → Sync → Änderungen → Sicherheitsregeln.
"""
import json
import re
from datetime import timedelta

import pytest
from icalendar import Calendar

from conftest import tomorrow_6, vevent, write_feed

FEED = "dienstplan.ics"
BASE = tomorrow_6()
MINE = [vevent("s1", BASE, 8, "Mo Frühdienst", "Max M."),
        vevent("s2", BASE + timedelta(days=2), 8, "Mi Spätdienst", "Max M."),
        vevent("s3", BASE + timedelta(days=4), 8, "Fr Nachtdienst", "Max M.")]
OTHERS = [vevent("o1", BASE, 8, "Mo Frühdienst", "Lena K."),
          vevent("o2", BASE + timedelta(days=1), 8, "Di Spätdienst", "Erika M.")]

S = {}  # geteilter Zustand zwischen den Tests


@pytest.fixture(scope="module")
def arbeit(dav):
    cal = dav.make_calendar(name="Arbeit")
    dav.make_calendar(name="Hochschule")
    # Termin des anderen Jobs – darf nie angefasst werden
    s = BASE.strftime("%Y%m%dT%H%M%S")
    cal.save_event("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:fremd-1\r\n"
                   f"DTSTAMP:20260101T000000Z\r\nDTSTART:{s}\r\nDTEND:{s}\r\n"
                   "SUMMARY:Anderer Job\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    return cal


def uids(cal):
    return {str(e.icalendar_component["UID"]): e.icalendar_component for e in cal.events()}


def own(cal):
    return [e for u, e in uids(cal).items() if u.startswith("calsync-dienstplan-")]


def settings_form(feed_server, **over):
    form = {"name": "Dienstplan", "key": "dienstplan", "url": f"{feed_server}/{FEED}", "account_id": "1",
            "calendar_url": S["cal_url"], "interval_minutes": "30", "past_days": "1", "match_mode": "all",
            "remove_properties": "LOCATION", "title_regex": r"^(Mo|Di|Mi|Do|Fr|Sa|So)\s+",
            "title_replace": "", "enabled": "on", "check_conflicts": "on"}
    form.update(over)
    return form


# ---------------------------------------------------------------- Einrichtung
def test_konto_anlegen(web, radicale_url, arbeit):
    r = web.post("/accounts", {"name": "Radicale", "url": radicale_url, "username": "test", "password": "x"})
    assert "Radicale" in r.text
    r = web.hx_post("/accounts/1/test")
    assert "Arbeit" in r.text and "Hochschule" in r.text
    r = web.hx_get("/calendars?account_id=1")
    S["cal_url"] = re.search(r'value="([^"]+)"[^>]*>Arbeit<', r.text).group(1)


def test_quelle_anlegen(web, feed_server):
    write_feed(FEED, MINE + OTHERS)
    r = web.post("/feeds", {"name": "Dienstplan", "url": f"webcal://{feed_server[7:]}/{FEED}",
                            "account_id": "1", "calendar_url": S["cal_url"], "key": "dienstplan"})
    assert "Dienstplan" in r.text and "Arbeit" in r.text
    web.hx_post("/feeds/1/rules", {"field": "LOCATION", "op": "equals", "value": "Max M."})
    r = web.hx_post("/feeds/1/alarms", {"kind": "at", "days_before": "1", "time": "18:00"})
    assert "am Vortag um 18:00" in r.text
    r = web.post("/feeds/1", settings_form(feed_server))
    assert "Gespeichert" in r.text


def test_ungueltiger_regex_wird_abgelehnt(web, feed_server):
    r = web.post("/feeds/1", settings_form(feed_server, title_regex="(kaputt"))
    assert "ungültiger Regex" in r.text
    web.post("/feeds/1", settings_form(feed_server))


# ---------------------------------------------------------------- Vorschau / Probelauf
def test_vorschau(web):
    r = web.hx_get("/feeds/1/preview")
    assert "<strong>3</strong> von 5" in r.text
    assert "Frühdienst" in r.text


def test_probelauf_schreibt_nichts(web, arbeit):
    r = web.hx_post("/feeds/1/dryrun")
    assert "3 neu" in r.text
    assert len(arbeit.events()) == 1


# ---------------------------------------------------------------- Sync
def test_sync_legt_eigene_schichten_an(web, arbeit):
    r = web.hx_post("/feeds/1/sync")
    assert "3 neu" in r.text
    assert "fremd-1" in uids(arbeit) and len(arbeit.events()) == 4


def test_ort_entfernt_und_titel_umgebaut(arbeit):
    events = own(arbeit)
    assert all("LOCATION" not in e for e in events)
    assert sorted(str(e["SUMMARY"]) for e in events) == ["Frühdienst", "Nachtdienst", "Spätdienst"]


def test_erinnerung_am_vortag_18_uhr(arbeit):
    for e in own(arbeit):
        alarms = [a for a in e.subcomponents if a.name == "VALARM"]
        assert len(alarms) == 1
        start = e["DTSTART"].dt
        when = start + alarms[0]["TRIGGER"].dt
        assert (when.hour, when.minute) == (18, 0)
        assert (start.date() - when.date()).days == 1


def test_zweiter_sync_ist_idempotent(web):
    r = web.hx_post("/feeds/1/sync")
    assert "0 neu · 0 geändert · 0 gelöscht" in r.text


def test_aenderung_und_loeschung(web, arbeit):
    write_feed(FEED, [MINE[0], vevent("s2", BASE + timedelta(days=2), 9, "Mi Spätdienst", "Max M.")] + OTHERS)
    r = web.hx_post("/feeds/1/sync")
    assert "0 neu · 1 geändert · 1 gelöscht" in r.text
    assert len(arbeit.events()) == 3 and "fremd-1" in uids(arbeit)


# ---------------------------------------------------------------- Überschneidungen
def _foreign(cal, uid, start, end, summary, extra=""):
    cal.save_event("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\n"
                   f"UID:{uid}\r\nDTSTAMP:20260101T000000Z\r\nDTSTART{start}\r\nDTEND{end}\r\n"
                   f"SUMMARY:{summary}\r\n{extra}END:VEVENT\r\nEND:VCALENDAR\r\n")


def test_ueberschneidung_wird_gemeldet(web, arbeit):
    day = BASE + timedelta(days=2)   # Spätdienst s2: 06:00–15:00
    t = lambda h: ";TZID=Europe/Berlin:" + day.replace(hour=h).strftime("%Y%m%dT%H%M%S")
    _foreign(arbeit, "zahnarzt", t(10), t(11), "Zahnarzt")
    _foreign(arbeit, "frei", t(11), t(12), "Nur Info", "TRANSP:TRANSPARENT\r\n")            # „frei“ → ignorieren
    _foreign(arbeit, "abends", t(15), t(16), "Direkt danach")                                  # angrenzend
    _foreign(arbeit, "urlaub", ";VALUE=DATE:" + day.strftime("%Y%m%d"),
             ";VALUE=DATE:" + (day + timedelta(days=1)).strftime("%Y%m%d"), "Ganztägig")        # ganztägig → ignorieren
    r = web.hx_post("/feeds/1/sync")
    assert "1 Überschneidung" in r.text and "Spätdienst ↔ Zahnarzt" in r.text
    page = web.get("/feeds/1").text
    assert "Überschneidungen (1)" in page and "Zahnarzt" in page
    assert "1 Überschneidung" in web.get("/").text
    for uid in ("zahnarzt", "frei", "abends", "urlaub"):
        arbeit.event_by_uid(uid).delete()
    r = web.hx_post("/feeds/1/sync")
    assert "Überschneidung" not in r.text
    assert "Überschneidungen (" not in web.get("/feeds/1").text


def test_ueberschneidung_abschaltbar(web, arbeit, feed_server):
    day = BASE + timedelta(days=2)
    t = lambda h: ";TZID=Europe/Berlin:" + day.replace(hour=h).strftime("%Y%m%dT%H%M%S")
    _foreign(arbeit, "zahnarzt2", t(10), t(11), "Zahnarzt")
    web.post("/feeds/1", settings_form(feed_server, check_conflicts=""))
    r = web.hx_post("/feeds/1/sync")
    assert "Überschneidung" not in r.text
    arbeit.event_by_uid("zahnarzt2").delete()
    web.post("/feeds/1", settings_form(feed_server))


# ---------------------------------------------------------------- Sicherheitsregeln
def test_feed_ohne_treffer_loescht_nichts(web, arbeit):
    write_feed(FEED, OTHERS)
    r = web.hx_post("/feeds/1/sync")
    assert "Löschen übersprungen" in r.text
    assert len(arbeit.events()) == 3
    write_feed(FEED, [MINE[0], vevent("s2", BASE + timedelta(days=2), 9, "Mi Spätdienst", "Max M.")] + OTHERS)


def test_uebernahme_ohne_duplikate(web, arbeit):
    from app.db import SessionLocal, SyncedEvent
    with SessionLocal() as db:
        db.query(SyncedEvent).delete()
        db.commit()
    r = web.hx_post("/feeds/1/sync")
    assert "vorhandene Events übernommen" in r.text
    assert len(arbeit.events()) == 3


# ---------------------------------------------------------------- Sammel-ICS
def test_sammel_ics(web, client):
    assert client.get("/ics/" + "x" * 32 + ".ics").status_code == 404
    web.post("/settings/ics-token")
    page = web.get("/settings").text
    url = re.search(r'value="http://testserver(/ics/[^"/]+\.ics)"', page).group(1)
    r = client.get(url)                      # ohne Login abrufbar
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    cal = Calendar.from_ical(r.content)
    events = list(cal.walk("VEVENT"))
    assert sorted(str(e["SUMMARY"]) for e in events) == ["Frühdienst", "Spätdienst"]
    assert all(str(e["UID"]).startswith("calsync-dienstplan-") for e in events)
    assert client.get(url.replace(".ics", "/dienstplan.ics")).status_code == 200
    assert client.get(url.replace(".ics", "/gibtsnicht.ics")).status_code == 404
    # Neuer Link → alter ungültig
    web.post("/settings/ics-token")
    assert client.get(url).status_code == 404


def test_kaputter_feed_loescht_nichts(web, arbeit, feed_server):
    web.post("/feeds/1", settings_form(feed_server, url=f"{feed_server}/gibtsnicht.ics"))
    r = web.hx_post("/feeds/1/sync")
    assert "Fehler" in r.text
    assert len(arbeit.events()) == 3
    web.post("/feeds/1", settings_form(feed_server))


def test_zielkalender_gesperrt_solange_events_existieren(web, feed_server):
    r = web.post("/feeds/1", settings_form(feed_server, calendar_url=S["cal_url"] + "x/"))
    assert "Zielkalender kann nicht geändert werden" in r.text


# ---------------------------------------------------------------- Sonstiges
def test_seiten_und_healthcheck(web, client):
    for url in ("/", "/accounts", "/accounts/1", "/feeds/1", "/feeds/new", "/runs"):
        assert web.get(url).status_code == 200, url
    assert client.get("/healthz").json()["status"] == "ok"


def test_csrf_ohne_token_abgelehnt(client):
    assert client.post("/feeds/1/sync").status_code == 403


def test_purge_loescht_nur_eigene(web, arbeit):
    web.post("/feeds/1/purge")
    assert list(uids(arbeit)) == ["fremd-1"]


# ---------------------------------------------------------------- Statistik (nach Purge noch da)
def test_statistik_ueberlebt_purge(web):
    page = web.get("/stats?feed_id=1").text
    assert "Spätdienst" in page and "Frühdienst" in page
    assert "17,0 Std." in page          # 8 h + 9 h geplant
    assert "Nachtdienst" not in page    # gestrichen → aus der Statistik entfernt
    assert "16,0 Std." in web.get("/stats?feed_id=1&breaks=on").text   # − 2 × 30 Min.
    csv = web.get("/stats?feed_id=1&format=csv")
    assert csv.headers["content-type"].startswith("text/csv") and "Summe" in csv.text


# ---------------------------------------------------------------- Export / Import
def test_regel_mit_oder_verknuepfen(web):
    r = web.hx_post("/feeds/1/rules", {"field": "X-MICROSOFT-CDO-BUSYSTATUS", "op": "equals", "value": "OOF",
                                       "connector": "or"})
    assert "Outlook-Status" in r.text and ">ODER</button>" in r.text
    rid = re.findall(r'/feeds/1/rules/(\d+)/connector', r.text)[-1]
    r = web.hx_post(f"/feeds/1/rules/{rid}/connector")
    assert ">ODER</button>" not in r.text and ">UND</button>" in r.text
    exported = web.get("/settings/export").json()["feeds"][0]["rules"]
    assert exported[-1]["connector"] == "and" and exported[-1]["field"] == "X-MICROSOFT-CDO-BUSYSTATUS"
    web.hx_post(f"/feeds/1/rules/{rid}/delete")


def test_uhrzeit_regel_anlegen(web):
    r = web.hx_post("/feeds/1/rules", {"field": "START_TIME", "op": "after", "value": "25:00", "connector": "or"})
    assert "Ungültige Uhrzeit" in r.text
    r = web.hx_post("/feeds/1/rules", {"field": "START_TIME", "op": "after", "value": "6:00", "connector": "or"})
    assert "Beginn (Uhrzeit)" in r.text and "<code>06:00</code>" in r.text
    rid = re.findall(r'/feeds/1/rules/(\d+)/delete', r.text)[-1]
    exported = web.get("/settings/export").json()["feeds"][0]["rules"]
    assert exported[-1] == {"field": "START_TIME", "op": "after", "value": "06:00", "negate": False, "connector": "or"}
    web.hx_post(f"/feeds/1/rules/{rid}/delete")


def test_import_alter_export_mit_oder_modus(web):
    data = {"calsync_export": 1, "accounts": [], "feeds": [{
        "key": "alt-oder", "name": "Alt", "url": "http://x/alt.ics", "match_mode": "any",
        "rules": [{"field": "SUMMARY", "op": "contains", "value": "Urlaub"},
                  {"field": "SUMMARY", "op": "contains", "value": "Gleittag"}]}]}
    _import(web, data)
    from app.db import Feed, SessionLocal
    with SessionLocal() as db:
        f = db.query(Feed).filter_by(key="alt-oder").one()
        assert [r.connector for r in f.rules] == ["or", "or"] and f.match_mode == "all"
        db.delete(f)
        db.commit()


def test_schalter_erster_termin_des_tages(web):
    r = web.hx_post("/feeds/1/alarms/first-of-day", {"alarms_first_of_day": "on"})
    assert 'name="alarms_first_of_day"' in r.text and "checked" in r.text.split('name="alarms_first_of_day"')[1][:200]
    assert web.get("/settings/export").json()["feeds"][0]["alarms_first_of_day"] is True
    r = web.hx_post("/feeds/1/alarms/first-of-day")         # ausgeschaltet: Checkbox schickt nichts
    assert "checked" not in r.text.split('name="alarms_first_of_day"')[1][:200]


def test_export(web):
    r = web.get("/settings/export")
    data = r.json()
    assert data["calsync_export"] == 1
    assert data["accounts"] == [{"name": "Radicale", "url": data["accounts"][0]["url"], "username": "test"}]
    assert "password" not in json.dumps(data).lower()
    f = data["feeds"][0]
    assert f["key"] == "dienstplan" and f["account"] == "Radicale"
    assert f["rules"] == [{"field": "LOCATION", "op": "equals", "value": "Max M.", "negate": False, "connector": "and"}]
    assert f["alarms"][0]["kind"] == "at" and f["alarms"][0]["time"] == "18:00"
    S["export"] = data


def _import(web, data):
    return web.c.post("/settings/import", data={"csrf_token": web.token},
                      files={"file": ("export.json", json.dumps(data).encode(), "application/json")})


def test_import_aktualisiert_und_legt_an(web):
    data = json.loads(json.dumps(S["export"]))
    data["feeds"][0]["name"] = "Dienstplan (importiert)"
    data["feeds"][0]["alarms"].append({"kind": "before", "minutes": 60, "days_before": 0, "time": "", "only_if": ""})
    new = dict(data["feeds"][0], key="hochschule", name="Hochschule", account="Neues Konto", rules=[], enabled=True)
    data["feeds"].append(new)
    data["accounts"].append({"name": "Neues Konto", "url": "https://caldav.icloud.com/", "username": "x@y.de"})
    r = _import(web, data)
    assert "aktualisiert" in r.text and "angelegt (pausiert)" in r.text and "Passwort setzen" in r.text
    page = web.get("/").text
    assert "Dienstplan (importiert)" in page and "Hochschule" in page
    feed = web.get("/feeds/2").text
    assert "pausiert" in feed and "1 Std. vorher" in feed
    assert "Passwort fehlt" in web.get("/accounts").text


def test_import_ungueltig(web):
    r = _import(web, {"foo": 1})
    assert "Import fehlgeschlagen" in r.text
    bad = json.loads(json.dumps(S["export"]))
    bad["feeds"][0]["title_regex"] = "(kaputt"
    bad["feeds"][0]["name"] = "SOLLTE NICHT GESPEICHERT WERDEN"
    r = _import(web, bad)
    assert "ungültiger Regex" in r.text
    assert "SOLLTE NICHT" not in web.get("/").text


def test_sammel_ics_fuellt_bestand_nach(web, client, feed_server):
    """Events aus der Zeit vor der Sammel-ICS (ohne gespeicherten Inhalt) erscheinen nach dem nächsten Sync."""
    from app.db import SessionLocal, SyncedEvent
    write_feed(FEED, MINE + OTHERS)
    web.post("/feeds/1", settings_form(feed_server))
    web.hx_post("/feeds/1/sync")
    with SessionLocal() as db:
        db.query(SyncedEvent).update({SyncedEvent.ics: ""})
        db.commit()
    r = web.hx_post("/feeds/1/sync")
    assert "0 neu · 0 geändert" in r.text          # kein erneutes Schreiben nötig
    url = re.search(r'value="http://testserver(/ics/[^"/]+\.ics)"', web.get("/settings").text).group(1)
    assert len(list(Calendar.from_ical(client.get(url).content).walk("VEVENT"))) == 3
