"""Siti salvati e preferenze (JSON in ~/.config/traghetto) e password (portachiavi)."""

import json
import os
import shlex
import stat
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import system


def _xdg(var, default):
    return Path(os.environ.get(var) or Path.home() / default)


def config_dir():
    override = os.environ.get("TRAGHETTO_CONFIG_DIR")
    return Path(override) if override else _xdg("XDG_CONFIG_HOME", ".config") / "traghetto"


def cache_dir():
    return _xdg("XDG_CACHE_HOME", ".cache") / "traghetto"


def runtime_dir():
    base = os.environ.get("XDG_RUNTIME_DIR")
    path = Path(base) / "traghetto" if base else cache_dir() / "run"
    # Il nome di un socket Unix è limitato (104 byte su macOS): se serve, ripiego corto.
    if len(os.fsencode(path)) > 75:
        path = Path(f"/tmp/traghetto-{os.getuid()}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"«{path}» appartiene a un altro utente")
    return path


def _write_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except ValueError:
        # File rovinato: lo mettiamo da parte invece di sovrascriverlo in silenzio.
        os.replace(path, path.with_name(path.name + ".corrotto"))
        return default


@dataclass
class Site:
    name: str = ""
    host: str = ""
    port: int = 22
    user: str = ""
    folder: str = ""
    key_file: str = ""
    remote_dir: str = ""
    local_dir: str = ""
    options: str = ""  # argomenti ssh aggiuntivi, es. -J utente@ponte
    save_password: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @classmethod
    def from_dict(cls, data):
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def label(self):
        return self.name or (f"{self.user}@{self.host}" if self.user else self.host)


class SiteStore:
    def __init__(self):
        self.path = config_dir() / "sites.json"
        self.sites = [Site.from_dict(d) for d in _read_json(self.path, [])]

    def get(self, site_id):
        return next((s for s in self.sites if s.id == site_id), None)

    def put(self, site):
        for index, existing in enumerate(self.sites):
            if existing.id == site.id:
                self.sites[index] = site
                break
        else:
            self.sites.append(site)
        self.save()

    def remove(self, site_id):
        self.sites = [s for s in self.sites if s.id != site_id]
        self.save()

    def sorted(self):
        return sorted(self.sites, key=lambda s: (s.folder.lower(), s.label.lower()))

    def save(self):
        _write_json(self.path, [asdict(s) for s in self.sites])


# Editor riconosciuti automaticamente per il menu "Apri con".
KNOWN_EDITORS = [
    ("Sublime Text", "subl"),
    ("Editor di testo", "gnome-text-editor"),
    ("gedit", "gedit"),
    ("Kate", "kate"),
    ("Visual Studio Code", "code"),
    ("VSCodium", "codium"),
    ("Zed", "zed"),
    ("Mousepad", "mousepad"),
]


MAC_EDITORS = [
    ("Sublime Text", "subl"),
    ("TextEdit", "open -e"),
    ("Visual Studio Code", "code"),
    ("VSCodium", "codium"),
    ("BBEdit", "bbedit"),
    ("Zed", "zed"),
]


def detected_editors():
    known = MAC_EDITORS if system.MACOS else KNOWN_EDITORS
    return [{"name": n, "command": c} for n, c in known
            if system.find_program(shlex.split(c)[0])]


class Settings:
    DEFAULTS = {
        "default_editor": "subl",
        "editors": None,  # None = quelli rilevati sul sistema
        "terminal": "",   # vuoto = automatico
        "show_hidden": False,
        "confirm_delete": True,
        "sync": {},       # ultime opzioni di sincronizzazione
        "temp_dir": "",   # copie dei file in modifica; vuoto = cache dell'utente
    }

    def __init__(self):
        self.path = config_dir() / "settings.json"
        self.values = dict(self.DEFAULTS)
        self.values.update(_read_json(self.path, {}))

    def __getitem__(self, key):
        return self.values[key]

    def __setitem__(self, key, value):
        self.values[key] = value
        _write_json(self.path, self.values)

    def editors(self):
        configured = self.values["editors"]
        return detected_editors() if configured is None else configured


# --- Password -----------------------------------------------------------------
# Le password vanno nel portachiavi di sistema (GNOME Keyring / KWallet), mai nei JSON.

def _secret():
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import Secret
    schema = Secret.Schema.new(
        "io.github.traghetto.Password",
        Secret.SchemaFlags.NONE,
        {"site": Secret.SchemaAttributeType.STRING},
    )
    return Secret, schema


def _keychain():
    from .keychain import Keychain
    return Keychain()


def load_password(site_id):
    if system.MACOS:
        return _keychain().load(site_id)
    Secret, schema = _secret()
    return Secret.password_lookup_sync(schema, {"site": site_id}, None)


def store_password(site_id, password, label):
    if system.MACOS:
        _keychain().store(site_id, password)
        return
    Secret, schema = _secret()
    Secret.password_store_sync(
        schema, {"site": site_id}, Secret.COLLECTION_DEFAULT,
        f"Traghetto: {label}", password, None,
    )


def delete_password(site_id):
    if system.MACOS:
        _keychain().delete(site_id)
        return
    Secret, schema = _secret()
    Secret.password_clear_sync(schema, {"site": site_id}, None)
