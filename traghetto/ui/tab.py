"""Una scheda connessa a un sito: due pannelli, trasferimenti e modifica dei file."""

import os
import stat as statmod
import threading
import time

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from .. import edit, sshcmd, sync, system
from ..session import Credentials, Session
from ..sftp import FX_NO_SUCH_FILE, Cancelled, SftpError, describe_os_error, join
from . import dialogs
from .panel import FilePanel, RemoteSelection, Row, human_size
from .sync import SyncDialog

BIG_FILE = 20 * 1024 * 1024


def post(function, *args):
    GLib.idle_add(lambda: function(*args) and False)


# Su macOS il tasto di comando è Cmd.
COMMAND_KEY = Gdk.ModifierType.CONTROL_MASK
if system.MACOS:
    COMMAND_KEY |= Gdk.ModifierType.META_MASK


def _expand_remote_home(client, path):
    if path == "~" or path.startswith("~/"):
        return client.realpath(".") + path[1:]
    return path


def _valid_name(name):
    return bool(name) and "/" not in name and name not in (".", "..")


class ConnectionTab(Gtk.Box):
    def __init__(self, window, site, askpass, settings, typed_password=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window, self.site, self.settings = window, site, settings
        self.askpass = askpass
        self.credentials = Credentials(
            site, lambda text, secret: dialogs.ssh_prompt(window, site, text, secret))
        if typed_password:
            identity_user, hosts = sshcmd.effective_identity(site)
            for host in hosts:
                self.credentials.answers[f"{identity_user}@{host}'s password: "] = typed_password
        self.session = Session(self.credentials, askpass, post)
        self.transfer_session = None
        self.edits = {}
        self.remote_request = 0  # per scartare le risposte superate da una richiesta nuova
        self.cancels = []
        self.closed = False

        toolbar = Gtk.Box(spacing=6, margin_start=6, margin_end=6, margin_top=6)
        for label, icon, callback in (
                ("Terminale SSH", "utilities-terminal-symbolic", self.open_terminal),
                ("Carica", "go-next-symbolic", lambda: self.upload_selected()),
                ("Scarica", "go-previous-symbolic", lambda: self.download_selected()),
                ("Sincronizza", "mail-send-receive-symbolic", self.open_sync)):
            button = Gtk.Button()
            button.set_child(Adw.ButtonContent(label=label, icon_name=icon))
            button.connect("clicked", lambda _b, c=callback: c())
            toolbar.append(button)
        self.append(toolbar)

        self.banner = Adw.Banner(button_label="Riprova")
        self.banner.connect("button-clicked", lambda _: self._retry())
        self.append(self.banner)

        self.local = FilePanel("Locale", settings)
        self.remote = FilePanel("Remoto", settings)
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True,
                          shrink_start_child=False, shrink_end_child=False,
                          resize_start_child=True, resize_end_child=True)
        paned.set_start_child(self.local)
        paned.set_end_child(self.remote)
        self.append(paned)

        self.transfer_bar = Gtk.Box(spacing=8, margin_start=8, margin_end=8,
                                    margin_bottom=8, visible=False)
        self.transfer_label = Gtk.Label(xalign=0, width_chars=40, max_width_chars=40,
                                        ellipsize=3)
        self.progress = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER,
                                        show_text=True)
        cancel = Gtk.Button(label="Interrompi")
        cancel.connect("clicked", lambda _: [e.set() for e in self.cancels])
        for widget in (self.transfer_label, self.progress, cancel):
            self.transfer_bar.append(widget)
        self.append(self.transfer_bar)

        self._setup_local()
        self._setup_remote()
        self.timer = GLib.timeout_add(700, self._poll_edits)

        start = os.path.expanduser(site.local_dir or "~")
        self.local.navigate(start if os.path.isdir(start) else os.path.expanduser("~"))
        self.remote.status.set_text("Connessione in corso…")
        self.session.submit(
            lambda c: c.realpath(site.remote_dir or "."),
            lambda path: self.remote.navigate(path),
            self._connect_failed)

    # --- errori e chiusura ----------------------------------------------------
    def _connect_failed(self, error):
        self.remote.status.set_text("Non connesso — premi Aggiorna per riprovare")
        self.remote.path = self.site.remote_dir or "."
        dialogs.message(self.window, f"Connessione a {self.site.label} non riuscita",
                        str(error))

    def _error(self, heading):
        def show(error):
            if not isinstance(error, Cancelled):
                dialogs.message(self.window, heading, describe_os_error(error))
        return show

    def pending_edits(self):
        return [e for e in self.edits.values() if e.dirty or e.uploading]

    def busy(self):
        return bool(self.cancels) or bool(self.pending_edits())

    def shutdown(self):
        self.closed = True
        GLib.source_remove(self.timer)
        for event in self.cancels:
            event.set()
        self.session.close()
        if self.transfer_session:
            self.transfer_session.close()

    def refresh_view(self):
        self.local._fill()
        self.remote._fill()

    def open_terminal(self):
        try:
            sshcmd.open_terminal(self.site, self.remote.path, self.settings["terminal"])
        except (OSError, RuntimeError, ValueError) as error:
            dialogs.message(self.window, "Impossibile aprire il terminale", str(error))

    # --- pannello locale ------------------------------------------------------
    def _setup_local(self):
        panel = self.local
        panel.load = self._load_local
        panel.activate = self._activate_local
        panel.menu = self._local_menu
        panel.shortcut = self._local_key
        panel.drag = lambda rows: Gdk.ContentProvider.new_for_value(
            Gdk.FileList.new_from_list(
                [Gio.File.new_for_path(os.path.join(panel.path, r.name)) for r in rows]))
        target = Gtk.DropTarget.new(RemoteSelection, Gdk.DragAction.COPY)
        target.connect("drop", self._drop_on_local)
        panel.view.add_controller(target)

        self._action(panel, "open", lambda: self._open_local(
            self.settings["default_editor"]))
        self._action(panel, "open-with", self._open_local, "s")
        self._action(panel, "choose-app", lambda: self._choose_app(self._open_local_app))
        self._action(panel, "command", lambda: self._ask_command(self._open_local))
        self._action(panel, "transfer", self.upload_selected)
        self._action(panel, "rename", lambda: self._rename_local())
        self._action(panel, "mkdir", lambda: self._new_local(folder=True))
        self._action(panel, "newfile", lambda: self._new_local(folder=False))
        self._action(panel, "symlink", lambda: self._new_link(panel))
        self._action(panel, "copy-path", lambda: self._copy_paths(panel))
        self._action(panel, "delete", self._trash_local)

    def _load_local(self, path, select=None):
        path = os.path.abspath(os.path.expanduser(path or "~"))
        try:
            rows = []
            with os.scandir(path) as iterator:
                for item in iterator:
                    try:
                        info = item.stat(follow_symlinks=True)
                    except OSError:
                        info = item.stat(follow_symlinks=False)
                    rows.append(Row(item.name, statmod.S_ISDIR(info.st_mode), info.st_size,
                                    int(info.st_mtime), info.st_mode, item.is_symlink()))
        except OSError as error:
            dialogs.message(self.window, "Cartella non leggibile", str(error))
            self.local.load_failed()
            return
        self.local.show_rows(path, rows, select)

    def _local_paths(self):
        return [os.path.join(self.local.path, r.name) for r in self.local.selected()]

    def _activate_local(self, row):
        if row.is_dir:
            self.local.navigate(os.path.join(self.local.path, row.name))
        else:
            self._open_local(self.settings["default_editor"])

    def _open_local(self, command):
        for row in self.local.selected():
            if not row.is_dir:
                try:
                    edit.open_in_editor(command, os.path.join(self.local.path, row.name))
                except (OSError, ValueError) as error:
                    self._editor_error(error)
                    return

    def _open_local_app(self, app):
        if isinstance(app, str):  # macOS: un comando `open -a …`
            self._open_local(app)
            return
        for path in self._local_paths():
            app.launch([Gio.File.new_for_path(path)], None)

    def _rename_local(self):
        rows = self.local.selected()
        if len(rows) != 1:
            return
        folder, old = self.local.path, rows[0].name

        def rename(new):
            if new is None or new == old or not _valid_name(new):
                return
            target = os.path.join(folder, new)
            try:
                if os.path.lexists(target):
                    raise OSError(f"«{new}» esiste già")
                os.rename(os.path.join(folder, old), target)
            except OSError as error:
                dialogs.message(self.window, "Rinomina non riuscita", str(error))
            self.local.navigate(folder, new)

        dialogs.ask_text(self.window, "Rinomina", rename, initial=old)

    def _new_local(self, folder):
        base = self.local.path

        def create(name):
            if name is None or not _valid_name(name):
                return
            target = os.path.join(base, name)
            try:
                if folder:
                    os.mkdir(target)
                else:
                    open(target, "x").close()
            except OSError as error:
                dialogs.message(self.window, "Creazione non riuscita", str(error))
            self.local.navigate(base, name)

        dialogs.ask_text(self.window, "Nuova cartella" if folder else "Nuovo file", create)

    def _trash_local(self):
        paths = self._local_paths()
        if not paths:
            return

        def trash():
            try:
                for path in paths:
                    system.move_to_trash(path)
            except OSError as error:
                dialogs.message(self.window, "Spostamento nel cestino non riuscito",
                                str(error))
            self.local.refresh()

        self._maybe_confirm("Spostare nel cestino?", paths, "Sposta", trash)

    # --- pannello remoto ------------------------------------------------------
    def _setup_remote(self):
        panel = self.remote
        panel.load = self._load_remote
        panel.activate = self._activate_remote
        panel.menu = self._remote_menu
        panel.shortcut = self._remote_key
        panel.drag = lambda rows: Gdk.ContentProvider.new_for_value(
            RemoteSelection(self, rows))
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect("drop", self._drop_on_remote)
        panel.view.add_controller(target)

        self._action(panel, "open", lambda: self._open_remote(
            self.settings["default_editor"]))
        self._action(panel, "open-with", self._open_remote, "s")
        self._action(panel, "choose-app", lambda: self._choose_app(
            lambda app: self._open_remote(app)))
        self._action(panel, "command", lambda: self._ask_command(self._open_remote))
        self._action(panel, "transfer", self.download_selected)
        self._action(panel, "rename", self._rename_remote)
        self._action(panel, "chmod", self._chmod)
        self._action(panel, "mkdir", lambda: self._new_remote(folder=True))
        self._action(panel, "newfile", lambda: self._new_remote(folder=False))
        self._action(panel, "symlink", lambda: self._new_link(panel))
        self._action(panel, "copy-path", lambda: self._copy_paths(panel))
        self._action(panel, "delete", self._delete_remote)

    def _load_remote(self, path, select=None):
        base = self.remote.path
        path = path or "."
        self.remote_request += 1
        request = self.remote_request

        def operation(client):
            target = _expand_remote_home(client, path)
            if base.startswith("/"):
                target = join(base, target)
            real = client.realpath(target)
            rows = [Row(e.name, e.is_dir, e.attr.size, e.attr.mtime, e.attr.mode,
                        e.attr.is_link) for e in client.listdir(real)]
            return real, rows

        def done(result):
            if request == self.remote_request:
                self.remote.show_rows(*result, select)

        def failed(error):
            if request != self.remote_request:
                return
            self.remote.load_failed()
            self._error("Impossibile leggere la cartella remota")(error)

        self.session.submit(operation, done, failed)

    def _activate_remote(self, row):
        if row.is_dir:
            self.remote.navigate(join(self.remote.path, row.name))
        else:
            self._open_remote(self.settings["default_editor"])

    def _rename_remote(self):
        rows = self.remote.selected()
        if len(rows) != 1:
            return
        folder, old = self.remote.path, rows[0].name

        def rename(new):
            if new is None or new == old or not _valid_name(new):
                return
            self.session.submit(
                lambda c: c.rename(join(folder, old), join(folder, new)),
                lambda _: self.remote.navigate(folder, new),
                self._error("Rinomina non riuscita"))

        dialogs.ask_text(self.window, "Rinomina", rename, initial=old)

    def _new_remote(self, folder):
        base = self.remote.path

        def create(name):
            if name is None or not _valid_name(name):
                return
            target = join(base, name)
            self.session.submit(
                lambda c: c.mkdir(target) if folder else c.create_empty(target),
                lambda _: self.remote.navigate(base, name),
                self._error("Creazione non riuscita (esiste già?)"))

        dialogs.ask_text(self.window, "Nuova cartella" if folder else "Nuovo file", create)

    def _chmod(self):
        rows = self.remote.selected()
        if not rows:
            return
        folder = self.remote.path

        def apply(text):
            if text is None:
                return
            try:
                mode = int(text, 8)
                if not 0 <= mode <= 0o7777:
                    raise ValueError
            except ValueError:
                dialogs.message(self.window, "Permessi non validi", "Esempio: 644 o 755")
                return

            def operation(client):
                for row in rows:
                    client.chmod(join(folder, row.name), mode)

            self.session.submit(operation, lambda _: self.remote.refresh(),
                                self._error("Modifica dei permessi non riuscita"))

        dialogs.ask_text(self.window, "Permessi (ottale)", apply,
                         initial=f"{rows[0].mode & 0o7777:o}")

    def _delete_remote(self):
        folder = self.remote.path
        paths = [join(folder, r.name) for r in self.remote.selected()]
        if not paths:
            return

        def delete():
            def operation(client):
                for path in paths:
                    client.remove_tree(path, lambda: self.closed)

            def failed(error):
                self.remote.refresh()
                self._error("Eliminazione non riuscita")(error)

            self.session.submit(operation, lambda _: self.remote.refresh(), failed)

        self._maybe_confirm("Eliminare dal server? Non si può annullare.", paths,
                            "Elimina", delete)

    # --- link simbolici -------------------------------------------------------
    def _new_link(self, panel):
        base = panel.path
        rows = panel.selected()
        target = rows[0].name if len(rows) == 1 else ""
        stem, extension = os.path.splitext(target)
        name = f"{stem} - collegamento{extension}" if target else ""

        def create(name, target):
            if name is None:
                return
            if not _valid_name(name) or not target:
                dialogs.message(self.window, "Dati non validi",
                                "Servono un nome (senza /) e una destinazione.")
                return
            if panel is self.local:
                try:
                    os.symlink(os.path.expanduser(target), os.path.join(base, name))
                except OSError as error:
                    dialogs.message(self.window, "Link non creato", str(error))
                self.local.navigate(base, name)
            else:
                self.session.submit(
                    lambda c: c.symlink(_expand_remote_home(c, target), join(base, name)),
                    lambda _: self.remote.navigate(base, name),
                    self._error("Link non creato"))

        dialogs.ask_link(self.window, create, name, target)

    # --- menu e scorciatoie ---------------------------------------------------
    def _action(self, panel, name, callback, parameter=None):
        action = Gio.SimpleAction.new(
            name, GLib.VariantType(parameter) if parameter else None)
        if parameter:
            action.connect("activate", lambda _a, value: callback(value.unpack()))
        else:
            action.connect("activate", lambda *_: callback())
        panel.actions.add_action(action)

    def _menu(self, rows, transfer_label, delete_label, remote):
        menu = Gio.Menu()
        if rows:
            open_section = Gio.Menu()
            if any(not r.is_dir for r in rows):
                open_section.append("Apri", "file.open")
                submenu = Gio.Menu()
                for item in self.settings.editors():
                    entry = Gio.MenuItem.new(item["name"], None)
                    entry.set_action_and_target_value(
                        "file.open-with", GLib.Variant("s", item["command"]))
                    submenu.append_item(entry)
                other = Gio.Menu()
                other.append("Altra applicazione…", "file.choose-app")
                other.append("Comando personalizzato…", "file.command")
                submenu.append_section(None, other)
                open_section.append_submenu("Apri con", submenu)
            open_section.append(transfer_label, "file.transfer")
            menu.append_section(None, open_section)
        edit_section = Gio.Menu()
        edit_section.append("Nuova cartella (F7)", "file.mkdir")
        edit_section.append("Nuovo file", "file.newfile")
        edit_section.append("Nuovo link simbolico…", "file.symlink")
        if len(rows) == 1:
            edit_section.append("Rinomina (F2)", "file.rename")
        if rows:
            if remote:
                edit_section.append("Permessi…", "file.chmod")
            edit_section.append("Copia percorso", "file.copy-path")
        menu.append_section(None, edit_section)
        if rows:
            danger = Gio.Menu()
            danger.append(delete_label, "file.delete")
            menu.append_section(None, danger)
        return menu

    def _local_menu(self, rows):
        return self._menu(rows, "Carica sul server (F5)", "Sposta nel cestino", False)

    def _remote_menu(self, rows):
        return self._menu(rows, "Scarica (F5)", "Elimina", True)

    def _key(self, panel, keyval, state, rows):
        if keyval == Gdk.KEY_h and state & COMMAND_KEY:
            self.settings["show_hidden"] = not self.settings["show_hidden"]
            self.refresh_view()
            return True
        names = {Gdk.KEY_F2: "rename", Gdk.KEY_F4: "open", Gdk.KEY_F5: "transfer",
                 Gdk.KEY_F7: "mkdir", Gdk.KEY_Delete: "delete"}
        if keyval in names:
            panel.actions.activate_action(names[keyval], None)
            return True
        if keyval == Gdk.KEY_s and state & COMMAND_KEY:
            self.open_sync()
            return True
        if keyval == Gdk.KEY_F9:
            self.open_terminal()
            return True
        return False

    def _local_key(self, keyval, state, rows):
        return self._key(self.local, keyval, state, rows)

    def _remote_key(self, keyval, state, rows):
        return self._key(self.remote, keyval, state, rows)

    def _copy_paths(self, panel):
        text = "\n".join(join(panel.path, r.name) for r in panel.selected())
        self.get_clipboard().set(text)

    def _maybe_confirm(self, heading, paths, accept, action):
        if not self.settings["confirm_delete"]:
            action()
            return
        names = [os.path.basename(p) for p in paths]
        body = "\n".join(names[:8]) + (f"\n… e altri {len(names) - 8}" if len(names) > 8 else "")
        dialogs.confirm(self.window, heading, body, accept, action)

    # --- editor ---------------------------------------------------------------
    def _choose_app(self, on_chosen):
        dialogs.choose_application(self.window, on_chosen)

    def _ask_command(self, open_with):
        def chosen(command, make_default):
            if not command or not command.strip():
                return
            if make_default:
                self.settings["default_editor"] = command.strip()
            open_with(command.strip())

        dialogs.ask_text(self.window, "Apri con un comando", chosen,
                         body="Per esempio: subl, gimp, code -n",
                         check_label="Usa come editor predefinito", accept="Apri")

    def _editor_error(self, error):
        dialogs.message(self.window, "Impossibile avviare l'editor",
                        f"{error}\n\nControlla l'editor nelle Preferenze.")

    def _launch(self, editor, path):
        """`editor` è un comando oppure un'applicazione scelta dall'elenco."""
        try:
            if isinstance(editor, str):
                edit.open_in_editor(editor, path)
            else:
                editor.launch([Gio.File.new_for_path(path)], None)
        except (OSError, ValueError, GLib.Error) as error:
            self._editor_error(error)

    def _open_remote(self, editor):
        rows = [r for r in self.remote.selected() if not r.is_dir]
        if not rows:
            return
        if isinstance(editor, str):
            try:
                edit.editor_argv(editor, "x")  # inutile scaricare se l'editor manca
            except (OSError, ValueError) as error:
                self._editor_error(error)
                return

        def go():
            for row in rows:
                self._edit(join(self.remote.path, row.name), editor)

        total = sum(r.size for r in rows)
        if total > BIG_FILE or len(rows) > 10:
            dialogs.confirm(self.window, "Aprire nell'editor?",
                            f"{len(rows)} file, {human_size(total)}", "Apri", go,
                            destructive=False)
        else:
            go()

    def _edit(self, remote, editor):
        item = self.edits.get(remote)
        if item and (item.dirty or item.uploading):
            self._launch(editor, item.local)  # non sovrascrivere modifiche non ancora inviate
            return
        temp_dir = self.settings["temp_dir"]
        if item is None or item.temp_dir != temp_dir:
            try:
                item = edit.EditedFile(self.site.id, remote, temp_dir)
                item.keep_previous_copy()
            except OSError as error:
                dialogs.message(self.window, "Cartella temporanea non utilizzabile",
                                f"{error}\n\nControlla le Preferenze.")
                return
            self.edits[remote] = item
        item.uploading = True  # blocca il controllo mentre il file locale viene riscritto

        def operation(client):
            attr = client.stat(remote)
            client.download(remote, item.local, cancelled=lambda: self.closed)
            return attr

        def done(attr):
            item.mark_synced(edit.signature(item.local), attr)
            self._launch(editor, item.local)

        def failed(error):
            item.uploading = False
            self._error("Impossibile aprire il file")(error)

        self.session.submit(operation, done, failed)

    def _poll_edits(self):
        for item in self.edits.values():
            state = item.poll()
            if state:
                self._upload_edit(item, state)
        return GLib.SOURCE_CONTINUE

    def _upload_edit(self, item, state, force=False):
        item.uploading = True
        name = os.path.basename(item.remote)

        def operation(client):
            if not force:
                try:
                    attr = client.stat(item.remote)
                except SftpError as error:
                    if error.code != FX_NO_SUCH_FILE:
                        raise
                else:
                    if item.changed_on_server(attr):
                        return None
            client.upload(item.local, item.remote)
            return client.stat(item.remote)

        def done(attr):
            if attr is None:
                dialogs.confirm(
                    self.window, f"«{name}» è cambiato sul server",
                    "Non è più il file che avevi aperto (modificato da altri, o un "
                    "caricamento interrotto). Sovrascrivere con la tua versione?", "Sovrascrivi",
                    lambda: self._upload_edit(item, edit.signature(item.local), force=True),
                    lambda: self._keep_local(item, state))
                return
            item.mark_synced(state, attr)
            self._update_banner()
            self.window.toast(f"«{name}» salvato sul server")
            if os.path.dirname(item.remote) == self.remote.path.rstrip("/"):
                self.remote.refresh()

        def failed(error):
            item.uploading = False
            item.failed = state
            self._update_banner(describe_os_error(error))

        self.session.submit(operation, done, failed)

    def _keep_local(self, item, state):
        item.uploading = False
        item.failed = state
        self.window.toast(f"Non caricato. La tua copia è in {item.local}")
        self._update_banner()

    def _update_banner(self, detail=""):
        failed = [e for e in self.edits.values() if e.failed]
        if failed:
            names = ", ".join(os.path.basename(e.remote) for e in failed)
            self.banner.set_title(GLib.markup_escape_text(
                f"Non salvato sul server: {names}. {detail}".strip()))
        self.banner.set_revealed(bool(failed))

    def _retry(self):
        for item in self.edits.values():
            if item.failed:
                item.failed = None  # al prossimo controllo viene ricaricato
        self.banner.set_revealed(False)

    # --- sincronizzazione -----------------------------------------------------
    def open_sync(self):
        if not self.remote.path.startswith("/"):
            dialogs.message(self.window, "Non ancora connesso")
            return
        SyncDialog(
            self.settings, self.local.path, self.remote.path,
            lambda operation, done, failed: self._transfers().submit(operation, done, failed),
            self._run_sync).present(self.window)

    def _run_sync(self, local_root, remote_root, actions):
        problems = []
        total = sum(a.size for a in actions
                    if a.checked and a.op in ("upload", "download"))

        def run(client, progress, cancelled, skipped, label):
            problems.extend(sync.execute(
                client, local_root, remote_root, actions, system.move_to_trash,
                progress, cancelled,
                lambda action: label(f"Sincronizzo {os.path.basename(action.path)}")))

        def report():
            if not problems:
                self.window.toast("Sincronizzazione completata")
                return
            body = "\n".join(problems[:12])
            if len(problems) > 12:
                body += f"\n… e altri {len(problems) - 12}"
            dialogs.message(self.window, "Sincronizzazione completata con avvisi", body)

        self._start(run, total, (self.local, self.remote), report)

    # --- trasferimenti --------------------------------------------------------
    def upload_selected(self):
        self.upload_paths(self._local_paths())

    def download_selected(self):
        self._download(self.remote.selected())

    def _drop_on_remote(self, _target, files, _x, _y):
        self.upload_paths([f.get_path() for f in files.get_files() if f.get_path()])
        return True

    def _drop_on_local(self, _target, selection, _x, _y):
        if selection.tab is not self:
            return False
        self._download(selection.rows)
        return True

    def _transfers(self):
        if self.transfer_session is None:
            self.transfer_session = Session(self.credentials, self.askpass, post)
        return self.transfer_session

    def upload_paths(self, paths):
        folder = self.remote.path
        if not paths or not folder.startswith("/"):
            return
        pairs = [(p, join(folder, os.path.basename(p.rstrip("/")))) for p in paths]

        def check(client):
            return [os.path.basename(r) for _, r in pairs if client.exists(r)]

        def run(client, progress, cancelled, skipped, label):
            for local, remote in pairs:
                label(f"Carico {os.path.basename(local)}")
                client.upload_tree(local, remote, progress, cancelled, skipped)

        def total():
            size = 0
            for path in paths:
                if os.path.isfile(path):
                    size += os.path.getsize(path)
                for base, _dirs, files in os.walk(path):
                    for name in files:
                        try:
                            size += os.path.getsize(os.path.join(base, name))
                        except OSError:
                            pass
            return size

        self.session.submit(
            check,
            lambda existing: self._confirm_overwrite(
                existing, lambda: self._start(run, total(), (self.remote,))),
            self._error("Caricamento non riuscito"))

    def _download(self, rows):
        source, folder = self.remote.path, self.local.path
        if not rows:
            return
        pairs = [(join(source, r.name), os.path.join(folder, r.name)) for r in rows]
        total = 0 if any(r.is_dir for r in rows) else sum(r.size for r in rows)

        def run(client, progress, cancelled, skipped, label):
            for remote, local in pairs:
                label(f"Scarico {os.path.basename(local)}")
                client.download_tree(remote, local, progress, cancelled, skipped)

        existing = [r.name for r in rows
                    if os.path.lexists(os.path.join(folder, r.name))]
        self._confirm_overwrite(existing, lambda: self._start(run, total, (self.local,)))

    def _confirm_overwrite(self, existing, action):
        if not existing:
            action()
            return
        body = "\n".join(existing[:8]) + ("\n…" if len(existing) > 8 else "")
        dialogs.confirm(self.window, "Sovrascrivere i file esistenti?", body,
                        "Sovrascrivi", action)

    def _start(self, run, total, panels, on_done=None):
        if not self.cancels:
            self.progress.set_fraction(0)
            self.progress.set_text("")
            self.transfer_label.set_text("")
        cancel = threading.Event()
        self.cancels.append(cancel)
        state = {"bytes": 0, "last": 0.0}
        skipped = []
        self.transfer_bar.set_visible(True)

        def show(count):
            if total:
                self.progress.set_fraction(min(count / total, 1))
            else:
                self.progress.pulse()
            self.progress.set_text(
                human_size(count) + (f" di {human_size(total)}" if total else ""))

        def progress(count):
            state["bytes"] += count
            now = time.monotonic()
            if now - state["last"] > 0.1:
                state["last"] = now
                post(show, state["bytes"])

        def operation(client):
            run(client, progress, cancel.is_set, skipped,
                lambda text: post(self.transfer_label.set_text, text))

        def finish():
            self.cancels.remove(cancel)
            if not self.cancels:
                self.transfer_bar.set_visible(False)
            for panel in panels:
                panel.refresh()

        def done(_result):
            finish()
            if on_done:
                on_done()
            elif skipped:
                dialogs.message(self.window, "Alcuni elementi sono stati saltati",
                                "Link a cartelle, file speciali o nomi in conflitto:\n" + "\n".join(skipped[:10]))
            else:
                self.window.toast("Trasferimento completato")

        def failed(error):
            finish()
            self._error("Trasferimento non riuscito")(error)

        self._transfers().submit(operation, done, failed)
