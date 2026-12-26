"""Modifica dei file remoti: copia locale, avvio dell'editor, ricarica a ogni salvataggio."""

import hashlib
import os
import shlex
import stat
import subprocess
from pathlib import Path

from . import config, system


def editor_argv(command, path):
    """`command` può contenere {file}; altrimenti il percorso va in coda."""
    parts = shlex.split(command)
    if not parts:
        raise ValueError("Nessun editor impostato")
    program = system.find_program(parts[0])
    if not program:
        raise FileNotFoundError(f"Editor «{parts[0]}» non trovato")
    parts[0] = program
    if any("{file}" in p for p in parts):
        return [p.replace("{file}", path) for p in parts]
    return parts + [path]


def open_in_editor(command, path):
    subprocess.Popen(editor_argv(command, path), start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def signature(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _private_folder(temp_dir, name):
    """Sottocartella riservata a un file, dentro la cartella temporanea scelta."""
    if temp_dir:
        root = Path(temp_dir).expanduser()
        if not root.is_absolute() or not root.is_dir():
            raise NotADirectoryError(f"La cartella temporanea «{temp_dir}» non esiste")
        folder = root / f"traghetto-{name}"
    else:
        folder = config.cache_dir() / "edit" / name
        folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(config.cache_dir(), 0o700)
    folder.mkdir(mode=0o700, exist_ok=True)
    info = os.lstat(folder)  # in cartelle condivise (/tmp) deve essere davvero nostra
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"«{folder}» appartiene a un altro utente")
    os.chmod(folder, 0o700)
    return folder


class EditedFile:
    def __init__(self, site_id, remote, temp_dir=""):
        self.remote = remote
        self.temp_dir = temp_dir
        digest = hashlib.sha256(f"{site_id}\0{remote}".encode("utf-8", "surrogateescape"))
        folder = _private_folder(temp_dir, digest.hexdigest()[:16])
        self.local = str(folder / os.path.basename(remote))
        self.synced = None        # firma locale corrispondente al contenuto sul server
        self.seen = None          # firma vista al controllo precedente
        self.remote_state = None  # (mtime, size) sul server, per rilevare modifiche altrui
        self.uploading = False
        self.failed = None        # firma del salvataggio che non si è riusciti a caricare

    def keep_previous_copy(self):
        """Una copia rimasta da prima può contenere modifiche mai arrivate al server."""
        if os.path.exists(self.local):
            os.replace(self.local, self.local + ".precedente")

    @property
    def dirty(self):
        current = signature(self.local)
        return current is not None and self.synced is not None and current != self.synced

    def mark_synced(self, local_state, attr):
        self.synced = self.seen = local_state
        self.remote_state = (attr.mtime, attr.size)
        self.uploading = False
        self.failed = None

    def poll(self):
        """Ritorna la firma da caricare quando un salvataggio è concluso, altrimenti None."""
        current = signature(self.local)
        stable, self.seen = current == self.seen, current
        if (not stable or current is None or self.uploading or self.synced is None
                or current == self.synced or current == self.failed):
            return None
        return current

    def changed_on_server(self, attr):
        return self.remote_state is not None and (attr.mtime, attr.size) != self.remote_state
