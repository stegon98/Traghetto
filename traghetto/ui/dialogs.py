import os
import shlex
import threading

from gi.repository import Adw, Gio, GLib, Gtk

from .. import config, sshcmd, system


def message(parent, heading, body=""):
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("ok", "Chiudi")
    dialog.present(parent)


def confirm(parent, heading, body, accept, on_accept, on_cancel=None, destructive=True):
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("cancel", "Annulla")
    dialog.add_response("ok", accept)
    if destructive:
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_close_response("cancel")

    def respond(_dialog, response):
        if response == "ok":
            on_accept()
        elif on_cancel:
            on_cancel()

    dialog.connect("response", respond)
    dialog.present(parent)


def ask_text(parent, heading, on_reply, initial="", body="", secret=False,
             accept="OK", check_label=None):
    """on_reply(testo | None), oppure on_reply(testo | None, spuntato) con check_label."""
    dialog = Adw.AlertDialog(heading=heading, body=body)
    entry = Gtk.PasswordEntry(show_peek_icon=True) if secret else Gtk.Entry()
    entry.set_text(initial)
    entry.set_property("activates-default", True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.append(entry)
    check = Gtk.CheckButton(label=check_label) if check_label else None
    if check:
        box.append(check)
    dialog.set_extra_child(box)
    dialog.add_response("cancel", "Annulla")
    dialog.add_response("ok", accept)
    dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("ok")
    dialog.set_close_response("cancel")

    def respond(_dialog, response):
        value = entry.get_text() if response == "ok" else None
        if check:
            on_reply(value, check.get_active())
        else:
            on_reply(value)

    dialog.connect("response", respond)
    dialog.present(parent)
    entry.grab_focus()


def ask_link(parent, on_reply, name="", target=""):
    """on_reply(nome, destinazione), oppure on_reply(None, None) se annullato."""
    dialog = Adw.AlertDialog(
        heading="Nuovo link simbolico",
        body="La destinazione può essere relativa a questa cartella o un percorso completo.")
    rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, width_request=360)
    rows.add_css_class("boxed-list")
    name_row = Adw.EntryRow(title="Nome del link", text=name, activates_default=True)
    target_row = Adw.EntryRow(title="Punta a", text=target, activates_default=True)
    rows.append(name_row)
    rows.append(target_row)
    dialog.set_extra_child(rows)
    dialog.add_response("cancel", "Annulla")
    dialog.add_response("ok", "Crea")
    dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("ok")
    dialog.set_close_response("cancel")
    dialog.connect("response", lambda _d, response: on_reply(
        name_row.get_text(), target_row.get_text()) if response == "ok"
        else on_reply(None, None))
    dialog.present(parent)
    name_row.grab_focus()


def ssh_prompt(window, site, text, secret):
    """Chiamata da un thread di lavoro: mostra la richiesta di ssh e attende."""
    done = threading.Event()
    result = [None]

    def finish(value):
        result[0] = value
        done.set()

    def show():
        if sshcmd.is_confirmation(text):
            confirm(window, f"Chiave del server sconosciuta — {site.label}", text.strip(),
                    "Fidati e continua", lambda: finish("yes"), lambda: finish("no"),
                    destructive=False)
        else:
            ask_text(window, f"Autenticazione — {site.label}", finish, body=text.strip(),
                     secret=secret, accept="Accedi")
        return GLib.SOURCE_REMOVE

    GLib.idle_add(show)
    done.wait()
    return result[0]


def _folder_button(parent, row, title):
    button = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER)
    button.add_css_class("flat")

    def chosen(chooser, result):
        try:
            row.set_text(chooser.select_folder_finish(result).get_path() or "")
        except GLib.Error:
            pass

    button.connect("clicked", lambda _: Gtk.FileDialog(title=title).select_folder(
        parent, None, chosen))
    row.add_suffix(button)


def _file_button(parent, row, title):
    button = Gtk.Button(icon_name="document-open-symbolic", valign=Gtk.Align.CENTER)
    button.add_css_class("flat")

    def chosen(chooser, result):
        try:
            row.set_text(chooser.open_finish(result).get_path() or "")
        except GLib.Error:
            pass

    button.connect("clicked", lambda _: Gtk.FileDialog(title=title).open(parent, None, chosen))
    row.add_suffix(button)


