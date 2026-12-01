"""CalDAV-Zugriff und Sync-Ablauf (inkl. Probelauf, Aufräumen, Zeitplaner)."""
import json
import logging
import os
import threading
from urllib.parse import urlsplit
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import caldav
import requests
from caldav.lib.error import DAVError, NotFoundError
from caldav.lib.url import URL
from sqlalchemy import select

from . import engine, notify, settings
from .crypto import decrypt
from .db import CalendarShare, Feed, SessionLocal, ShiftLog, SyncedEvent, SyncRun, utcnow

log = logging.getLogger("calsync")
_locks = defaultdict(threading.Lock)


class Busy(Exception):
    pass


# ---------------------------------------------------------------- CalDAV
def client_for(account, password=None):
    return caldav.DAVClient(url=account.url, username=account.username,
                            password=password if password is not None else decrypt(account.password_enc),
                            timeout=60)


def close_client(client):
    try:
        client.close()
    except Exception:
        pass


def list_calendars(account, password=None):
    """[(url, name)] aller Kalender, die Events können."""
    client = client_for(account, password)
    try:
        out = []
        for c in client.principal().calendars():
            try:
                comps = c.get_supported_components()
                if comps and "VEVENT" not in comps:
                    continue
            except Exception:
                pass
            out.append((str(c.url), c.get_display_name() or str(c.url)))
        return sorted(out, key=lambda x: x[1].casefold())
    finally:
        close_client(client)


def _calendar(client, url):
    """Kalender-Objekt; liegt der Kalender auf einem anderen Host als die Konto-URL (iCloud: caldav.icloud.com →
    pXX-caldav.icloud.com), wird der Client auf diesen Host umgestellt – wie es caldav bei der Discovery auch tut."""
    p = urlsplit(str(url))
    if p.scheme and p.hostname:
        base = URL.objectify(f"{p.scheme}://{p.netloc.rpartition('@')[2]}/")
        cur = client.url
        if (base.scheme, base.hostname, base.port) != (cur.scheme, cur.hostname, cur.port):
            client.url = base
    return caldav.Calendar(client=client, url=url)


def _put(client, cal, ics, url=None):
    if url:
        obj = caldav.Event(client=client, url=url, data=ics.decode(), parent=cal)
        obj.save()
        return str(obj.url)
    return str(cal.save_event(ics.decode()).url)


def _delete(client, cal, url):
    try:
        caldav.Event(client=client, url=url, parent=cal).delete()
    except NotFoundError:
        pass


def _find_own(cal, prefix, start, end):
    """Bereits vorhandene calsync-Events im Kalender finden (Übernahme nach Migration/State-Verlust)."""
    found = {}
    try:
        results = cal.search(start=start, end=end, event=True, expand=False)
    except Exception as e:
        log.warning("Suche nach vorhandenen Events fehlgeschlagen: %s", e)
        return found
    for obj in results:
        try:
            comp = obj.icalendar_component
            uid = str(comp.get("UID", ""))
        except Exception:
            continue
        if uid.startswith(prefix):
            tz = settings.APP_TZ
            end_iso = (engine.FAR_FUTURE if engine.is_recurring(comp)
                       else engine.ev_end(comp, tz).astimezone(timezone.utc).isoformat())
            found[uid] = (str(obj.url), end_iso, engine.text(comp, "SUMMARY"),
                          engine.ev_start(comp, tz).isoformat())
    return found


def _foreign_events(cal, own_prefix, start, end):
    """Fremde Termine (nicht von dieser Quelle) mit Uhrzeit im Zeitraum, wiederkehrende aufgelöst.

    Ganztägige und als „frei“ (TRANSP:TRANSPARENT) markierte Termine werden ignoriert.
    """
    tz = settings.APP_TZ
    out = []
    for obj in cal.search(start=start, end=end, event=True, expand=True):
        try:
            comps = list(obj.icalendar_instance.walk("VEVENT"))
        except Exception:
            continue
        for comp in comps:
            uid = str(comp.get("UID", ""))
            if uid.startswith(own_prefix) or "DTSTART" not in comp:
                continue
            if not isinstance(comp["DTSTART"].dt, datetime):
                continue
            if str(comp.get("TRANSP", "")).upper() == "TRANSPARENT":
                continue
            out.append((engine.text(comp, "SUMMARY") or "(ohne Titel)", engine.ev_start(comp, tz),
                        engine.ev_end(comp, tz)))
    return out


