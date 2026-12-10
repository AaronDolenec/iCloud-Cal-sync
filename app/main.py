"""calsync-web – Weboberfläche zum Verwalten von Kalender-Abos → iCloud/CalDAV."""
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import IntegrityError
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from . import engine, notify, settings, sync
from .crypto import decrypt, encrypt, hash_password, verify_password
from .db import (Account, Alert, AlarmSpec, CalendarShare, Feed, MailConfig, Rule, SessionLocal, ShiftLog,
                 SyncedEvent, SyncRun, User, app_config, init_db)

logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("calsync")
BASE = Path(__file__).parent


# ---------------------------------------------------------------- Start/Stop
def ensure_admin():
    if not (settings.LOCAL_LOGIN and settings.ADMIN_PASSWORD):
        return
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.username == settings.ADMIN_USER))
        if not u:
            u = User(username=settings.ADMIN_USER, display_name=settings.ADMIN_USER)
            db.add(u)
        if not verify_password(settings.ADMIN_PASSWORD, u.password_hash):
            u.password_hash = hash_password(settings.ADMIN_PASSWORD)
        u.is_admin = True
        db.commit()


def load_runtime_config():
    """In der Oberfläche gespeicherte Einstellungen (Adresse, OIDC) übernehmen und OIDC-Client neu aufbauen."""
    with SessionLocal() as db:
        c = app_config(db)
        try:
            secret = decrypt(c.oidc_client_secret_enc) if c.oidc_client_secret_enc else ""
        except Exception:
            secret = ""
        settings.apply_runtime(c.base_url, c.oidc_discovery_url, c.oidc_client_id, secret, c.oidc_name,
                               c.oidc_auto_redirect, c.oidc_admin_username, c.oidc_extra_scopes,
                               c.oidc_groups_claim)
    rebuild_oauth()


# ---------------------------------------------------------------- Ersteinrichtung
SETUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_setup = {"code": None}


def needs_setup(db=None):
    """Einrichtung nötig, solange es noch gar kein Konto gibt."""
    if db is None:
        with SessionLocal() as d:
            return d.scalar(select(User.id).limit(1)) is None
    return db.scalar(select(User.id).limit(1)) is None


def setup_code_path():
    return settings.DATA_DIR / "setup-code.txt"


def prepare_setup():
    """Einrichtungscode erzeugen, ins Log schreiben und in DATA_DIR/setup-code.txt ablegen."""
    if not needs_setup():
        try:
            setup_code_path().unlink()
        except OSError:
            pass
        return
    raw = "".join(secrets.choice(SETUP_ALPHABET) for _ in range(8))
    _setup["code"] = f"{raw[:4]}-{raw[4:]}"
    try:
        setup_code_path().write_text(_setup["code"] + "\n")
    except OSError:
        pass
    bar = "=" * 60
    log.warning("\n%s\n  calsync ist noch nicht eingerichtet.\n  Im Browser öffnen und diesen Code eingeben:\n\n"
                "      EINRICHTUNGSCODE: %s\n\n%s", bar, _setup["code"], bar)


@asynccontextmanager
async def lifespan(app):
    init_db()
    ensure_admin()
    load_runtime_config()
    prepare_setup()
    if settings.SCHEDULER_ENABLED:
        sync.scheduler.start()
    yield
    sync.scheduler.shutdown()


# ---------------------------------------------------------------- CSRF / Auth
async def csrf_check(request: Request):
    if request.method == "POST":
        token = request.headers.get("X-CSRF-Token")
        if not token:
            token = (await request.form()).get("csrf_token")
        if not token or not secrets.compare_digest(str(token), request.session.get("csrf", "")):
            raise HTTPException(403, "CSRF-Token ungültig – Seite neu laden.")


app = FastAPI(title="calsync", lifespan=lifespan, dependencies=[Depends(csrf_check)],
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, session_cookie="calsync_session",
                   same_site="lax", https_only=settings.BASE_URL.startswith("https"), max_age=14 * 24 * 3600)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")

oauth = None


def rebuild_oauth():
    """OIDC-Client passend zur aktuellen Konfiguration (neu) erzeugen."""
    global oauth
    if not settings.OIDC_ENABLED:
        oauth = None
        return
    from authlib.integrations.starlette_client import OAuth
    client = OAuth()
    client.register("oidc", server_metadata_url=settings.OIDC_DISCOVERY_URL,
                    client_id=settings.OIDC_CLIENT_ID, client_secret=settings.OIDC_CLIENT_SECRET,
                    client_kwargs={"scope": settings.oidc_scopes()})
    oauth = client


rebuild_oauth()


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _login_redirect(request, exc):
    target = "/setup" if needs_setup() else "/login"
    if request.headers.get("HX-Request"):
        return HTMLResponse("", headers={"HX-Redirect": target})
    return RedirectResponse(target, 303)


@app.exception_handler(Exception)
async def _unexpected(request, exc):
    """Unerwartete Fehler: protokollieren, freundliche Meldung – der Dienst läuft weiter."""
    log.exception("Unerwarteter Fehler bei %s %s", request.method, request.url.path)
    msg = "Interner Fehler – bitte erneut versuchen. Details stehen im Container-Log."
    if request.headers.get("HX-Request"):
        return HTMLResponse(f'<p class="flash error">{msg}</p>', status_code=500)
    return HTMLResponse(f'<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">'
                        f'<link rel=stylesheet href="/static/pico.min.css"><main class=container>'
                        f'<h2>Ups</h2><p>{msg}</p><p><a href="/">Zur Startseite</a></p></main>', status_code=500)


def get_db():
    with SessionLocal() as db:
        yield db


def current_user(request: Request, db=Depends(get_db)) -> User:
    uid = request.session.get("uid")
    user = db.get(User, uid) if uid else None
    if not user:
        raise LoginRequired()
    return user


# ---------------------------------------------------------------- Helfer
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def fmt_dt(dt, with_year=False):
    if not dt:
        return "–"
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    dt = dt.astimezone(settings.APP_TZ)
    return f"{WEEKDAYS[dt.weekday()]} {dt.strftime('%d.%m.%Y %H:%M' if with_year else '%d.%m. %H:%M')}"


def ago(dt):
    if not dt:
        return "nie"
    s = int((datetime.now(timezone.utc) - dt).total_seconds())
    return "gerade eben" if s < 60 else f"vor {s // 60} Min." if s < 3600 else \
        f"vor {s // 3600} Std." if s < 86400 else fmt_dt(dt, True)


templates.env.filters["dt"] = fmt_dt
templates.env.filters["ago"] = ago
templates.env.filters["hm"] = lambda d: datetime.fromisoformat(d).astimezone(settings.APP_TZ).strftime("%H:%M") if d else ""
templates.env.filters["fromjson"] = lambda s: json.loads(s or "[]")
templates.env.filters["hours"] = lambda h: f"{h:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
templates.env.globals.update(FIELDS=engine.FIELDS, OPS=engine.OPS, TEXT_OPS=engine.TEXT_OPS,
                             TIME_OPS=engine.TIME_OPS, TIME_FIELDS=engine.TIME_FIELDS, REMOVABLE=engine.REMOVABLE,
                             describe_alarm=engine.describe_alarm, settings=settings)


def csrf_token(request):
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


def flash(request, msg, kind="ok"):
    request.session.setdefault("flash", []).append([kind, msg])


