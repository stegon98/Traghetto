"""Client SFTP (protocollo v3) che parla con `ssh -s ... sftp` tramite pipe.

Autenticazione, chiavi, known_hosts e ~/.ssh/config restano quelli di OpenSSH.
Un'istanza va usata da un solo thread alla volta.
"""

import errno
import os
import stat as statmod
import struct
import subprocess
import threading
import uuid
from collections import deque
from dataclasses import dataclass

from . import system

INIT, VERSION, OPEN, CLOSE, READ, WRITE, LSTAT, FSTAT, SETSTAT = 1, 2, 3, 4, 5, 6, 7, 8, 9
OPENDIR, READDIR, REMOVE, MKDIR, RMDIR, REALPATH, STAT, RENAME, READLINK = (
    11, 12, 13, 14, 15, 16, 17, 18, 19)
SYMLINK = 20
STATUS, HANDLE, DATA, NAME, ATTRS = 101, 102, 103, 104, 105
EXTENDED = 200
POSIX_RENAME = "posix-rename@openssh.com"

FX_OK, FX_EOF, FX_NO_SUCH_FILE, FX_PERMISSION_DENIED = 0, 1, 2, 3
F_READ, F_WRITE, F_CREAT, F_TRUNC, F_EXCL = 0x01, 0x02, 0x08, 0x10, 0x20
A_SIZE, A_UIDGID, A_PERMISSIONS, A_ACMODTIME, A_EXTENDED = 1, 2, 4, 8, 0x80000000

CHUNK = 32768
WINDOW = 64  # richieste in volo: senza pipelining i trasferimenti sarebbero lentissimi
MAX_PACKET = 4 * 1024 * 1024


class SftpError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ConnectionLost(Exception):
    pass


class Cancelled(Exception):
    pass


@dataclass
class Attr:
    size: int = 0
    mode: int = 0
    mtime: int = 0
    uid: int = 0
    gid: int = 0

    @property
    def is_dir(self):
        return statmod.S_ISDIR(self.mode)

    @property
    def is_link(self):
        return statmod.S_ISLNK(self.mode)


@dataclass
class Entry:
    name: str
    attr: Attr
    is_dir: bool  # per i link simbolici: il bersaglio è una cartella


def temporary_name():
    return f".traghetto-{uuid.uuid4().hex[:8]}.part"


def join(directory, name):
    return name if name.startswith("/") else directory.rstrip("/") + "/" + name


def _u32(value):
    return struct.pack(">I", value)


def _u64(value):
    return struct.pack(">Q", value)


def _str(value):
    if isinstance(value, str):
        value = value.encode("utf-8", "surrogateescape")
    return _u32(len(value)) + value


def _attrs(mode=None):
    if mode is None:
        return _u32(0)
    return _u32(A_PERMISSIONS) + _u32(mode)


class _Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def raw(self, count):
        if self.pos + count > len(self.data):
            raise ConnectionLost("Risposta SFTP troncata o non valida")
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def u32(self):
        return struct.unpack(">I", self.raw(4))[0]

    def u64(self):
        return struct.unpack(">Q", self.raw(8))[0]

    def string(self):
        return self.raw(self.u32())

    def text(self):
        return self.string().decode("utf-8", "surrogateescape")

    def attr(self):
        flags = self.u32()
        attr = Attr()
        if flags & A_SIZE:
            attr.size = self.u64()
        if flags & A_UIDGID:
            attr.uid, attr.gid = self.u32(), self.u32()
        if flags & A_PERMISSIONS:
            attr.mode = self.u32()
        if flags & A_ACMODTIME:
            self.u32()
            attr.mtime = self.u32()
        if flags & A_EXTENDED:
            for _ in range(self.u32()):
                self.string()
                self.string()
        return attr


