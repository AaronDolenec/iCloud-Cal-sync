"""Konfiguration über Umgebungsvariablen."""
import logging
import os
import secrets
from zoneinfo import ZoneInfo

log = logging.getLogger("calsync")


def _bool(name, default):
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


SECRET_KEY = os.environ.get("SECRET_KEY", "")
if not SECRET_KEY:
    SECRET_KEY = secrets.token_urlsafe(32)
    log.warning("SECRET_KEY nicht gesetzt – zufälliger Schlüssel; gespeicherte Passwörter "
                "sind nach Neustart NICHT mehr lesbar. Bitte SECRET_KEY setzen!")

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
APP_TZ = ZoneInfo(os.environ.get("APP_TIMEZONE", "Europe/Berlin"))
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:////data/calsync.db")

# Lokaler Login (Admin aus Umgebung)
LOCAL_LOGIN = _bool("LOCAL_LOGIN", True)
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# OIDC (z. B. Authentik) – aktiv, sobald CLIENT_ID + DISCOVERY_URL gesetzt sind
OIDC_DISCOVERY_URL = os.environ.get("OIDC_DISCOVERY_URL", "")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_NAME = os.environ.get("OIDC_NAME", "Authentik")
OIDC_ENABLED = bool(OIDC_DISCOVERY_URL and OIDC_CLIENT_ID)
# /login leitet direkt zu Authentik weiter (lokaler Login dann über /login?local=1)
OIDC_AUTO_REDIRECT = _bool("OIDC_AUTO_REDIRECT", False)
# Authentik-Benutzername, der mit dem lokalen Admin-Konto verknüpft wird (Standard: ADMIN_USER)
OIDC_ADMIN_USERNAME = os.environ.get("OIDC_ADMIN_USERNAME", "") or ADMIN_USER

SCHEDULER_ENABLED = _bool("SCHEDULER_ENABLED", True)
SYNC_WORKERS = max(1, int(os.environ.get("SYNC_WORKERS", "3")))       # parallele Syncs
SYNC_HUNG_MINUTES = max(5, int(os.environ.get("SYNC_HUNG_MINUTES", "30")))  # danach gilt ein Sync als hängend
MAX_BACKOFF_MINUTES = 360   # bei wiederholten Fehlern höchstens alle 6 Std. erneut versuchen
