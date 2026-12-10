"""Reine Kalender-Logik: Feed laden, filtern, umwandeln, Erinnerungen setzen.

Arbeitet mit beliebigen Objekten, die die Attribute von db.Feed / db.Rule / db.AlarmSpec haben.
"""
import hashlib
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Optional

import requests
from icalendar import Alarm, Calendar, Event

FAR_FUTURE = "9999-12-31T00:00:00+00:00"
FIELDS = {"SUMMARY": "Titel", "LOCATION": "Ort", "DESCRIPTION": "Beschreibung",
          # Outlook „Anzeigen als“: FREE, TENTATIVE, BUSY, OOF (abwesend), WORKINGELSEWHERE
          "X-MICROSOFT-CDO-BUSYSTATUS": "Outlook-Status",
          # Uhrzeit-Felder (Ortszeit), z. B. „Beginn ab 16:00“ für späte Meetings / Weihnachtsfeier
          "START_TIME": "Beginn (Uhrzeit)", "END_TIME": "Ende (Uhrzeit)"}
TEXT_OPS = {"equals": "ist gleich", "contains": "enthält", "startswith": "beginnt mit", "regex": "passt zu Regex"}
TIME_OPS = {"after": "ab", "before": "vor"}
OPS = {**TEXT_OPS, **TIME_OPS}
TIME_FIELDS = {"START_TIME", "END_TIME"}
REMOVABLE = {"LOCATION": "Ort", "DESCRIPTION": "Beschreibung", "URL": "URL", "ORGANIZER": "Organisator",
             "ATTENDEE": "Teilnehmer"}


# ---------------------------------------------------------------- Zeit
def to_aware(value, tz):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=tz)
    if isinstance(value, date):
        return datetime.combine(value, dtime(0, 0), tzinfo=tz)
    raise TypeError(f"Unbekannter Zeitwert: {value!r}")


def ev_start(ev, tz):
    return to_aware(ev["DTSTART"].dt, tz)


def ev_end(ev, tz):
    start = ev_start(ev, tz)
    if "DTEND" in ev:
        return to_aware(ev["DTEND"].dt, tz)
    if "DURATION" in ev:
        return start + ev["DURATION"].dt
    return start + (timedelta(days=1) if not isinstance(ev["DTSTART"].dt, datetime) else timedelta(0))


def is_recurring(ev):
    return "RRULE" in ev or "RDATE" in ev


# ---------------------------------------------------------------- Filter
def text(ev, fld):
    v = ev.get(fld)
    return str(v).strip() if v is not None else ""


def parse_hhmm(value):
    """„7:30“ / „07:30“ → Minuten seit Mitternacht; ValueError bei ungültiger Uhrzeit."""
    m = re.fullmatch(r"\s*([01]?\d|2[0-3])[:.]([0-5]\d)\s*", value or "")
    if not m:
        raise ValueError(f"Ungültige Uhrzeit „{value}“ – bitte HH:MM, z. B. 16:00.")
    return int(m.group(1)) * 60 + int(m.group(2))


def validate_rule(field, op, value):
    """Prüft Feld/Operator/Wert und gibt den normalisierten Wert zurück (ValueError bei Fehler)."""
    if field not in FIELDS or op not in OPS:
        raise ValueError("Ungültige Regel.")
    if (field in TIME_FIELDS) != (op in TIME_OPS):
        raise ValueError("Uhrzeit-Felder brauchen „ab“/„vor“, Textfelder die übrigen Bedingungen.")
    if field in TIME_FIELDS:
        mins = parse_hhmm(value)
        return f"{mins // 60:02d}:{mins % 60:02d}"
    return (value or "").strip()


def time_of_day(ev, fld, tz):
    """Minuten seit Mitternacht (Ortszeit) von Beginn/Ende; None bei ganztägigen Terminen.

    Ein Ende nach Mitternacht (Folgetag) zählt als ≥ 24:00, damit „Ende vor 18:00“ es nicht trifft.
    """
    if not isinstance(ev["DTSTART"].dt, datetime):
        return None
    start = ev_start(ev, tz).astimezone(tz)
    t = start if fld == "START_TIME" else ev_end(ev, tz).astimezone(tz)
    return (t.date() - start.date()).days * 1440 + t.hour * 60 + t.minute


