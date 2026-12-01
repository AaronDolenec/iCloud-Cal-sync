"""E-Mail-Benachrichtigungen bei dauerhaften Problemen mit Konten (iCloud/CalDAV), Quellen und Freigaben.

Ablauf: Nach jedem Sync/Abruf meldet sync.py Erfolg oder Fehler. Fehler werden pro Problemstelle gezählt
(Konto, Quelle oder Freigabe). Ab `fail_threshold` Fehlschlägen in Folge geht eine Mail mit Anleitung an den
Besitzer, danach höchstens alle `reminder_days` eine Erinnerung. Klappt es wieder, wird das Problem gelöscht
und (optional) eine Entwarnung verschickt.

Alles hier ist „best effort“: Fehler beim Mailversand werden protokolliert, brechen aber nie einen Sync ab.
"""
import logging
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

import requests
from caldav.lib import error as caldav_error

from . import engine, settings
from .crypto import decrypt
from .db import Account, Alert, CalendarShare, Feed, MailConfig, SessionLocal, User

log = logging.getLogger("calsync")

# Problemarten → (Problemstelle, Betreff)
CATEGORIES = {
    "auth": ("account", "Anmeldung beim Kalender-Konto fehlgeschlagen"),
    "caldav": ("account", "Kalender-Server nicht erreichbar"),
    "calendar_missing": (None, "Zielkalender nicht gefunden"),
    "source_gone": ("feed", "Kalender-Link funktioniert nicht mehr"),
    "source_invalid": ("feed", "Kalender-Link liefert keinen Kalender"),
    "source_unreachable": ("feed", "Kalender-Quelle nicht erreichbar"),
}


# ---------------------------------------------------------------- Fehler einordnen
def _status(exc):
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None) or getattr(exc, "status", None) or getattr(exc, "code", None)


def classify(exc, stage):
    """Fehler einer Problemart zuordnen. stage: "source" (ICS-Download) oder "caldav". None = keine Mail."""
    if isinstance(exc, ValueError) and not isinstance(exc, engine.FeedError):
        return None   # Konfigurationsfehler (z. B. kein Zielkalender) – sieht man direkt in der Oberfläche
    if stage == "source":
        if isinstance(exc, engine.FeedError):
            return "source_invalid"
        if isinstance(exc, requests.HTTPError) and _status(exc) in (401, 403, 404, 410):
            return "source_gone"
        return "source_unreachable"
    text = f"{type(exc).__name__} {exc}"
    if isinstance(exc, caldav_error.AuthorizationError) or _status(exc) in (401, 403) \
            or "401" in text or "Unauthorized" in text:
        return "auth"
    if isinstance(exc, caldav_error.NotFoundError) or _status(exc) == 404:
        return "calendar_missing"
    return "caldav"


# ---------------------------------------------------------------- Mailversand
def mail_config(db):
    cfg = db.get(MailConfig, 1)
    if cfg is None:
        cfg = MailConfig(id=1)
        db.add(cfg)
        db.commit()
    return cfg


def mail_ready(cfg):
    return bool(cfg and cfg.enabled and cfg.host and cfg.from_addr)


