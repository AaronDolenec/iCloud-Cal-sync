# calsync

**Kalender-Abos (ICS/Webcal) als echte Termine in iCloud – gefiltert, angepasst, mit Erinnerungen.**

Viele Dienste bieten ihren Kalender nur als ICS-Abo an: Dienstpläne, Hochschul- und Stundenpläne,
Vereinskalender, Müllabfuhr … Als Abo in Apple Kalender haben die Termine aber Grenzen:
Man kann nichts filtern, keine eigenen Erinnerungen setzen, und Abos lassen sich nicht wie normale
Kalender mit der Familie teilen.

calsync holt solche Abos regelmäßig ab und schreibt sie als **normale Termine** in einen bestehenden
iCloud-Kalender (oder jeden anderen CalDAV-Kalender). Dadurch erscheinen sie auf allen Geräten, lassen sich teilen
und haben Erinnerungen, die überall funktionieren.

Selbst gehostet, ein Docker-Container, Weboberfläche auf Deutsch, mobilfreundlich.

## Funktionen

- **Filtern** – z. B. aus einem Dienstplan mit allen Kollegen nur die eigenen Schichten übernehmen
  (Titel/Ort/Beschreibung · ist gleich/enthält/beginnt mit/Regex · „nicht“ · UND/ODER)
- **Anpassen** – Felder entfernen (z. B. den eigenen Namen im Ort), Titel per Regex umbauen, Präfix, fester Ort
- **Erinnerungen** – „am Vortag um 18:00“, „1 Std. vorher“ …, optional nur für bestimmte Titel.
  Sie werden im Termin gespeichert und funktionieren dadurch auf iPhone, iPad, Mac und Watch.
- **Sicher im geteilten Kalender** – calsync ändert und löscht nur Termine, die es selbst angelegt hat. Andere
  Termine im selben Kalender bleiben unberührt. Liefert ein Feed plötzlich nichts mehr, wird nichts gelöscht.
  Vergangene Termine bleiben stehen.
- **Vorschau und Probelauf** – vor dem ersten Schreiben sehen, was übernommen wird und was sich ändern würde
- **Mehrere Nutzer** – z. B. die Familie: jede Person hat eigene Konten, Quellen und Links;
  Anmeldung lokal oder per OIDC (z. B. Authentik)
- **E-Mail bei Problemen** – wenn ein iCloud-App-Passwort ungültig wird oder ein Abo-Link nicht mehr funktioniert,
  bekommt die betroffene Person eine Mail mit Anleitung zur Behebung
- **Freigaben** – ganze iCloud-Kalender als geheimen ICS-Link teilen (z. B. für Android-Nutzer in der Familie),
  optional nur als „Belegt“
- **Sammel-ICS** – alle übernommenen Termine als ein Link, z. B. für Home Assistant
- **Stunden-Statistik** – geleistete und geplante Stunden je Monat aus Schichten, optional mit gesetzlichen Pausen, als CSV
- **Überschneidungen** (optional) – Hinweis, wenn ein übernommener Termin mit einem anderen kollidiert
- **Protokoll** aller Läufe, **Export/Import** der Konfiguration

## Schnellstart

Voraussetzung: Docker mit Compose.

```bash
git clone <repo-url> calsync && cd calsync
cp .env.example .env
# In .env mindestens setzen:
#   SECRET_KEY      → openssl rand -hex 32   (danach nie mehr ändern!)
#   ADMIN_PASSWORD  → Passwort für den lokalen Admin
#   BASE_URL        → Adresse, unter der calsync erreichbar ist
docker compose up -d --build
```

