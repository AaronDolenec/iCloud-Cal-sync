"""Konfiguration über Umgebungsvariablen."""
import logging
import os
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("calsync")


def _bool(name, default):
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:////data/calsync.db")
if os.environ.get("DATA_DIR"):
    DATA_DIR = Path(os.environ["DATA_DIR"])
elif DATABASE_URL.startswith("sqlite:///"):
    DATA_DIR = Path(DATABASE_URL.removeprefix("sqlite:///")).parent
else:
    DATA_DIR = Path("/data")


def _load_secret_key():
    """SECRET_KEY aus der Umgebung – sonst einmalig erzeugen und in DATA_DIR/secret_key speichern."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = DATA_DIR / "secret_key"
    try:
        if path.exists():
            key = path.read_text().strip()
            if key:
                return key
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        key = secrets.token_urlsafe(48)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(key + "\n")
        log.warning("Neuer Schlüssel erzeugt und in %s gespeichert – diese Datei mitsichern!", path)
        return key
    except FileExistsError:
        return path.read_text().strip()
    except OSError as e:
        log.error("Schlüsseldatei %s nicht schreibbar (%s) – temporärer Schlüssel, gespeicherte Passwörter "
                  "sind nach Neustart nicht mehr lesbar!", path, e)
        return secrets.token_urlsafe(48)


SECRET_KEY = _load_secret_key()

# Per Umgebung gesetzte Werte haben Vorrang und sind in der Oberfläche gesperrt.
ENV_LOCKED = {k for k in ("BASE_URL", "OIDC_DISCOVERY_URL", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_NAME",
                          "OIDC_AUTO_REDIRECT", "OIDC_ADMIN_USERNAME", "OIDC_EXTRA_SCOPES",
                          "OIDC_GROUPS_CLAIM") if os.environ.get(k)}

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
APP_TZ = ZoneInfo(os.environ.get("APP_TIMEZONE") or os.environ.get("TZ") or "Europe/Berlin")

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
# Authentik-Benutzername, der mit dem lokalen Admin-Konto verknüpft wird (leer: gleicher Name wie der Admin)
OIDC_ADMIN_USERNAME = os.environ.get("OIDC_ADMIN_USERNAME", "")
# Zusätzlich angefragte Scopes (Leerzeichen/Komma-getrennt), z. B. "groups" bei eigener Scope-Zuordnung
OIDC_EXTRA_SCOPES = os.environ.get("OIDC_EXTRA_SCOPES", "")
# Claim, der die Gruppen enthält (für die Admin-Gruppe)
OIDC_GROUPS_CLAIM = os.environ.get("OIDC_GROUPS_CLAIM", "groups")
BASE_SCOPES = ("openid", "email", "profile")


def oidc_scopes():
    """Angefragte Scopes: openid email profile + zusätzliche (ohne Dubletten)."""
    out = list(BASE_SCOPES)
    for sc in OIDC_EXTRA_SCOPES.replace(",", " ").split():
        if sc not in out:
            out.append(sc)
    return " ".join(out)

SCHEDULER_ENABLED = _bool("SCHEDULER_ENABLED", True)
SYNC_WORKERS = max(1, int(os.environ.get("SYNC_WORKERS", "3")))       # parallele Syncs
SYNC_HUNG_MINUTES = max(5, int(os.environ.get("SYNC_HUNG_MINUTES", "30")))  # danach gilt ein Sync als hängend
MAX_BACKOFF_MINUTES = 360   # bei wiederholten Fehlern höchstens alle 6 Std. erneut versuchen


def apply_runtime(base_url="", oidc_discovery_url="", oidc_client_id="", oidc_client_secret="", oidc_name="",
                  oidc_auto_redirect=False, oidc_admin_username="", oidc_extra_scopes="", oidc_groups_claim=""):
    """In der Oberfläche gespeicherte Werte übernehmen (Umgebungsvariablen haben Vorrang)."""
    g = globals()
    values = {"BASE_URL": (base_url or "").rstrip("/"), "OIDC_DISCOVERY_URL": oidc_discovery_url,
              "OIDC_CLIENT_ID": oidc_client_id, "OIDC_CLIENT_SECRET": oidc_client_secret,
              "OIDC_NAME": oidc_name, "OIDC_ADMIN_USERNAME": oidc_admin_username,
              "OIDC_EXTRA_SCOPES": oidc_extra_scopes, "OIDC_GROUPS_CLAIM": oidc_groups_claim}
    for k, v in values.items():
        if k not in ENV_LOCKED:
            g[k] = v or {"BASE_URL": "http://localhost:8000", "OIDC_NAME": "Authentik",
                             "OIDC_GROUPS_CLAIM": "groups"}.get(k, "")
    if "OIDC_AUTO_REDIRECT" not in ENV_LOCKED:
        g["OIDC_AUTO_REDIRECT"] = bool(oidc_auto_redirect)
    g["OIDC_ENABLED"] = bool(g["OIDC_DISCOVERY_URL"] and g["OIDC_CLIENT_ID"])