def rule_matches(ev, rule, tz=timezone.utc):
    if rule.field in TIME_FIELDS:
        mins = time_of_day(ev, rule.field, tz) if "DTSTART" in ev else None
        if mins is None:
            return False          # ganztägig: Uhrzeit-Regeln greifen nie (auch nicht umgekehrt)
        limit = parse_hhmm(rule.value)
        if rule.op == "after":
            ok = mins >= limit
        elif rule.op == "before":
            ok = mins < limit
        else:
            raise ValueError(f"Operator {rule.op} passt nicht zu Uhrzeit-Feld")
        return not ok if rule.negate else ok
    value = text(ev, rule.field)
    pattern = (rule.value or "").strip()
    v, p = value.casefold(), pattern.casefold()
    if rule.op == "equals":
        ok = v == p
    elif rule.op == "contains":
        ok = p in v
    elif rule.op == "startswith":
        ok = v.startswith(p)
    elif rule.op == "regex":
        ok = re.search(rule.value, value, re.IGNORECASE) is not None
    else:
        raise ValueError(f"Unbekannter Operator {rule.op}")
    return not ok if rule.negate else ok


def rule_groups(rules, mode="all"):
    """Regeln in ODER-Gruppen teilen: UND bindet stärker als ODER („A UND B ODER C“ = „(A und B) oder C“).

    Jede Regel trägt die Verknüpfung zur vorherigen (connector = and | or). mode="any" ist der frühere
    Schalter „eine Regel reicht“ und verknüpft alle Regeln mit ODER.
    """
    groups = []
    for i, r in enumerate(rules):
        connector = "or" if mode == "any" else (getattr(r, "connector", None) or "and")
        if i == 0 or connector == "or":
            groups.append([])
        groups[-1].append(r)
    return groups


def feed_matches(ev, rules, mode="all", tz=timezone.utc):
    if not rules:
        return True
    return any(all(rule_matches(ev, r, tz) for r in g) for g in rule_groups(rules, mode))


# ---------------------------------------------------------------- Erinnerungen
def alarm_applies(spec, summary):
    return not spec.only_if or re.search(spec.only_if, summary, re.IGNORECASE) is not None


def alarm_trigger(spec, start, tz):
    """Relative (negative) Dauer zum Eventbeginn – funktioniert in allen Clients."""
    if spec.kind == "before":
        return -timedelta(minutes=int(spec.minutes))
    if spec.kind == "at":
        local = start.astimezone(tz)
        h, m = map(int, spec.time.split(":"))
        when = datetime.combine(local.date() - timedelta(days=int(spec.days_before)), dtime(h, m), tzinfo=tz)
        return when - start
    raise ValueError(f"Unbekannte Erinnerungsart {spec.kind}")


def describe_alarm(spec):
    if spec.kind == "before":
        m = int(spec.minutes)
        txt = f"{m // 1440} Tag(e) vorher" if m and m % 1440 == 0 else \
              f"{m // 60} Std. vorher" if m and m % 60 == 0 else f"{m} Min. vorher"
    else:
        d = int(spec.days_before)
        day = {0: "am selben Tag", 1: "am Vortag"}.get(d, f"{d} Tage vorher")
        txt = f"{day} um {spec.time}"
    return txt + (f" (nur wenn Titel ~ „{spec.only_if}“)" if spec.only_if else "")


# ---------------------------------------------------------------- Umwandlung
def new_summary(feed, summary):
    if feed.title_regex:
        summary = re.sub(feed.title_regex, feed.title_replace or "", summary).strip()
    return (feed.summary_prefix or "") + summary


