#!/bin/sh
# Installa Traghetto per l'utente corrente, senza sudo (Linux e macOS).
# Con --uninstall lo rimuove.
set -eu
cd "$(dirname "$0")"
id=io.github.traghetto.Traghetto
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' traghetto/__init__.py)

check='import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw
assert (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 5)'

missing() {
    echo "Mancano delle dipendenze (servono GTK 4, libadwaita 1.5 o più recente, PyGObject e ssh)." >&2
    echo "Installale con:" >&2
    echo "  $1" >&2
    exit 1
}

install_macos() {
    app="$HOME/Applications/Traghetto.app"
    if [ "${1:-}" = "--uninstall" ]; then
        rm -rf "$app"
        echo "Rimosso. Siti e preferenze restano in ~/.config/traghetto."
        return
    fi
    brew_line="brew install python pygobject3 gtk4 libadwaita adwaita-icon-theme"
    command -v brew >/dev/null || missing "installa Homebrew da https://brew.sh, poi: $brew_line"
    prefix=$(brew --prefix)
    python=
    # PyGObject di Homebrew è compilato per una versione precisa di Python.
    for candidate in "$prefix"/bin/python3 "$prefix"/bin/python3.[0-9]*; do
        if [ -x "$candidate" ] && "$candidate" -c "$check" >/dev/null 2>&1; then
            python=$candidate
            break
        fi
    done
    [ -n "$python" ] || missing "$brew_line"

    SHEBANG="$python" sh ./build.sh
    rm -rf "$app"
    mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
    cp dist/traghetto "$app/Contents/Resources/traghetto"
    cat > "$app/Contents/MacOS/Traghetto" <<EOF
#!/bin/sh
export PATH="$prefix/bin:\$PATH"
exec "$python" "\$(dirname "\$0")/../Resources/traghetto" "\$@"
EOF
    chmod 755 "$app/Contents/MacOS/Traghetto"

    icon_key=
    if command -v rsvg-convert >/dev/null && command -v iconutil >/dev/null; then
        set_dir=$(mktemp -d)/Traghetto.iconset
        mkdir "$set_dir"
        for size in 16 32 128 256 512; do
            rsvg-convert -w $size -h $size "data/$id.svg" -o "$set_dir/icon_${size}x${size}.png"
            double=$((size * 2))
            rsvg-convert -w $double -h $double "data/$id.svg" -o "$set_dir/icon_${size}x${size}@2x.png"
        done
        iconutil -c icns "$set_dir" -o "$app/Contents/Resources/Traghetto.icns"
        rm -rf "$(dirname "$set_dir")"
        icon_key="<key>CFBundleIconFile</key><string>Traghetto</string>"
    fi

    # LSArchitecturePriority: senza, su Apple silicon un'app-script può chiedere Rosetta.
    cat > "$app/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Traghetto</string>
  <key>CFBundleIdentifier</key><string>$id</string>
  <key>CFBundleExecutable</key><string>Traghetto</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>LSArchitecturePriority</key><array><string>arm64</string><string>x86_64</string></array>
  <key>NSHighResolutionCapable</key><true/>
  $icon_key
</dict>
</plist>
EOF
    echo "Installato in $app: aprilo dal Finder o da Launchpad."
}

install_linux() {
    bin="$HOME/.local/bin/traghetto"
    data="${XDG_DATA_HOME:-$HOME/.local/share}"
    desktop="$data/applications/$id.desktop"
    icon="$data/icons/hicolor/scalable/apps/$id.svg"

    if [ "${1:-}" = "--uninstall" ]; then
        rm -f "$bin" "$desktop" "$icon"
        echo "Rimosso. Siti e preferenze restano in ~/.config/traghetto."
        return
    fi

    if ! /usr/bin/python3 -c "$check
gi.require_version('Secret', '1'); from gi.repository import Secret" >/dev/null 2>&1 \
            || ! command -v ssh >/dev/null; then
        distro=$( (. /etc/os-release && echo "$ID ${ID_LIKE:-}") 2>/dev/null || true)
        case "$distro" in
            *arch*) missing "sudo pacman -S --needed python-gobject gtk4 libadwaita libsecret openssh" ;;
            *fedora*|*rhel*) missing "sudo dnf install python3-gobject gtk4 libadwaita libsecret openssh-clients" ;;
            *debian*|*ubuntu*) missing "sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-secret-1 openssh-client" ;;
            *) missing "i pacchetti di PyGObject, GTK 4, libadwaita, libsecret e OpenSSH della tua distribuzione" ;;
        esac
    fi

    sh ./build.sh
    mkdir -p "$(dirname "$bin")" "$(dirname "$icon")" "$data/applications"
    cp dist/traghetto "$bin.nuovo" && chmod 755 "$bin.nuovo" && mv -f "$bin.nuovo" "$bin"
    cp "data/$id.svg" "$icon"
    cat > "$desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Traghetto
Comment=Client SFTP e SSH
Exec="$bin"
Icon=$id
Terminal=false
Categories=Network;FileTransfer;
Keywords=ssh;sftp;scp;winscp;
EOF
    update-desktop-database "$data/applications" 2>/dev/null || true
    echo "Installato: cerca «Traghetto» tra le applicazioni, oppure esegui $bin"
}

case "$(uname -s)" in
    Darwin) install_macos "$@" ;;
    *) install_linux "$@" ;;
esac
