"""The editor's Settings tab: behaviour, keyboard shortcuts, restore defaults.

Everything here edits the same ``Config`` object the layout canvases use; nothing
reaches disk until the editor saves, and a running daemon reloads the file within
two seconds of that. Values are checked by pushing them back through
``Settings.from_json`` - the same path ``fancy-pants set`` uses - so the GUI
cannot store something the daemon would have to repair on load.

Shortcuts are *recorded* rather than typed: click a binding, press the
combination. The recorder cannot check that the key is free, because X has no way
to ask who holds a root-window grab and the daemon holds the current ones by
definition. What it can check is that the binding is bindable at all - has a
modifier, names a key this keyboard has, is not already used by another action -
and it leaves "someone else owns that" to the daemon, which publishes refusals in
its status file for the strip at the bottom of this page.
"""

from __future__ import annotations

from typing import Callable

from ._gi import GLib, Gdk, Gtk
from . import APP_NAME, __version__
from .config import Settings, pid_alive, read_status
from .hotkeys import BINDINGS
from .xwin import XWin

#: Modifier bits a binding may use, in the order they are written out.
MOD_LABELS: tuple[tuple[str, int], ...] = (
    ("Super", Gdk.ModifierType.SUPER_MASK),
    ("Alt", Gdk.ModifierType.MOD1_MASK),
    ("Ctrl", Gdk.ModifierType.CONTROL_MASK),
    ("Shift", Gdk.ModifierType.SHIFT_MASK),
)

#: Pressing one of these alone never completes a binding - the user is still
#: holding the combination together. Looked up by name for the same reason as
#: NON_KEYS: a missing attribute here would break the whole editor on import.
BARE_MODIFIERS = frozenset(
    key for key in (getattr(Gdk, f"KEY_{n}", 0) for n in (
        "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
        "Meta_L", "Meta_R", "Super_L", "Super_R", "Hyper_L", "Hyper_R",
        "Caps_Lock")) if key
)

#: Keys that mean "finish" or "cancel" in the recorder, so they must never be
#: captured as a binding themselves. Names are looked up defensively: the XKB
#: keymap has them all, but not every name is exported by every GI build.
NON_KEYS = frozenset(
    key for key in (getattr(Gdk, f"KEY_{n}", 0) for n in
                    ("Return", "KP_Enter", "Tab", "ISO_Left_Tab")) if key
)


_ESCAPE = getattr(Gdk, "KEY_Escape", 0)

#: Prefix tokens mapped to the names this page shows. Matching is deliberately
#: textual: ``hotkeys.mods_of()`` returns *Xlib* mask bits while Gdk numbers the
#: same keys differently (Mod4 is 1<<13 there, SUPER_MASK is 1<<26 here), so
#: comparing them leaves checkboxes quietly wrong.
PREFIX_TOKENS = {
    "<super>": "Super", "<meta>": "Super", "<hyper>": "Super",
    "<alt>": "Alt",
    "<ctrl>": "Ctrl", "<control>": "Ctrl",
    "<shift>": "Shift",
}


def prefix_names(spec: str) -> set[str]:
    """The modifier names written in a binding prefix such as ``<Super><Alt>``."""
    out: set[str] = set()
    rest = (spec or "").strip().lower()
    while rest.startswith("<"):
        end = rest.find(">")
        if end < 0:
            break
        name = PREFIX_TOKENS.get(rest[: end + 1])
        if name:
            out.add(name)
        rest = rest[end + 1 :]
    return out


def key_name(keyval: int) -> str:
    """How a key is written in a binding: ``4``, ``]``, ``Right``, ``F5``.

    Printable ASCII keeps its character because that reads better in config than
    the keysym name; everything else needs its (case-sensitive) keysym name, as
    ``XWin.parse_binding`` resolves names through python-xlib and only single
    characters through their Latin-1 code point.
    """
    ch = Gdk.keyval_to_unicode(keyval)
    if 0x20 < ch < 0x7F:
        return chr(ch)
    return Gdk.keyval_name(keyval) or ""


def prefix_of(state: int) -> str:
    """``'<Super><Alt>'`` for a modifier mask, in canonical order."""
    mods = state & Gtk.accelerator_get_default_mod_mask()
    return "".join(f"<{name}>" for name, bit in MOD_LABELS if mods & bit)