class SftpClient:
    fold_case = system.MACOS

    def __init__(self, argv, env=None):
        self._stderr = deque(maxlen=40)
        self._next_id = 0
        self._proc = subprocess.Popen(
            argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True,
        )
        self._drain = threading.Thread(target=self._drain_stderr, daemon=True)
        self._drain.start()
        try:
            self._send(INIT, _u32(3))
            kind, body = self._recv()
            if kind != VERSION:
                raise ConnectionLost("Il server non ha risposto con il protocollo SFTP")
            reader = _Reader(body)
            reader.u32()
            self.extensions = set()
            while reader.pos < len(body):
                self.extensions.add(reader.text())
                reader.string()
        except BaseException:
            self.close()
            raise

    # --- trasporto ------------------------------------------------------------
    def _drain_stderr(self):
        for line in self._proc.stderr:
            self._stderr.append(line.decode("utf-8", "replace").rstrip())

    def _lost(self):
        try:
            self._proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        self._drain.join(timeout=1)
        detail = "\n".join(self._stderr).strip()
        return ConnectionLost(detail or "Connessione chiusa dal server")

    def _send(self, kind, payload):
        try:
            self._proc.stdin.write(_u32(len(payload) + 1) + bytes([kind]) + payload)
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            raise self._lost() from None

    def _read_exact(self, count):
        try:
            data = self._proc.stdout.read(count)
        except (ValueError, OSError):
            raise self._lost() from None
        if len(data) < count:
            raise self._lost()
        return data

    def _recv(self):
        length = struct.unpack(">I", self._read_exact(4))[0]
        if not 1 <= length <= MAX_PACKET:
            # Tipico quando il .bashrc del server scrive testo sullo stdout.
            self.close()
            raise ConnectionLost("Il server invia dati non SFTP (un messaggio nel .bashrc?)")
        body = self._read_exact(length)
        return body[0], body[1:]

    def _request(self, kind, payload):
        self._next_id = (self._next_id + 1) & 0xFFFFFFFF
        self._send(kind, _u32(self._next_id) + payload)
        return self._next_id

    def _response(self):
        kind, body = self._recv()
        reader = _Reader(body)
        return reader.u32(), kind, reader

    def _call(self, kind, payload, expect=None):
        wanted = self._request(kind, payload)
        got, reply, reader = self._response()
        if got != wanted:
            self.close()
            raise ConnectionLost("Risposta SFTP fuori sequenza")
        if reply == STATUS:
            code = reader.u32()
            if code != FX_OK or expect is not None:
                raise SftpError(code, reader.text() or f"Errore SFTP {code}")
        elif reply != expect:
            raise ConnectionLost("Tipo di risposta SFTP inatteso")
        return reader

    @property
    def alive(self):
        return self._proc.poll() is None

    def close(self):
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait()
        self._drain.join(timeout=1)
        for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass

    # --- operazioni -----------------------------------------------------------
    def realpath(self, path):
        reader = self._call(REALPATH, _str(path or "."), NAME)
        reader.u32()
        return reader.text()

    def stat(self, path):
        return self._call(STAT, _str(path), ATTRS).attr()

    def lstat(self, path):
        return self._call(LSTAT, _str(path), ATTRS).attr()

    def exists(self, path):
        try:
            self.lstat(path)
            return True
        except SftpError as error:
            if error.code == FX_NO_SUCH_FILE:
                return False
            raise

    def listdir(self, path):
        handle = self._call(OPENDIR, _str(path), HANDLE).string()
        found = []
        try:
            while True:
                try:
                    reader = self._call(READDIR, _str(handle), NAME)
                except SftpError as error:
                    if error.code == FX_EOF:
                        break
                    raise
                for _ in range(reader.u32()):
                    name = reader.text()
                    reader.string()
                    attr = reader.attr()
                    # Un server ostile non deve poter far scrivere fuori cartella.
                    if name in (".", "..") or "/" in name or "\0" in name or not name:
                        continue
                    found.append((name, attr))
        finally:
            self._call(CLOSE, _str(handle))
        entries = []
        for name, attr in found:
            is_dir = attr.is_dir
            if attr.is_link:
                try:
                    is_dir = self.stat(join(path, name)).is_dir
                except SftpError:
                    is_dir = False
            entries.append(Entry(name, attr, is_dir))
        return entries

    def mkdir(self, path):
        self._call(MKDIR, _str(path) + _attrs())

    def rmdir(self, path):
        self._call(RMDIR, _str(path))

    def remove(self, path):
        self._call(REMOVE, _str(path))

    def rename(self, old, new):
        self._call(RENAME, _str(old) + _str(new))

    def chmod(self, path, mode):
        self._call(SETSTAT, _str(path) + _attrs(mode))

    def set_mtime(self, path, mtime):
        stamp = _u32(min(max(int(mtime), 0), 0xFFFFFFFF))
        self._call(SETSTAT, _str(path) + _u32(A_ACMODTIME) + stamp + stamp)

    def _try_set_mtime(self, path, mtime):
        try:
            self.set_mtime(path, mtime)
            return True
        except SftpError:
            return False

    def posix_rename(self, old, new):
        """Rinomina sostituendo la destinazione (estensione di OpenSSH)."""
        self._call(EXTENDED, _str(POSIX_RENAME) + _str(old) + _str(new))

    def readlink(self, path):
        reader = self._call(READLINK, _str(path), NAME)
        reader.u32()
        return reader.text()

    def symlink(self, target, path):
        """Crea `path` come link simbolico verso `target`.

        OpenSSH (e chi lo imita) vuole gli argomenti al contrario rispetto allo
        standard, quindi dopo la creazione rileggiamo il link per controllare.
        """
        if self.exists(path):
            raise SftpError(4, f"«{path}» esiste già")
        openssh_order = any(e.endswith("@openssh.com") for e in self.extensions)
        first, second = (target, path) if openssh_order else (path, target)
        self._call(SYMLINK, _str(first) + _str(second))
        try:
            if self.readlink(path) == target:
                return
        except SftpError:
            pass
        try:  # ordine sbagliato: togliamo il link nato al posto sbagliato
            if self.lstat(target).is_link and self.readlink(target) == path:
                self.remove(target)
        except SftpError:
            pass
        raise SftpError(4, "Il server non ha creato il link come richiesto")

    def create_empty(self, path):
        handle = self._call(OPEN, _str(path) + _u32(F_WRITE | F_CREAT | F_EXCL) + _attrs(),
                            HANDLE).string()
        self._call(CLOSE, _str(handle))

    def remove_tree(self, path, cancelled=None):
        if cancelled and cancelled():
            raise Cancelled()
        if not self.lstat(path).is_dir:  # i link si cancellano, non si seguono
            self.remove(path)
            return
        for entry in self.listdir(path):
            self.remove_tree(join(path, entry.name), cancelled)
        self.rmdir(path)

    # --- trasferimenti --------------------------------------------------------
    def download(self, remote, local, progress=None, cancelled=None, mtime=None):
        """Scarica in un file .part e lo rinomina solo a trasferimento completo."""
        handle = self._call(OPEN, _str(remote) + _u32(F_READ) + _attrs(), HANDLE).string()
        # Nome casuale: un file «qualcosa.part» dell'utente non va toccato.
        part = os.path.join(os.path.dirname(local), temporary_name())
        try:
            with open(part, "xb") as out:
                self._pipeline_read(handle, out, progress, cancelled)
            if os.path.exists(local):
                os.chmod(part, statmod.S_IMODE(os.stat(local).st_mode))
            if mtime is not None:
                os.utime(part, (mtime, mtime))
            os.replace(part, local)
        finally:
            if os.path.exists(part):
                os.unlink(part)
            if self.alive:
                self._call(CLOSE, _str(handle))

    def _pipeline_read(self, handle, out, progress, cancelled):
        pending = {}
        next_offset = 0
        done = 0
        eof = False
        failure = None

        def ask(offset, length):
            request = self._request(READ, _str(handle) + _u64(offset) + _u32(length))
            pending[request] = (offset, length)

        while True:
            stop = failure is not None or bool(cancelled and cancelled())
            while not stop and not eof and len(pending) < WINDOW:
                ask(next_offset, CHUNK)
                next_offset += CHUNK
            if not pending:
                break
            request, kind, reader = self._response()
            offset, length = pending.pop(request)
            if kind == DATA:
                data = reader.string()
                out.seek(offset)
                out.write(data)
                done += len(data)
                if progress and data:
                    progress(len(data))
                if 0 < len(data) < length and not stop:  # lettura parziale: richiedi il resto
                    ask(offset + len(data), length - len(data))
                elif not data:
                    eof = True
            elif kind == STATUS:
                code = reader.u32()
                if code == FX_EOF:
                    eof = True
                else:
                    failure = SftpError(code, reader.text())
            else:
                raise ConnectionLost("Tipo di risposta SFTP inatteso")
        if failure:
            raise failure
        if cancelled and cancelled():
            raise Cancelled()

    def upload(self, local, remote, progress=None, cancelled=None, mode=None):
        """Sovrascrive sul posto, così permessi e proprietario del file remoto restano."""
        with open(local, "rb") as source:
            handle = self._call(
                OPEN, _str(remote) + _u32(F_WRITE | F_CREAT | F_TRUNC) + _attrs(mode),
                HANDLE).string()
            try:
                self._pipeline_write(handle, source, progress, cancelled)
            finally:
                if self.alive:
                    self._call(CLOSE, _str(handle))

    def upload_replacing(self, local, remote, mtime, progress=None, cancelled=None):
        """Carica impostando la data, senza mai lasciare a metà il file definitivo.

        Scrive in un temporaneo e lo scambia solo a trasferimento completo. Se non si
        può (server senza posix-rename, proprietario diverso) scrive sul posto.
        Ritorna False se il server non accetta la data.
        """
        try:
            old = self.lstat(remote)
        except SftpError as error:
            if error.code != FX_NO_SUCH_FILE:
                raise
            old = None
        temporary = join(remote.rsplit("/", 1)[0] or "/", temporary_name())
        swap = old is None or POSIX_RENAME in self.extensions
        if swap:
            try:
                self.create_empty(temporary)
                created = self.lstat(temporary)
            except SftpError:
                swap = False
            else:
                if old and (old.uid, old.gid) != (created.uid, created.gid):
                    self.remove(temporary)
                    swap = False
        if not swap:
            try:
                self.upload(local, remote, progress, cancelled)
            except BaseException:
                self._mark_incomplete(remote, old)
                raise
            return self._try_set_mtime(remote, mtime)
        try:
            self.upload(local, temporary, progress, cancelled)
            if old:
                self.chmod(temporary, statmod.S_IMODE(old.mode))
            dated = self._try_set_mtime(temporary, mtime)
            (self.posix_rename if old else self.rename)(temporary, remote)
        except BaseException:
            if self.alive:
                try:
                    self.remove(temporary)
                except (SftpError, ConnectionLost):
                    pass
            raise
        return dated

    def _mark_incomplete(self, remote, old):
        """Un file scritto a metà non deve sembrare il più recente al prossimo confronto."""
        if not self.alive:
            return
        try:
            now = self.lstat(remote)
            if old is None:
                self.remove(remote)
            elif (now.size, now.mtime) != (old.size, old.mtime):
                self.set_mtime(remote, 0)
        except (SftpError, ConnectionLost):
            pass

    def _pipeline_write(self, handle, source, progress, cancelled):
        pending = {}
        offset = 0
        finished = False
        failure = None
        while True:
            stop = failure is not None or bool(cancelled and cancelled())
            while not stop and not finished and len(pending) < WINDOW:
                data = source.read(CHUNK)
                if not data:
                    finished = True
                    break
                request = self._request(WRITE, _str(handle) + _u64(offset) + _str(data))
                pending[request] = len(data)
                offset += len(data)
            if not pending:
                break
            request, kind, reader = self._response()
            length = pending.pop(request)
            if kind != STATUS:
                raise ConnectionLost("Tipo di risposta SFTP inatteso")
            code = reader.u32()
            if code != FX_OK:
                failure = SftpError(code, reader.text())
            elif progress:
                progress(length)
        if failure:
            raise failure
        if cancelled and cancelled():
            raise Cancelled()

    def download_tree(self, remote, local, progress=None, cancelled=None, skipped=None):
        if cancelled and cancelled():
            raise Cancelled()
        attr = self.stat(remote)
        if not attr.is_dir:
            self.download(remote, local, progress, cancelled)
            return
        os.makedirs(local, exist_ok=True)
        names = set()
        for entry in self.listdir(remote):
            source = join(remote, entry.name)
            if self.fold_case:  # il secondo sovrascriverebbe il primo
                key = system.fold_name(entry.name)
                if key in names:
                    if skipped is not None:
                        skipped.append(source)
                    continue
                names.add(key)
            special = not (entry.is_dir or entry.attr.is_link
                           or statmod.S_ISREG(entry.attr.mode))
            if special or (entry.attr.is_link and entry.is_dir):
                if skipped is not None:  # niente cicli tramite link, niente socket/fifo
                    skipped.append(source)
                continue
            self.download_tree(source, os.path.join(local, entry.name),
                               progress, cancelled, skipped)

    def upload_tree(self, local, remote, progress=None, cancelled=None, skipped=None):
        if cancelled and cancelled():
            raise Cancelled()
        if os.path.isfile(local):
            self.upload(local, remote, progress, cancelled)
            return
        if not os.path.isdir(local):
            if skipped is not None:
                skipped.append(local)
            return
        try:
            self.mkdir(remote)
        except SftpError:
            if not self.stat(remote).is_dir:
                raise
        with os.scandir(local) as iterator:
            for item in iterator:
                if item.is_symlink() and item.is_dir():
                    if skipped is not None:
                        skipped.append(item.path)
                    continue
                self.upload_tree(item.path, join(remote, item.name),
                                 progress, cancelled, skipped)


def describe_os_error(error):
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "Spazio esaurito sul disco"
    return str(error)