def check_conflicts(cal, feed, items, now):
    """Überschneidungen der künftigen eigenen Events mit anderen Terminen im Zielkalender."""
    future = [i for i in items.values() if not i.recurring and i.end is not None and i.end > now]
    if not future:
        return []
    start = min(i.start for i in future)
    end = min(max(i.end for i in future), now + timedelta(days=400))
    others = _foreign_events(cal, f"calsync-{feed.key}-", start, end)
    return engine.find_overlaps(future, others, settings.APP_TZ)


# ---------------------------------------------------------------- Sync
def _detail(action, summary, start=None):
    return {"action": action, "summary": summary,
            "start": start.astimezone(settings.APP_TZ).strftime("%d.%m.%Y %H:%M") if start else ""}


def run_feed(feed_id, dry_run=False, trigger="manual"):
    """Synchronisiert eine Quelle. Gibt die SyncRun-ID zurück (None, wenn die Quelle nicht mehr existiert)."""
    run_id, exc, stage = _run_feed(feed_id, dry_run, trigger)
    if run_id is not None and not dry_run:
        notify.report("feed", feed_id, exc, stage)   # nach Freigabe der Sperre; fängt alle Fehler ab
    return run_id


def _run_feed(feed_id, dry_run, trigger):
    lock = _locks[feed_id]
    if not lock.acquire(blocking=False):
        raise Busy("Für diese Quelle läuft gerade schon ein Sync.")
    client = None
    failure, stage = None, "source"
    try:
        with SessionLocal() as db:
            feed = db.get(Feed, feed_id)
            if feed is None:      # inzwischen gelöscht
                return None, None, stage
            run = SyncRun(feed_id=feed.id, trigger="dryrun" if dry_run else trigger, dry_run=dry_run)
            db.add(run)
            db.commit()
            details, now = [], datetime.now(timezone.utc)
            try:
                if not feed.account or not feed.calendar_url:
                    raise ValueError("Kein Zielkonto/Zielkalender gewählt.")
                source = engine.fetch(feed.url)
                items, _ = engine.build(feed, source, settings.APP_TZ, now)
                stage = "caldav"
                client = client_for(feed.account)
                cal = _calendar(client, feed.calendar_url)

                state = {e.uid: e for e in feed.events}
                if not state:  # erster Lauf: eigene Events aus früheren Läufen/CLI übernehmen
                    prefix = f"calsync-{feed.key}-"
                    found = _find_own(cal, prefix, now - timedelta(days=int(feed.past_days) + 1),
                                      now + timedelta(days=3 * 365))
                    for uid, (url, end_iso, summ, start_iso) in found.items():
                        se = SyncedEvent(feed_id=feed.id, uid=uid, url=url, hash="", end_iso=end_iso, summary=summ,
                                         start_iso=start_iso)
                        state[uid] = se
                        if not dry_run:
                            db.add(se)
                    if found and not dry_run:
                        db.commit()
                    if found:
                        details.append({"action": "info", "summary": f"{len(found)} vorhandene Events übernommen", "start": ""})

                for uid, item in items.items():
                    old = state.get(uid)
                    if old is not None and old.hash == item.hash:
                        if not old.ics and not dry_run:   # Bestand vor Sammel-ICS: Inhalt nachtragen
                            old.ics = item.ics.decode()
                        continue
                    action = "update" if old is not None else "create"
                    if not dry_run:
                        url = _put(client, cal, item.ics, old.url if old is not None else None)
                        if old is None:
                            old = SyncedEvent(feed_id=feed.id, uid=uid, url=url)
                            db.add(old)
                        old.url, old.hash, old.end_iso = url, item.hash, item.end_iso
                        old.summary, old.start_iso = item.summary, item.start.isoformat()
                        old.ics = item.ics.decode()
                        db.commit()   # sofort festhalten: bei Absturz mitten im Sync keine Duplikate
                    if action == "update":
                        run.updated += 1
                    else:
                        run.created += 1
                    details.append(_detail(action, item.summary, item.start))

                future_state = [se for se in state.values() if datetime.fromisoformat(se.end_iso) >= now]
                if not items and future_state:
                    run.status = "warning"
                    run.message = "Feed lieferte 0 passende Events – Löschen übersprungen (Sicherheit)."
                else:
                    for uid, se in list(state.items()):
                        if uid in items:
                            continue
                        if datetime.fromisoformat(se.end_iso) < now:
                            continue   # Vergangenheit bleibt im Kalender und in der DB (Statistik)
                        if not dry_run:
                            _delete(client, cal, se.url)
                            if se.id is not None:
                                db.delete(se)
                            db.commit()
                        run.deleted += 1
                        details.append(_detail("delete", se.summary,
                                               datetime.fromisoformat(se.start_iso) if se.start_iso else None))
                run.total = len(items)
                if not dry_run and run.status == "running":
                    _update_shift_log(db, feed, items, now)
                if feed.check_conflicts:
                    try:
                        conflicts = check_conflicts(cal, feed, items, now)
                    except Exception as e:
                        log.warning("[%s] Überschneidungsprüfung fehlgeschlagen: %s", feed.key, e)
                        conflicts = []
                    run.conflicts = len(conflicts)
                    for c in conflicts:
                        details.append({"action": "conflict", "summary": f"{c['summary']} ↔ {c['other']}",
                                        "start": datetime.fromisoformat(c["start"]).strftime("%d.%m.%Y %H:%M")})
                    if not dry_run:
                        feed.conflicts = json.dumps(conflicts, ensure_ascii=False)
                elif not dry_run:
                    feed.conflicts = "[]"
                if run.status == "running":
                    run.status = "ok"
                if not dry_run:
                    feed.last_status, feed.last_error, feed.fail_count = run.status, run.message, 0
            except Exception as e:
                failure = e
                if isinstance(e, (engine.FeedError, ValueError, requests.RequestException, DAVError)):
                    log.warning("[%s] Sync fehlgeschlagen: %s", feed.key, e)
                else:
                    log.exception("[%s] Sync fehlgeschlagen", feed.key)
                db.rollback()
                feed = db.get(Feed, feed_id)
                run = db.get(SyncRun, run.id)
                run.status, run.message = "error", f"{type(e).__name__}: {e}"[:2000]
                if not dry_run:
                    feed.last_status, feed.last_error = "error", run.message
                    feed.fail_count = (feed.fail_count or 0) + 1
            run.details = json.dumps(details, ensure_ascii=False)
            run.finished_at = utcnow()
            if not dry_run:
                feed.last_sync_at = now
            db.commit()
            return run.id, failure, stage
    finally:
        if client is not None:
            close_client(client)
        lock.release()


