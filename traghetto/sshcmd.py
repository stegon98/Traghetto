"""Costruzione dei comandi ssh, apertura del terminale e gestione di SSH_ASKPASS.

La password non compare mai sulla riga di comando né nell'ambiente: OpenSSH la chiede
al programma indicato in SSH_ASKPASS, che qui è Traghetto stesso.
"""

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import termios
import threading
import uuid
from pathlib import Path

from . import config, system


def self_argv():
    """Comando che rilancia questo programma (app impacchettata, zipapp o sorgente)."""
    if getattr(sys, "frozen", False):  # PyInstaller: l'eseguibile è già il programma
        return [sys.executable]
    package_root = Path(__file__).resolve().parent.parent
    if package_root.is_file():  # zipapp
        return [sys.executable, str(package_root)]
    return ["/usr/bin/env", f"PYTHONPATH={package_root}", sys.executable, "-m", "traghetto"]


def askpass_script():
    """SSH_ASKPASS deve essere un file eseguibile: un piccolo wrapper nella runtime dir."""
    path = config.runtime_dir() / f"askpass-{os.getpid()}.sh"
    command = " ".join(shlex.quote(a) for a in self_argv())
    # PyInstaller: il rilancio deve partire come istanza a sé.
    reset = ("export PYINSTALLER_RESET_ENVIRONMENT=1\n"
             if getattr(sys, "frozen", False) else "")
    content = f'#!/bin/sh\n{reset}exec {command} "$@"\n'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
    with os.fdopen(fd, "w") as handle:
        handle.write(content)
    return str(path)


def base_argv(site):
    argv = ["ssh", "-p", str(int(site.port))]
    if site.user:
        argv += ["-l", site.user]
    if site.key_file:
        argv += ["-i", os.path.expanduser(site.key_file)]
    argv += shlex.split(site.options)  # prima dei nostri: in ssh vince il primo valore
    argv += ["-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30"]
    return argv


def sftp_argv(site):
    return base_argv(site) + [
        "-o", "ForwardX11=no", "-o", "ForwardAgent=no",
        "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
        "-s", "--", site.host, "sftp",
    ]


def shell_argv(site, cwd=""):
    argv = base_argv(site)
    if cwd:
        remote = f'cd -- {shlex.quote(cwd)}; exec "${{SHELL:-/bin/sh}}" -l'
        argv += ["-t", "--", site.host, remote]
    else:
        argv += ["--", site.host]
    return argv


