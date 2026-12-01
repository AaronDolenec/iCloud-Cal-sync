"""Unit-Tests für die reine Logik (ohne Server)."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from icalendar import Calendar
from sqlalchemy import create_engine, inspect, text

from app import engine
from conftest import TZ_BERLIN, vevent

TZ = ZoneInfo("Europe/Berlin")


def item(summary, start, hours, recurring=False):
    return engine.Item(uid=summary, ics=b"", hash="", summary=summary, start=start, end_iso="",
                       end=None if recurring else start + timedelta(hours=hours), recurring=recurring)


def dt(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


# ---------------------------------------------------------------- Überschneidungen
def test_overlap_gefunden():
    res = engine.find_overlaps([item("Spätdienst", dt(3, 13), 8)], [("Zahnarzt", dt(3, 15), dt(3, 16))], TZ)
    assert len(res) == 1 and res[0]["other"] == "Zahnarzt" and res[0]["summary"] == "Spätdienst"


def test_angrenzend_ist_keine_ueberschneidung():
    res = engine.find_overlaps([item("Frühdienst", dt(3, 6), 8)],
                               [("Vorher", dt(3, 5), dt(3, 6)), ("Nachher", dt(3, 14), dt(3, 15))], TZ)
    assert res == []


def test_wiederkehrend_wird_nicht_geprueft():
    res = engine.find_overlaps([item("Serie", dt(3, 6), 8, recurring=True)], [("X", dt(3, 7), dt(3, 8))], TZ)
    assert res == []


def test_mehrere_ueberschneidungen():
    items = [item("A", dt(3, 6), 8), item("B", dt(4, 6), 8)]
    others = [("X", dt(3, 7), dt(3, 8)), ("Y", dt(3, 13), dt(4, 7))]
    assert {(o["summary"], o["other"]) for o in engine.find_overlaps(items, others, TZ)} == \
        {("A", "X"), ("A", "Y"), ("B", "Y")}


# ---------------------------------------------------------------- Sammel-ICS
def _cal(*events):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\n" + TZ_BERLIN + "".join(events)
            + "END:VCALENDAR\r\n")


def test_merge_calendars():
    start = datetime(2026, 12, 3, 6)
    merged = Calendar.from_ical(engine.merge_calendars(
        [_cal(vevent("a", start, 8, "A")), _cal(vevent("b", start, 8, "B")), "", "kaputt"], "Test"))
    assert [str(e["UID"]) for e in merged.walk("VEVENT")] == ["a", "b"]
    assert len(list(merged.walk("VTIMEZONE"))) == 1
    assert str(merged["X-WR-CALNAME"]) == "Test"


# ---------------------------------------------------------------- Statistik
def test_shift_stats():
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    shifts = [("Früh", dt(3, 6), dt(3, 14)),             # 8 h, geleistet
              ("Nacht", dt(31, 21), dt(31, 21) + timedelta(hours=10)),  # 10 h, geplant, Dez (Beginn zählt)
              ("Früh", datetime(2026, 11, 2, 6, tzinfo=TZ), datetime(2026, 11, 2, 11, tzinfo=TZ)),  # 5 h
              ("Alt", datetime(2025, 5, 1, 6, tzinfo=TZ), datetime(2025, 5, 1, 14, tzinfo=TZ))]   # anderes Jahr
    s = engine.shift_stats(shifts, 2026, TZ, now)
    dec, nov = s["months"][11], s["months"][10]
    assert (dec["done_n"], dec["done_h"], dec["plan_n"], dec["plan_h"]) == (1, 8, 1, 10)
    assert (nov["done_n"], nov["done_h"]) == (1, 5)
    assert s["total"]["done_h"] == 13 and s["total"]["plan_h"] == 10
    assert s["titles"][0] == ("Früh", 2, 13)

    b = engine.shift_stats(shifts, 2026, TZ, now, deduct_breaks=True)
    assert b["months"][11]["done_h"] == 7.5      # 8 h − 30 Min.
    assert b["months"][11]["plan_h"] == 9.25     # 10 h − 45 Min.
    assert b["months"][10]["done_h"] == 5        # ≤ 6 h: keine Pause


# ---------------------------------------------------------------- Migration
def test_migrate_ergaenzt_fehlende_spalten(tmp_path):
    from app.db import init_db
    eng = create_engine(f"sqlite:///{tmp_path}/alt.db")
    with eng.begin() as c:   # Stand vor Phase 2: users ohne ics_token
        c.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(150), display_name VARCHAR(200),"
                       " email VARCHAR(200), password_hash VARCHAR(300), oidc_sub VARCHAR(300), created_at DATETIME)"))
        c.execute(text("INSERT INTO users (id, username) VALUES (1, 'admin')"))
    init_db(eng)
    init_db(eng)   # idempotent
    cols = {c["name"] for c in inspect(eng).get_columns("users")}
    assert "ics_token" in cols
    with eng.connect() as c:
        assert c.execute(text("SELECT ics_token FROM users")).scalar() == ""
    assert "check_conflicts" in {c["name"] for c in inspect(eng).get_columns("feeds")}