def spec_from_key(keyval: int, state: int,
                  reserved: dict[str, str] | None = None
                  ) -> tuple[str | None, str]:
    """Turn a recorded key press into a config binding such as ``<Super><Alt>4``.

    Returns ``(spec, "")`` on success, ``(None, "")`` when the key does not end
    recording (a bare modifier is still being held down), and ``(None, reason)``
    when the combination is refused - with a message worth showing to the user.

    Pure: no X connection, so the rules are testable without a display.
    """
    if keyval in NON_KEYS:
        return None, ""
    if keyval in BARE_MODIFIERS:
        return None, ""
    mods = state & Gtk.accelerator_get_default_mod_mask()
    if not mods:
        return None, ("a shortcut needs at least one modifier - a bare key would "
                      "be swallowed from every application")
    name = key_name(keyval)
    if not name:
        return None, "that key has no name this program can bind"
    spec = f"{prefix_of(state)}{name}"
    if not XWin.parse_binding(spec):
        return None, f"{spec} cannot be turned into a key binding"
    clash = (reserved or {}).get(spec)
    if clash:
        return None, f"{spec} is already used for “{clash}”"
    return spec, ""


class BindButton(Gtk.Button):
    """One shortcut's value: shows the binding, records a new one on click."""

    PROMPT = "Press a key combination…"

    def __init__(self, action: str, spec: str,
                 on_pick: Callable[[str, str], None],
                 reserved: Callable[[], dict[str, str]] | None = None):
        super().__init__(label=spec or "not set")
        self.action = action
        self.spec = spec or ""
        self.on_pick = on_pick
        self._reserved = reserved or (lambda: {})
        self._capturing = False
        self.set_tooltip_text(spec or "Click, then press the new combination")
        self.connect("clicked", self._begin)
        self.connect("key-press-event", self._on_key)

    @property
    def capturing(self) -> bool:
        return self._capturing

    def set_spec(self, spec: str) -> None:
        """Show a binding chosen elsewhere (a reset, or the config on load)."""
        self.spec = spec or ""
        self.set_label(self.spec or "not set")
        self.set_tooltip_text(self.spec or "Click, then press the new combination")

    def warn(self, note: str) -> None:
        """Flag that this binding is not live, without changing what it says."""
        if not note:
            self.set_spec(self.spec)      # also clears any earlier warning
            return
        self.set_label(f"{self.spec}  ⚠")
        self.set_tooltip_text(f"{self.spec or 'not set'}\n{note}")

    # ------------------------------------------------------------------ capture
    def _begin(self, _button=None) -> None:
        self._capturing = True
        self.set_label(self.PROMPT)
        # Route keys here even though the window has its own shortcuts; the
        # editor asks `capturing` and stays out of the way while we hold it.
        self.grab_add()
        self.grab_focus()

    def _end(self) -> None:
        self._capturing = False
        self.grab_remove()

    def _on_key(self, _widget, event) -> bool:
        if not self._capturing:
            return False
        if _ESCAPE and event.keyval == _ESCAPE:
            self._end()
            self.set_spec(self.spec)
            return True
        spec, why = spec_from_key(event.keyval, event.state, self._reserved())
        if spec is None:
            if why:
                # Stay in capture mode: the message says what to press instead.
                self.set_label(why)
            return True
        self._end()
        self.set_spec(spec)
        self.on_pick(self.action, spec)
        return True