def render(request, name, user=None, status=200, **ctx):
    flashes = request.session.pop("flash", []) if not name.startswith("_") else []
    return templates.TemplateResponse(request, name, {"user": user, "csrf": csrf_token(request),
                                                      "flashes": flashes, **ctx}, status_code=status)


def own_feed(db, user, feed_id) -> Feed:
    f = db.get(Feed, feed_id)
    if not f or f.owner_id != user.id:
        raise HTTPException(404, "Quelle nicht gefunden")
    return f


def own_account(db, user, account_id) -> Account:
    a = db.get(Account, account_id)
    if not a or a.owner_id != user.id:
        raise HTTPException(404, "Konto nicht gefunden")
    return a


def check_regex(pattern, label):
    if pattern:
        try:
            re.compile(pattern)
        except re.error as e:
            raise ValueError(f"{label}: ungültiger Regex ({e})")


def redirect(url):
    return RedirectResponse(url, 303)


def retry_soon(objs):
    """Nach einer Korrektur (Passwort, Link): Backoff zurücksetzen, damit der Zeitplaner gleich neu versucht."""
    for o in objs:
        o.fail_count = 0
        if isinstance(o, Feed):
            o.last_sync_at = None
        else:
            o.last_refresh_at = None



# ---------------------------------------------------------------- Ersteinrichtung (Routen)
@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, db=Depends(get_db)):
    if not needs_setup(db):
        return redirect("/")
    if not _setup["code"]:
        prepare_setup()
    base = settings.BASE_URL if "BASE_URL" in settings.ENV_LOCKED else str(request.base_url).rstrip("/")
    return render(request, "setup.html", base=base, base_locked="BASE_URL" in settings.ENV_LOCKED,
                  code_file=str(setup_code_path()))


@app.post("/setup")
def setup_submit(request: Request, code: str = Form(""), username: str = Form("admin"), password: str = Form(""),
                 password2: str = Form(""), base_url: str = Form(""), db=Depends(get_db)):
    if not needs_setup(db):
        return redirect("/")
    norm = lambda c: re.sub(r"[^A-Z0-9]", "", (c or "").upper())
    if not _setup["code"] or not secrets.compare_digest(norm(code), norm(_setup["code"])):
        time.sleep(1)   # Raten bremsen
        flash(request, "Einrichtungscode stimmt nicht. Er steht im Container-Log (docker logs calsync).", "error")
        return redirect("/setup")
    username = re.sub(r"\s+", "", username)[:150] or "admin"
    if len(password) < 8:
        flash(request, "Das Passwort muss mindestens 8 Zeichen haben.", "error")
        return redirect("/setup")
    if password != password2:
        flash(request, "Die Passwörter stimmen nicht überein.", "error")
        return redirect("/setup")
    base_url = base_url.strip().rstrip("/")
    if base_url and not re.match(r"^https?://[^/\s]+", base_url):
        flash(request, "Die Adresse muss mit http:// oder https:// beginnen.", "error")
        return redirect("/setup")
    u = User(username=username, display_name=username, password_hash=hash_password(password), is_admin=True)
    db.add(u)
    if base_url and "BASE_URL" not in settings.ENV_LOCKED:
        app_config(db).base_url = base_url
    db.commit()
    _setup["code"] = None
    try:
        setup_code_path().unlink()
    except OSError:
        pass
    load_runtime_config()
    request.session.clear()
    request.session["uid"] = u.id
    flash(request, "calsync ist eingerichtet. Als Nächstes: ein Kalender-Konto verbinden.")
    return redirect("/")


# ---------------------------------------------------------------- Login
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, local: str = "", logged_out: str = ""):
    if needs_setup():
        return redirect("/setup")
    # Auto-Weiterleitung zu Authentik – außer: lokaler Login gewünscht, gerade abgemeldet oder Fehlermeldung offen
    if (settings.OIDC_ENABLED and settings.OIDC_AUTO_REDIRECT and not local and not logged_out
            and not request.session.get("flash")):
        return redirect("/login/oidc")
    return render(request, "login.html", logged_out=bool(logged_out),
                  show_local=settings.LOCAL_LOGIN and (bool(local) or not settings.OIDC_AUTO_REDIRECT
                                                       or not settings.OIDC_ENABLED))


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), db=Depends(get_db)):
    if not settings.LOCAL_LOGIN:
        raise HTTPException(403)
    u = db.scalar(select(User).where(User.username == username))
    if not u or not verify_password(password, u.password_hash):
        flash(request, "Benutzername oder Passwort falsch.", "error")
        return redirect("/login?local=1")
    request.session.clear()
    request.session["uid"] = u.id
    return redirect("/")


@app.get("/login/oidc")
async def login_oidc(request: Request):
    if not oauth:
        raise HTTPException(404)
    try:
        return await oauth.oidc.authorize_redirect(request, f"{settings.BASE_URL}/auth/callback")
    except Exception as e:
        log.exception("OIDC-Weiterleitung fehlgeschlagen")
        flash(request, f"{settings.OIDC_NAME} nicht erreichbar: {type(e).__name__}", "error")
        return redirect("/login")


def claim_groups(info):
    """Gruppen aus dem konfigurierten Claim lesen (Liste, Komma-String oder Liste von Objekten mit name)."""
    raw = info
    for part in (settings.OIDC_GROUPS_CLAIM or "groups").split("."):   # verschachtelt: realm_access.roles
        raw = raw.get(part) if isinstance(raw, dict) else None
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.split(",")
    if isinstance(raw, dict):
        raw = list(raw)
    out = []
    for g in raw if isinstance(raw, (list, tuple)) else []:
        if isinstance(g, dict):
            g = g.get("name") or g.get("path") or ""
        g = str(g).strip()
        if g:
            out.append(g)
    return out


def oidc_user(db, info):
    """Nutzer zu OIDC-Claims finden oder anlegen.

    Wer sich anmelden darf, entscheidet Authentik (Application/Policies) – hier wird nichts geprüft.
    Admin wird, wer in der im Admin-Bereich festgelegten Gruppe ist (bei jedem Login neu bestimmt);
    das lokale Admin-Konto bleibt immer Admin (kein Aussperren möglich).
    """
    sub = str(info.get("sub") or "")
    if not sub:
        raise ValueError("Antwort enthält keine Benutzer-ID (sub).")
    groups = claim_groups(info)
    uname = str(info.get("preferred_username") or info.get("email") or sub)[:140]
    u = db.scalar(select(User).where(User.oidc_sub == sub))
    if not u:
        # Authentik-Konto des Admins mit dem lokalen Admin verknüpfen (behält seine Quellen).
        # Lokaler Admin = Konto mit Passwort; verknüpft wird über OIDC_ADMIN_USERNAME oder gleichen Namen.
        local = db.scalars(select(User).where(User.password_hash.is_not(None), User.oidc_sub.is_(None))
                           .order_by(User.id)).first()
        if local and uname == (settings.OIDC_ADMIN_USERNAME or local.username):
            u = local
        if not u:
            name, i = uname, 2
            while db.scalar(select(User).where(User.username == name)):
                name, i = f"{uname}-{i}", i + 1
            u = User(username=name)
            db.add(u)
        u.oidc_sub = sub
    u.display_name = str(info.get("name") or uname)[:200]
    u.email = str(info.get("email") or "")[:200]
    admin_group = app_config(db).oidc_admin_group.strip()
    # Konten mit lokalem Passwort sind immer Admins (nur der Admin hat eins) → kein Aussperren möglich
    u.is_admin = bool(u.password_hash) or bool(admin_group and admin_group in groups)
    if admin_group:
        log.info("OIDC-Login %s: Claim '%s' = %s → %s", uname, settings.OIDC_GROUPS_CLAIM, groups or "(fehlt)",
                 "Admin" if u.is_admin else "Nutzer")
    db.commit()
    return u