def effective_identity(site):
    """Utente e host che ssh userà davvero, tenendo conto di ~/.ssh/config."""
    try:
        output = subprocess.run(
            base_argv(site) + ["-G", "--", site.host],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return site.user, {site.host}
    values = dict(line.split(" ", 1) for line in output.splitlines() if " " in line)
    hosts = {site.host, values.get("hostname", site.host)}
    if values.get("hostkeyalias"):
        hosts.add(values["hostkeyalias"])
    return values.get("user", site.user), hosts


def is_password_prompt_for(prompt, user, hosts):
    """Vero solo se la richiesta è la password di *questo* server.

    Evita di consegnare la password salvata a un jump host o per una passphrase.
    """
    lowered = prompt.strip().lower()
    for host in hosts:
        target = f"{user}@{host}".lower()
        if lowered == f"{target}'s password:":
            return True
        if lowered.startswith(f"({target}) ") and re.fullmatch(
                r"password( for [^:]+)?:", lowered[len(target) + 3:].strip()):
            return True
    return False


def is_confirmation(prompt):
    return "(yes/no" in prompt


def is_secret_prompt(prompt):
    return not is_confirmation(prompt)


# --- Terminale ----------------------------------------------------------------

TERMINALS = [
    ("ptyxis", ["--new-window", "--"]),
    ("kgx", ["--"]),
    ("gnome-terminal", ["--"]),
    ("konsole", ["-e"]),
    ("xfce4-terminal", ["-x"]),
    ("kitty", []),
    ("alacritty", ["-e"]),
    ("x-terminal-emulator", ["-e"]),
]


def terminal_argv(custom=""):
    if custom.strip():
        return shlex.split(custom)
    for name, extra in TERMINALS:
        if shutil.which(name):
            return [name] + extra
    raise RuntimeError("Nessun terminale trovato: impostane uno nelle preferenze")


def open_terminal(site, cwd="", terminal=""):
    # I terminali GNOME non ereditano l'ambiente di chi li lancia: tutto passa dagli argomenti.
    command = self_argv() + ["ssh", site.id]
    if cwd:
        command += ["--cwd", cwd]
    if os.environ.get("TRAGHETTO_CONFIG_DIR"):
        command = ["/usr/bin/env",
                   f"TRAGHETTO_CONFIG_DIR={os.environ['TRAGHETTO_CONFIG_DIR']}"] + command
    if system.MACOS:
        opener = shlex.split(terminal) or ["open", "-a", "Terminal"]
        if opener[0] == "open":  # Terminal e iTerm eseguono i file .command
            return subprocess.Popen(opener + [command_file(command)], start_new_session=True)
    return subprocess.Popen(terminal_argv(terminal) + command, start_new_session=True)


def command_file(command):
    """Script usa e getta che il terminale di macOS apre ed esegue (senza segreti)."""
    path = config.runtime_dir() / f"ssh-{uuid.uuid4().hex[:8]}.command"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
    with os.fdopen(fd, "w") as handle:
        handle.write(f'#!/bin/sh\nrm -f -- "$0"\nexec {shlex.join(command)}\n')
    return str(path)


def run_in_terminal(site_id, cwd=""):
    """Sottocomando `traghetto ssh <id>`, eseguito dentro il terminale."""
    site = config.SiteStore().get(site_id)
    if site is None:
        print("Sito non trovato.")
        _wait_enter()
        return 1
    env = dict(os.environ)
    password = None
    if site.save_password:
        try:
            password = config.load_password(site.id)
        except Exception as error:  # portachiavi bloccato o assente
            print(f"Portachiavi non disponibile ({error}): inserisci la password a mano.")
    script = None
    if password is not None:
        script = askpass_script()
        env.update(SSH_ASKPASS=script, SSH_ASKPASS_REQUIRE="force",
                   TRAGHETTO_ASKPASS="tty", TRAGHETTO_SITE=site.id,
                   TRAGHETTO_RUN=uuid.uuid4().hex)
    print(f"Connessione a {site.label}…", flush=True)
    try:
        code = subprocess.call(shell_argv(site, cwd), env=env)
    except KeyboardInterrupt:
        code = 130
    finally:
        if script:
            _unlink(script)
            _unlink(config.runtime_dir() / f"used-{env['TRAGHETTO_RUN']}")
    if code == 255:  # errore di ssh: la finestra resta aperta per leggere il motivo
        print("\nConnessione non riuscita o interrotta.")
        _wait_enter()
    return code


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _wait_enter():
    try:
        input("Premi Invio per chiudere…")
    except (EOFError, KeyboardInterrupt):
        pass


def _ask_tty(prompt):
    with open("/dev/tty", "r+b", buffering=0) as tty:
        tty.write(prompt.encode())
        fd = tty.fileno()
        old = termios.tcgetattr(fd)
        hidden = termios.tcgetattr(fd)
        if is_secret_prompt(prompt):
            hidden[3] &= ~termios.ECHO
        try:
            termios.tcsetattr(fd, termios.TCSAFLUSH, hidden)
            answer = tty.readline().decode("utf-8", "replace").rstrip("\r\n")
        finally:
            termios.tcsetattr(fd, termios.TCSAFLUSH, old)
            if is_secret_prompt(prompt):
                tty.write(b"\n")
    return answer


def askpass_main(prompt):
    """Eseguito da ssh al posto della richiesta sul terminale."""
    mode = os.environ["TRAGHETTO_ASKPASS"]
    if mode == "gui":
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(os.environ["TRAGHETTO_SOCKET"])
            request = {"token": os.environ["TRAGHETTO_TOKEN"], "prompt": prompt}
            client.sendall((json.dumps(request) + "\n").encode())
            reply = json.loads(client.makefile("rb").readline() or b"{}")
        if reply.get("answer") is None:
            return 1
        print(reply["answer"])
        return 0

    site = config.SiteStore().get(os.environ["TRAGHETTO_SITE"])
    used = config.runtime_dir() / f"used-{os.environ['TRAGHETTO_RUN']}"
    if site and not used.exists():
        user, hosts = effective_identity(site)
        if is_password_prompt_for(prompt, user, hosts):
            password = config.load_password(site.id)
            if password is not None:
                used.touch(mode=0o600)  # una volta sola: se è sbagliata chiediamo a mano
                print(password)
                return 0
    try:
        print(_ask_tty(prompt if prompt.endswith(" ") else prompt + " "))
    except (OSError, KeyboardInterrupt):
        return 1
    return 0


class AskpassServer:
    """Socket locale con cui le connessioni SFTP della GUI ricevono le richieste di ssh."""

    def __init__(self):
        self.handlers = {}
        self.path = str(config.runtime_dir() / f"askpass-{os.getpid()}.sock")
        _unlink(self.path)
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.bind(self.path)
        os.chmod(self.path, 0o600)
        self.socket.listen(8)
        self.script = askpass_script()
        threading.Thread(target=self._serve, daemon=True).start()

    def env_for(self, handler):
        token = uuid.uuid4().hex
        self.handlers[token] = handler
        env = dict(os.environ)
        env.update(SSH_ASKPASS=self.script, SSH_ASKPASS_REQUIRE="force",
                   TRAGHETTO_ASKPASS="gui", TRAGHETTO_SOCKET=self.path,
                   TRAGHETTO_TOKEN=token)
        return token, env

    def forget(self, token):
        self.handlers.pop(token, None)

    def _serve(self):
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, connection):
        with connection:
            try:
                request = json.loads(connection.makefile("rb").readline())
                handler = self.handlers.get(request["token"])
                answer = handler(request["prompt"]) if handler else None
                connection.sendall((json.dumps({"answer": answer}) + "\n").encode())
            except (ValueError, KeyError, OSError):
                pass

    def close(self):
        self.socket.close()
        _unlink(self.path)
        _unlink(self.script)