class SiteDialog(Adw.Dialog):
    """Creazione e modifica di un sito. on_saved(site, connetti, password_digitata)."""

    def __init__(self, window, store, site, on_saved, on_deleted):
        super().__init__(title="Modifica sito" if site else "Nuovo sito",
                         content_width=520, content_height=640)
        self.window, self.store = window, store
        self.existing = site is not None
        self.site = site or config.Site()
        self.on_saved, self.on_deleted = on_saved, on_deleted

        page = Adw.PreferencesPage()
        main = Adw.PreferencesGroup()
        page.add(main)
        self.name = self._entry(main, "Nome del sito", self.site.name)
        self.folder = self._entry(main, "Cartella (per raggruppare)", self.site.folder)
        self.host = self._entry(main, "Host (o alias di ~/.ssh/config)", self.site.host)
        self.port = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.port.set_title("Porta")
        self.port.set_value(self.site.port)
        main.add(self.port)
        self.user = self._entry(main, "Utente", self.site.user)

        auth = Adw.PreferencesGroup(title="Autenticazione")
        page.add(auth)
        keep = self.existing and self.site.save_password
        self.password = Adw.PasswordEntryRow(
            title="Password (vuota = invariata)" if keep else "Password")
        auth.add(self.password)
        self.save_password = Adw.SwitchRow(title="Salva la password",
                                           subtitle="Nel portachiavi di sistema, cifrata")
        self.save_password.set_active(self.site.save_password or not self.existing)
        auth.add(self.save_password)
        self.key_file = self._entry(auth, "Chiave privata (facoltativa)", self.site.key_file)
        _file_button(window, self.key_file, "Scegli la chiave privata")
        self.options = self._entry(auth, "Opzioni ssh extra (es. -J utente@ponte)",
                                   self.site.options)

        folders = Adw.PreferencesGroup(title="Cartelle iniziali")
        page.add(folders)
        self.remote_dir = self._entry(folders, "Cartella remota", self.site.remote_dir)
        self.local_dir = self._entry(folders, "Cartella locale", self.site.local_dir)

        if self.existing:
            danger = Adw.PreferencesGroup()
            page.add(danger)
            delete = Gtk.Button(label="Elimina sito", halign=Gtk.Align.CENTER)
            delete.add_css_class("destructive-action")
            delete.connect("clicked", lambda _: self._delete())
            danger.add(delete)

        header = Adw.HeaderBar()
        save = Gtk.Button(label="Salva")
        save.connect("clicked", lambda _: self._save(False))
        connect = Gtk.Button(label="Salva e connetti")
        connect.add_css_class("suggested-action")
        connect.connect("clicked", lambda _: self._save(True))
        header.pack_start(save)
        header.pack_end(connect)
        view = Adw.ToolbarView()
        view.add_top_bar(header)
        view.set_content(page)
        self.set_child(view)

    def _entry(self, group, title, value):
        row = Adw.EntryRow(title=title)
        row.set_text(value)
        group.add(row)
        return row

    def _save(self, connect):
        host = self.host.get_text().strip()
        if not host or host.startswith("-") or any(c.isspace() for c in host):
            message(self, "Host mancante o non valido")
            return
        try:
            shlex.split(self.options.get_text())
        except ValueError:
            message(self, "Virgolette non chiuse nelle opzioni ssh")
            return
        site = self.site
        updated = config.Site(
            id=site.id, name=self.name.get_text().strip(),
            folder=self.folder.get_text().strip().strip("/"), host=host,
            port=int(self.port.get_value()), user=self.user.get_text().strip(),
            key_file=self.key_file.get_text().strip(),
            remote_dir=self.remote_dir.get_text().strip(),
            local_dir=self.local_dir.get_text().strip(),
            options=self.options.get_text().strip(),
        )
        password = self.password.get_text()
        wants = self.save_password.get_active()
        try:
            if wants and password:
                config.store_password(updated.id, password, updated.label)
                updated.save_password = True
            elif wants:
                updated.save_password = self.existing and site.save_password
            elif self.existing and site.save_password:
                config.delete_password(updated.id)
        except Exception as error:
            message(self, "Il portachiavi non ha accettato la password", str(error))
            return
        self.store.put(updated)
        self.close()
        self.on_saved(updated, connect, password)

    def _delete(self):
        def delete():
            try:
                if self.site.save_password:
                    config.delete_password(self.site.id)
            except Exception as error:
                message(self, "Password non rimossa dal portachiavi", str(error))
            self.store.remove(self.site.id)
            self.close()
            self.on_deleted()

        confirm(self, "Eliminare il sito?", self.site.label, "Elimina", delete)


def parse_editor_lines(text):
    editors = []
    for line in text.splitlines():
        name, sep, command = line.partition("=")
        if not sep:
            command = name
        if command.strip():
            editors.append({"name": name.strip() or command.strip(),
                            "command": command.strip()})
    return editors


