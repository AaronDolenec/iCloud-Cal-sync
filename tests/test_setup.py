"""Ersteinrichtung ohne Umgebungsvariablen: Schlüssel, Einrichtungsassistent, Einstellungen in der Oberfläche."""
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main, settings
from app.db import SessionLocal, User, app_config
from conftest import Session

ROOT = Path(__file__).resolve().parent.parent


def run_isolated(code, tmp_path, **env):
    """Python-Code in frischem Prozess (eigene Settings/DB) ausführen."""
    e = {k: v for k, v in os.environ.items() if not k.startswith(("SECRET_KEY", "ADMIN_", "OIDC_", "BASE_URL"))}
    e.update(DATABASE_URL=f"sqlite:///{tmp_path}/calsync.db", SCHEDULER_ENABLED="false", **env)
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, env=e, capture_output=True,
                          text=True, timeout=60)


def test_schluessel_wird_erzeugt_und_wiederverwendet(tmp_path):
    code = "from app import settings; print(settings.SECRET_KEY)"
    a = run_isolated(code, tmp_path)
    b = run_isolated(code, tmp_path)
    assert a.returncode == 0, a.stderr
    key = (tmp_path / "secret_key").read_text().strip()
    assert a.stdout.strip() == b.stdout.strip() == key and len(key) > 40
    assert oct((tmp_path / "secret_key").stat().st_mode)[-3:] == "600"


def test_einrichtungsassistent(tmp_path):
    code = r'''
        import re
        from fastapi.testclient import TestClient
        from app.main import app
        from app import settings
        with TestClient(app) as c:
            r = c.get("/")
            assert r.url.path == "/setup", r.url
            code = (settings.DATA_DIR / "setup-code.txt").read_text().strip()
            tok = re.search(r'name="csrf_token" value="([^"]+)"', r.text).group(1)
            form = dict(csrf_token=tok, username="chef", password="geheim123", password2="geheim123",
                        base_url="https://cal.example.org")
            r = c.post("/setup", data=dict(form, code="FALSCH-00"))
            assert "Einrichtungscode stimmt nicht" in r.text
            r = c.post("/setup", data=dict(form, code=code.lower().replace("-", " "), password2="anders123"))
            assert "stimmen nicht" in r.text
            r = c.post("/setup", data=dict(form, code=code))
            assert r.url.path == "/" and "ist eingerichtet" in r.text and "Admin" in r.text
            assert not (settings.DATA_DIR / "setup-code.txt").exists()
            assert settings.BASE_URL == "https://cal.example.org"
            assert c.get("/setup").url.path == "/"          # nur einmal möglich
        print("OK")
    '''
    res = run_isolated(code, tmp_path)
    assert res.returncode == 0 and "OK" in res.stdout, res.stdout + res.stderr
    assert "EINRICHTUNGSCODE" in res.stderr                     # im Log sichtbar


def test_mit_admin_passwort_kein_assistent(tmp_path):
    code = '''
        from fastapi.testclient import TestClient
        from app.main import app
        with TestClient(app) as c:
            assert c.get("/").url.path == "/login"
        print("OK")
    '''
    res = run_isolated(code, tmp_path, ADMIN_PASSWORD="geheim123")
    assert res.returncode == 0 and "OK" in res.stdout, res.stderr


def test_oidc_in_der_oberflaeche(client, monkeypatch):
    web = Session(client)
    # nach dem Test alles zurücksetzen
    monkeypatch.setattr(settings, "OIDC_ENABLED", settings.OIDC_ENABLED)
    monkeypatch.setattr(main, "oauth", main.oauth)
    r = web.post("/admin/auth", {"oidc_discovery_url": "http://127.0.0.1:1/.well-known/openid-configuration",
                                 "oidc_client_id": "calsync", "oidc_client_secret": "geheim", "oidc_name": "Firmen-SSO",
                                 "oidc_auto_redirect": "on", "oidc_extra_scopes": "groups,offline_access",
                                 "oidc_groups_claim": "roles"})
    assert "Discovery-URL ist nicht erreichbar" in r.text     # gespeichert, aber gewarnt
    assert settings.OIDC_ENABLED and settings.OIDC_NAME == "Firmen-SSO" and main.oauth is not None
    assert settings.oidc_scopes() == "openid email profile groups offline_access"
    assert settings.OIDC_GROUPS_CLAIM == "roles"
    assert "openid email profile groups offline_access" in web.get("/admin").text
    with SessionLocal() as db:
        assert app_config(db).oidc_client_secret_enc and "geheim" not in app_config(db).oidc_client_secret_enc
    c = TestClient(main.app)
    assert c.get("/login", follow_redirects=False).headers["location"].endswith("/login/oidc")
    assert "Mit Firmen-SSO anmelden" in c.get("/login?local=1").text
    # wieder ausschalten
    web.post("/admin/auth", {"oidc_discovery_url": "", "oidc_client_id": ""})
    assert not settings.OIDC_ENABLED and main.oauth is None
    assert settings.OIDC_GROUPS_CLAIM == "groups" and settings.OIDC_EXTRA_SCOPES == ""
    settings.apply_runtime()


def test_adresse_in_der_oberflaeche(client, monkeypatch):
    web = Session(client)
    # per Umgebung gesetzt (wie in der Testumgebung) → hat Vorrang
    web.post("/admin/general", {"base_url": "https://calsync.example.org/"})
    assert settings.BASE_URL == "http://testserver"
    # ohne Umgebungsvariable → Wert aus der Oberfläche gilt
    monkeypatch.setattr(settings, "ENV_LOCKED", settings.ENV_LOCKED - {"BASE_URL"})
    monkeypatch.setattr(settings, "BASE_URL", settings.BASE_URL)
    r = web.post("/admin/general", {"base_url": "ftp://falsch"})
    assert "http:// oder https://" in r.text
    web.post("/admin/general", {"base_url": "https://calsync.example.org/"})
    assert settings.BASE_URL == "https://calsync.example.org"
    assert "https://calsync.example.org/auth/callback" in web.get("/admin").text
    web.post("/admin/general", {"base_url": ""})
