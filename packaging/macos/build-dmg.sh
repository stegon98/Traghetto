#!/bin/sh
# Costruisce dist/macos/Traghetto.app e il DMG. Solo su macOS.
# PYTHON deve vedere PyGObject e avere PyInstaller installato.
set -eu
cd "$(dirname "$0")/../.."
[ "$(uname -s)" = Darwin ] || { echo "Va eseguito su macOS." >&2; exit 1; }
python=${PYTHON:-python3}
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' traghetto/__init__.py)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

mkdir "$work/Traghetto.iconset"
for size in 16 32 128 256 512; do
    svg=data/io.github.traghetto.Traghetto.svg
    rsvg-convert -w $size -h $size $svg -o "$work/Traghetto.iconset/icon_${size}x${size}.png"
    double=$((size * 2))
    rsvg-convert -w $double -h $double $svg -o "$work/Traghetto.iconset/icon_${size}x${size}@2x.png"
done
iconutil -c icns "$work/Traghetto.iconset" -o "$work/Traghetto.icns"

# dist/macos e non dist: sul Mac «dist/Traghetto» e «dist/traghetto» sono lo stesso nome.
TRAGHETTO_ICON="$work/Traghetto.icns" "$python" -m PyInstaller --noconfirm --clean \
    --distpath dist/macos --workpath "$work/build" packaging/macos/traghetto.spec
codesign --verify --deep --strict dist/macos/Traghetto.app

mkdir "$work/dmg"
cp -R dist/macos/Traghetto.app "$work/dmg/"
ln -s /Applications "$work/dmg/Applications"
hdiutil create -volname Traghetto -srcfolder "$work/dmg" -ov -format UDZO \
    "dist/macos/Traghetto-$version-arm64.dmg"
