"""Finestra «Sincronizza»: opzioni, confronto, elenco delle operazioni da spuntare."""

import os
import threading
import time

from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from .. import sync
from ..sftp import Cancelled, describe_os_error
from . import dialogs
from .panel import _display, human_size

DIRECTIONS = [
    (sync.UPLOAD, "Locale → Server (carica)"),
    (sync.DOWNLOAD, "Server → Locale (scarica)"),
    (sync.BOTH, "Entrambe (vince il più recente)"),
]
LABELS = {
    "upload": "Carica →", "download": "← Scarica",
    "mkdir_remote": "Crea sul server", "mkdir_local": "Crea in locale",
    "delete_remote": "Elimina dal server", "delete_local": "Cestina in locale",
    "rmdir_remote": "Rimuovi cartella server", "rmdir_local": "Rimuovi cartella locale",
    "conflict": "Conflitto",
}


class SyncRow(GObject.Object):
    def __init__(self, action):
        super().__init__()
        self.action = action


class SyncDialog(Adw.Dialog):
    """`compare(operazione, fatto, fallito)` esegue sul thread SFTP;
    `apply(cartella_locale, cartella_remota, azioni)` avvia la sincronizzazione."""

    def __init__(self, settings, local_dir, remote_dir, compare, apply):
        super().__init__(title="Sincronizza cartelle", content_width=820,
                         content_height=640)
        self.settings, self.compare, self.apply = settings, compare, apply
        self.cancel_event = None
        self.roots = None
        saved = settings["sync"]

        header = Adw.HeaderBar()
        self.back = Gtk.Button(label="Indietro", visible=False)
        self.back.connect("clicked", lambda _: self._show_options())
        header.pack_start(self.back)
        self.action_button = Gtk.Button()
        self.action_button.add_css_class("suggested-action")
        self.action_button.connect("clicked", lambda _: self._primary())
        header.pack_end(self.action_button)

        self.stack = Gtk.Stack()
        view = Adw.ToolbarView()
        view.add_top_bar(header)
        view.set_content(self.stack)
        self.set_child(view)

        self.stack.add_named(self._options_page(local_dir, remote_dir, saved), "options")

        spinner = Gtk.Spinner(spinning=True, width_request=48, height_request=48,
                              halign=Gtk.Align.CENTER)
        self.working = Adw.StatusPage(title="Confronto in corso…", child=spinner)
        self.stack.add_named(self.working, "working")

        self.stack.add_named(self._results_page(), "results")
        self.stack.add_named(Adw.StatusPage(
            icon_name="object-select-symbolic", title="Le cartelle sono già allineate"), "same")
        self.connect("closed", lambda _: self._stop())
        self._show_options()

    def _options_page(self, local_dir, remote_dir, saved):
        page = Adw.PreferencesPage()
        folders = Adw.PreferencesGroup(title="Cartelle")
        page.add(folders)
        self.local_entry = Adw.EntryRow(title="Locale", text=local_dir)
        self.remote_entry = Adw.EntryRow(title="Server", text=remote_dir)
        folders.add(self.local_entry)
        folders.add(self.remote_entry)

        options = Adw.PreferencesGroup(title="Opzioni")
        page.add(options)
        self.direction = Adw.ComboRow(
            title="Direzione", model=Gtk.StringList.new([text for _, text in DIRECTIONS]))
        keys = [key for key, _ in DIRECTIONS]
        if saved.get("direction") in keys:
            self.direction.set_selected(keys.index(saved["direction"]))
        options.add(self.direction)
        # Mai ricordata: eliminare va chiesto ogni volta.
        self.delete = Adw.SwitchRow(
            title="Elimina ciò che non c'è nell'origine",
            subtitle="Rende la destinazione identica; potrai controllare l'elenco prima")
        options.add(self.delete)
        self.hidden = Adw.SwitchRow(title="Includi i file nascosti",
                                    active=saved.get("hidden", True))
        options.add(self.hidden)
        self.exclude = Adw.EntryRow(title="Escludi (es. .git/; *.log; node_modules/)",
                                    text=saved.get("exclude", sync.Options.exclude))
        options.add(self.exclude)

        def direction_changed(*_):
            both = DIRECTIONS[self.direction.get_selected()][0] == sync.BOTH
            self.delete.set_sensitive(not both)
            if both:
                self.delete.set_active(False)

        self.direction.connect("notify::selected", direction_changed)
        direction_changed()
        return page

    def _results_page(self):
        self.store = Gio.ListStore(item_type=SyncRow)
        table = Gtk.ColumnView(model=Gtk.NoSelection(model=self.store))
        table.add_css_class("data-table")

        check = Gtk.SignalListItemFactory()
        check.connect("setup", lambda _f, item: item.set_child(Gtk.CheckButton()))
        check.connect("bind", self._bind_check)
        check.connect("unbind", self._unbind_check)
        table.append_column(Gtk.ColumnViewColumn(factory=check))

        for title, text, expand in (
                ("Operazione", lambda a: LABELS[a.op], False),
                ("File", lambda a: _display(a.path), True),
                ("Dimensione", lambda a: human_size(a.size) if a.size else "", False),
                ("Motivo", lambda a: a.reason, False)):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", lambda _f, item, grow=expand: item.set_child(
                Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE if grow
                          else Pango.EllipsizeMode.NONE)))
            factory.connect("bind", lambda _f, item, fn=text: (
                item.get_child().set_text(fn(item.get_item().action)),
                item.get_child().set_tooltip_text(fn(item.get_item().action))))
            table.append_column(Gtk.ColumnViewColumn(title=title, factory=factory,
                                                     expand=expand, resizable=True))

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(Gtk.ScrolledWindow(vexpand=True, child=table))
        footer = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8,
                         margin_start=8, margin_end=8)
        self.summary = Gtk.Label(xalign=0, hexpand=True, wrap=True)
        footer.append(self.summary)
        for label, value in (("Tutti", True), ("Nessuno", False)):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, v=value: self._check_all(v))
            footer.append(button)
        box.append(footer)
        return box

    def _bind_check(self, _factory, item):
        row, button = item.get_item(), item.get_child()
        button.set_sensitive(row.action.op != "conflict")
        button.set_active(row.action.checked)

        def toggled(widget):
            row.action.checked = widget.get_active()
            self._update_summary()

        item.handler = button.connect("toggled", toggled)

    def _unbind_check(self, _factory, item):
        item.get_child().disconnect(item.handler)

    def _check_all(self, value):
        rows = [self.store.get_item(i) for i in range(self.store.get_n_items())]
        for row in rows:
            row.action.checked = value and row.action.op != "conflict"
        # Oggetti nuovi: con gli stessi GTK non ridisegna le caselle.
        self.store.splice(0, len(rows), [SyncRow(row.action) for row in rows])
        self._update_summary()

    def _actions(self):
        return [self.store.get_item(i).action for i in range(self.store.get_n_items())]

    def _update_summary(self):
        chosen = [a for a in self._actions() if a.checked]

        def count(*ops):
            return sum(a.op in ops for a in chosen)

        size = sum(a.size for a in chosen if a.op in ("upload", "download"))
        self.summary.set_text(
            f"Da caricare: {count('upload')} · da scaricare: {count('download')} · "
            f"da eliminare: {count(*sync.DELETIONS)} · {human_size(size)}")
        self.action_button.set_sensitive(bool(chosen))

    # --- passaggi -------------------------------------------------------------
    def _show(self, page, button=None, back=True):
        self.stack.set_visible_child_name(page)
        self.back.set_visible(back)
        self.action_button.set_visible(bool(button))
        if button:
            self.action_button.set_label(button)
            self.action_button.set_sensitive(True)

    def _show_options(self):
        self._stop()
        self._show("options", "Confronta", back=False)

    def _stop(self):
        if self.cancel_event:
            self.cancel_event.set()
            self.cancel_event = None

    def _primary(self):
        if self.stack.get_visible_child_name() == "options":
            self._start_compare()
        else:
            self._confirm_apply()

    def _start_compare(self):
        local = os.path.abspath(os.path.expanduser(self.local_entry.get_text() or "."))
        remote = self.remote_entry.get_text().strip()
        if not os.path.isdir(local):
            dialogs.message(self, "La cartella locale non esiste", local)
            return
        if not remote:
            dialogs.message(self, "Indica la cartella sul server")
            return
        options = sync.Options(
            direction=DIRECTIONS[self.direction.get_selected()][0],
            delete=self.delete.get_active(), hidden=self.hidden.get_active(),
            exclude=self.exclude.get_text())
        self.settings["sync"] = {"direction": options.direction,
                                 "hidden": options.hidden, "exclude": options.exclude}
        cancel = self.cancel_event = threading.Event()
        self.working.set_description("")
        self._show("working")
        last = [0.0]

        def progress(count):
            now = time.monotonic()
            if now - last[0] > 0.15:
                last[0] = now
                GLib.idle_add(lambda: self.working.set_description(
                    f"{count} voci lette") and False)

        def operation(client):
            real = client.realpath(remote)
            return real, sync.plan(client, local, real, options, cancel.is_set, progress)

        def done(result):
            if cancel is not self.cancel_event:
                return  # annullato o superato da un altro confronto
            real, actions = result
            self.roots = (local, real)
            self.store.splice(0, self.store.get_n_items(), [SyncRow(a) for a in actions])
            if actions:
                self._show("results", "Sincronizza")
                self._update_summary()
            else:
                self._show("same")

        def failed(error):
            if cancel is not self.cancel_event or isinstance(error, Cancelled):
                return
            self._show_options()
            dialogs.message(self, "Confronto non riuscito", describe_os_error(error))

        self.compare(operation, done, failed)

    def _confirm_apply(self):
        actions = self._actions()
        deletions = [a for a in actions if a.checked and a.op in sync.DELETIONS]

        def go():
            self.close()
            self.apply(*self.roots, actions)

        if not deletions:
            go()
            return
        names = "\n".join(_display(a.path) for a in deletions[:8])
        if len(deletions) > 8:
            names += f"\n… e altri {len(deletions) - 8}"
        noun = "elemento" if len(deletions) == 1 else "elementi"
        dialogs.confirm(self, f"Eliminare {len(deletions)} {noun}?",
                        names + "\n\nSul server l'eliminazione è definitiva.",
                        "Sincronizza ed elimina", go)