def _update_shift_log(db, feed, items, now):
    """Statistik-Log nachführen: neue/geänderte Termine eintragen, abgesagte künftige entfernen."""
    log_rows = {r.uid: r for r in feed.shifts}
    for uid, it in items.items():
        if it.recurring or it.end is None:
            continue
        start = it.start.astimezone(timezone.utc).isoformat()
        end = it.end.astimezone(timezone.utc).isoformat()
        row = log_rows.get(uid)
        if row is None:
            db.add(ShiftLog(feed_id=feed.id, uid=uid, summary=it.summary, start_iso=start, end_iso=end))
        elif (row.summary, row.start_iso, row.end_iso) != (it.summary, start, end):
            row.summary, row.start_iso, row.end_iso = it.summary, start, end
    for uid, row in log_rows.items():
        if uid not in items and datetime.fromisoformat(row.end_iso) > now:
            db.delete(row)


def purge_feed(feed_id):
    """Alle von dieser Quelle angelegten Events aus dem Zielkalender löschen."""
    lock = _locks[feed_id]
    if not lock.acquire(blocking=False):
        raise Busy("Für diese Quelle läuft gerade ein Sync.")
    try:
        with SessionLocal() as db:
            feed = db.get(Feed, feed_id)
            run = SyncRun(feed_id=feed.id, trigger="purge")
            cleanup = []
            n = 0
            if feed.account and feed.calendar_url:
                client = client_for(feed.account)
                cal = _calendar(client, feed.calendar_url)
                cleanup.append(client)
                urls = {e.url for e in feed.events}
                now = datetime.now(timezone.utc)
                urls |= {v[0] for v in _find_own(cal, f"calsync-{feed.key}-", now - timedelta(days=3 * 365),
                                                    now + timedelta(days=5 * 365)).values()}
                for url in urls:
                    _delete(client, cal, url)
                    n += 1
            for e in list(feed.events):
                db.delete(e)
            run.deleted, run.status, run.finished_at = n, "ok", utcnow()
            run.message = f"{n} Events aus „{feed.calendar_name}“ gelöscht."
            feed.conflicts = "[]"
            feed.last_status = "geleert"
            db.add(run)
            db.commit()
            for c in cleanup:
                close_client(c)
            return n
    finally:
        lock.release()


