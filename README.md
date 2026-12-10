# calsync

[![CI](https://github.com/AaronDolenec/iCloud-Cal-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/AaronDolenec/iCloud-Cal-sync/actions/workflows/ci.yml)
[![Lizenz: MIT](https://img.shields.io/badge/Lizenz-MIT-blue.svg)](LICENSE)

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

Du brauchst nur Docker. Es ist **keine Konfigurationsdatei nötig**.

**1. `docker-compose.yml` anlegen** (in einem leeren Ordner, z. B. `~/calsync`):

```yaml
services:
  calsync:
    image: ghcr.io/aarondolenec/icloud-cal-sync:latest
    container_name: calsync
    restart: unless-stopped
    init: true
    ports:
      - "8000:8000"
    volumes:
      - ./data:/data
    environment:
      TZ: Europe/Berlin
```

**2. Starten:**

```bash
docker compose up -d
docker logs calsync      # zeigt den EINRICHTUNGSCODE
```

**3. Im Browser `http://<server>:8000` öffnen.** Einrichtungscode eingeben und das Admin-Passwort festlegen.
Fertig.

Danach führt dich die Oberfläche weiter: Kalender-Konto verbinden, erste Quelle anlegen.
Mailserver und Login über Authentik richtest du später unter **Admin** ein, auch das ohne Konfigurationsdatei.

> **Backup:** Alles liegt im Ordner `./data`, auch der automatisch erzeugte Schlüssel `secret_key`, mit dem die
> gespeicherten Kalender-Passwörter verschlüsselt sind. Den ganzen Ordner sichern.

**Update:** `docker compose pull && docker compose up -d`

Images gibt es für `linux/amd64` und `linux/arm64` (z. B. Raspberry Pi, Apple Silicon, viele NAS).
Neben `latest` gibt es Versions-Tags (`1.2.3`, `1.2`, `1`) zum Festpinnen.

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

Zweites Beispiel: Aus dem Outlook-Kalender sollen Abwesenheiten **und** späte Termine (Weihnachtsfeier,
Abend-Meeting) übernommen werden, normale Meetings nicht:

| Schritt | Einstellung |
|---|---|
| Filter | Outlook-Status · ist gleich · `OOF` **ODER** Beginn (Uhrzeit) · ab · `16:00` |

Uhrzeit-Regeln (*Beginn*/*Ende*, Bedingung *ab* oder *vor*) gelten in der eingestellten Zeitzone. Ganztägige
Termine werden von ihnen nie erfasst.

### 4. Prüfen und aktivieren

**Vorschau** zeigt live, welche Termine übernommen werden. **Probelauf** zeigt, was im Kalender passieren würde,
ohne etwas zu schreiben. Passt alles, „Automatisch synchronisieren“ einschalten und speichern.

Danach das alte Abo auf den Geräten entfernen, sonst erscheinen die Termine doppelt.

### Vorhandene Termine übernehmen

Jeder Termin bekommt die Kennung `calsync-<Kürzel>-<Hash>`. Findet calsync beim ersten Sync bereits Termine mit
diesem Kürzel im Zielkalender (z. B. nach einer Neuinstallation mit gleichem Kürzel), übernimmt es sie, statt
Duplikate anzulegen.

## Benutzer und Anmeldung

### Admin

Das Admin-Konto legst du beim ersten Aufruf im Einrichtungsassistenten an. Es hat ein lokales Passwort und ist
immer Admin. Es ist auch als Notzugang gedacht, falls der OIDC-Anbieter nicht erreichbar ist.

### Anmeldung über OIDC (z. B. Authentik)

1. **In Authentik:** *Applications → Providers → Create → OAuth2/OpenID Provider*
   - Client type: *Confidential*
   - Redirect URI: `<deine calsync-Adresse>/auth/callback` (wird unter **Admin** angezeigt)
   - Scopes: `openid`, `email`, `profile`

   Dann eine *Application* anlegen (Slug z. B. `calsync`) und den Provider zuweisen. **Wer sich anmelden darf,
   regelst du in Authentik** (Policy/Gruppen-Bindung an der Application). calsync prüft das nicht noch einmal.
2. **In calsync unter Admin → Anmeldung über OIDC** eintragen:
   - Discovery-URL, z. B. `https://auth.example.org/application/o/calsync/.well-known/openid-configuration`
   - Client-ID und Client-Secret
   - optional die **Admin-Gruppe** (z. B. `calsync-admins`): Mitglieder werden Admins, alle anderen normale
     Nutzer. Das wird bei jedem Login neu bestimmt.
   - optional **zusätzliche Scopes** (z. B. `groups`), falls dein Anbieter die Gruppen nur über einen eigenen
     Scope herausgibt, und der **Claim mit den Gruppen** (Standard `groups`; verschachtelt mit Punkt, z. B.
     `realm_access.roles`)
   - optional: Login-Seite direkt zum Anbieter weiterleiten

   Beim Speichern prüft calsync, ob die Discovery-URL erreichbar ist.

Der Authentik-Nutzer mit demselben Benutzernamen wie das Admin-Konto übernimmt beim ersten Login dieses Konto,
inklusive aller Quellen. Ein anderer Name lässt sich ebenfalls unter **Admin** eintragen.

Jede weitere Person bekommt beim ersten Login ein eigenes, leeres Konto und verbindet dort ihre eigene Apple-ID.
Quellen, Freigaben, Links und Statistik sind pro Person getrennt.

Ist die Weiterleitung aktiv, bleibt der lokale Login unter `/login?local=1` erreichbar.

**Admin-Gruppe greift nicht?** calsync liest die Claims aus dem ID-Token und zusätzlich vom Userinfo-Endpunkt. Bei
gesetzter Admin-Gruppe steht nach jedem Login im Log (`docker logs calsync`), welche Gruppen ankamen, z. B.
`OIDC-Login max: Claim 'groups' = (fehlt) → Nutzer`. Steht dort „(fehlt)“, gibt der Anbieter die Gruppen nicht
heraus. In Authentik muss dann am Provider unter *Advanced protocol settings → Scopes* eine Zuordnung ausgewählt
sein, die `groups` liefert (die Standard-Zuordnung für `profile` tut das). Eine eigene Zuordnung trägst du
zusätzlich unter **Zusätzliche Scopes** ein.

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

## Konfiguration

Alles Wichtige wird in der Oberfläche eingestellt: Adresse, OIDC, Admin-Gruppe und Mailserver unter **Admin**.
Wer lieber Umgebungsvariablen nutzt (z. B. für Infrastructure-as-Code), kann sie setzen. Sie haben dann Vorrang
und erscheinen in der Oberfläche gesperrt. Eine Vorlage liegt in [`.env.example`](.env.example).

| Variable | Standard | Bedeutung |
|---|---|---|
| `TZ` | `Europe/Berlin` | Zeitzone für Erinnerungen und Anzeige |
| `PUID` / `PGID` | `1000` | Benutzer/Gruppe, dem `./data` gehört und unter dem calsync läuft (z. B. für NAS) |
| `BASE_URL` | aus der Einrichtung | Öffentliche Adresse (Links, OIDC-Redirect) |
| `SECRET_KEY` | automatisch (`data/secret_key`) | Schlüssel für Sessions und Passwort-Verschlüsselung |
| `ADMIN_USER` / `ADMIN_PASSWORD` | – | Admin per Umgebung anlegen statt per Assistent |
| `LOCAL_LOGIN` | `true` | Lokalen Login erlauben |
| `OIDC_DISCOVERY_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_NAME`, `OIDC_AUTO_REDIRECT`, `OIDC_ADMIN_USERNAME`, `OIDC_EXTRA_SCOPES`, `OIDC_GROUPS_CLAIM` | – | OIDC per Umgebung statt Oberfläche |
| `SYNC_WORKERS` | `3` | Parallele Syncs |
| `SYNC_HUNG_MINUTES` | `30` | Danach gilt ein Sync als hängend → Neustart des Dienstes |

## Betrieb

- **Reverse Proxy:** calsync hinter einen Proxy mit HTTPS stellen (Traefik, Caddy, nginx, Pangolin …) und
  unter **Admin → Allgemein** die HTTPS-Adresse eintragen. Ohne direkten Zugriff von außen kann die `ports:`-Zeile in
  `docker-compose.yml` entfallen.
- **Nur ein Container, ein Worker:** Der Zeitplaner läuft im Prozess. Mehrere Instanzen auf denselben Daten
  würden doppelt synchronisieren.
- **Healthcheck:** `/healthz` meldet 503 nur bei eigenen Problemen (Datenbank, Zeitplaner), nicht bei
  Feed- oder iCloud-Störungen.
- **Backup:** `./data` komplett sichern (SQLite inkl. `-wal`/`-shm` und `secret_key`).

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

Python 3.9+ (Docker-Image: `python:3.9-slim`). Beiträge sind willkommen: Issues und Pull Requests.
Die CI (GitHub Actions) führt bei jedem Push die Tests aus und veröffentlicht bei Push auf `main` bzw. bei einem
Versions-Tag `vX.Y.Z` das Image auf ghcr.io.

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
.github/      CI: Tests + Multi-Arch-Image nach ghcr.io
```

Neue Datenbank-Spalten werden beim Start automatisch ergänzt (`db.migrate()`). Sie brauchen dafür einen festen
`default=`. Umbenennen oder Löschen von Spalten wird nicht unterstützt.

## Lizenz

[MIT](LICENSE)
