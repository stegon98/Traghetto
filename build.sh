#!/bin/sh
# Crea l'eseguibile singolo dist/traghetto (Python impacchettato, usa GTK di sistema).
# SHEBANG sceglie l'interprete con cui partirà (su macOS quello di Homebrew).
set -eu
cd "$(dirname "$0")"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/traghetto/ui" dist
cp traghetto/*.py "$stage/traghetto/"
cp traghetto/ui/*.py "$stage/traghetto/ui/"
"${PYTHON:-python3}" -m zipapp "$stage" -p "${SHEBANG:-/usr/bin/python3}" -m "traghetto.__main__:main" -c -o dist/traghetto
chmod 755 dist/traghetto
echo "Creato dist/traghetto"
