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


# ---------------------------------------------------------------- Erinnerung nur für den ersten Termin am Tag
def _feed(first_only):
    from types import SimpleNamespace as NS
    return NS(key="uni", past_days=30, removed=[], rules=[], match_mode="all", location_override="",
              keep_source_alarms=False, title_regex="", title_replace="", summary_prefix="",
              alarms_first_of_day=first_only,
              alarms=[NS(kind="before", minutes=60, days_before=0, time="", only_if="")])


def _alarmed(items):
    out = set()
    for it in items.values():
        for e in Calendar.from_ical(it.ics).walk("VEVENT"):
            if list(e.walk("VALARM")):
                out.add(str(e["SUMMARY"]))
    return out


def _uni():
    day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=3)
    return Calendar.from_ical(_cal(
        vevent("m1", day.replace(hour=10), 2, "Mathe"),          # Montag: 08:00 kommt nach 10:00 in der Datei
        vevent("m0", day.replace(hour=8), 2, "Physik"),
        vevent("m2", day.replace(hour=14), 2, "Chemie"),
        vevent("t1", day.replace(hour=12) + timedelta(days=1), 2, "Informatik"),
        vevent("t0", day.replace(hour=23, minute=30) + timedelta(days=1), 1, "Spät")))


def test_erinnerung_nur_erster_termin_am_tag():
    now = datetime.now(timezone.utc)
    items, rows = engine.build(_feed(True), _uni(), TZ, now)
    assert _alarmed(items) == {"Physik", "Informatik"}
    assert {r.summary for r in rows if r.alarms} == {"Physik", "Informatik"}


def test_erinnerung_fuer_alle_termine_wenn_aus():
    now = datetime.now(timezone.utc)
    items, _ = engine.build(_feed(False), _uni(), TZ, now)
    assert _alarmed(items) == {"Mathe", "Physik", "Chemie", "Informatik", "Spät"}


# ---------------------------------------------------------------- Regeln mit UND/ODER je Regel
def _rule(field, op, value, connector="and", negate=False):
    from types import SimpleNamespace as NS
    return NS(field=field, op=op, value=value, negate=negate, connector=connector)


def _ev(summary, status=""):
    from icalendar import Event
    e = Event()
    e.add("summary", summary)
    if status:
        e.add("X-MICROSOFT-CDO-BUSYSTATUS", status)
    return e


def test_regeln_oder():
    rules = [_rule("SUMMARY", "contains", "Urlaub"), _rule("SUMMARY", "contains", "Gleittag", "or")]
    assert engine.feed_matches(_ev("Urlaub Spanien"), rules)
    assert engine.feed_matches(_ev("Gleittag"), rules)
    assert not engine.feed_matches(_ev("Meeting"), rules)


def test_regeln_und_bindet_staerker_als_oder():
    # Status = OOF UND Titel enthält Urlaub   ODER   Titel enthält Gleittag
    rules = [_rule("X-MICROSOFT-CDO-BUSYSTATUS", "equals", "OOF"),
             _rule("SUMMARY", "contains", "Urlaub"),
             _rule("SUMMARY", "contains", "Gleittag", "or")]
    assert engine.feed_matches(_ev("Urlaub", "OOF"), rules)
    assert not engine.feed_matches(_ev("Urlaub", "BUSY"), rules)
    assert engine.feed_matches(_ev("Gleittag", "BUSY"), rules)
    assert not engine.feed_matches(_ev("Meeting", "OOF"), rules)


def test_alter_oder_modus_bleibt_gueltig():
    rules = [_rule("SUMMARY", "contains", "A"), _rule("SUMMARY", "contains", "B")]
    assert engine.feed_matches(_ev("B"), rules, "any")
    assert not engine.feed_matches(_ev("B"), rules, "all")


def test_migration_oder_schalter_wird_zu_regel_verknuepfung(tmp_path):
    from app.db import init_db
    eng = create_engine(f"sqlite:///{tmp_path}/oder.db")
    with eng.begin() as c:   # Stand vorher: match_mode je Quelle, Regeln ohne connector
        c.execute(text("CREATE TABLE feeds (id INTEGER PRIMARY KEY, owner_id INTEGER, key VARCHAR(60), "
                       "name VARCHAR(200), url TEXT, match_mode VARCHAR(3))"))
        c.execute(text("CREATE TABLE rules (id INTEGER PRIMARY KEY, feed_id INTEGER, field VARCHAR(30), "
                       "op VARCHAR(20), value VARCHAR(300), negate BOOLEAN)"))
        c.execute(text("INSERT INTO feeds VALUES (1, 1, 'a', 'A', 'x', 'any'), (2, 1, 'b', 'B', 'x', 'all')"))
        c.execute(text("INSERT INTO rules VALUES (1, 1, 'SUMMARY', 'contains', 'x', 0), "
                       "(2, 1, 'SUMMARY', 'contains', 'y', 0), (3, 2, 'SUMMARY', 'contains', 'z', 0)"))
    init_db(eng)
    init_db(eng)
    with eng.connect() as c:
        assert dict(c.execute(text("SELECT id, connector FROM rules")).all()) == {1: "or", 2: "or", 3: "and"}
        assert {m for (m,) in c.execute(text("SELECT match_mode FROM feeds"))} == {"all"}