@app.get("/auth/callback")
async def auth_callback(request: Request, db=Depends(get_db)):
    if not oauth:
        raise HTTPException(404)
    try:
        token = await oauth.oidc.authorize_access_token(request)
        info = dict(token.get("userinfo") or {})
        # Viele Anbieter (z. B. Authentik ohne „Include claims in id_token“) liefern Gruppen & Co. nur
        # am Userinfo-Endpunkt → immer abfragen und ergänzen.
        try:
            extra = dict(await oauth.oidc.userinfo(token=token))
            if info.get("sub") and extra.get("sub") not in (None, info["sub"]):
                raise ValueError("Userinfo gehört zu anderem Benutzer")
            for k, v in extra.items():
                info.setdefault(k, v)
        except ValueError:
            raise
        except Exception as e:
            if not info.get("sub"):
                raise
            log.warning("OIDC-Userinfo nicht abrufbar (%s) – nur Claims aus dem ID-Token", type(e).__name__)
        u = oidc_user(db, info)
    except Exception as e:
        log.exception("OIDC-Callback fehlgeschlagen")
        db.rollback()
        flash(request, f"Anmeldung über {settings.OIDC_NAME} fehlgeschlagen: {type(e).__name__}", "error")
        return redirect("/login")
    request.session.clear()
    request.session["uid"] = u.id
    return redirect("/")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return redirect("/login?logged_out=1")


@app.get("/healthz")
def healthz():
    """503 nur bei eigenen Problemen (DB, Zeitplaner) – nicht bei Fehlern externer Feeds/iCloud."""
    try:
        with SessionLocal() as db:
            errors = len(db.scalars(select(Feed).where(Feed.enabled.is_(True), Feed.last_status == "error")).all())
    except Exception as e:
        return JSONResponse({"status": "error", "database": str(e)}, status_code=503)
    ok, sched = sync.scheduler.health()
    return JSONResponse({"status": "ok" if ok else "error", "scheduler": sched, "feeds_with_errors": errors,
                         "scheduler_restarts": sync.scheduler.restarts}, status_code=200 if ok else 503)


# ---------------------------------------------------------------- Übersicht
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user=Depends(current_user), db=Depends(get_db)):
    feeds = db.scalars(select(Feed).where(Feed.owner_id == user.id).order_by(Feed.name)).all()
    accounts = db.scalars(select(Account).where(Account.owner_id == user.id)).all()
    return render(request, "dashboard.html", user, feeds=feeds, accounts=accounts, alerts=_alerts_for(db, user))


def _alerts_for(db, user):
    """Offene Probleme für die Übersicht (gleiche Einteilung wie die E-Mails)."""
    out = []
    for a in db.scalars(select(Alert).where(Alert.owner_id == user.id)).all():
        model = {"account": Account, "feed": Feed, "share": CalendarShare}[a.kind]
        obj = db.get(model, a.ref_id)
        if obj is None:
            continue
        path = {"account": "accounts", "feed": "feeds", "share": "shares"}[a.kind]
        hint = {"auth": "Anmeldung abgelehnt – neues (App-)Passwort hinterlegen.",
                "caldav": "Server nicht erreichbar.",
                "calendar_missing": "Zielkalender nicht gefunden.",
                "source_gone": "Kalender-Link ungültig – neuen Link eintragen.",
                "source_invalid": "Link liefert keinen Kalender.",
                "source_unreachable": "Quelle nicht erreichbar."}.get(a.category, a.category)
        out.append({"title": f"„{obj.name}“", "text": f"{hint} ({a.fail_count}× fehlgeschlagen)",
                    "link": f"/{path}/{obj.id}"})
    return out


@app.post("/feeds/{feed_id}/sync", response_class=HTMLResponse)
def feed_sync(request: Request, feed_id: int, user=Depends(current_user), db=Depends(get_db)):
    own_feed(db, user, feed_id)
    try:
        sync.run_feed(feed_id, trigger="manual")
    except sync.Busy as e:
        flash(request, str(e), "error")
    db.expire_all()
    feed = own_feed(db, user, feed_id)
    if request.headers.get("HX-Target", "").startswith("feed-row"):
        return render(request, "_feed_row.html", user, f=feed)
    run = db.scalars(select(SyncRun).where(SyncRun.feed_id == feed_id).order_by(SyncRun.id.desc())).first()
    return render(request, "_run_result.html", user, run=run, details=json.loads(run.details))


# ---------------------------------------------------------------- Konten
@app.get("/accounts", response_class=HTMLResponse)
def accounts(request: Request, user=Depends(current_user), db=Depends(get_db)):
    accs = db.scalars(select(Account).where(Account.owner_id == user.id).order_by(Account.name)).all()
    return render(request, "accounts.html", user, accounts=accs)


@app.post("/accounts")
def account_create(request: Request, name: str = Form(...), url: str = Form(...), username: str = Form(...),
                   password: str = Form(...), user=Depends(current_user), db=Depends(get_db)):
    a = Account(owner_id=user.id, name=name.strip(), url=url.strip(), username=username.strip(),
                password_enc=encrypt(password.strip()))
    db.add(a)
    db.commit()
    flash(request, f"Konto „{a.name}“ angelegt. Teste jetzt die Verbindung.")
    return redirect(f"/accounts/{a.id}")


@app.get("/accounts/{account_id}", response_class=HTMLResponse)
def account_edit(request: Request, account_id: int, user=Depends(current_user), db=Depends(get_db)):
    return render(request, "account_edit.html", user, a=own_account(db, user, account_id))


@app.post("/accounts/{account_id}")
def account_update(request: Request, account_id: int, name: str = Form(...), url: str = Form(...),
                   username: str = Form(...), password: str = Form(""), user=Depends(current_user),
                   db=Depends(get_db)):
    a = own_account(db, user, account_id)
    changed = (url.strip(), username.strip()) != (a.url, a.username) or bool(password.strip())
    a.name, a.url, a.username = name.strip(), url.strip(), username.strip()
    if password.strip():
        a.password_enc = encrypt(password.strip())
    if changed:
        retry_soon(a.feeds + a.shares)
    db.commit()
    flash(request, "Konto gespeichert." + (" Betroffene Quellen und Freigaben werden in Kürze neu synchronisiert."
                                          if changed and (a.feeds or a.shares) else ""))
    return redirect(f"/accounts/{a.id}")


@app.post("/accounts/{account_id}/delete")
def account_delete(request: Request, account_id: int, user=Depends(current_user), db=Depends(get_db)):
    a = own_account(db, user, account_id)
    if a.feeds or a.shares:
        flash(request, "Konto wird noch verwendet: " + ", ".join([f.name for f in a.feeds] + [x.name for x in a.shares]),
              "error")
        return redirect(f"/accounts/{a.id}")
    notify.forget(db, "account", a.id)
    db.delete(a)
    db.commit()
    flash(request, "Konto gelöscht.")
    return redirect("/accounts")


