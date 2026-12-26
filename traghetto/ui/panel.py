"""Pannello di file (usato sia per il lato locale sia per quello remoto)."""

import stat as statmod
import time

from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from .. import system
from ..history import History


class Row(GObject.Object):
    def __init__(self, name, is_dir, size=0, mtime=0, mode=0, is_link=False):
        super().__init__()
        self.name, self.is_dir, self.size = name, is_dir, size
        self.mtime, self.mode, self.is_link = mtime, mode, is_link


class RemoteSelection(GObject.Object):
    """Contenuto del trascinamento dal pannello remoto."""

    def __init__(self, tab, rows):
        super().__init__()
        self.tab, self.rows = tab, rows


def human_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _date(mtime):
    return time.strftime("%d/%m/%Y %H:%M", time.localtime(mtime)) if mtime else ""


def _display(name):
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class FilePanel(Gtk.Box):
    """Il proprietario assegna i callback: load, activate, menu, shortcut, drag."""

    def __init__(self, title, settings):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.settings = settings
        self.path = ""
        self.rows = []
        self.history = History()
        self.load = self.activate = self.menu = self.shortcut = self.drag = None
        self.actions = Gio.SimpleActionGroup()
        self.insert_action_group("file", self.actions)

        bar = Gtk.Box(spacing=6, margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        label = Gtk.Label(label=title)
        label.add_css_class("heading")
        def button(icon, tooltip, callback):
            widget = Gtk.Button(icon_name=icon, tooltip_text=tooltip)
            widget.connect("clicked", lambda _: callback())
            return widget

        self.back_button = button("go-previous-symbolic", "Indietro (Alt+←)",
                                  lambda: self.go_history(-1))
        self.forward_button = button("go-next-symbolic", "Avanti (Alt+→)",
                                     lambda: self.go_history(1))
        up = button("go-up-symbolic", "Cartella superiore (Backspace)", self.go_up)
        home = button("user-home-symbolic", "Cartella home (Alt+Home)", self.go_home)
        self.back_button.set_sensitive(False)
        self.forward_button.set_sensitive(False)
        self.entry = Gtk.Entry(hexpand=True)
        self.entry.connect("activate", lambda e: self.navigate(e.get_text()))
        reload_button = Gtk.Button(icon_name="view-refresh-symbolic",
                                   tooltip_text="Aggiorna")
        reload_button.connect("clicked", lambda _: self.refresh())
        for widget in (label, self.back_button, self.forward_button, up, home,
                       self.entry, reload_button):
            bar.append(widget)
        self.append(bar)

        # Sul pannello intero: valgono anche se il fuoco è su un pulsante.
        navigation = Gtk.EventControllerKey()
        navigation.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        navigation.connect("key-pressed", self._navigation_key)
        self.add_controller(navigation)
        side_buttons = Gtk.GestureClick(button=0)  # tasti indietro/avanti del mouse
        side_buttons.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        side_buttons.connect("pressed", self._side_button)
        self.add_controller(side_buttons)

        self.store = Gio.ListStore(item_type=Row)
        self.selection = Gtk.MultiSelection(model=self.store)
        self.view = Gtk.ColumnView(model=self.selection, enable_rubberband=True)
        self.view.add_css_class("data-table")
        self.view.connect("activate", self._activated)
        self._add_column("Nome", self._name_setup, self._name_bind, "name", expand=True)
        self._add_column("Dimensione", self._text_setup,
                         lambda w, r: w.set_text("" if r.is_dir else human_size(r.size)),
                         "size")
        self._add_column("Modificato", self._text_setup,
                         lambda w, r: w.set_text(_date(r.mtime)), "mtime")
        self._add_column("Permessi", self._text_setup,
                         lambda w, r: w.set_text(statmod.filemode(r.mode) if r.mode else ""),
                         None)
        self.view.get_sorter().connect("changed", lambda *_: self._fill())

        right = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        right.connect("pressed", self._background_menu)
        self.view.add_controller(right)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.view.add_controller(keys)

        self.scroller = Gtk.ScrolledWindow(vexpand=True, hexpand=True, child=self.view)
        self.append(self.scroller)
        self.status = Gtk.Label(xalign=0, margin_start=8, margin_top=4, margin_bottom=4,
                                ellipsize=Pango.EllipsizeMode.END)
        self.status.add_css_class("dim-label")
        self.append(self.status)

    # --- colonne --------------------------------------------------------------
    def _add_column(self, title, setup, bind, key, expand=False):
        factory = Gtk.SignalListItemFactory()

        def on_setup(_factory, item):
            widget = setup()
            click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
            click.connect("pressed", self._row_menu, item, widget)
            widget.add_controller(click)
            source = Gtk.DragSource(actions=Gdk.DragAction.COPY)
            source.connect("prepare", self._drag_prepare, item)
            widget.add_controller(source)
            item.set_child(widget)

        factory.connect("setup", on_setup)
        factory.connect("bind", lambda _f, item: bind(item.get_child(), item.get_item()))
        column = Gtk.ColumnViewColumn(title=title, factory=factory, expand=expand,
                                      resizable=True)
        if key:
            column.set_id(key)
            column.set_sorter(Gtk.CustomSorter.new(lambda *_: 0))  # ordina _fill()
        self.view.append_column(column)

    def _name_setup(self):
        box = Gtk.Box(spacing=8)
        box.append(Gtk.Image())
        box.append(Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE))
        return box

    def _name_bind(self, box, row):
        icon = box.get_first_child()
        if row.is_dir:
            icon.set_from_icon_name("folder-symbolic")
        else:
            content_type, _ = Gio.content_type_guess(_display(row.name), None)
            icon.set_from_gicon(Gio.content_type_get_symbolic_icon(content_type))
        text = _display(row.name)
        box.get_last_child().set_text(text + (" ↗" if row.is_link else ""))
        box.get_last_child().set_tooltip_text(text)

    def _text_setup(self):
        return Gtk.Label(xalign=0)

    # --- contenuto ------------------------------------------------------------
    def navigate(self, path, select=None, from_history=False):
        if not from_history:
            self.history.pending = None
        if self.load:
            self.load(path, select)

    def refresh(self):
        self.navigate(self.path)

    def go_home(self):
        self.navigate("~")

    def go_history(self, step):
        path = self.history.move(step)
        if path is not None:
            # tornando indietro da una sottocartella la lasciamo selezionata
            prefix = path.rstrip("/") + "/"
            child = self.path[len(prefix):].split("/")[0] \
                if self.path.startswith(prefix) else None
            self.navigate(path, child, from_history=True)

    def load_failed(self):
        self.history.failed()
        self.entry.set_text(_display(self.path))
        self._update_history_buttons()

    def _update_history_buttons(self):
        self.back_button.set_sensitive(self.history.can_back)
        self.forward_button.set_sensitive(self.history.can_forward)

    def _navigation_key(self, _controller, keyval, _code, state):
        if not state & Gdk.ModifierType.ALT_MASK:
            return False
        actions = {Gdk.KEY_Left: lambda: self.go_history(-1),
                   Gdk.KEY_Right: lambda: self.go_history(1),
                   Gdk.KEY_Home: self.go_home}
        if keyval not in actions:
            return False
        actions[keyval]()
        return True

    def _side_button(self, gesture, _n, _x, _y):
        step = {8: -1, 9: 1}.get(gesture.get_current_button())
        if step:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.go_history(step)

    def go_up(self):
        if self.path and self.path != "/":
            current = self.path.rstrip("/")
            self.navigate(current.rsplit("/", 1)[0] or "/", current.rsplit("/", 1)[1])

    def show_rows(self, path, rows, select=None):
        same = path == self.path
        keep = {r.name for r in self.selected()} if same else set()
        if select:
            keep = {select}
        position = self.scroller.get_vadjustment().get_value() if same else 0
        self.path, self.rows = path, rows
        self.history.shown(path)
        self._update_history_buttons()
        self.entry.set_text(_display(path))
        self._fill(keep)
        GLib.idle_add(lambda: self.scroller.get_vadjustment().set_value(position) and False)

    def _fill(self, keep=None):
        if keep is None:
            keep = {r.name for r in self.selected()}
        sorter = self.view.get_sorter()
        column = sorter.get_primary_sort_column()
        key = column.get_id() if column else "name"
        descending = column is not None and \
            sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
        visible = [r for r in self.rows
                   if self.settings["show_hidden"] or not r.name.startswith(".")]
        visible.sort(key=lambda r: r.name.lower() if key == "name"
                     else (getattr(r, key), r.name.lower()), reverse=descending)
        visible.sort(key=lambda r: not r.is_dir)  # cartelle sempre in cima
        self.store.splice(0, self.store.get_n_items(), visible)
        self.selection.unselect_all()
        for index, row in enumerate(visible):
            if row.name in keep:
                self.selection.select_item(index, False)
        files = [r for r in visible if not r.is_dir]
        self.status.set_text(
            f"Cartelle: {len(visible) - len(files)} · File: {len(files)} · "
            f"{human_size(sum(r.size for r in files))}")

    def selected(self):
        bits = self.selection.get_selection()
        return [self.store.get_item(bits.get_nth(i)) for i in range(bits.get_size())]

    # --- eventi ---------------------------------------------------------------
    def _activated(self, _view, position):
        if self.activate:
            self.activate(self.store.get_item(position))

    def _row_menu(self, gesture, _n, x, y, item, widget):
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        position = item.get_position()
        if not self.selection.is_selected(position):
            self.selection.select_item(position, True)
        ok, point = widget.compute_point(self.view, _point(x, y))
        if ok:
            self.popup(point.x, point.y)

    def _background_menu(self, gesture, _n, x, y):
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self.selection.unselect_all()
        self.popup(x, y)

    def popup(self, x, y):
        model = self.menu(self.selected())
        popover = Gtk.PopoverMenu.new_from_model_full(model, Gtk.PopoverMenuFlags.NESTED)
        # Ancorato al pannello, non alla tabella: lì GTK taglia il menu.
        ok, point = self.view.compute_point(self, _point(x, y))
        if ok:
            x, y = point.x, point.y
        popover.set_parent(self)
        popover.set_has_arrow(False)
        popover.set_halign(Gtk.Align.START)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        # Rimosso solo dopo che l'azione scelta è partita.
        popover.connect("closed", lambda p: GLib.idle_add(lambda: p.unparent() or False))
        popover.popup()

    def _key(self, _controller, keyval, _code, state):
        if keyval == Gdk.KEY_BackSpace:
            if system.MACOS and state & Gdk.ModifierType.META_MASK:  # Cmd+⌫ elimina
                keyval = Gdk.KEY_Delete
            else:
                self.go_up()
                return True
        return bool(self.shortcut and self.shortcut(keyval, state, self.selected()))

    def _drag_prepare(self, _source, _x, _y, item):
        if not self.drag:
            return None
        if not self.selection.is_selected(item.get_position()):
            self.selection.select_item(item.get_position(), True)
        return self.drag(self.selected())


def _point(x, y):
    import gi
    gi.require_version("Graphene", "1.0")
    from gi.repository import Graphene
    point = Graphene.Point()
    point.init(x, y)
    return point