def uid_for(feed_key, orig_uid):
    return f"calsync-{feed_key}-{hashlib.sha1(orig_uid.encode()).hexdigest()[:20]}"


def stable_hash(ics_bytes):
    lines = [l for l in ics_bytes.decode().splitlines() if not l.startswith("DTSTAMP")]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


@dataclass
class Item:
    uid: str
    ics: bytes
    hash: str
    summary: str
    start: datetime
    end_iso: str
    end: Optional[datetime] = None   # None bei wiederkehrenden Events
    recurring: bool = False


@dataclass
class PreviewRow:
    summary: str
    new_summary: str
    start: datetime
    end: datetime
    matched: bool
    recurring: bool
    location: str
    alarms: list = field(default_factory=list)


class FeedError(Exception):
    pass


MAX_FEED_BYTES = 20_000_000
FEED_DEADLINE_SECONDS = 120


def download(url, max_bytes=MAX_FEED_BYTES, deadline=FEED_DEADLINE_SECONDS):
    """ICS herunterladen – mit Verbindungs-/Lese-Timeout, Größenlimit und Gesamtzeitlimit."""
    url = re.sub(r"^webcal://", "https://", url.strip(), flags=re.I)
    if not re.match(r"^https?://", url, re.I):
        raise FeedError("Link muss mit http(s):// oder webcal:// beginnen.")
    t0 = time.monotonic()
    buf = bytearray()
    with requests.get(url, timeout=(15, 60), stream=True, headers={"User-Agent": "calsync-web/1.0"}) as r:
        r.raise_for_status()
        for chunk in r.iter_content(65536):
            buf += chunk
            if len(buf) > max_bytes:
                raise FeedError(f"Feed größer als {max_bytes // 1_000_000} MB.")
            if time.monotonic() - t0 > deadline:
                raise FeedError(f"Download dauerte länger als {deadline} s.")
    return bytes(buf)


def parse(data):
    if not data.lstrip(b"\xef\xbb\xbf \t\r\n").upper().startswith(b"BEGIN:VCALENDAR"):
        raise FeedError("Antwort ist kein Kalender (kein BEGIN:VCALENDAR) – Link abgelaufen oder falsch?")
    try:
        return Calendar.from_ical(data)
    except Exception as e:
        raise FeedError(f"Kalender nicht lesbar: {e}")


def fetch(url):
    return parse(download(url))


def skipped_by_first_of_day(matched, tz):
    """id() der Termine, die keine Erinnerung bekommen, weil am selben Tag ein früherer Termin liegt.

    Gezählt werden Termine mit Uhrzeit (Tag = Ortszeit des Beginns). Ganztägige Termine und wiederkehrende
    Serien bleiben unberührt (eine Serie hat eine gemeinsame Erinnerung für alle Wiederholungen).
    """
    first = {}
    for ev, row in matched:
        if row.recurring or not isinstance(ev["DTSTART"].dt, datetime):
            continue
        day = row.start.astimezone(tz).date()
        if day not in first or row.start < first[day][0]:
            first[day] = (row.start, id(ev))
    keep = {i for _, i in first.values()}
    return {id(ev) for ev, row in matched
            if not row.recurring and isinstance(ev["DTSTART"].dt, datetime) and id(ev) not in keep}