class SettingsPage(Gtk.ScrolledWindow):
    """Behaviour, shortcuts and defaults for the whole application."""

    def __init__(self, cfg, on_change: Callable[[], None] | None = None,
                 status_reader=read_status):
        super().__init__()
        self.cfg = cfg
        self.on_change = on_change or (lambda: None)
        self._status_reader = status_reader
        # Guards callbacks while values are being pushed in from the config, so
        # loading does not look like the user changing everything at once.
        self._syncing = True
        self.binds: dict[str, BindButton] = {}
        self.radios: dict[str, Gtk.RadioButton] = {}

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        margin=12)
        self.add(inner)
        self.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)

        self._build_dropping(inner)
        self._build_overlay(inner)
        self._build_keys(inner)
        self._build_reset(inner)
        self._build_footer(inner)

        self.sync()
        self._syncing = False
        self.refresh_status()

    # ------------------------------------------------------------------ building
    def _frame(self, parent: Gtk.Box, title: str, blurb: str = "") -> Gtk.Grid:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=6, margin_bottom=10)
        head = Gtk.Label(xalign=0)
        head.set_markup(f"<b>{title}</b>")
        box.pack_start(head, False, False, 0)
        if blurb:
            sub = Gtk.Label(xalign=0, use_markup=True, wrap=True)
            sub.set_markup(f"<small>{blurb}</small>")
            box.pack_start(sub, False, False, 0)
        grid = Gtk.Grid(row_spacing=6, column_spacing=12, margin_top=4)
        box.pack_start(grid, False, False, 0)
        parent.pack_start(box, False, False, 0)
        return grid

    def _labelled(self, grid: Gtk.Grid, row: int, text: str,
                  widget, hint: str = "") -> None:
        name = Gtk.Label(label=text, xalign=0)
        if hint:
            name.set_tooltip_text(hint)
        grid.attach(name, 0, row, 1, 1)
        grid.attach(widget, 1, row, 1, 1)

    def _check(self, grid: Gtk.Grid, row: int, text: str, key: str,
               hint: str = "") -> Gtk.CheckButton:
        box = Gtk.CheckButton(label=text)
        box.connect("toggled", self._on_setting, key, bool)
        if hint:
            box.set_tooltip_text(hint)
        grid.attach(box, 0, row, 2, 1)
        setattr(self, f"w_{key}", box)
        return box

    def _combo(self, grid: Gtk.Grid, row: int, text: str, key: str,
               options: list[tuple[str, str]], hint: str = "") -> Gtk.ComboBoxText:
        combo = Gtk.ComboBoxText()
        for value, label in options:
            combo.append_text(label)
        #: PyGObject has no set_data(); a plain Python attribute is the idiom.
        combo.values = [v for v, _l in options]
        combo.connect("changed", self._on_combo, key)
        if hint:
            combo.set_tooltip_text(hint)
        self._labelled(grid, row, text, combo, hint)
        setattr(self, f"w_{key}", combo)
        return combo

    def _spin(self, grid: Gtk.Grid, row: int, text: str, key: str,
              low: int, high: int, hint: str = "") -> Gtk.SpinButton:
        spin = Gtk.SpinButton.new_with_range(low, high, 1)
        spin.connect("value-changed", self._on_spin, key)
        if hint:
            spin.set_tooltip_text(hint)
        self._labelled(grid, row, text, spin, hint)
        setattr(self, f"w_{key}", spin)
        return spin

    def _build_dropping(self, parent: Gtk.Box) -> None:
        grid = self._frame(
            parent, "Dropping a window",
            "What happens when you release on a zone that already holds one.")
        first = None
        for value, text in (
            ("overlap", "Stack them - both fill the zone, the focused one on top"),
            ("modifier", "Stack normally, swap while a modifier is held at release"),
            ("always", "Always swap the two windows"),
        ):
            radio = (Gtk.RadioButton.new_with_label_from_widget(first, text)
                     if first is None else
                     Gtk.RadioButton.new_with_label_from_widget(first, text))
            if first is None:
                first = radio
            radio.connect("toggled", self._on_radio, "swap_on_drop", value)
            grid.attach(radio, 0, len(self.radios), 2, 1)
            self.radios[value] = radio
        self.w_swap_modifier = self._combo(
            grid, len(self.radios) + 1, "Swap modifier", "swap_modifier",
            [("ctrl", "Ctrl"), ("alt", "Alt"), ("shift", "Shift"),
             ("super", "Super")],
            "Held at the moment of release to swap instead of stack. Alt is "
            "Cinnamon's window-move button by default, so Ctrl is suggested.")
        self._check(grid, len(self.radios) + 2,
                    "Cycle the windows stacked in one zone (see shortcuts)",
                    "zone_cycle",
                    "The topmost window covers the others completely; this is the "
                    "only way to bring what is underneath forward.")

    def _build_overlay(self, parent: Gtk.Box) -> None:
        grid = self._frame(parent, "Zones and overlay")
        self._combo(grid, 0, "Show zones while dragging with", "trigger",
                    [("shift", "Shift"), ("ctrl", "Ctrl"), ("alt", "Alt"),
                     ("super", "Super"), ("none", "Nothing - always show")],
                    "Hold this while you drag to bring the zones up.")
        self._check(grid, 1, "Show the overlay while dragging",
                    "show_overlay_on_drag")
        self._check(grid, 2, "Draw a number in each zone", "show_zone_numbers")
        self._check(grid, 3, "Fade the zones you are not pointing at",
                    "dim_others")
        self._check(grid, 4, "A drop on a line between zones takes them all"
                            " - three or four at a corner", "zone_spanning")
        self._spin(grid, 5, "How close to that line counts (px)",
                   "span_tolerance_px", 0, 120)
        self._check(grid, 6,
                    "Size cell-based apps (terminals) so they fill the zone",
                    "fill_cell_sized",
                    "Ask a terminal for a height that is already a whole number of "
                    "character rows, so it cannot round down and leave a strip of "
                    "desktop above the panel.")
        self._combo(grid, 7, "Frame of desktop around the grid", "edge_gap",
                    [("full", "As thick as the gap between two zones"),
                     ("half", "Half that - like FancyZones")])
        self._combo(grid, 8, "A browser tab torn out lands in the zone it was "
                            "dropped on", "snap_torn_off_tabs",
                    [("always", "Always - no key held"),
                     ("trigger", "Only while the drag trigger is held"),
                     ("off", "Never - leave it where the browser put it")],
                    "Tearing a tab out creates its window mid-drag (Chromium) or as "
                    "you release (Firefox), so no window is dragged and no overlay "
                    "appears. If the gesture ended over a zone, the new window goes "
                    "there. Chromium cancels its own drag when you press a key "
                    "halfway through, so holding the trigger is not an option there.")

    def _build_keys(self, parent: Gtk.Box) -> None:
        grid = self._frame(
            parent, "Keyboard shortcuts",
            "Click a binding and press the combination you want. Esc cancels. "
            "A shortcut already owned by another program is reported below once "
            "you save - the daemon is the only one who can tell.")        # Modifier-only prefix for the zone number keys: recording makes no sense
        # when there is no key to press.
        self.prefix_checks: dict[str, Gtk.CheckButton] = {}
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for name, _bit in MOD_LABELS:
            cb = Gtk.CheckButton(label=name)
            cb.connect("toggled", self._on_prefix)
            box.pack_start(cb, False, False, 0)
            self.prefix_checks[name] = cb
        self._labelled(grid, 0, "Zone keys (1-9) prefix", box,
                       "Press this prefix with a number to snap the focused "
                       "window into that zone.")
        row = 1
        for action, what in BINDINGS.items():
            btn = BindButton(action, "", self._on_pick, self._reserved)
            self.binds[action] = btn
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            line.pack_start(btn, False, False, 0)
            back = Gtk.Button(label="↺")
            back.set_tooltip_text(f"Restore the default for “{what}”")
            back.connect("clicked", self._reset_one, action)
            line.pack_start(back, False, False, 0)
            self._labelled(grid, row, what, line)
            row += 1
        self.daemon_label = Gtk.Label(xalign=0, use_markup=True, wrap=True)
        grid.attach(self.daemon_label, 0, row, 2, 1)

    def _build_reset(self, parent: Gtk.Box) -> None:
        grid = self._frame(
            parent, "Restore defaults",
            "Nothing is written until you save; a running daemon picks the file "
            "up within two seconds of that.")
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for text, fn in (
            ("Behaviour", self.reset_behaviour),
            ("Shortcuts", self.reset_shortcuts),
            ("Everything", self.reset_all),
        ):
            btn = Gtk.Button(label=text)
            btn.connect("clicked", lambda _w, f=fn: f())
            line.pack_start(btn, False, False, 0)
        grid.attach(line, 0, 0, 2, 1)
        self.notice = Gtk.Label(xalign=0, use_markup=True, wrap=True)
        grid.attach(self.notice, 0, 1, 2, 1)

    def _build_footer(self, parent: Gtk.Box) -> None:
        """A quiet version stamp.

        The control panel should be able to say which version of itself it is
        without anyone opening a terminal - bug reports start with "what do you
        see", and the first thing to establish is what *is* seen. Dim and small
        on purpose: it is an answer to a question, not a headline.
        """
        foot = Gtk.Label(xalign=1, use_markup=True)
        foot.set_markup(f"<small>{APP_NAME} {__version__}</small>")
        foot.get_style_context().add_class("dim-label")
        foot.set_margin_top(8)
        self.version_label = foot
        parent.pack_start(foot, False, False, 0)

    # ------------------------------------------------------------------ syncing
    def sync(self) -> None:
        """Push cfg.settings into every widget (on open, and after a reset)."""
        self._syncing = True
        s = self.cfg.settings
        for key in ("show_overlay_on_drag", "show_zone_numbers", "dim_others",
                    "zone_spanning", "fill_cell_sized", "zone_cycle"):
            getattr(self, f"w_{key}").set_active(bool(getattr(s, key)))
        self._set_combo("trigger", s.trigger)
        self._set_combo("swap_modifier", s.swap_modifier)
        self._set_combo("edge_gap", s.edge_gap)
        self._set_combo("snap_torn_off_tabs", s.snap_torn_off_tabs)
        self.w_span_tolerance_px.set_value(int(s.span_tolerance_px))
        for value, radio in self.radios.items():
            if s.swap_on_drop == value:
                radio.set_active(True)
        chosen = prefix_names(str(s.hotkeys.get("zone_prefix", "")))
        for name, _bit in MOD_LABELS:
            self.prefix_checks[name].set_active(name in chosen)
        for action, btn in self.binds.items():
            btn.set_spec(str(s.hotkeys.get(action) or ""))
        self._syncing = False
        self._update_dependents()

    def _set_combo(self, key: str, value: str) -> None:
        combo = getattr(self, f"w_{key}")
        values = getattr(combo, "values", [])
        if value in values:
            combo.set_active(values.index(value))

    def _update_dependents(self) -> None:
        """Sensitivity and warnings that follow from other choices."""
        s = self.cfg.settings
        self.w_span_tolerance_px.set_sensitive(bool(s.zone_spanning))
        self.w_swap_modifier.set_sensitive(s.swap_on_drop == "modifier")
        for action in ("cycle_stack", "cycle_stack_back"):
            self.binds[action].set_sensitive(bool(s.zone_cycle))
        if s.swap_on_drop == "modifier" and s.swap_modifier == s.trigger \
                and s.trigger != "none":
            self._notice(f"{s.swap_modifier.upper()} is also the key that shows "
                         "the zones, so every drop onto an occupied zone would "
                         "swap.")
        else:
            self._notice("")

    def _notice(self, markup: str) -> None:
        self.notice.set_markup(
            f"<span foreground='#c47b18'>{markup}</span>" if markup else "")

    # ----------------------------------------------------------------- callbacks
    def _changed(self) -> None:
        if not self._syncing:
            self.on_change()

    def _commit(self, key: str, value) -> None:
        """Write one setting and re-run the validation the CLI applies."""
        setattr(self.cfg.settings, key, value)
        self.cfg.settings = Settings.from_json(self.cfg.settings.to_json())
        self._changed()
        self._update_dependents()

    def _on_setting(self, _widget, key: str, cast) -> None:
        if self._syncing:
            return
        self._commit(key, cast(getattr(self, f"w_{key}").get_active()))

    def _on_combo(self, combo, key: str) -> None:
        if self._syncing:
            return
        values = getattr(combo, "values", [])
        idx = combo.get_active()
        if 0 <= idx < len(values):
            self._commit(key, values[idx])

    def _on_spin(self, spin, key: str) -> None:
        if self._syncing:
            return
        self._commit(key, int(spin.get_value()))

    def _on_radio(self, radio, key: str, value: str) -> None:
        if self._syncing or not radio.get_active():
            return
        self._commit(key, value)

    def _reserved(self) -> dict[str, str]:
        """Every spec already spoken for, so a clash is refused while recording."""
        s = self.cfg.settings
        out: dict[str, str] = {}
        prefix = str(s.hotkeys.get("zone_prefix", "<Super><Alt>"))
        for digit in range(1, 10):
            out[f"{prefix}{digit}"] = f"snap to zone {digit}"
        for action, what in BINDINGS.items():
            spec = str(s.hotkeys.get(action) or "")
            if spec:
                out[spec] = what
        return out

    def _on_pick(self, action: str, spec: str) -> None:
        hk = dict(self.cfg.settings.hotkeys)
        hk[action] = spec
        self.cfg.settings.hotkeys = hk
        self._changed()
        self.refresh_status()

    def _on_prefix(self, *_a) -> None:
        if self._syncing:
            return
        chosen = [f"<{name}>" for name, _b in MOD_LABELS
                  if self.prefix_checks[name].get_active()]
        if not chosen:
            # Grabbing the number row with no modifiers would take those digits
            # from every application on the desktop. Never write that.
            self._notice("The zone keys need at least one modifier.")
            return
        hk = dict(self.cfg.settings.hotkeys)
        hk["zone_prefix"] = "".join(chosen)
        self.cfg.settings.hotkeys = hk
        self._changed()

    def _reset_one(self, _button, action: str) -> None:
        default = Settings.defaults().hotkeys.get(action, "")
        hk = dict(self.cfg.settings.hotkeys)
        hk[action] = default
        self.cfg.settings.hotkeys = hk
        self.binds[action].set_spec(default)
        self._changed()

    # ------------------------------------------------------------------- reset
    def reset_behaviour(self) -> None:
        """Every behaviour setting back to default; shortcuts and colours stay."""
        fresh = Settings.defaults().to_json()
        merged = self.cfg.settings.to_json()
        for key in merged:
            if key in ("hotkeys", "colors"):
                continue
            merged[key] = fresh[key]
        self.cfg.settings = Settings.from_json(merged)
        self.sync()
        self._changed()

    def reset_shortcuts(self) -> None:
        self.cfg.settings.hotkeys = dict(Settings.defaults().hotkeys)
        self.sync()
        self._changed()

    def reset_all(self) -> None:
        """Defaults across the board, with a confirmation before it happens."""
        confirm = Gtk.MessageDialog(
            transient_for=self.get_toplevel(), modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType_YES_NO, text="Restore every setting?")
        confirm.format_secondary_text(
            "Behaviour and shortcuts go back to what ships with fancy-pants. "
            "Zone layouts are not touched. Nothing is written until you save.")
        answer = confirm.run()
        confirm.destroy()
        if answer != Gtk.ResponseType.YES:
            return
        self.cfg.settings = Settings.defaults()
        self.sync()
        self._changed()

    # ------------------------------------------------------------------ status
    def _set_status(self, text: str, bad: bool = False) -> None:
        colour = "#b3261e" if bad else "#5c6b72"
        # The text carries notes from the daemon's status file, so it goes through
        # markup escaping: a "&" in a path would otherwise blank the label.
        safe = GLib.markup_escape_text(text)
        self.daemon_label.set_markup(f"<small><span foreground='{colour}'>"
                                     f"{safe}</span></small>")

    def refresh_status(self) -> None:
        """Show what the running daemon made of these bindings."""
        for btn in self.binds.values():
            btn.warn("")                      # repaint without a warning
        status = self._status_reader()
        if not status:
            self._set_status("no daemon has reported yet - these bindings apply "
                             "when it next starts")
            return
        if not status.get("running") or not pid_alive(status.get("pid")):
            # The file outlives the process, so trust the pid, not the claim.
            self._set_status("the daemon is not running - start it with "
                             "`fancy-pants run`, these bindings apply when it does")
            return
        if not status.get("hotkeys_on", True):
            self._set_status("keyboard snapping is switched off "
                             "(settings: enable_hotkeys) - nothing is bound")
            return
        failed = {row.get("action"): row.get("note", "")
                  for row in status.get("bindings", [])
                  if row.get("note") or not row.get("ok")}
        for action, note in failed.items():
            btn = self.binds.get(action)
            if btn:
                btn.warn(note or "not installed")
        problems = [n for n in failed.values() if n]
        problems += [str(n) for n in status.get("zone_key_failures", [])]
        if problems:
            # One line, so it has to stay readable: name the first few and count
            # the rest rather than scrolling the label off the window.
            shown = "; ".join(problems[:3])
            more = f" (+{len(problems) - 3} more)" if len(problems) > 3 else ""
            self._set_status(f"daemon: {len(problems)} shortcut(s) not fully "
                             f"bound - {shown}{more}", bad=True)
        else:
            self._set_status("daemon: every binding is live")

    @property
    def capturing(self) -> bool:
        """True while a BindButton is waiting for the user to press a combo."""
        return any(btn.capturing for btn in self.binds.values())
