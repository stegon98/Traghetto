"""Sincronizzazione di cartelle: confronto (l'anteprima) e applicazione.

Regole di prudenza: un errore di lettura interrompe il confronto (mai scambiarlo per
"cartella vuota"), link e file speciali sono ignorati da entrambi i lati, e prima di
sovrascrivere o eliminare si ricontrolla che il file sia ancora quello confrontato.
"""

import fnmatch
import os
import re
import stat
from dataclasses import dataclass

from . import system
from .sftp import FX_NO_SUCH_FILE, Cancelled, SftpError, join

UPLOAD, DOWNLOAD, BOTH = "upload", "download", "both"
TOLERANCE = 2  # secondi: alcuni filesystem arrotondano le date
DELETIONS = ("delete_local", "delete_remote", "rmdir_local", "rmdir_remote")


@dataclass(frozen=True)
class Options:
    direction: str = UPLOAD
    delete: bool = False
    hidden: bool = True
    exclude: str = ".git/"
    fold_case: bool = system.MACOS  # disco locale che non distingue le maiuscole


@dataclass(frozen=True)
class Node:
    is_dir: bool
    size: int = 0
    mtime: int = 0


@dataclass
class Action:
    op: str  # upload, download, mkdir_*, delete_*, rmdir_*, conflict
    path: str  # relativo alle due cartelle, separato da /
    reason: str
    size: int = 0
    checked: bool = True
    target: Node = None  # com'era la destinazione al momento del confronto


class _Changed(Exception):
    pass


def parse_patterns(text):
    return [p.strip() for p in re.split(r"[;,\n]", text) if p.strip()]


def is_excluded(path, is_dir, patterns):
    """`*.log` vale sul nome, `build/` solo per cartelle, `a/b` sul percorso relativo."""
    for pattern in patterns:
        if pattern.endswith("/"):
            if not is_dir:
                continue
            pattern = pattern.rstrip("/")
        subject = path if "/" in pattern else path.rsplit("/", 1)[-1]
        if fnmatch.fnmatchcase(subject, pattern.lstrip("/")):
            return True
    return False


# --- lettura ------------------------------------------------------------------

def _local_lister(root):
    def list_folder(folder):
        with os.scandir(os.path.join(root, folder)) as iterator:
            for item in iterator:
                info = item.stat(follow_symlinks=False)
                kind = ("dir" if stat.S_ISDIR(info.st_mode)
                        else "file" if stat.S_ISREG(info.st_mode) else "other")
                yield item.name, kind, info.st_size, int(info.st_mtime)
    return list_folder


def _remote_lister(client, root):
    def list_folder(folder):
        path = join(root, folder) if folder else root
        try:
            entries = client.listdir(path)
        except SftpError as error:
            raise SftpError(error.code, f"{path}: {error}") from None
        for entry in entries:
            attr = entry.attr
            kind = ("other" if attr.is_link else "dir" if attr.is_dir
                    else "file" if stat.S_IFMT(attr.mode) in (0, stat.S_IFREG) else "other")
            yield entry.name, kind, attr.size, attr.mtime
    return list_folder


def _scan(list_folder, options, ignored, cancelled, progress):
    patterns = parse_patterns(options.exclude)
    found, pending = {}, [""]
    while pending:
        if cancelled and cancelled():
            raise Cancelled()
        folder = pending.pop()
        for name, kind, size, mtime in list_folder(folder):
            path = f"{folder}/{name}" if folder else name
            temporary = name.startswith(".traghetto-") and name.endswith(".part")
            if (kind == "other" or temporary
                    or (not options.hidden and name.startswith("."))
                    or is_excluded(path, kind == "dir", patterns)):
                ignored.add(path)
                continue
            found[path] = Node(kind == "dir", size, mtime)
            if kind == "dir":
                pending.append(path)
        if progress:
            progress(len(found))
    return found


def plan(client, local_root, remote_root, options, cancelled=None, progress=None):
    """Ritorna le operazioni necessarie. `progress` riceve quante voci sono state lette."""
    if not os.path.isdir(local_root):
        raise NotADirectoryError(f"{local_root}: non è una cartella")
    if not client.stat(remote_root).is_dir:
        raise SftpError(FX_NO_SUCH_FILE, f"{remote_root}: non è una cartella")
    ignored = set()
    local = _scan(_local_lister(local_root), options, ignored, cancelled, progress)
    offset = len(local)
    remote = _scan(_remote_lister(client, remote_root), options, ignored, cancelled,
                   progress and (lambda count: progress(offset + count)))
    return compare(local, remote, options, ignored)


# --- confronto ----------------------------------------------------------------

def _ancestors(path):
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _case_clashes(paths, blocked):
    """Nomi diversi sul server che sul disco locale sarebbero lo stesso file."""
    groups = {}
    for path in paths:
        groups.setdefault(system.fold_name(path), []).append(path)
    conflicts = []
    for names in sorted(groups.values(), key=lambda g: g[0].count("/")):
        if len(names) < 2:
            continue
        names = sorted(names)
        if not all(any(a in blocked for a in _ancestors(n)) for n in names):
            conflicts.append(Action(
                "conflict", names[0], "nomi che qui coincidono: " + ", ".join(names),
                checked=False))
        blocked.update(names)
    return conflicts