def build(feed, source, tz, now, preview_limit=300):
    """Gibt (items: {uid: Item}, preview: [PreviewRow]) zurück."""
    cutoff = now - timedelta(days=int(feed.past_days))
    removed = feed.removed
    timezones = {str(c["TZID"]): c for c in source.walk("VTIMEZONE")}

    groups, rows, matched_evs = {}, [], []
    for ev in source.walk("VEVENT"):
        if "DTSTART" not in ev:
            continue
        rec = is_recurring(ev)
        start, end = ev_start(ev, tz), ev_end(ev, tz)
        if not rec and end < cutoff:
            continue
        matched = feed_matches(ev, feed.rules, feed.match_mode, tz)
        summary = text(ev, "SUMMARY")
        row = PreviewRow(summary, new_summary(feed, summary) if matched else "", start, end,
                         matched, rec, text(ev, "LOCATION"))
        if matched:
            matched_evs.append((ev, row))
            orig_uid = str(ev.get("UID", "")) or hashlib.sha1(ev.to_ical()).hexdigest()
            groups.setdefault(orig_uid, []).append(ev)
        rows.append(row)

    no_alarm = skipped_by_first_of_day(matched_evs, tz) if getattr(feed, "alarms_first_of_day", False) else set()
    for ev, row in matched_evs:
        if id(ev) not in no_alarm:
            row.alarms = [row.start + alarm_trigger(a, row.start, tz) for a in feed.alarms
                          if alarm_applies(a, row.new_summary)]

    items = {}
    for orig_uid, events in groups.items():
        uid = uid_for(feed.key, orig_uid)
        cal = Calendar()
        cal.add("prodid", "-//calsync-web//DE")
        cal.add("version", "2.0")
        used_tz = {str(e[k].params["TZID"]) for e in events for k in ("DTSTART", "DTEND")
                   if k in e and "TZID" in e[k].params}
        for tzid in sorted(used_tz):
            if tzid in timezones:
                cal.add_component(timezones[tzid])

        ends, starts, end_dts, title, recurring = [], [], [], "", False
        for ev in events:
            e = Event.from_ical(ev.to_ical())
            e["UID"] = uid
            for p in removed:
                e.pop(p, None)
            if feed.location_override:
                e["LOCATION"] = feed.location_override
            summary = new_summary(feed, text(e, "SUMMARY"))
            if "SUMMARY" in e or summary:
                e["SUMMARY"] = summary
            if not feed.keep_source_alarms:
                e.subcomponents = [c for c in e.subcomponents if c.name != "VALARM"]
            start = ev_start(e, tz)
            for spec in ([] if id(ev) in no_alarm else feed.alarms):
                if alarm_applies(spec, summary):
                    a = Alarm()
                    a.add("action", "DISPLAY")
                    a.add("description", summary or "Erinnerung")
                    a.add("trigger", alarm_trigger(spec, start, tz))
                    e.add_component(a)
            e["X-CALSYNC-FEED"] = feed.key
            cal.add_component(e)
            if "RECURRENCE-ID" not in e:
                title = summary
            starts.append(start)
            recurring = recurring or is_recurring(e)
            end_dts.append(ev_end(e, tz))
            ends.append(FAR_FUTURE if is_recurring(e)
                        else ev_end(e, tz).astimezone(timezone.utc).isoformat())
        ics = cal.to_ical()
        items[uid] = Item(uid, ics, stable_hash(ics), title or summary, min(starts), max(ends),
                          None if recurring else max(end_dts), recurring)

    rows.sort(key=lambda r: r.start)
    return items, rows[:preview_limit]


# ---------------------------------------------------------------- Überschneidungen
def find_overlaps(items, others, tz):
    """Überschneidungen zwischen eigenen Items und fremden Terminen.

    items: Iterable[Item]; others: Iterable[(summary, start, end)] (aware datetimes).
    Wiederkehrende eigene Events werden nicht geprüft.
    """
    out = []
    others = sorted(others, key=lambda o: o[1])
    for it in sorted(items, key=lambda i: i.start):
        if it.recurring or it.end is None:
            continue
        for summary, start, end in others:
            if start >= it.end:
                break
            if end > it.start:
                out.append({"summary": it.summary, "start": it.start.astimezone(tz).isoformat(),
                            "end": it.end.astimezone(tz).isoformat(), "other": summary,
                            "other_start": start.astimezone(tz).isoformat(),
                            "other_end": end.astimezone(tz).isoformat()})
    return out