Dann `BASE_URL` öffnen (lokal: http://localhost:8000) und mit `ADMIN_USER` / `ADMIN_PASSWORD` anmelden.

> **`SECRET_KEY` nicht mehr ändern.** Mit diesem Schlüssel werden die gespeicherten Kalender-Passwörter
> verschlüsselt. Bei einem neuen Schlüssel müssen alle Passwörter neu eingegeben werden.

Alle Daten liegen in `./data` (SQLite). Dieses Verzeichnis gehört ins Backup.

## Einrichtung

### 1. Kalender-Konto verbinden

**Konten → Neues Konto.** Für iCloud:

- CalDAV-URL: `https://caldav.icloud.com/` (vorausgefüllt)
- Benutzer: deine Apple-ID (E-Mail-Adresse)
- Passwort: ein **app-spezifisches Passwort**. Erzeugen unter
  [account.apple.com](https://account.apple.com) → *Anmeldung und Sicherheit* → *App-spezifische Passwörter*.
  Das normale Apple-ID-Passwort funktioniert nicht.

Mit **„Kalender abrufen“** prüfst du die Verbindung.

Andere CalDAV-Server (Nextcloud, Radicale, mailbox.org …) funktionieren genauso. Dafür die CalDAV-Adresse des
Anbieters eintragen.

### 2. Quelle anlegen

**Neue Quelle** → Name, ICS-/Webcal-Link, Konto und Zielkalender wählen. Die Quelle startet **pausiert**.

### 3. Filter, Anpassungen und Erinnerungen

Beispiel: Ein Dienstplan-Feed enthält die Schichten aller Mitarbeitenden, der Name steht im Feld *Ort*:

| Schritt | Einstellung |
|---|---|
| Filter | Ort · ist gleich · `Max M.` |
| Anpassungen | „Ort“ entfernen; Titel-Regex `^(Mo\|Di\|Mi\|Do\|Fr\|Sa\|So)\s+` → leer (aus „Mo Frühdienst“ wird „Frühdienst“) |
| Erinnerungen | am Vortag um 18:00 |

### 4. Prüfen und aktivieren

**Vorschau** zeigt live, welche Termine übernommen werden. **Probelauf** zeigt, was im Kalender passieren würde,
ohne etwas zu schreiben. Passt alles, „Automatisch synchronisieren“ einschalten und speichern.

Danach das alte Abo auf den Geräten entfernen, sonst erscheinen die Termine doppelt.

### Vorhandene Termine übernehmen

Jeder Termin bekommt die Kennung `calsync-<Kürzel>-<Hash>`. Findet calsync beim ersten Sync bereits Termine mit
diesem Kürzel im Zielkalender (z. B. nach einer Neuinstallation mit gleichem Kürzel), übernimmt es sie, statt
Duplikate anzulegen.

## Benutzer und Anmeldung

### Lokaler Admin

Wird aus `ADMIN_USER` / `ADMIN_PASSWORD` angelegt und ist immer Admin. Er ist auch als Notzugang gedacht,
falls der OIDC-Anbieter nicht erreichbar ist.

### Anmeldung über OIDC (z. B. Authentik)

1. **Vorher (optional):** Als lokaler Admin unter **Admin → Anmeldung** die **Admin-Gruppe** festlegen
   (z. B. `calsync-admins`). Mitglieder dieser Gruppe werden Admins, alle anderen normale Nutzer.
   Das wird bei jedem Login neu bestimmt.
2. **In Authentik:** *Applications → Providers → Create → OAuth2/OpenID Provider*
   - Client type: *Confidential*
   - Redirect URI: `<BASE_URL>/auth/callback` (strict)
   - Scopes: `openid`, `email`, `profile` (das Profil liefert die Gruppen, die E-Mail dient für Benachrichtigungen)

   Dann eine *Application* anlegen (Slug z. B. `calsync`) und den Provider zuweisen. **Wer sich anmelden darf,
   regelst du in Authentik** (Policy/Gruppen-Bindung an der Application). calsync prüft das nicht noch einmal.
3. **In `.env`:**
   ```env
   OIDC_DISCOVERY_URL=https://auth.example.com/application/o/calsync/.well-known/openid-configuration
   OIDC_CLIENT_ID=…
   OIDC_CLIENT_SECRET=…
   OIDC_AUTO_REDIRECT=true      # /login leitet direkt weiter
   OIDC_ADMIN_USERNAME=max      # dieser Authentik-Nutzer übernimmt das lokale Admin-Konto
   ```
4. `docker compose up -d`

Jede Person bekommt beim ersten Login ein eigenes, leeres Konto und verbindet dort ihre eigene Apple-ID.
Quellen, Freigaben, Links und Statistik sind pro Person getrennt.

Mit `OIDC_AUTO_REDIRECT=true` bleibt der lokale Login unter `/login?local=1` erreichbar. Wird er nicht
gebraucht, schaltet `LOCAL_LOGIN=false` ihn ab.

## E-Mail-Benachrichtigungen

Unter **Admin → Mailserver** einen SMTP-Server eintragen (STARTTLS, SSL/TLS oder unverschlüsselt) und mit
„Test-E-Mail senden“ prüfen.

Eine Mail an den Besitzer geht, wenn ein Problem **mehrmals hintereinander** auftritt (Standard: 2-mal).
So lösen kurze Störungen keine Mail aus:

| Problem | Inhalt der Mail |
|---|---|
| iCloud lehnt die Anmeldung ab | Schritt-für-Schritt: neues app-spezifisches Passwort erzeugen und in calsync hinterlegen |
| Kalender-Server nicht erreichbar | Hinweis; calsync versucht es automatisch weiter |
| Zielkalender gelöscht | wie man einen neuen Zielkalender wählt |
| Abo-Link ungültig (404/403/410) | wo man einen neuen Link bekommt und wo man ihn einträgt |
| Link liefert keinen Kalender | z. B. eine Login-Seite statt Termine |

Probleme eines Kontos werden gebündelt: Ein ungültiges iCloud-Passwort ergibt **eine** Mail, auch wenn mehrere
Quellen betroffen sind. Solange das Problem besteht, folgt eine Erinnerung (Standard: alle 7 Tage). Klappt es
wieder, kommt eine kurze Entwarnung. Wird ein Passwort oder Link korrigiert, versucht calsync es sofort erneut.

Die Empfängeradresse kommt aus dem E-Mail-Claim des OIDC-Logins. Unter **Einstellungen → Benachrichtigungen**
kann jede Person eine andere Adresse eintragen oder die Mails abschalten. Offene Probleme stehen zusätzlich
oben in der Übersicht.

## Weitere Funktionen

- **Freigaben** (Menü *Freigaben*): einen oder mehrere Kalender eines Kontos als ICS-Link veröffentlichen.
  Der Inhalt wird regelmäßig abgerufen und zwischengespeichert. Ist iCloud gerade nicht erreichbar, liefert der
  Link den letzten Stand. Erinnerungen werden nicht mitgeliefert. Optional werden nur „Belegt“-Blöcke gezeigt.
- **Sammel-ICS** (*Einstellungen*): alle von calsync übernommenen Termine als ein Link, dazu ein Link pro Quelle.
  Für Home Assistant: *Integration hinzufügen → Remote Calendar*.
- **Statistik**: Stunden je Monat (geleistet und geplant) pro Quelle und Jahr. Die Daten bleiben auch nach
  „Events löschen“ erhalten.
- **Export/Import** (*Einstellungen*): Quellen, Filter und Erinnerungen als JSON, ohne Passwörter.

Alle Links enthalten ein zufälliges Geheimnis. Wer den Link kennt, sieht die Termine. Bei Bedarf kann man einen
neuen Link erzeugen, dann ist der alte ungültig.

## Konfiguration (`.env`)

| Variable | Standard | Bedeutung |
|---|---|---|
| `SECRET_KEY` | – | **Pflicht.** Schlüssel für Sessions und Passwort-Verschlüsselung. Nie ändern. |
| `BASE_URL` | `http://localhost:8000` | Öffentliche Adresse (Links, Cookies, OIDC-Redirect) |
| `APP_TIMEZONE` | `Europe/Berlin` | Zeitzone für Erinnerungen und Anzeige |
| `LOCAL_LOGIN` | `true` | Lokalen Login erlauben |
| `ADMIN_USER` / `ADMIN_PASSWORD` | `admin` / – | Lokaler Admin |
| `OIDC_DISCOVERY_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | – | OIDC aktivieren |
| `OIDC_NAME` | `Authentik` | Name auf dem Login-Button |
| `OIDC_AUTO_REDIRECT` | `false` | `/login` direkt zum OIDC-Anbieter weiterleiten |
| `OIDC_ADMIN_USERNAME` | = `ADMIN_USER` | OIDC-Benutzername, der mit dem lokalen Admin verknüpft wird |
| `SYNC_WORKERS` | `3` | Parallele Syncs |
| `SYNC_HUNG_MINUTES` | `30` | Danach gilt ein Sync als hängend → Neustart des Dienstes |

Mailserver und Admin-Gruppe werden in der Oberfläche eingestellt (*Admin*).

## Betrieb

- **Reverse Proxy:** calsync hinter einen Proxy mit HTTPS stellen (Traefik, Caddy, nginx, Pangolin …) und
  `BASE_URL` auf die HTTPS-Adresse setzen. Ohne direkten Zugriff von außen kann die `ports:`-Zeile in
  `docker-compose.yml` entfallen.
- **Nur ein Container, ein Worker:** Der Zeitplaner läuft im Prozess. Mehrere Instanzen auf denselben Daten
  würden doppelt synchronisieren.
- **Healthcheck:** `/healthz` meldet 503 nur bei eigenen Problemen (Datenbank, Zeitplaner), nicht bei
  Feed- oder iCloud-Störungen.
- **Backup:** `./data` sichern (SQLite inkl. `-wal`/`-shm`).

### Zuverlässigkeit

- Syncs laufen parallel, mit Netzwerk-Timeouts sowie Größen- und Zeitlimit für Feeds. Ein hängender Feed
  blockiert die anderen nicht.
- Bei wiederholten Fehlern wird seltener versucht (bis höchstens alle 6 Stunden). Nach einem Erfolg gilt wieder
  das normale Intervall.
- Jeder geschriebene Termin wird sofort vermerkt. Bricht ein Sync ab, entstehen keine Duplikate.
- Ein Watchdog startet den Zeitplaner neu, falls er ausfällt. Hängt er dauerhaft, beendet sich der Prozess
  bewusst, und Docker (`restart: unless-stopped`) startet ihn sauber neu.
- Fehler in der Oberfläche führen zu einer Fehlerseite, nicht zum Absturz.

### Hinweise

- Das **Kürzel** einer Quelle ist Teil der Termin-Kennung und nach dem ersten Sync fest.
- **Zielkalender wechseln:** erst „Events löschen“, dann umstellen.
- Ein im Kalender von Hand gelöschter Termin wird erst wieder angelegt, wenn er sich im Feed ändert.
- Geänderte Einstellungen (Filter, Titel, Erinnerungen) wirken beim nächsten Sync auch auf bereits angelegte Termine.
- Teilen sich mehrere Nutzer einen Zielkalender, sollten ihre Quellen unterschiedliche Kürzel haben.

## Entwicklung

Python 3.9+ (Docker-Image: `python:3.9-slim`).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Die Tests starten einen echten CalDAV-Server (Radicale), einen Feed-Server, einen Test-Mailserver und einen
simulierten OIDC-Anbieter. Sie decken unter anderem den kompletten Sync-Ablauf, Mehrbenutzer-Trennung,
Freigaben, Benachrichtigungen und den Watchdog ab.

### Lokale Testumgebung im Browser

```bash
docker compose -f docker-compose.dev.yml up -d --build
```

| Was | Wo |
|---|---|
| calsync | http://localhost:8000. Der Login leitet zum Test-OIDC-Anbieter weiter, dort Nutzer wählen. Lokal: `/login?local=1` mit `admin` / `dev` |
| Kalenderübersicht und Beispiel-Feeds | http://localhost:8081 |
| CalDAV-Konto in calsync | URL `http://devtools:5232/`, Benutzer `test` (oder `erika`), beliebiges Passwort |
| Beispiel-Feeds | `http://devtools:8081/dienstplan.ics`, `http://devtools:8081/hochschule.ics` |

| E-Mails (Mailpit) | http://localhost:8025. In calsync unter Admin → Mailserver: Server `mailpit`, Port `1025`, Verschlüsselung keine |

Auf :8081 verschiebt bzw. streicht „Dienstplan-Feed ändern“ Schichten, um Updates zu testen. Ein widerrufenes
iCloud-App-Passwort lässt sich simulieren, indem man die Konto-URL auf `http://devtools:8081/caldav-401/` setzt.
Testdaten liegen in `./data-dev`.

### Aufbau

```
app/
  engine.py   Feed laden/prüfen, filtern, umbauen, Erinnerungen, Freigaben, Statistik (reine Logik)
  sync.py     CalDAV, Sync/Probelauf/Löschen, Freigaben abrufen, Zeitplaner mit Watchdog
  notify.py   Fehler einordnen, E-Mail-Benachrichtigungen
  main.py     FastAPI-Routen, Login (lokal + OIDC), CSRF, Admin
  db.py       SQLAlchemy-Modelle (SQLite), automatische Spalten-Migration
  templates/  Jinja2 + htmx + Pico.css
dev/          Testumgebung (Radicale, Beispiel-Feeds, Test-OIDC)
tests/        pytest
```

Neue Datenbank-Spalten werden beim Start automatisch ergänzt (`db.migrate()`). Sie brauchen dafür einen festen
`default=`. Umbenennen oder Löschen von Spalten wird nicht unterstützt.