@app.post("/accounts/{account_id}/test", response_class=HTMLResponse)
def account_test(request: Request, account_id: int, user=Depends(current_user), db=Depends(get_db)):
    a = own_account(db, user, account_id)
    try:
        cals, err = sync.list_calendars(a), None
    except Exception as e:
        cals, err = [], f"{type(e).__name__}: {e}"
    return render(request, "_account_test.html", user, cals=cals, err=err)


@app.get("/calendars", response_class=HTMLResponse)
def calendars_options(request: Request, account_id: Optional[int] = None, selected: str = "", mode: str = "select",
                      user=Depends(current_user), db=Depends(get_db)):
    if not account_id:
        return HTMLResponse('<p class="muted small">Erst Konto wählen.</p>' if mode == "checkbox"
                            else '<option value="">– erst Konto wählen –</option>')
    a = own_account(db, user, account_id)
    try:
        cals, err = sync.list_calendars(a), None
    except Exception as e:
        cals, err = [], str(e)
    if mode == "checkbox":
        return render(request, "_calendar_checkboxes.html", user, cals=cals, err=err,
                      selected=set(request.query_params.getlist("sel")))
    return render(request, "_calendar_options.html", user, cals=cals, err=err, selected=selected)


# ---------------------------------------------------------------- Quellen
@app.get("/feeds/new", response_class=HTMLResponse)
def feed_new(request: Request, user=Depends(current_user), db=Depends(get_db)):
    accs = db.scalars(select(Account).where(Account.owner_id == user.id)).all()
    return render(request, "feed_new.html", user, accounts=accs)


def _slug(s):
    s = s.lower().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:40] or "feed"


def _resolve_calendar(db, user, account_id, calendar_url):
    if not account_id or not calendar_url:
        return ""
    a = own_account(db, user, account_id)
    try:
        return dict(sync.list_calendars(a)).get(calendar_url, calendar_url)
    except Exception:
        return calendar_url


@app.post("/feeds")
def feed_create(request: Request, name: str = Form(...), url: str = Form(...), key: str = Form(""),
                account_id: Optional[int] = Form(None), calendar_url: str = Form(""),
                user=Depends(current_user), db=Depends(get_db)):
    # Kalendername zuerst holen (dauert bei iCloud einige Sekunden), danach Kürzel prüfen und sofort speichern
    calendar_name = _resolve_calendar(db, user, account_id, calendar_url)
    name, url = name.strip(), url.strip()

    def twin():
        """Gleiche, noch nie synchronisierte Quelle = Formular doppelt abgeschickt (Doppelklick)."""
        return db.scalar(select(Feed).where(Feed.owner_id == user.id, Feed.url == url, Feed.name == name,
                                            Feed.calendar_url == calendar_url, Feed.last_sync_at.is_(None))
                         .order_by(Feed.id.desc()))

    if twin():
        return redirect(f"/feeds/{twin().id}")
    base = _slug(key or name)
    for _ in range(3):
        key, i = base, 2
        while db.scalar(select(Feed).where(Feed.owner_id == user.id, Feed.key == key)):
            key, i = f"{base}-{i}", i + 1
        f = Feed(owner_id=user.id, name=name, url=url, key=key, account_id=account_id or None,
                 calendar_url=calendar_url, calendar_name=calendar_name)
        db.add(f)
        try:
            db.commit()
            break
        except IntegrityError:
            # Formular doppelt abgeschickt (Doppelklick): die andere Anfrage hat die Quelle schon angelegt
            db.rollback()
            t = twin()
            if t:
                return redirect(f"/feeds/{t.id}")
    else:
        raise HTTPException(409, "Quelle konnte nicht angelegt werden – bitte erneut versuchen.")
    flash(request, "Quelle angelegt. Stelle Filter und Erinnerungen ein, prüfe die Vorschau und aktiviere sie dann.")
    return redirect(f"/feeds/{f.id}")