def compare(local, remote, options, ignored=()):
    blocked = set(ignored)
    clashes = (_case_clashes(set(local) | set(remote), blocked)
               if options.fold_case else [])
    holds_ignored = {a for path in blocked for a in _ancestors(path)}
    parents = {side: {a for path in nodes if path not in blocked for a in _ancestors(path)}
               for side, nodes in (("local", local), ("remote", remote))}
    actions = list(clashes)

    def copy(op, path, source, target, reason, checked=True):
        actions.append(Action(op, path, reason, source.size, checked, target))

    for path in sorted(set(local) | set(remote), key=lambda p: p.split("/")):
        if path in blocked or any(a in blocked for a in _ancestors(path)):
            continue
        here, there = local.get(path), remote.get(path)

        if here and there:
            if here.is_dir and there.is_dir:
                continue
            if here.is_dir != there.is_dir:
                blocked.add(path)
                actions.append(Action("conflict", path,
                                      "file da un lato, cartella dall'altro", checked=False))
            elif options.direction == BOTH:
                if abs(here.mtime - there.mtime) <= TOLERANCE:
                    if here.size != there.size:
                        actions.append(Action("conflict", path,
                                              "stessa data, dimensioni diverse",
                                              checked=False))
                elif here.mtime > there.mtime:
                    copy("upload", path, here, there, "più recente in locale")
                else:
                    copy("download", path, there, here, "più recente sul server")
            else:
                op = options.direction
                source, target = (here, there) if op == UPLOAD else (there, here)
                if source.size == target.size and source.mtime <= target.mtime + TOLERANCE:
                    continue
                if abs(source.mtime - target.mtime) <= TOLERANCE:
                    copy(op, path, source, target, "dimensione diversa")
                elif source.mtime > target.mtime:
                    copy(op, path, source, target, "modificato")
                else:  # sovrascriverebbe lavoro più recente: lo decide l'utente
                    copy(op, path, source, target, "la destinazione è più recente", False)
            continue

        node, side = (here, "local") if here else (there, "remote")
        toward = "remote" if here else "local"
        wanted = (options.direction == BOTH
                  or (options.direction == UPLOAD) == (side == "local"))
        if wanted:
            if node.is_dir:
                if path not in parents[side]:  # le altre nascono copiando i file
                    actions.append(Action(f"mkdir_{toward}", path, "nuova cartella"))
            else:
                copy("upload" if here else "download", path, node, None, "nuovo")
        elif options.delete:
            if node.is_dir:
                if path not in holds_ignored:
                    actions.append(Action(f"rmdir_{side}", path, "non c'è nell'origine"))
            else:
                actions.append(Action(f"delete_{side}", path, "non c'è nell'origine",
                                      node.size, target=node))
    return actions


# --- applicazione -------------------------------------------------------------

def _local_node(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise _Changed()
    return Node(False, info.st_size, int(info.st_mtime))


def _remote_node(client, path):
    try:
        attr = client.lstat(path)
    except SftpError as error:
        if error.code == FX_NO_SUCH_FILE:
            return None
        raise
    if attr.is_link or attr.is_dir:
        raise _Changed()
    return Node(False, attr.size, attr.mtime)


def _make_remote_dirs(client, root, relative):
    current = root
    for part in relative.split("/") if relative else []:
        current = join(current, part)
        try:
            client.mkdir(current)
        except SftpError:
            if not client.stat(current).is_dir:
                raise


def _apply(client, local_root, remote_root, action, trash, progress, cancelled):
    """Ritorna un avviso, oppure None."""
    local = os.path.join(local_root, action.path)
    remote = join(remote_root, action.path)
    folder = action.path.rsplit("/", 1)[0] if "/" in action.path else ""
    op = action.op

    if op == "upload":
        if _remote_node(client, remote) != action.target:
            raise _Changed()
        source = _local_node(local)
        if source is None:
            raise _Changed()
        _make_remote_dirs(client, remote_root, folder)
        if not client.upload_replacing(local, remote, source.mtime, progress, cancelled):
            return "caricato, ma il server non permette di impostare la data"
    elif op == "download":
        if _local_node(local) != action.target:
            raise _Changed()
        attr = client.stat(remote)
        os.makedirs(os.path.dirname(local), exist_ok=True)
        client.download(remote, local, progress, cancelled, mtime=attr.mtime)
    elif op == "mkdir_remote":
        _make_remote_dirs(client, remote_root, action.path)
    elif op == "mkdir_local":
        os.makedirs(local, exist_ok=True)
    elif op == "delete_remote":
        if os.path.lexists(local) or _remote_node(client, remote) != action.target:
            raise _Changed()
        client.remove(remote)
    elif op == "delete_local":
        if client.exists(remote) or _local_node(local) != action.target:
            raise _Changed()
        trash(local)
    elif op == "rmdir_remote":
        client.rmdir(remote)  # solo se vuota: niente cancellazioni ricorsive
    elif op == "rmdir_local":
        os.rmdir(local)
    return None


def execution_order(actions):
    stage = {"mkdir_local": 0, "mkdir_remote": 0, "upload": 1, "download": 1,
             "delete_local": 2, "delete_remote": 2, "rmdir_local": 3, "rmdir_remote": 3}
    selected = [a for a in actions if a.checked and a.op in stage]
    # le cartelle da rimuovere partono dalle più profonde
    return sorted(selected, key=lambda a: (
        stage[a.op], -a.path.count("/") if stage[a.op] == 3 else 0))


def execute(client, local_root, remote_root, actions, trash,
            progress=None, cancelled=None, label=None):
    """Esegue le operazioni spuntate. Ritorna l'elenco dei problemi incontrati."""
    problems = []
    for action in execution_order(actions):
        if cancelled and cancelled():
            raise Cancelled()
        if label:
            label(action)
        try:
            warning = _apply(client, local_root, remote_root, action, trash,
                             progress, cancelled)
        except _Changed:
            problems.append(f"{action.path}: cambiato dopo il confronto, saltato")
        except (SftpError, OSError) as error:
            problems.append(f"{action.path}: {error}")
        else:
            if warning:
                problems.append(f"{action.path}: {warning}")
    return problems
