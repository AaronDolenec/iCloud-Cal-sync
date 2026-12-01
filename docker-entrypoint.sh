#!/bin/sh
# Startet calsync ohne root-Rechte. Läuft der Container als root (Standard), wird vorher sichergestellt,
# dass das Datenverzeichnis dem App-Benutzer gehört – so funktioniert auch ein frisch angelegtes ./data.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
DATA="${DATA_DIR:-/data}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA"
    if [ "$(stat -c %u "$DATA")" != "$PUID" ] || [ "$(stat -c %g "$DATA")" != "$PGID" ]; then
        echo "calsync: setze Besitzer von $DATA auf $PUID:$PGID"
        chown -R "$PUID:$PGID" "$DATA"
    fi
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