@app.get("/feeds/{feed_id}", response_class=HTMLResponse)
def feed_edit(request: Request, feed_id: int, user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    accs = db.scalars(select(Account).where(Account.owner_id == user.id)).all()
    return render(request, "feed_edit.html", user, f=f, accounts=accs, n_events=len(f.events),
                  conflicts=json.loads(f.conflicts or "[]"))


@app.post("/feeds/{feed_id}")
async def feed_update(request: Request, feed_id: int, user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    form = await request.form()
    try:
        new_key = _slug(form.get("key", f.key))
        if new_key != f.key:
            if f.events:
                raise ValueError("Kürzel kann nach dem ersten Sync nicht mehr geändert werden "
                                 "(sonst verwaisen Events). Erst „Events löschen“.")
            if db.scalar(select(Feed).where(Feed.owner_id == user.id, Feed.key == new_key, Feed.id != f.id)):
                raise ValueError("Kürzel bereits vergeben.")
        check_regex(form.get("title_regex", ""), "Titel ersetzen")
        account_id = int(form["account_id"]) if form.get("account_id") else None
        calendar_url = form.get("calendar_url", "")
        if f.events and (account_id != f.account_id or calendar_url != f.calendar_url):
            raise ValueError("Zielkalender kann nicht geändert werden, solange Events angelegt sind. "
                             "Erst „Events löschen“, dann umstellen.")
        if calendar_url != f.calendar_url or account_id != f.account_id:
            f.calendar_name = _resolve_calendar(db, user, account_id, calendar_url)
        f.key, f.account_id, f.calendar_url = new_key, account_id, calendar_url
        f.name = form.get("name", f.name).strip()
        new_url = form.get("url", f.url).strip()
        if new_url != f.url:
            retry_soon([f])
        f.url = new_url
        f.enabled = form.get("enabled") == "on"
        f.interval_minutes = max(5, int(form.get("interval_minutes") or 30))
        f.past_days = max(0, int(form.get("past_days") or 1))
        f.remove_properties = ",".join(p for p in form.getlist("remove_properties") if p in engine.REMOVABLE)
        f.title_regex = form.get("title_regex", "")
        f.title_replace = form.get("title_replace", "")
        f.summary_prefix = form.get("summary_prefix", "")
        f.location_override = form.get("location_override", "").strip()
        f.keep_source_alarms = form.get("keep_source_alarms") == "on"
        f.check_conflicts = form.get("check_conflicts") == "on"
        if not f.check_conflicts:
            f.conflicts = "[]"
        if f.enabled and not (f.account_id and f.calendar_url):
            raise ValueError("Zum Aktivieren muss ein Zielkalender gewählt sein.")
        db.commit()
        flash(request, "Gespeichert.")
    except ValueError as e:
        db.rollback()
        flash(request, str(e), "error")
    return redirect(f"/feeds/{feed_id}")


@app.post("/feeds/{feed_id}/rules", response_class=HTMLResponse)
def rule_add(request: Request, feed_id: int, field: str = Form(...), op: str = Form(...), value: str = Form(""),
             negate: str = Form(""), connector: str = Form("and"), user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    err = None
    try:
        value = engine.validate_rule(field, op, value)
        if op == "regex":
            check_regex(value, "Regel")
        db.add(Rule(feed_id=f.id, field=field, op=op, value=value, negate=negate == "on",
                    connector="or" if connector == "or" else "and"))
        db.commit()
        db.refresh(f)
    except ValueError as e:
        err = str(e)
    return render(request, "_rules.html", user, f=f, err=err)


@app.post("/feeds/{feed_id}/rules/{rule_id}/connector", response_class=HTMLResponse)
def rule_connector(request: Request, feed_id: int, rule_id: int, user=Depends(current_user), db=Depends(get_db)):
    """UND ↔ ODER zur vorherigen Regel umschalten."""
    f = own_feed(db, user, feed_id)
    r = db.get(Rule, rule_id)
    if r and r.feed_id == f.id:
        r.connector = "and" if r.connector == "or" else "or"
        db.commit()
        db.refresh(f)
    return render(request, "_rules.html", user, f=f, err=None)


@app.post("/feeds/{feed_id}/rules/{rule_id}/delete", response_class=HTMLResponse)
def rule_delete(request: Request, feed_id: int, rule_id: int, user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    r = db.get(Rule, rule_id)
    if r and r.feed_id == f.id:
        db.delete(r)
        db.commit()
        db.refresh(f)
    return render(request, "_rules.html", user, f=f, err=None)


@app.post("/feeds/{feed_id}/alarms", response_class=HTMLResponse)
def alarm_add(request: Request, feed_id: int, kind: str = Form(...), amount: int = Form(0), unit: str = Form("min"),
              days_before: int = Form(1), time: str = Form("18:00"), only_if: str = Form(""),
              user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    err = None
    try:
        check_regex(only_if, "Nur wenn Titel")
        if kind == "before":
            minutes = amount * {"min": 1, "h": 60, "d": 1440}.get(unit, 1)
            if minutes < 0:
                raise ValueError("Ungültige Dauer.")
            db.add(AlarmSpec(feed_id=f.id, kind="before", minutes=minutes, only_if=only_if.strip()))
        elif kind == "at":
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time):
                raise ValueError("Uhrzeit im Format HH:MM angeben.")
            db.add(AlarmSpec(feed_id=f.id, kind="at", days_before=max(0, days_before), time=time,
                             only_if=only_if.strip()))
        else:
            raise ValueError("Ungültige Art.")
        db.commit()
        db.refresh(f)
    except ValueError as e:
        err = str(e)
    return render(request, "_alarms.html", user, f=f, err=err)


@app.post("/feeds/{feed_id}/alarms/first-of-day", response_class=HTMLResponse)
def alarm_first_of_day(request: Request, feed_id: int, alarms_first_of_day: str = Form(""),
                       user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    f.alarms_first_of_day = alarms_first_of_day == "on"
    db.commit()
    db.refresh(f)
    return render(request, "_alarms.html", user, f=f, err=None)


@app.post("/feeds/{feed_id}/alarms/{alarm_id}/delete", response_class=HTMLResponse)
def alarm_delete(request: Request, feed_id: int, alarm_id: int, user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    a = db.get(AlarmSpec, alarm_id)
    if a and a.feed_id == f.id:
        db.delete(a)
        db.commit()
        db.refresh(f)
    return render(request, "_alarms.html", user, f=f, err=None)


@app.get("/feeds/{feed_id}/preview", response_class=HTMLResponse)
def feed_preview(request: Request, feed_id: int, only: str = "all", user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    try:
        source = engine.fetch(f.url)
        _, rows = engine.build(f, source, settings.APP_TZ, datetime.now(timezone.utc))
        err = None
    except Exception as e:
        rows, err = [], f"{type(e).__name__}: {e}"
    n_match, n_total = sum(r.matched for r in rows), len(rows)
    if only == "matched":
        rows = [r for r in rows if r.matched]
    return render(request, "_preview.html", user, f=f, rows=rows, err=err, n_match=n_match, n_total=n_total, only=only)


@app.post("/feeds/{feed_id}/dryrun", response_class=HTMLResponse)
def feed_dryrun(request: Request, feed_id: int, user=Depends(current_user), db=Depends(get_db)):
    own_feed(db, user, feed_id)
    try:
        run_id = sync.run_feed(feed_id, dry_run=True)
    except sync.Busy as e:
        return HTMLResponse(f'<p class="error">{e}</p>')
    run = db.get(SyncRun, run_id)
    return render(request, "_run_result.html", user, run=run, details=json.loads(run.details))


@app.post("/feeds/{feed_id}/purge")
def feed_purge(request: Request, feed_id: int, user=Depends(current_user), db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    try:
        n = sync.purge_feed(f.id)
        db.expire_all()
        f = own_feed(db, user, feed_id)
        f.enabled = False
        db.commit()
        flash(request, f"{n} Events gelöscht. Quelle wurde deaktiviert.")
    except Exception as e:
        flash(request, f"Löschen fehlgeschlagen: {e}", "error")
    return redirect(f"/feeds/{feed_id}")


@app.post("/feeds/{feed_id}/delete")
def feed_delete(request: Request, feed_id: int, purge: str = Form(""), user=Depends(current_user),
                db=Depends(get_db)):
    f = own_feed(db, user, feed_id)
    if purge == "on":
        try:
            sync.purge_feed(f.id)
        except Exception as e:
            flash(request, f"Events konnten nicht gelöscht werden: {e} – Quelle bleibt bestehen.", "error")
            return redirect(f"/feeds/{feed_id}")
    db.expire_all()
    notify.forget(db, "feed", feed_id)
    db.delete(own_feed(db, user, feed_id))
    db.commit()
    flash(request, "Quelle gelöscht.")
    return redirect("/")


# ---------------------------------------------------------------- Protokoll
@app.get("/runs", response_class=HTMLResponse)
def runs(request: Request, feed_id: Optional[int] = None, user=Depends(current_user), db=Depends(get_db)):
    q = select(SyncRun).join(Feed).where(Feed.owner_id == user.id)
    if feed_id:
        q = q.where(SyncRun.feed_id == feed_id)
    q = q.order_by(SyncRun.id.desc()).limit(150)
    items = [(r, json.loads(r.details or "[]")) for r in db.scalars(q).all()]
    feeds = db.scalars(select(Feed).where(Feed.owner_id == user.id).order_by(Feed.name)).all()
    return render(request, "runs.html", user, runs=items, feeds=feeds, feed_id=feed_id)


# ---------------------------------------------------------------- Einstellungen
@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
    feeds = db.scalars(select(Feed).where(Feed.owner_id == user.id).order_by(Feed.name)).all()
    return render(request, "settings.html", user, feeds=feeds, base_url=settings.BASE_URL,
                  mail_ready=notify.mail_ready(notify.mail_config(db)))


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/settings/notifications")
def notifications_save(request: Request, notify_email: str = Form(""), notify_enabled: str = Form(""),
                       user=Depends(current_user), db=Depends(get_db)):
    addr = notify_email.strip()
    if addr and not EMAIL_RE.match(addr):
        flash(request, "Ungültige E-Mail-Adresse.", "error")
        return redirect("/settings#benachrichtigungen")
    user.notify_email, user.notify_enabled = addr[:200], notify_enabled == "on"
    db.commit()
    flash(request, "Benachrichtigungen gespeichert.")
    return redirect("/settings#benachrichtigungen")


@app.post("/settings/notifications/test")
def notifications_test(request: Request, user=Depends(current_user), db=Depends(get_db)):
    _send_test(request, db, user.effective_email)
    return redirect("/settings#benachrichtigungen")


def _send_test(request, db, to):
    cfg = notify.mail_config(db)
    if not notify.mail_ready(cfg):
        flash(request, "Es ist noch kein Mailserver eingerichtet (Admin → Mailserver).", "error")
    elif not to:
        flash(request, "Keine E-Mail-Adresse hinterlegt.", "error")
    else:
        try:
            notify.send_mail(cfg, to, "calsync: Test-E-Mail",
                             "Hallo,\n\ndiese Test-E-Mail zeigt, dass Benachrichtigungen von calsync ankommen.\n"
                             f"\n–\n{settings.BASE_URL}")
            flash(request, f"Test-E-Mail an {to} verschickt.")
        except Exception as e:
            flash(request, f"Versand fehlgeschlagen: {type(e).__name__}: {e}", "error")


@app.post("/settings/ics-token")
def ics_token_new(request: Request, user=Depends(current_user), db=Depends(get_db)):
    had = bool(user.ics_token)
    user.ics_token = secrets.token_urlsafe(24)
    db.commit()
    flash(request, "Neuer Link erzeugt – der alte funktioniert nicht mehr." if had else "Link erzeugt.")
    return redirect("/settings")


@app.post("/settings/ics-token/delete")
def ics_token_delete(request: Request, user=Depends(current_user), db=Depends(get_db)):
    user.ics_token = ""
    db.commit()
    flash(request, "Sammel-ICS deaktiviert.")
    return redirect("/settings")


# ---------------------------------------------------------------- Sammel-ICS (ohne Login, per Token)
ICS_HISTORY_DAYS = 90


def _ics_response(db, token, key=None):
    if not token or len(token) < 20:
        raise HTTPException(404)
    user = db.scalar(select(User).where(User.ics_token == token))
    if not user or not secrets.compare_digest(user.ics_token, token):
        raise HTTPException(404)
    q = select(Feed).where(Feed.owner_id == user.id)
    if key:
        q = q.where(Feed.key == key)
    feeds = db.scalars(q.order_by(Feed.name)).all()
    if key and not feeds:
        raise HTTPException(404)
    cutoff = datetime.now(timezone.utc) - timedelta(days=ICS_HISTORY_DAYS)
    ics_list = [e.ics for f in feeds for e in f.events
                if e.ics and datetime.fromisoformat(e.end_iso) >= cutoff]
    name = feeds[0].name if key else "calsync"
    body = engine.merge_calendars(ics_list, name)
    return Response(body, media_type="text/calendar; charset=utf-8",
                    headers={"Cache-Control": "no-store",
                             "Content-Disposition": f'inline; filename="{key or "calsync"}.ics"'})


@app.get("/ics/{token}.ics")
def ics_all(token: str, db=Depends(get_db)):
    return _ics_response(db, token)


@app.get("/ics/{token}/{key}.ics")
def ics_feed(token: str, key: str, db=Depends(get_db)):
    return _ics_response(db, token, key)


# ---------------------------------------------------------------- Stunden-Statistik
@app.get("/stats", response_class=HTMLResponse)
def stats(request: Request, feed_id: Optional[int] = None, year: Optional[int] = None, breaks: str = "",
          format: str = "html", user=Depends(current_user), db=Depends(get_db)):
    feeds = db.scalars(select(Feed).where(Feed.owner_id == user.id).order_by(Feed.name)).all()
    feed = next((f for f in feeds if f.id == feed_id), None) or (feeds[0] if feeds else None)
    tz, now = settings.APP_TZ, datetime.now(timezone.utc)
    shifts = [] if not feed else [
        (r.summary, datetime.fromisoformat(r.start_iso), datetime.fromisoformat(r.end_iso))
        for r in db.scalars(select(ShiftLog).where(ShiftLog.feed_id == feed.id)).all()]
    years = sorted({s.astimezone(tz).year for _, s, _ in shifts} | {now.astimezone(tz).year})
    year = year or now.astimezone(tz).year
    data = engine.shift_stats(shifts, year, tz, now, deduct_breaks=breaks == "on")
    if format == "csv" and feed:
        lines = ["Monat;Schichten geleistet;Stunden geleistet;Schichten geplant;Stunden geplant"]
        for m in data["months"] + [dict(data["total"], name="Summe")]:
            lines.append(f"{m['name']} {year if m['name'] != 'Summe' else ''};{m['done_n']};"
                         f"{m['done_h']:.2f};{m['plan_n']};{m['plan_h']:.2f}".replace(".", ","))
        return Response("\ufeff" + "\n".join(lines) + "\n", media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="stunden-{feed.key}-{year}.csv"'})
    max_h = max([m["done_h"] + m["plan_h"] for m in data["months"]] + [1])
    return render(request, "stats.html", user, feeds=feeds, feed=feed, year=year, years=years,
                  data=data, max_h=max_h, breaks=breaks == "on")


# ---------------------------------------------------------------- Konfig-Export / -Import
FEED_FIELDS = ["name", "url", "enabled", "interval_minutes", "past_days", "calendar_url", "calendar_name",
               "match_mode", "remove_properties", "title_regex", "title_replace", "summary_prefix",
               "location_override", "keep_source_alarms", "alarms_first_of_day", "check_conflicts"]


def export_config(db, user):
    accounts = db.scalars(select(Account).where(Account.owner_id == user.id).order_by(Account.name)).all()
    feeds = db.scalars(select(Feed).where(Feed.owner_id == user.id).order_by(Feed.name)).all()
    return {
        "calsync_export": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "accounts": [{"name": a.name, "url": a.url, "username": a.username} for a in accounts],
        "feeds": [dict({k: getattr(f, k) for k in FEED_FIELDS}, key=f.key,
                       account=f.account.name if f.account else None,
                       rules=[{"field": r.field, "op": r.op, "value": r.value, "negate": r.negate,
                               "connector": r.connector or "and"} for r in f.rules],
                       alarms=[{"kind": a.kind, "minutes": a.minutes, "days_before": a.days_before,
                                "time": a.time, "only_if": a.only_if} for a in f.alarms])
                  for f in feeds],
    }


def import_config(db, user, data):
    """Konfiguration übernehmen. Gibt eine Liste von Meldungen zurück. Wirft ValueError bei ungültigen Daten."""
    if not isinstance(data, dict) or data.get("calsync_export") != 1:
        raise ValueError("Keine calsync-Exportdatei (Version 1).")
    msgs = []
    accounts = {a.name: a for a in db.scalars(select(Account).where(Account.owner_id == user.id)).all()}
    for ad in data.get("accounts", []):
        name = str(ad["name"]).strip()
        if name not in accounts:
            a = Account(owner_id=user.id, name=name, url=str(ad.get("url") or "https://caldav.icloud.com/"),
                        username=str(ad.get("username", "")), password_enc=encrypt(""))
            db.add(a)
            accounts[name] = a
            msgs.append(f"Konto „{name}“ angelegt – bitte Passwort setzen.")
    db.flush()

    for fd in data.get("feeds", []):
        key = _slug(str(fd.get("key") or fd.get("name") or "feed"))
        for r in fd.get("rules", []):
            try:
                engine.validate_rule(r.get("field"), r.get("op"), str(r.get("value", "")))
            except ValueError as e:
                raise ValueError(f"Quelle „{key}“: ungültige Regel {r}: {e}")
            if r["op"] == "regex":
                check_regex(r.get("value", ""), f"Quelle „{key}“, Regel")
        for a in fd.get("alarms", []):
            if a.get("kind") not in ("at", "before"):
                raise ValueError(f"Quelle „{key}“: ungültige Erinnerung {a}.")
            if a.get("kind") == "at" and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(a.get("time", ""))):
                raise ValueError(f"Quelle „{key}“: ungültige Uhrzeit {a.get('time')}.")
            check_regex(a.get("only_if", ""), f"Quelle „{key}“, Erinnerung")
        check_regex(fd.get("title_regex", ""), f"Quelle „{key}“, Titel ersetzen")

        f = db.scalar(select(Feed).where(Feed.owner_id == user.id, Feed.key == key))
        is_new = f is None
        if is_new:
            f = Feed(owner_id=user.id, key=key, name=str(fd.get("name") or key), url=str(fd.get("url", "")))
            db.add(f)
        locked = not is_new and bool(f.events)   # Ziel/Kürzel nicht ändern, solange Events existieren
        for k in FEED_FIELDS:
            if k not in fd or (locked and k in ("calendar_url", "calendar_name")):
                continue
            setattr(f, k, fd[k])
        legacy_or = f.match_mode == "any"        # ältere Exporte: „eine Regel reicht“
        f.match_mode = "all"
        f.remove_properties = ",".join(p for p in str(f.remove_properties or "").split(",") if p in engine.REMOVABLE)
        f.interval_minutes = max(5, int(f.interval_minutes or 30))
        f.past_days = max(0, int(f.past_days or 0))
        if not locked:
            acc = accounts.get(fd.get("account") or "")
            f.account_id = acc.id if acc else None
        if is_new:
            f.enabled = False
        f.rules = [Rule(field=r["field"], op=r["op"], value=engine.validate_rule(r["field"], r["op"], str(r.get("value", ""))), negate=bool(r.get("negate")),
                        connector="or" if r.get("connector", "or" if legacy_or else "and") == "or" else "and")
                   for r in fd.get("rules", [])]
        f.alarms = [AlarmSpec(kind=a["kind"], minutes=int(a.get("minutes") or 0),
                              days_before=max(0, int(a.get("days_before") or 0)),
                              time=str(a.get("time") or "18:00"), only_if=str(a.get("only_if") or ""))
                    for a in fd.get("alarms", [])]
        msgs.append(f"Quelle „{f.name}“ {'angelegt (pausiert)' if is_new else 'aktualisiert'}"
                    + (" – Zielkalender unverändert, da schon Events angelegt sind." if locked else "."))
    return msgs


@app.get("/settings/export")
def config_export(user=Depends(current_user), db=Depends(get_db)):
    body = json.dumps(export_config(db, user), ensure_ascii=False, indent=2)
    stamp = datetime.now(settings.APP_TZ).strftime("%Y-%m-%d")
    return Response(body, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="calsync-export-{stamp}.json"'})


@app.post("/settings/import")
async def config_import(request: Request, file: UploadFile = File(...), user=Depends(current_user),
                        db=Depends(get_db)):
    try:
        raw = await file.read()
        if len(raw) > 1_000_000:
            raise ValueError("Datei zu groß.")
        msgs = import_config(db, user, json.loads(raw.decode("utf-8-sig")))
        db.commit()
        for m in msgs or ["Nichts zu importieren."]:
            flash(request, m)
    except (ValueError, KeyError, TypeError) as e:
        db.rollback()
        flash(request, f"Import fehlgeschlagen: {e}", "error")
    return redirect("/settings")


# ---------------------------------------------------------------- Freigaben (ganzer Kalender als ICS)
def own_share(db, user, share_id) -> CalendarShare:
    s = db.get(CalendarShare, share_id)
    if not s or s.owner_id != user.id:
        raise HTTPException(404, "Freigabe nicht gefunden")
    return s


@app.get("/shares", response_class=HTMLResponse)
def shares(request: Request, user=Depends(current_user), db=Depends(get_db)):
    items = db.scalars(select(CalendarShare).where(CalendarShare.owner_id == user.id)
                       .order_by(CalendarShare.name)).all()
    accs = db.scalars(select(Account).where(Account.owner_id == user.id).order_by(Account.name)).all()
    return render(request, "shares.html", user, shares=items, accounts=accs, base_url=settings.BASE_URL)


async def _share_from_form(request, db, user, share):
    form = await request.form()
    account_id = int(form.get("account_id") or 0)
    a = own_account(db, user, account_id)
    urls = [u for u in form.getlist("calendar_urls") if u]
    if not urls:
        raise ValueError("Mindestens einen Kalender auswählen.")
    try:
        names = dict(sync.list_calendars(a))
    except Exception:
        names = {}
    if names and any(u not in names for u in urls):
        raise ValueError("Unbekannter Kalender ausgewählt.")
    share.account_id = a.id
    share.name = (form.get("name") or "").strip()[:100] or "Kalender"
    share.calendars = json.dumps([[u, names.get(u, u)] for u in urls], ensure_ascii=False)
    share.past_days = min(3650, max(0, int(form.get("past_days") or 30)))
    share.future_days = min(3650, max(1, int(form.get("future_days") or 365)))
    share.interval_minutes = max(5, int(form.get("interval_minutes") or 30))
    share.hide_details = form.get("hide_details") == "on"
    share.enabled = form.get("enabled", "on") == "on"


@app.post("/shares")
async def share_create(request: Request, user=Depends(current_user), db=Depends(get_db)):
    s = CalendarShare(owner_id=user.id, token=secrets.token_urlsafe(24))
    try:
        await _share_from_form(request, db, user, s)
        db.add(s)
        db.commit()
    except ValueError as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect("/shares")
    _refresh_share_now(request, s.id)
    flash(request, f"Freigabe „{s.name}“ angelegt.")
    return redirect(f"/shares#share-{s.id}")


def _refresh_share_now(request, share_id):
    try:
        sync.refresh_share(share_id)
    except sync.Busy as e:
        flash(request, str(e), "error")


@app.get("/shares/{share_id}", response_class=HTMLResponse)
def share_edit(request: Request, share_id: int, user=Depends(current_user), db=Depends(get_db)):
    s = own_share(db, user, share_id)
    accs = db.scalars(select(Account).where(Account.owner_id == user.id).order_by(Account.name)).all()
    return render(request, "share_edit.html", user, s=s, accounts=accs)


@app.post("/shares/{share_id}")
async def share_update(request: Request, share_id: int, user=Depends(current_user), db=Depends(get_db)):
    s = own_share(db, user, share_id)
    try:
        await _share_from_form(request, db, user, s)
        db.commit()
    except ValueError as e:
        db.rollback()
        flash(request, str(e), "error")
        return redirect(f"/shares/{share_id}")
    _refresh_share_now(request, s.id)
    flash(request, "Gespeichert und aktualisiert.")
    return redirect(f"/shares#share-{s.id}")


@app.post("/shares/{share_id}/refresh")
def share_refresh(request: Request, share_id: int, user=Depends(current_user), db=Depends(get_db)):
    own_share(db, user, share_id)
    _refresh_share_now(request, share_id)
    db.expire_all()
    s = own_share(db, user, share_id)
    if s.last_status == "ok":
        flash(request, f"„{s.name}“ aktualisiert: {s.event_count} Termine.")
    else:
        flash(request, f"Aktualisierung fehlgeschlagen: {s.last_error}", "error")
    return redirect(f"/shares#share-{share_id}")


@app.post("/shares/{share_id}/token")
def share_new_token(request: Request, share_id: int, user=Depends(current_user), db=Depends(get_db)):
    s = own_share(db, user, share_id)
    s.token = secrets.token_urlsafe(24)
    db.commit()
    flash(request, "Neuer Link erzeugt – der alte funktioniert nicht mehr.")
    return redirect(f"/shares#share-{share_id}")


@app.post("/shares/{share_id}/delete")
def share_delete(request: Request, share_id: int, user=Depends(current_user), db=Depends(get_db)):
    notify.forget(db, "share", share_id)
    db.delete(own_share(db, user, share_id))
    db.commit()
    flash(request, "Freigabe gelöscht.")
    return redirect("/shares")


@app.get("/share/{token}.ics")
def share_ics(token: str, db=Depends(get_db)):
    """Öffentlicher (geheimer) Link. Liefert den zwischengespeicherten Stand – auch wenn iCloud gerade hakt."""
    if not token or len(token) < 20:
        raise HTTPException(404)
    s = db.scalar(select(CalendarShare).where(CalendarShare.token == token))
    if not s or not s.enabled or not secrets.compare_digest(s.token, token):
        raise HTTPException(404)
    if not s.cached_ics and s.last_success_at is None:
        try:
            sync.refresh_share(s.id)
        except sync.Busy:
            pass
        db.expire_all()
        s = db.get(CalendarShare, s.id)
    if not s.cached_ics:
        raise HTTPException(503, "Kalender noch nicht verfügbar")
    return Response(s.cached_ics, media_type="text/calendar; charset=utf-8",
                    headers={"Cache-Control": "no-store", "Content-Disposition": 'inline; filename="kalender.ics"'})



# ---------------------------------------------------------------- Admin
def require_admin(user=Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(404)
    return user


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, user=Depends(require_admin), db=Depends(get_db)):
    users = db.scalars(select(User).order_by(User.username)).all()
    stats = {}
    for u in users:
        stats[u.id] = {
            "feeds": db.query(Feed).filter(Feed.owner_id == u.id).count(),
            "shares": db.query(CalendarShare).filter(CalendarShare.owner_id == u.id).count(),
            "alerts": db.query(Alert).filter(Alert.owner_id == u.id).count(),
        }
    return render(request, "admin.html", user, cfg=notify.mail_config(db), app_cfg=app_config(db), users=users,
                  stats=stats, callback_url=f"{settings.BASE_URL}/auth/callback", locked=settings.ENV_LOCKED,
                  base_guess=str(request.base_url).rstrip("/"))


@app.post("/admin/general")
def admin_general_save(request: Request, base_url: str = Form(""), user=Depends(require_admin), db=Depends(get_db)):
    base_url = base_url.strip().rstrip("/")
    if base_url and not re.match(r"^https?://[^/\s]+", base_url):
        flash(request, "Die Adresse muss mit http:// oder https:// beginnen.", "error")
        return redirect("/admin")
    app_config(db).base_url = base_url
    db.commit()
    load_runtime_config()
    flash(request, "Gespeichert.")
    return redirect("/admin")


@app.post("/admin/auth")
def admin_auth_save(request: Request, oidc_admin_group: str = Form(""), oidc_discovery_url: str = Form(""),
                    oidc_client_id: str = Form(""), oidc_client_secret: str = Form(""), oidc_name: str = Form(""),
                    oidc_auto_redirect: str = Form(""), oidc_admin_username: str = Form(""),
                    oidc_extra_scopes: str = Form(""), oidc_groups_claim: str = Form(""),
                    user=Depends(require_admin), db=Depends(get_db)):
    c = app_config(db)
    c.oidc_admin_group = oidc_admin_group.strip()[:200]
    c.oidc_discovery_url = oidc_discovery_url.strip()[:500]
    c.oidc_client_id = oidc_client_id.strip()[:300]
    if oidc_client_secret:
        c.oidc_client_secret_enc = encrypt(oidc_client_secret.strip())
    c.oidc_name = oidc_name.strip()[:100]
    c.oidc_auto_redirect = oidc_auto_redirect == "on"
    c.oidc_admin_username = oidc_admin_username.strip()[:150]
    c.oidc_extra_scopes = " ".join(oidc_extra_scopes.replace(",", " ").split())[:300]
    c.oidc_groups_claim = oidc_groups_claim.strip()[:100]
    db.commit()
    load_runtime_config()
    msg = "Gespeichert."
    if settings.OIDC_ENABLED and "OIDC_DISCOVERY_URL" not in settings.ENV_LOCKED:
        try:
            import requests
            r = requests.get(settings.OIDC_DISCOVERY_URL, timeout=10)
            r.raise_for_status()
            if "issuer" not in r.json():
                raise ValueError("keine OIDC-Konfiguration")
            msg += f" Verbindung zu {settings.OIDC_NAME} OK."
        except Exception as e:
            flash(request, f"Gespeichert, aber die Discovery-URL ist nicht erreichbar: {type(e).__name__}: {e}",
                  "error")
            return redirect("/admin#auth")
    flash(request, msg + " Änderungen an der Admin-Gruppe gelten ab der nächsten Anmeldung.")
    return redirect("/admin#auth")


@app.post("/admin/mail")
def admin_mail_save(request: Request, enabled: str = Form(""), host: str = Form(""), port: int = Form(587),
                    security: str = Form("starttls"), username: str = Form(""), password: str = Form(""),
                    clear_password: str = Form(""), from_addr: str = Form(""), from_name: str = Form("calsync"),
                    fail_threshold: int = Form(2), reminder_days: int = Form(7), send_recovery: str = Form(""),
                    user=Depends(require_admin), db=Depends(get_db)):
    cfg = notify.mail_config(db)
    if from_addr.strip() and not EMAIL_RE.match(from_addr.strip()):
        flash(request, "Ungültige Absender-Adresse.", "error")
        return redirect("/admin")
    if enabled == "on" and not (host.strip() and from_addr.strip()):
        flash(request, "Zum Aktivieren werden Server und Absender benötigt.", "error")
        return redirect("/admin")
    cfg.enabled = enabled == "on"
    cfg.host, cfg.port = host.strip(), max(1, min(65535, port))
    cfg.security = security if security in ("starttls", "ssl", "none") else "starttls"
    cfg.username = username.strip()
    if password:
        cfg.password_enc = encrypt(password)
    elif clear_password == "on":
        cfg.password_enc = ""
    cfg.from_addr, cfg.from_name = from_addr.strip(), (from_name.strip() or "calsync")[:100]
    cfg.fail_threshold = max(1, min(50, fail_threshold))
    cfg.reminder_days = max(0, min(365, reminder_days))
    cfg.send_recovery = send_recovery == "on"
    db.commit()
    flash(request, "Mail-Einstellungen gespeichert.")
    return redirect("/admin")


@app.post("/admin/mail/test")
def admin_mail_test(request: Request, to: str = Form(""), user=Depends(require_admin), db=Depends(get_db)):
    _send_test(request, db, to.strip() or user.effective_email)
    return redirect("/admin")