# ---------------------------------------------------------------- Sammel-ICS
def merge_calendars(ics_list, name):
    """Mehrere VCALENDAR-Texte zu einem Kalender zusammenführen (Zeitzonen nur einmal)."""
    cal = Calendar()
    cal.add("prodid", "-//calsync-web//DE")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", name)
    tzs, events = OrderedDict(), []
    for ics in ics_list:
        if not ics:
            continue
        try:
            src = Calendar.from_ical(ics)
        except Exception:
            continue
        for comp in src.subcomponents:
            if comp.name == "VTIMEZONE":
                tzs.setdefault(str(comp["TZID"]), comp)
            elif comp.name == "VEVENT":
                events.append(comp)
    for comp in list(tzs.values()) + events:
        cal.add_component(comp)
    return cal.to_ical()


# ---------------------------------------------------------------- Stunden-Statistik
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September",
          "Oktober", "November", "Dezember"]


def legal_break(hours):
    """Gesetzliche Mindestpause (ArbZG §4): > 6 Std. → 30 Min., > 9 Std. → 45 Min."""
    return 0.75 if hours > 9 else 0.5 if hours > 6 else 0.0


def shift_stats(shifts, year, tz, now, deduct_breaks=False):
    """Stunden je Monat. shifts: Iterable[(summary, start, end)]; Zuordnung nach Beginn (Ortszeit).

    Gibt {"months": [...12 dicts], "total": dict, "titles": [(titel, anzahl, stunden)]} zurück.
    """
    months = [{"month": i + 1, "name": MONTHS[i], "done_n": 0, "done_h": 0.0, "plan_n": 0, "plan_h": 0.0}
              for i in range(12)]
    titles = {}
    for summary, start, end in shifts:
        local = start.astimezone(tz)
        if local.year != year:
            continue
        hours = max(0.0, (end - start).total_seconds() / 3600)
        if deduct_breaks:
            hours -= legal_break(hours)
        m = months[local.month - 1]
        key = "done" if end <= now else "plan"
        m[key + "_n"] += 1
        m[key + "_h"] += hours
        t = titles.setdefault(summary or "(ohne Titel)", [0, 0.0])
        t[0] += 1
        t[1] += hours
    total = {k: sum(m[k] for m in months) for k in ("done_n", "done_h", "plan_n", "plan_h")}
    return {"months": months, "total": total,
            "titles": sorted(((k, v[0], v[1]) for k, v in titles.items()), key=lambda x: -x[2])}


# ---------------------------------------------------------------- Freigaben (ganzer Kalender als ICS)
BUSY_KEEP = {"UID", "DTSTAMP", "DTSTART", "DTEND", "DURATION", "RRULE", "RDATE", "EXDATE", "RECURRENCE-ID",
             "SEQUENCE", "TRANSP", "STATUS"}


def share_component(comp, hide_details):
    """Event für eine Freigabe aufbereiten: Erinnerungen entfernen, optional nur „Belegt“."""
    e = Event.from_ical(comp.to_ical())
    e.subcomponents = [c for c in e.subcomponents if c.name != "VALARM"]
    if hide_details:
        for k in list(e.keys()):
            if k not in BUSY_KEEP:
                del e[k]
        e["SUMMARY"] = "Belegt"
    return e


def build_share(calendars, name, hide_details):
    """calendars: Iterable[Calendar] (je CalDAV-Objekt einer). Gibt (ics_bytes, anzahl_events) zurück."""
    out = Calendar()
    out.add("prodid", "-//calsync-web//DE")
    out.add("version", "2.0")
    out.add("x-wr-calname", name)
    tzs, events, seen = OrderedDict(), [], set()
    for cal in calendars:
        for comp in cal.subcomponents:
            if comp.name == "VTIMEZONE":
                tzs.setdefault(str(comp.get("TZID")), comp)
            elif comp.name == "VEVENT" and "DTSTART" in comp:
                rid = comp.get("RECURRENCE-ID")
                key = (str(comp.get("UID", "")), rid.to_ical() if rid is not None else b"")
                if key in seen:
                    continue
                seen.add(key)
                events.append(share_component(comp, hide_details))
    for comp in list(tzs.values()) + events:
        out.add_component(comp)
    return out.to_ical(), len(events)