# ---------------------------------------------------------------- Freigaben
def refresh_share(share_id):
    """Kalender einer Freigabe abrufen und als ICS zwischenspeichern.

    Bei Fehlern bleibt der letzte erfolgreiche Stand erhalten und wird weiter ausgeliefert.
    """
    found, exc = _refresh_share(share_id)
    if found:
        notify.report("share", share_id, exc, "caldav")


def _refresh_share(share_id):
    lock = _locks[("share", share_id)]
    if not lock.acquire(blocking=False):
        raise Busy("Diese Freigabe wird gerade aktualisiert.")
    client = None
    failure = None
    try:
        with SessionLocal() as db:
            share = db.get(CalendarShare, share_id)
            if share is None:
                return False, None
            now = datetime.now(timezone.utc)
            try:
                if not share.calendar_list:
                    raise ValueError("Keine Kalender ausgewählt.")
                client = client_for(share.account)
                start = now - timedelta(days=int(share.past_days))
                end = now + timedelta(days=int(share.future_days))
                cals = []
                for url, _ in share.calendar_list:
                    for obj in _calendar(client, url).search(start=start, end=end, event=True, expand=False):
                        try:
                            cals.append(obj.icalendar_instance)
                        except Exception as e:
                            log.warning("[Freigabe %s] Event nicht lesbar: %s", share.id, e)
                ics, n = engine.build_share(cals, share.name, share.hide_details)
                share.cached_ics, share.event_count = ics.decode(), n
                share.last_status, share.last_error, share.fail_count = "ok", "", 0
                share.last_success_at = now
            except Exception as e:
                failure = e
                log.warning("[Freigabe %s] Aktualisierung fehlgeschlagen: %s", share_id, e)
                db.rollback()
                share = db.get(CalendarShare, share_id)
                share.last_status, share.last_error = "error", f"{type(e).__name__}: {e}"[:2000]
                share.fail_count = (share.fail_count or 0) + 1
            share.last_refresh_at = now
            db.commit()
            return True, failure
    finally:
        if client is not None:
            close_client(client)
        lock.release()


# ---------------------------------------------------------------- Zeitplaner
def next_due(last, interval_minutes, fail_count):
    """Nächster Lauf; bei Fehlern exponentiell seltener (max. MAX_BACKOFF_MINUTES)."""
    if last is None:
        return None
    interval = max(5, int(interval_minutes or 30))
    if fail_count:
        interval = min(interval * 2 ** min(int(fail_count), 8), max(interval, settings.MAX_BACKOFF_MINUTES))
    return last + timedelta(minutes=interval)


def _due(rows, now):
    out = []
    for r in rows:
        due = next_due(r[1], r[2], r[3])
        if due is None or due <= now:
            out.append(r[0])
    return out


def due_feeds(now=None):
    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        rows = [(f.id, f.last_sync_at, f.interval_minutes, f.fail_count)
                for f in db.scalars(select(Feed).where(Feed.enabled.is_(True))).all()
                if f.account_id and f.calendar_url]
    return _due(rows, now)


def due_shares(now=None):
    now = now or datetime.now(timezone.utc)
    with SessionLocal() as db:
        rows = [(s.id, s.last_refresh_at, s.interval_minutes, s.fail_count)
                for s in db.scalars(select(CalendarShare).where(CalendarShare.enabled.is_(True))).all()]
    return _due(rows, now)


def mark_interrupted_runs():
    """Nach einem Neustart: Läufe, die noch auf „running“ stehen, als abgebrochen markieren."""
    with SessionLocal() as db:
        for r in db.scalars(select(SyncRun).where(SyncRun.status == "running")).all():
            r.status, r.message, r.finished_at = "error", "Abgebrochen (Neustart des Dienstes).", utcnow()
        db.commit()


_last_cleanup = 0.0


def _cleanup_runs(keep_days=60):
    global _last_cleanup
    if time.time() - _last_cleanup < 3600:
        return
    _last_cleanup = time.time()
    with SessionLocal() as db:
        cutoff = utcnow() - timedelta(days=keep_days)
        for r in db.scalars(select(SyncRun).where(SyncRun.started_at < cutoff)).all():
            db.delete(r)
        db.commit()


