from gi.repository import Adw, Gio, GLib, Gtk

from .. import APP_ID, __version__, config, sshcmd, system, winscp_import
from . import dialogs
from .tab import ConnectionTab


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Traghetto",
                         default_width=1280, default_height=760)
        self.store = config.SiteStore()
        self.settings = config.Settings()
        self.askpass = sshcmd.AskpassServer()
        self.force_close = False

        sidebar = Adw.ToolbarView(width_request=270)
        header = Adw.HeaderBar(show_end_title_buttons=False,
                               title_widget=Adw.WindowTitle(title="Siti"))
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Nuovo sito")
        add.connect("clicked", lambda _: self.edit_site(None))
        header.pack_start(add)
        menu = Gio.Menu()
        menu.append("Importa da WinSCP.ini…", "win.import")
        menu.append("Preferenze", "win.preferences")
        menu.append("Informazioni", "win.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))
        sidebar.add_top_bar(header)

        self.search = Gtk.SearchEntry(placeholder_text="Cerca un sito", margin_start=8,
                                      margin_end=8, margin_bottom=8)
        sidebar.add_top_bar(self.search)
        self.list = Gtk.ListBox(activate_on_single_click=False)
        self.list.add_css_class("navigation-sidebar")
        self.list.set_placeholder(Gtk.Label(
            label="Nessun sito.\nPremi + per aggiungerne uno.",
            justify=Gtk.Justification.CENTER, margin_top=24))
        self.list.set_filter_func(self._matches)
        self.list.set_header_func(self._header)
        self.list.connect("row-activated", lambda _l, row: self.connect_site(row.site))
        self.search.connect("search-changed", lambda _: (
            self.list.invalidate_filter(), self.list.invalidate_headers()))
        sidebar.set_content(Gtk.ScrolledWindow(
            child=self.list, hscrollbar_policy=Gtk.PolicyType.NEVER))

        content = Adw.ToolbarView()
        content.add_top_bar(Adw.HeaderBar(show_start_title_buttons=False))
        self.tabs = Adw.TabView()
        content.add_top_bar(Adw.TabBar(view=self.tabs, autohide=False))
        self.stack = Gtk.Stack()
        self.stack.add_named(Adw.StatusPage(
            icon_name="network-server-symbolic", title="Traghetto",
            description="Doppio clic su un sito per sfogliare i file,\n"
                        "oppure l'icona del terminale per aprire SSH."), "empty")
        self.stack.add_named(self.tabs, "tabs")
        content.set_content(self.stack)
        self.tabs.connect("notify::n-pages", lambda *_: self.stack.set_visible_child_name(
            "tabs" if self.tabs.get_n_pages() else "empty"))
        self.tabs.connect("close-page", self._close_page)

        paned = Gtk.Paned(start_child=sidebar, end_child=content,
                          resize_start_child=False, shrink_start_child=False)
        self.toasts = Adw.ToastOverlay(child=paned)
        self.set_content(self.toasts)

        for name, callback in (("import", self.import_winscp),
                               ("preferences", self.open_preferences),
                               ("about", self.about)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_a, c=callback: c())
            self.add_action(action)
        self.connect("close-request", self._close_request)
        self.reload_sites()

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text)))

    # --- elenco siti ----------------------------------------------------------
    def reload_sites(self):
        self.list.remove_all()
        for site in self.store.sorted():
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(site.label),
                subtitle=GLib.markup_escape_text(
                    (f"{site.user}@" if site.user else "") + site.host
                    + (f":{site.port}" if site.port != 22 else "")),
                activatable=True, title_lines=1, subtitle_lines=1)
            row.site = site
            for icon, tip, callback in (
                    ("utilities-terminal-symbolic", "Terminale SSH", self.open_terminal),
                    ("document-edit-symbolic", "Modifica", self.edit_site)):
                button = Gtk.Button(icon_name=icon, tooltip_text=tip,
                                    valign=Gtk.Align.CENTER)
                button.add_css_class("flat")
                button.connect("clicked", lambda _b, c=callback, s=site: c(s))
                row.add_suffix(button)
            self.list.append(row)

    def _matches(self, row):
        needle = self.search.get_text().lower()
        site = row.site
        return needle in f"{site.label} {site.host} {site.user} {site.folder}".lower()

    def _header(self, row, before):
        folder = row.site.folder
        if folder and (before is None or before.site.folder != folder):
            label = Gtk.Label(label=folder, xalign=0, margin_start=8, margin_top=8)
            label.add_css_class("heading")
            row.set_header(label)
        else:
            row.set_header(None)

    def edit_site(self, site):
        def saved(updated, connect, password):
            self.reload_sites()
            if connect:
                self.connect_site(updated, password)

        dialogs.SiteDialog(self, self.store, site, saved, self.reload_sites).present(self)

    def connect_site(self, site, password=None):
        tab = ConnectionTab(self, site, self.askpass, self.settings, password)
        page = self.tabs.append(tab)
        page.set_title(site.label)
        self.tabs.set_selected_page(page)

    def open_terminal(self, site):
        try:
            sshcmd.open_terminal(site, "", self.settings["terminal"])
        except (OSError, RuntimeError, ValueError) as error:
            dialogs.message(self, "Impossibile aprire il terminale", str(error))

    # --- chiusura -------------------------------------------------------------
    def _close_page(self, view, page):
        tab = page.get_child()

        def close():
            tab.shutdown()
            view.close_page_finish(page, True)

        if tab.busy():
            dialogs.confirm(
                self, "Chiudere la scheda?",
                "Ci sono trasferimenti in corso o file modificati non ancora inviati.",
                "Chiudi comunque", close, lambda: view.close_page_finish(page, False))
        else:
            close()
        return True

    def _all_tabs(self):
        return [self.tabs.get_nth_page(i).get_child() for i in range(self.tabs.get_n_pages())]

    def _close_request(self, _window):
        def finish():
            for tab in self._all_tabs():
                tab.shutdown()
            self.askpass.close()
            self.force_close = True
            self.close()

        if self.force_close:
            return False
        if any(tab.busy() for tab in self._all_tabs()):
            dialogs.confirm(
                self, "Uscire?",
                "Ci sono trasferimenti in corso o file modificati non ancora inviati.",
                "Esci comunque", finish)
            return True
        for tab in self._all_tabs():
            tab.shutdown()
        self.askpass.close()
        return False

    # --- menu -----------------------------------------------------------------
    def open_preferences(self):
        dialogs.preferences(self, self.settings,
                            lambda: [t.refresh_view() for t in self._all_tabs()])

    def about(self):
        Adw.AboutDialog(
            application_name="Traghetto", version=__version__,
            comments="Client SFTP e SSH per Linux ispirato a WinSCP.\n"
                     "Progetto indipendente, non affiliato a WinSCP.",
            license_type=Gtk.License.GPL_3_0).present(self)

    def import_winscp(self):
        def chosen(chooser, result):
            try:
                path = chooser.open_finish(result).get_path()
            except GLib.Error:
                return
            self.import_file(path)

        Gtk.FileDialog(title="Scegli WinSCP.ini").open(self, None, chosen)

    def import_file(self, path):
        try:
            found, warnings = winscp_import.read_file(path)
        except (OSError, ValueError) as error:
            dialogs.message(self, "Importazione non riuscita", str(error))
            return
        known = {(s.folder, s.name, s.host, s.user, s.port) for s in self.store.sites}
        added = 0
        for site, password in found:
            if (site.folder, site.name, site.host, site.user, site.port) in known:
                continue
            if password:
                try:
                    config.store_password(site.id, password, site.label)
                except Exception as error:
                    site.save_password = False
                    warnings.append(f"{site.label}: password non salvata ({error})")
            self.store.put(site)
            added += 1
        self.reload_sites()
        body = f"{added} siti importati, {len(found) - added} già presenti."
        if warnings:
            body += "\n\n" + "\n".join(warnings[:12])
            if len(warnings) > 12:
                body += f"\n… e altri {len(warnings) - 12} avvisi"
        dialogs.message(self, "Importazione completata", body)


def run(argv):
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("Traghetto")
    app = Adw.Application(application_id=APP_ID)
    app.connect("activate", lambda a: (a.get_active_window() or MainWindow(a)).present())
    if system.MACOS:
        app.set_accels_for_action("window.close", ["<Meta>q", "<Meta>w"])
    return app.run(argv[:1])
