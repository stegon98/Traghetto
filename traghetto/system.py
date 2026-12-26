"""Quello che cambia tra Linux e macOS, tenuto in un posto solo."""

import os
import shutil
import sys
import unicodedata
from pathlib import Path

MACOS = sys.platform == "darwin"

# Le app avviate dal Finder hanno un PATH minimo: i comandi degli editor stanno altrove.
MAC_BIN_DIRS = [
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/Applications/Sublime Text.app/Contents/SharedSupport/bin",
    "/Applications/Visual Studio Code.app/Contents/Resources/app/bin",
    "/Applications/VSCodium.app/Contents/Resources/app/bin",
    "/Applications/BBEdit.app/Contents/Helpers",
]
MAC_APP_DIRS = ["/Applications", "/System/Applications", "~/Applications"]


def find_program(name):
    """Ritorna il comando da eseguire, o None.

    Il nome stesso se è nel PATH; su macOS anche il percorso dentro un'applicazione.
    """
    if shutil.which(name):
        return name
    if not MACOS or os.sep in name:
        return None
    return shutil.which(name, path=os.pathsep.join(MAC_BIN_DIRS))


def mac_applications(folders=None):
    """[(nome, percorso)] delle applicazioni installate su macOS."""
    found = {}
    for folder in folders or MAC_APP_DIRS:
        try:
            entries = sorted(Path(folder).expanduser().iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.suffix == ".app":
                found.setdefault(entry.stem, str(entry))
    return sorted(found.items(), key=lambda item: item[0].lower())


def move_to_trash(path):
    from gi.repository import Gio, GLib
    try:
        Gio.File.new_for_path(path).trash(None)
    except GLib.Error as error:
        if not MACOS:
            raise OSError(f"non spostato nel cestino: {error.message}") from None
        into_folder(path, Path.home() / ".Trash")


def into_folder(path, trash):
    """Sposta in `trash` senza sovrascrivere nulla (ripiego quando GIO non ha il cestino)."""
    stem, extension = os.path.splitext(os.path.basename(path))
    target = Path(trash) / f"{stem}{extension}"
    number = 1
    while os.path.lexists(target):
        number += 1
        target = Path(trash) / f"{stem} {number}{extension}"
    shutil.move(path, target)


def fold_name(name):
    """Chiave con cui un disco Mac (di norma) considera uguali due nomi."""
    return unicodedata.normalize("NFC", name).casefold()