class Scheduler:
    """Zeitplaner mit Selbstheilung.

    - Syncs laufen in einem Thread-Pool: eine hängende Quelle blockiert die anderen nicht.
    - Ein Watchdog startet die Zeitplaner-Schleife neu, falls sie stirbt.
    - Hängt die Schleife oder ein Sync länger als erlaubt, beendet sich der Prozess bewusst
      (Exit-Code 70) – Docker (restart: unless-stopped) startet ihn sauber neu.
    """
    TICK = 15
    STALE_SECONDS = 300

    def __init__(self, exit_fn=None):
        self.stop = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=settings.SYNC_WORKERS, thread_name_prefix="sync")
        self.inflight = {}          # key -> (future, started_monotonic)
        self.heartbeat = time.monotonic()
        self.loop_thread = None
        self.watchdog_thread = None
        self.restarts = 0
        self.problem = ""
        self._exit = exit_fn or (lambda code: os._exit(code))

    # -- Lebenszyklus
    def start(self):
        mark_interrupted_runs()
        self._start_loop()
        self.watchdog_thread = threading.Thread(target=self._watchdog, name="watchdog", daemon=True)
        self.watchdog_thread.start()
        log.info("Zeitplaner gestartet (%d Worker)", settings.SYNC_WORKERS)

    def shutdown(self):
        self.stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _start_loop(self):
        self.heartbeat = time.monotonic()
        self.loop_thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self.loop_thread.start()

    # -- Schleife
    def _loop(self):
        while not self.stop.is_set():
            self.heartbeat = time.monotonic()
            try:
                self.tick()
            except Exception:
                log.exception("Zeitplaner-Fehler (wird fortgesetzt)")
            self.stop.wait(self.TICK)

    def tick(self):
        self._reap()
        now = datetime.now(timezone.utc)
        for fid in due_feeds(now):
            self.submit(("feed", fid), run_feed, fid, trigger="schedule")
        for sid in due_shares(now):
            self.submit(("share", sid), refresh_share, sid)
        _cleanup_runs()

    def submit(self, key, fn, *args, **kw):
        if key in self.inflight or self.stop.is_set():
            return False
        self.inflight[key] = (self.pool.submit(self._safe, key, fn, *args, **kw), time.monotonic())
        return True

    @staticmethod
    def _safe(key, fn, *args, **kw):
        try:
            fn(*args, **kw)
        except Busy:
            pass
        except Exception:
            log.exception("Hintergrund-Job %s fehlgeschlagen", key)

    def _reap(self):
        for key, (fut, _) in list(self.inflight.items()):
            if fut.done():
                del self.inflight[key]

    def hung_jobs(self):
        limit = settings.SYNC_HUNG_MINUTES * 60
        now = time.monotonic()
        return [k for k, (fut, started) in list(self.inflight.items()) if not fut.done() and now - started > limit]

    # -- Überwachung
    def health(self):
        """(ok, text) für /healthz."""
        if self.problem:
            return False, self.problem
        if self.loop_thread is None:
            return True, "nicht gestartet" if settings.SCHEDULER_ENABLED else "deaktiviert"
        age = time.monotonic() - self.heartbeat
        if age > self.STALE_SECONDS:
            return False, f"Zeitplaner reagiert seit {int(age)} s nicht"
        return True, "ok"

    def check(self):
        """Eine Watchdog-Runde (separat aufrufbar für Tests)."""
        if self.stop.is_set():
            return
        if self.loop_thread is None or not self.loop_thread.is_alive():
            self.restarts += 1
            log.error("Zeitplaner-Schleife beendet – Neustart #%d", self.restarts)
            self._start_loop()
            return
        age = time.monotonic() - self.heartbeat
        hung = self.hung_jobs()
        if age > self.STALE_SECONDS or hung:
            self.problem = f"hängt (Schleife {int(age)} s, Jobs {hung})"
            log.critical("Zeitplaner %s – Prozess wird für einen sauberen Neustart beendet", self.problem)
            for h in logging.getLogger().handlers:
                try:
                    h.flush()
                except Exception:
                    pass
            self._exit(70)

    def _watchdog(self):
        while not self.stop.wait(30):
            try:
                self.check()
            except Exception:
                log.exception("Watchdog-Fehler")


scheduler = Scheduler()