def preferences(window, settings, on_closed):
    dialog = Adw.PreferencesDialog(title="Preferenze", content_width=560)
    page = Adw.PreferencesPage()
    dialog.add(page)

    editor = Adw.PreferencesGroup(
        title="Editor predefinito",
        description="Usato col doppio clic. Comando, con {file} facoltativo.")
    page.add(editor)
    default = Adw.EntryRow(title="Comando")
    default.set_text(settings["default_editor"])
    editor.add(default)
    found = config.detected_editors()
    if found:
        quick = Gtk.MenuButton(label="Rilevati", valign=Gtk.Align.CENTER)
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for item in found:
            button = Gtk.Button(label=item["name"])
            button.add_css_class("flat")
            button.connect("clicked", lambda _b, c=item["command"]: (
                default.set_text(c), popover.popdown()))
            box.append(button)
        popover.set_child(box)
        quick.set_popover(popover)
        default.add_suffix(quick)

    others = Adw.PreferencesGroup(title="Editor nel menu «Apri con»",
                                  description="Uno per riga: Nome = comando")
    page.add(others)
    view = Gtk.TextView(monospace=True, top_margin=8, bottom_margin=8,
                        left_margin=8, right_margin=8)
    view.get_buffer().set_text(
        "\n".join(f"{e['name']} = {e['command']}" for e in settings.editors()))
    initial_list = parse_editor_lines(view.get_buffer().props.text)
    scroller = Gtk.ScrolledWindow(min_content_height=130, child=view)
    scroller.add_css_class("card")
    others.add(scroller)

    temporary = Adw.PreferencesGroup(
        title="Cartella temporanea",
        description="Dove finiscono le copie dei file aperti nell'editor. "
                    "Vuota = ~/.cache/traghetto/edit.")
    page.add(temporary)
    temp_dir = Adw.EntryRow(title="Percorso")
    temp_dir.set_text(settings["temp_dir"])
    _folder_button(window, temp_dir, "Scegli la cartella temporanea")
    temporary.add(temp_dir)

    general = Adw.PreferencesGroup(title="Generale")
    page.add(general)
    terminal = Adw.EntryRow(
        title="Terminale (vuoto = Terminal; es. open -a iTerm)" if system.MACOS
        else "Comando terminale (vuoto = automatico)")
    terminal.set_text(settings["terminal"])
    general.add(terminal)
    hidden = Adw.SwitchRow(title="Mostra i file nascosti")
    hidden.set_active(settings["show_hidden"])
    general.add(hidden)
    confirm_delete = Adw.SwitchRow(title="Chiedi conferma prima di eliminare")
    confirm_delete.set_active(settings["confirm_delete"])
    general.add(confirm_delete)

    def save(_dialog):
        settings["default_editor"] = default.get_text().strip()
        settings["terminal"] = terminal.get_text().strip()
        settings["show_hidden"] = hidden.get_active()
        settings["confirm_delete"] = confirm_delete.get_active()
        chosen = temp_dir.get_text().strip()
        if chosen and not os.path.isabs(os.path.expanduser(chosen)):
            message(window, "Cartella temporanea non salvata", "Serve un percorso completo.")
        elif chosen and not os.path.isdir(os.path.expanduser(chosen)):
            message(window, "Cartella temporanea non salvata", f"«{chosen}» non esiste.")
        else:
            settings["temp_dir"] = chosen
        editors = parse_editor_lines(view.get_buffer().props.text)
        if editors != initial_list:  # se intatta resta il rilevamento automatico
            settings["editors"] = editors
        on_closed()

    dialog.connect("closed", save)
    dialog.present(window)


def _installed_applications():
    """[(nome, icona, cosa passare a on_chosen)]."""
    if system.MACOS:
        return [(name, None, f"open -a {shlex.quote(path)}")
                for name, path in system.mac_applications()]
    apps = sorted((a for a in Gio.AppInfo.get_all()
                   if a.should_show() and (a.supports_files() or a.supports_uris())),
                  key=lambda a: a.get_display_name().lower())
    return [(a.get_display_name(), a.get_icon(), a) for a in apps]


def choose_application(parent, on_chosen):
    """Elenco delle applicazioni installate capaci di aprire un file."""
    dialog = Adw.Dialog(title="Apri con", content_width=420, content_height=520)
    listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    listbox.add_css_class("boxed-list")
    for name, icon, app in _installed_applications():
        row = Adw.ActionRow(title=GLib.markup_escape_text(name), activatable=True)
        if icon:
            row.add_prefix(Gtk.Image(gicon=icon, pixel_size=32))
        row.connect("activated", lambda _r, a=app: (dialog.close(), on_chosen(a)))
        listbox.append(row)

    search = Gtk.SearchEntry(placeholder_text="Cerca")
    listbox.set_filter_func(
        lambda row: search.get_text().lower() in row.get_title().lower())
    search.connect("search-changed", lambda _: listbox.invalidate_filter())

    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
    content.append(search)
    content.append(Gtk.ScrolledWindow(vexpand=True, child=listbox,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER))
    view = Adw.ToolbarView()
    view.add_top_bar(Adw.HeaderBar())
    view.set_content(content)
    dialog.set_child(view)
    dialog.present(parent)
