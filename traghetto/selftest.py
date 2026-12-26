"""`Traghetto --selftest`: controlla che l'app impacchettata abbia tutto ciò che le serve.

Lo usa la build del DMG, dove nessuno può cliccare. Non tocca siti e preferenze veri.
"""

import json
import os
import queue
import tempfile
import traceback

from . import APP_ID, config, system

ICONS = [
    "go-previous-symbolic", "go-next-symbolic", "go-up-symbolic", "user-home-symbolic",
    "view-refresh-symbolic", "list-add-symbolic", "open-menu-symbolic",
    "document-edit-symbolic", "utilities-terminal-symbolic", "folder-symbolic",
    "folder-open-symbolic", "mail-send-receive-symbolic", "object-select-symbolic",
]


def _keychain():
    account = "traghetto-selftest"
    config.store_password(account, "vecchia", "autotest")
    try:
        config.store_password(account, "prova perché", "autotest")
        assert config.load_password(account) == "prova perché", "password diversa"
    finally:
        config.delete_password(account)
    assert config.load_password(account) is None, "password non eliminata"


def _ssh():
    """Collegamento vero: prova anche che ssh riesca a richiamare l'app per la passphrase."""
    from . import sshcmd
    from .session import Credentials, Session

    site = config.Site.from_dict(json.loads(os.environ["TRAGHETTO_SELFTEST_SITE"]))
    asked, results = [], queue.Queue()

    def prompt(text, _secret):
        asked.append(text)
        return ("yes" if sshcmd.is_confirmation(text)
                else os.environ["TRAGHETTO_SELFTEST_PASSPHRASE"])

    server = sshcmd.AskpassServer()
    session = Session(Credentials(site, prompt), server, lambda function, *a: function(*a))
    try:
        session.submit(lambda client: client.listdir(client.realpath(".")),
                       results.put, results.put)
        result = results.get(timeout=60)
        if isinstance(result, BaseException):
            raise result
        assert asked, "ssh non ha richiamato l'applicazione"
    finally:
        session.close()
        server.close()


def _interface():
    from gi.repository import Adw, Gio, GLib, Gtk

    from .ui import dialogs
    from .ui.app import MainWindow
    from .ui.panel import _point
    from .ui.sync import SyncDialog

    assert Gtk.init_check(), "nessun display"
    app = Adw.Application(application_id=APP_ID + ".SelfTest",
                          flags=Gio.ApplicationFlags.NON_UNIQUE)
    problems = []

    def activate(_app):
        try:
            window = MainWindow(app)
            window.present()
            theme = Gtk.IconTheme.get_for_display(window.get_display())
            missing = [name for name in ICONS if not theme.has_icon(name)]
            assert not missing, f"icone mancanti: {missing}"
            _point(1, 1)
            dialogs.SiteDialog(window, window.store, None, None, None).present(window)
            dialogs.preferences(window, window.settings, lambda: None)
            SyncDialog(window.settings, "/tmp", "/", None, None).present(window)
            GLib.timeout_add(1500, finish, window)
        except BaseException as error:  # le eccezioni nei callback GTK non risalgono
            problems.append(error)
            app.quit()

    def finish(window):
        window.askpass.close()
        app.quit()
        return False

    app.connect("activate", activate)
    app.run([])
    if problems:
        raise problems[0]


def run():
    os.environ.setdefault("TRAGHETTO_CONFIG_DIR", tempfile.mkdtemp())
    checks = [("interfaccia", _interface)]
    if system.MACOS:
        checks.append(("portachiavi", _keychain))
    if os.environ.get("TRAGHETTO_SELFTEST_SITE"):
        checks.append(("ssh", _ssh))
    failed = 0
    for name, check in checks:
        try:
            check()
        except BaseException as error:
            failed += 1
            print(f"KO  {name}: {error!r}", flush=True)
            traceback.print_exc()
        else:
            print(f"ok  {name}", flush=True)
    return 1 if failed else 0