def send_mail(cfg, to, subject, body):
    """Mail per SMTP senden. Wirft bei Fehlern (Aufrufer fängt ab)."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg.from_name or "calsync", cfg.from_addr))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg.from_addr.split("@")[-1] or None)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    password = decrypt(cfg.password_enc) if cfg.password_enc else ""
    context = ssl.create_default_context()
    if cfg.security == "ssl":
        server = smtplib.SMTP_SSL(cfg.host, int(cfg.port or 465), timeout=20, context=context)
    else:
        server = smtplib.SMTP(cfg.host, int(cfg.port or 587), timeout=20)
    try:
        if cfg.security == "starttls":
            server.starttls(context=context)
        if cfg.username:
            server.login(cfg.username, password)
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


# ---------------------------------------------------------------- Texte
def _footer():
    return (f"\n\n–\nDiese Nachricht wurde automatisch von calsync verschickt ({settings.BASE_URL}).\n"
            "Benachrichtigungen kannst du unter „Einstellungen“ abschalten.")


def _is_icloud(account):
    return "icloud.com" in (account.url or "").lower()


def _affected(db, account):
    names = [f"Quelle „{f.name}“" for f in account.feeds] + [f"Freigabe „{s.name}“" for s in account.shares]
    return "\n".join(f"  • {n}" for n in names) or "  • (derzeit nichts)"


def compose(db, alert, user):
    """(Betreff, Text) für eine Problem-Mail."""
    name = user.display_name or user.username
    err = alert.last_error[:300]
    since = alert.first_failed_at.astimezone(settings.APP_TZ).strftime("%d.%m.%Y %H:%M")
    head = f"Hallo {name},\n\n"
    subject = "calsync: " + CATEGORIES[alert.category][1]

    if alert.kind == "account":
        acc = db.get(Account, alert.ref_id)
        link = f"{settings.BASE_URL}/accounts/{acc.id}"
        if alert.category == "auth" and _is_icloud(acc):
            text = (f"calsync kann sich seit {since} nicht mehr bei iCloud anmelden (Konto „{acc.name}“, "
                    f"Apple-ID {acc.username}). Deine Termine werden deshalb gerade nicht aktualisiert.\n\n"
                    "Das passiert meistens, wenn das app-spezifische Passwort widerrufen wurde oder du das "
                    "Passwort deiner Apple-ID geändert hast – dabei werden alle app-spezifischen Passwörter "
                    "ungültig.\n\n"
                    "So stellst du die Verbindung wieder her:\n"
                    "  1. https://account.apple.com öffnen und mit deiner Apple-ID anmelden.\n"
                    "  2. „Anmeldung und Sicherheit“ → „App-spezifische Passwörter“ wählen.\n"
                    "  3. Ein neues Passwort erzeugen (Name z. B. „calsync“) und kopieren.\n"
                    f"  4. In calsync das Konto öffnen: {link}\n"
                    "  5. Das neue Passwort bei „Neues Passwort“ einfügen und speichern.\n"
                    "  6. Mit „Kalender abrufen“ prüfen – danach wird automatisch wieder synchronisiert.\n\n"
                    "Hinweis: Dein normales Apple-ID-Passwort funktioniert hier nicht.\n")
        elif alert.category == "auth":
            text = (f"calsync kann sich seit {since} nicht mehr beim Kalender-Server anmelden "
                    f"(Konto „{acc.name}“, Benutzer {acc.username}).\n\n"
                    "So stellst du die Verbindung wieder her:\n"
                    "  1. Beim Anbieter des Kalenders prüfen, ob Benutzer und Passwort noch stimmen\n"
                    "     (ggf. ein neues App-Passwort erzeugen).\n"
                    f"  2. In calsync das Konto öffnen: {link}\n"
                    "  3. Das Passwort bei „Neues Passwort“ eintragen und speichern.\n"
                    "  4. Mit „Kalender abrufen“ prüfen.\n")
        else:
            text = (f"Der Kalender-Server für das Konto „{acc.name}“ ist seit {since} nicht erreichbar.\n\n"
                    "Oft ist das eine vorübergehende Störung beim Anbieter – calsync versucht es automatisch "
                    "weiter und meldet sich, sobald es wieder klappt.\n\n"
                    f"Wenn das länger anhält: Konto öffnen ({link}), „Kalender abrufen“ testen und ggf. die "
                    "Server-Adresse prüfen.\n")
        text += f"\nBetroffen:\n{_affected(db, acc)}\n"
    else:
        obj = db.get(Feed if alert.kind == "feed" else CalendarShare, alert.ref_id)
        what = "Quelle" if alert.kind == "feed" else "Freigabe"
        link = f"{settings.BASE_URL}/{'feeds' if alert.kind == 'feed' else 'shares'}/{obj.id}"
        if alert.category == "calendar_missing":
            text = (f"Der Zielkalender der {what} „{obj.name}“ wurde seit {since} nicht mehr gefunden – "
                    "vermutlich wurde er gelöscht oder umbenannt.\n\n"
                    "So behebst du das:\n"
                    f"  1. Die {what} öffnen: {link}\n")
            if alert.kind == "feed":
                text += ("  2. Unten „Gefahrenzone“ → „Events löschen“ (setzt die Verknüpfung zurück).\n"
                         "  3. Einen vorhandenen Zielkalender auswählen, speichern und wieder aktivieren.\n")
            else:
                text += "  2. Die Kalender neu auswählen und speichern.\n"
        elif alert.category == "source_gone":
            text = (f"Der Kalender-Link der Quelle „{obj.name}“ funktioniert seit {since} nicht mehr "
                    "(der Anbieter meldet „nicht gefunden“ bzw. „kein Zugriff“). Meist wurde der Abo-Link "
                    "erneuert oder die Freigabe beim Anbieter beendet.\n\n"
                    "So behebst du das:\n"
                    "  1. Beim Anbieter (z. B. Dienstplan-App, Hochschule) den aktuellen Abo-/ICS-Link kopieren\n"
                    "     (oft unter „Kalender abonnieren“, „iCal“ oder „Export“).\n"
                    f"  2. Die Quelle in calsync öffnen: {link}\n"
                    "  3. Den neuen Link bei „ICS-/Webcal-Link“ eintragen und speichern.\n"
                    "  4. Mit „Vorschau“ prüfen.\n\n"
                    "Bereits übernommene Termine bleiben unverändert im Kalender, bis der Link wieder funktioniert.\n")
        elif alert.category == "source_invalid":
            text = (f"Der Link der Quelle „{obj.name}“ liefert seit {since} keinen gültigen Kalender mehr "
                    "(z. B. eine Anmeldeseite statt der Termine).\n\n"
                    "So behebst du das:\n"
                    "  1. Prüfen, ob der Link im Browser noch eine .ics-Datei liefert.\n"
                    "  2. Falls nicht: beim Anbieter einen neuen Abo-Link erzeugen.\n"
                    f"  3. In calsync bei der Quelle eintragen: {link}\n")
        else:
            text = (f"Die Quelle „{obj.name}“ ist seit {since} nicht erreichbar. Oft ist das eine "
                    "vorübergehende Störung beim Anbieter – calsync versucht es automatisch weiter.\n\n"
                    f"Wenn das länger anhält, den Link prüfen: {link}\n")
    text += f"\nLetzte Fehlermeldung: {err}\n"
    return subject, head + text + _footer()


def compose_recovery(db, alert, user):
    if alert.kind == "account":
        obj = db.get(Account, alert.ref_id)
        what = f"Das Konto „{obj.name}“" if obj else "Dein Konto"
    else:
        obj = db.get(Feed if alert.kind == "feed" else CalendarShare, alert.ref_id)
        what = f"Die {'Quelle' if alert.kind == 'feed' else 'Freigabe'} „{obj.name}“" if obj else "Die Quelle"
    name = user.display_name or user.username
    return ("calsync: Problem behoben",
            f"Hallo {name},\n\n{what} funktioniert wieder – die Termine werden wieder automatisch "
            "aktualisiert. Es ist nichts weiter zu tun." + _footer())


# ---------------------------------------------------------------- Problem erfassen / auflösen
def _target(category, obj_kind, obj_id, account_id):
    """Problemstelle: Konto-Probleme bündeln alle Quellen/Freigaben dieses Kontos in einer Mail."""
    if CATEGORIES[category][0] == "account":
        return "account", account_id
    return obj_kind, obj_id


def report(obj_kind, obj_id, exc=None, stage="caldav", now=None):
    """Ergebnis eines Laufs melden (exc=None → Erfolg). Wird nach dem Sync aufgerufen und fängt alles ab."""
    try:
        _report(obj_kind, obj_id, exc, stage, now or datetime.now(timezone.utc))
    except Exception:
        log.exception("Benachrichtigung für %s %s fehlgeschlagen", obj_kind, obj_id)


def _report(obj_kind, obj_id, exc, stage, now):
    with SessionLocal() as db:
        obj = db.get(Feed if obj_kind == "feed" else CalendarShare, obj_id)
        if obj is None:
            return
        user = db.get(User, obj.owner_id)
        if exc is None:
            targets = [(obj_kind, obj_id)] + ([("account", obj.account_id)] if obj.account_id else [])
            for kind, ref in targets:
                _resolve(db, user, kind, ref)
            return
        category = classify(exc, stage)
        if category is None:
            return
        kind, ref = _target(category, obj_kind, obj_id, obj.account_id)
        if ref is None:
            return
        alert = db.query(Alert).filter_by(kind=kind, ref_id=ref).one_or_none()
        if alert is None:
            alert = Alert(owner_id=obj.owner_id, kind=kind, ref_id=ref, category=category, fail_count=0,
                          first_failed_at=now)
            db.add(alert)
        alert.category = category
        alert.fail_count += 1
        alert.last_error = f"{type(exc).__name__}: {exc}"[:2000]
        db.commit()

        cfg = mail_config(db)
        due = alert.fail_count >= max(1, cfg.fail_threshold) and (
            alert.notified_at is None
            or (cfg.reminder_days > 0 and now - alert.notified_at >= timedelta(days=cfg.reminder_days)))
        to = user.effective_email
        if not (due and mail_ready(cfg) and user.notify_enabled and to):
            return
        subject, body = compose(db, alert, user)
        if alert.notified_at is not None:
            subject = subject.replace("calsync:", "calsync (Erinnerung):", 1)
        try:
            send_mail(cfg, to, subject, body)
        except Exception as e:
            log.warning("Mail an %s fehlgeschlagen: %s", to, e)
            return
        alert.notified_at = now
        alert.notify_count += 1
        db.commit()
        log.info("Benachrichtigung „%s“ an %s verschickt", subject, to)


def _resolve(db, user, kind, ref):
    alert = db.query(Alert).filter_by(kind=kind, ref_id=ref).one_or_none()
    if alert is None:
        return
    was_notified = alert.notified_at is not None
    subject, body = compose_recovery(db, alert, user) if was_notified else (None, None)
    db.delete(alert)
    db.commit()
    cfg = mail_config(db)
    if was_notified and cfg.send_recovery and mail_ready(cfg) and user.notify_enabled and user.effective_email:
        try:
            send_mail(cfg, user.effective_email, subject, body)
        except Exception as e:
            log.warning("Entwarnungs-Mail an %s fehlgeschlagen: %s", user.effective_email, e)


def forget(db, kind, ref_id):
    """Offene Probleme eines gelöschten Objekts entfernen."""
    db.query(Alert).filter_by(kind=kind, ref_id=ref_id).delete()
