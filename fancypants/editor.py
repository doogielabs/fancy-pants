"""Graphical layout editor.

Run with ``fancy-pants editor`` (or press Super+Alt+Z while the daemon runs).

One tab per display. Zones are fractions of the display's work area, drawn to
fit; you create them by dragging on empty space and adjust them by dragging the
body or any edge/handle. Keyboard shortcuts exist because aligning a zone exactly
on a third of a 4K panel by hand is miserable.

    drag empty space      draw a new zone
    drag inside a zone    move it              drag an edge/corner  resize it
    click                 select               Shift+click          add to selection
    Delete                remove selection     Ctrl+D               duplicate
    Ctrl+A                select all           X                    split in two
    arrows                nudge 1 %            Shift+arrows         nudge 5 %
    = / -                 grow / shrink        R / C                arrange rows / columns
    G                     toggle gap           Ctrl+Z               undo
    I                     name every display on the screen itself
    Enter                 save and close       Esc                  quit without saving

Nothing is written until you save, so experimenting is free. The daemon watches
config.json and reloads it, so a save takes effect immediately.

The last tab, **Settings**, holds behaviour (gaps at the display edge, spanning,
stacking versus swapping), every keyboard shortcut - click one and press a new
combination - and the restore-defaults buttons. Its shortcuts are deliberately
kept away from the drawing tabs: while Settings is visible, the keys above do
nothing to your zones.
"""

from __future__ import annotations

import sys

from ._gi import Gdk, Gtk, Pango, PangoCairo

from . import APP_ID, APP_NAME
from .config import Config, Layout, config_path
from .defaults import seed, templates
from .display import Monitor, list_monitors
from .geometry import Rect, ZoneFrac, grid, resolve_zones
from .identify import Chip, badge_lines, close_all as close_badges, flash
from .installer import repo_root
from .settingspage import SettingsPage

MIN_FRACTION = 0.04      # smallest allowed zone
SNAP_PCT = 0.018         # snap-to-edge tolerance
HANDLE_PX = 13           # resize-handle grab radius on screen


def _rgb(hex_str: str) -> tuple[float, float, float]:
    s = hex_str.lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    n = int(s, 16)
    return ((n >> 16 & 255) / 255.0, (n >> 8 & 255) / 255.0, (n & 255) / 255.0)


ACCENT = _rgb("#39d0c3")

CURSOR_FOR_HANDLE = {
    0: "nw-resize", 1: "ne-resize", 2: "sw-resize", 3: "se-resize",
    4: "ns-resize", 5: "ns-resize", 6: "ew-resize", 7: "ew-resize",
}


class ZoneCanvas(Gtk.DrawingArea):
    """Editable zone canvas for one display."""

    def __init__(self, monitor: Monitor, base: Layout, on_change=None,
                 edge_full: bool = True):
        super().__init__()
        self.monitor = monitor
        self.name = base.name
        self.zones: list[ZoneFrac] = list(base.zones)
        self.gap_px = base.gap
        self.margin_px = base.margin
        self.workarea_only = base.workarea_only
        self.note = base.note
        #: Match the daemon's outer frame so the editor shows what you get.
        self.edge_full = edge_full

        self.selected: set[int] = set()
        self.undo_stack: list[list[ZoneFrac]] = []
        self.on_change = on_change

        # Drag state: ("new", fx, fy) | ("move", fx, fy, snapshot)
        #            | ("resize", index, handle, original)
        self._drag: tuple | None = None
        self._preview: tuple[float, float, float, float] | None = None
        self._scale = 0.25

        self.set_size_request(620, 460)
        self.set_can_focus(True)
        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_press)
        self.connect("button-release-event", self._on_release)
        self.connect("motion-notify-event", self._on_motion)

    # ------------------------------------------------------------- coordinate
    @property
    def reference(self) -> Rect:
        """Rect the zone fractions are relative to.

        Deliberately the same area the engine lays zones into - the work area (or
        the whole display) shrunk by the margin and by whatever the edge-gap
        setting takes off the outer frame. Anything else and what you draw here
        would not be what you get on screen.
        """
        base = self.monitor.work if self.workarea_only else self.monitor.geom
        inset = self.margin_px + ((self.gap_px + 1) // 2 if self.edge_full else 0)
        return base.inflate(-inset) if inset > 0 else base

    def paint_rect(self, z: ZoneFrac) -> Rect:
        """Where a zone is *drawn*: its cell minus half the gap on each side.

        The hit area stays the full cell, so grabbing a zone near its edge is
        forgiving; only the painting shows the seam.
        """
        r = self.to_screen(z)
        inset = round(self.gap_px * self._scale / 2.0)
        if inset < 1:
            return r
        return Rect(r.x + inset, r.y + inset,
                    max(2, r.w - 2 * inset), max(2, r.h - 2 * inset))

    def _fit(self) -> None:
        alloc = self.get_allocation()
        pad = 26
        aw = max(60, alloc.width - pad * 2)
        ah = max(60, alloc.height - pad * 2)
        self._scale = min(aw / self.monitor.geom.w, ah / self.monitor.geom.h)

    def _origin(self) -> tuple[float, float]:
        alloc = self.get_allocation()
        w = self.monitor.geom.w * self._scale
        h = self.monitor.geom.h * self._scale
        return (alloc.x + (alloc.width - w) / 2, alloc.y + (alloc.height - h) / 2)

    def to_screen(self, z: ZoneFrac) -> Rect:
        """Screen rect of a zone, placed inside the reference rect."""
        ox, oy = self._origin()
        g, ref = self.monitor.geom, self.reference
        rx, ry = ref.x - g.x, ref.y - g.y
        return Rect(
            int(ox + (rx + z.x * ref.w) * self._scale),
            int(oy + (ry + z.y * ref.h) * self._scale),
            max(3, int(z.w * ref.w * self._scale)),
            max(3, int(z.h * ref.h * self._scale)),
        )

    def to_frac(self, x: float, y: float) -> tuple[float, float]:
        ox, oy = self._origin()
        g, ref = self.monitor.geom, self.reference
        px = x - ox - (ref.x - g.x) * self._scale
        py = y - oy - (ref.y - g.y) * self._scale
        fx = px / max(1.0, ref.w * self._scale)
        fy = py / max(1.0, ref.h * self._scale)
        return (min(1.0, max(0.0, fx)), min(1.0, max(0.0, fy)))

    def _clamp(self, fx: float, fy: float) -> tuple[float, float]:
        """Snap to the edges, thirds, halves and neighbouring zone edges."""
        targets_x = {0.0, 0.25, 1 / 3, 0.5, 2 / 3, 0.75, 1.0}
        targets_y = set(targets_x)
        for z in self.zones:
            targets_x |= {z.x, z.x + z.w}
            targets_y |= {z.y, z.y + z.h}
        for t in sorted(targets_x):
            if abs(fx - t) < SNAP_PCT:
                fx = t
                break
        for t in sorted(targets_y):
            if abs(fy - t) < SNAP_PCT:
                fy = t
                break
        return (fx, fy)

    # --------------------------------------------------------------- painting
    def _on_draw(self, _widget, cr):
        self._fit()
        ox, oy = self._origin()
        g, ref = self.monitor.geom, self.reference
        dw, dh = g.w * self._scale, g.h * self._scale

        cr.set_source_rgb(0.105, 0.115, 0.13)
        cr.paint()

        # display outline
        cr.set_source_rgb(0.16, 0.18, 0.21)
        cr.rectangle(ox, oy, dw, dh)
        cr.fill()

        # work area shading (the part zones may fill)
        rx, ry = (ref.x - g.x) * self._scale, (ref.y - g.y) * self._scale
        rw, rh = ref.w * self._scale, ref.h * self._scale
        cr.set_source_rgba(1, 1, 1, 0.05)
        cr.rectangle(ox + rx, oy + ry, rw, rh)
        cr.fill()
        cr.set_line_width(1)
        cr.set_source_rgba(1, 1, 1, 0.25)
        cr.rectangle(ox + rx, oy + ry, rw, rh)
        cr.stroke()

        for i, z in enumerate(self.zones):
            r = self.paint_rect(z)
            sel = i in self.selected
            cr.set_source_rgba(ACCENT[0], ACCENT[1], ACCENT[2], 0.32 if sel else 0.15)
            cr.rectangle(r.x, r.y, r.w, r.h)
            cr.fill()
            cr.set_line_width(2.5 if sel else 1.5)
            cr.set_source_rgba(ACCENT[0], ACCENT[1], ACCENT[2], 0.95 if sel else 0.6)
            cr.rectangle(r.x, r.y, r.w, r.h)
            cr.stroke()

            text = f"{i + 1}" + (f"  {z.name}" if z.name else "")
            layout = self.create_pango_layout(text)
            layout.set_font_description(Pango.FontDescription("Sans Bold 11"))
            cr.set_source_rgba(1, 1, 1, 0.92)
            cr.move_to(r.x + 7, r.y + 5)
            PangoCairo.show_layout(cr, layout)

            if sel:
                for hx, hy in self._handles(r):
                    cr.set_source_rgb(1, 1, 1)
                    cr.arc(hx, hy, 4.5, 0, 2 * 3.14159)
                    cr.fill()

        if self._preview:
            fx, fy, fw, fh = self._preview
            r = self.paint_rect(ZoneFrac(fx, fy, fw, fh))
            cr.set_source_rgba(ACCENT[0], ACCENT[1], ACCENT[2], 0.25)
            cr.rectangle(r.x, r.y, r.w, r.h)
            cr.fill()
            cr.set_line_width(2)
            cr.set_dash([6, 4])
            cr.rectangle(r.x, r.y, r.w, r.h)
            cr.stroke()
            cr.set_dash([])

        layout = self.create_pango_layout(
            f"{self.monitor.label}   zones are {int(self._scale * 100)}% of display"
        )
        layout.set_font_description(Pango.FontDescription("Sans 9"))
        cr.set_source_rgba(1, 1, 1, 0.55)
        cr.move_to(ox, oy + dh + 6)
        PangoCairo.show_layout(cr, layout)
        return False

    @staticmethod
    def _handles(r: Rect) -> list[tuple[float, float]]:
        return [
            (r.x, r.y), (r.right, r.y), (r.x, r.bottom), (r.right, r.bottom),
            ((r.x + r.right) / 2, r.y), ((r.x + r.right) / 2, r.bottom),
            (r.x, (r.y + r.bottom) / 2), (r.right, (r.y + r.bottom) / 2),
        ]

    # ---------------------------------------------------------------- hit test
    def _hit(self, x: float, y: float) -> tuple:
        for i in sorted(self.selected, reverse=True):
            r = self.to_screen(self.zones[i])
            for h, (hx, hy) in enumerate(self._handles(r)):
                if abs(x - hx) <= HANDLE_PX and abs(y - hy) <= HANDLE_PX:
                    return ("handle", i, h)
        for i in range(len(self.zones) - 1, -1, -1):
            if self.to_screen(self.zones[i]).contains(int(x), int(y)):
                return ("zone", i)
        return ("new",)

    # ------------------------------------------------------------------ events
    def _on_press(self, _w, ev):
        self.grab_focus()
        fx, fy = self.to_frac(ev.x, ev.y)
        hit = self._hit(ev.x, ev.y)
        if hit[0] == "new":
            self.push_undo()
            self.selected = set()
            self._drag = ("new", fx, fy)
            self._preview = (fx, fy, 0.0, 0.0)
        elif hit[0] == "zone":
            i = hit[1]
            if ev.state & Gdk.ModifierType.SHIFT_MASK:
                self.selected ^= {i}
            elif i not in self.selected:
                self.selected = {i}
            self.push_undo()
            snapshot = {k: self.zones[k] for k in self.selected}
            self._drag = ("move", fx, fy, snapshot)
        else:
            _, i, h = hit
            self.push_undo()
            self._drag = ("resize", i, h, self.zones[i])
        self._set_cursor(ev)
        self.queue_draw()
        return True

    def _on_motion(self, _w, ev):
        if self._drag is None:
            self._set_cursor(ev)
            return False
        fx, fy = self.to_frac(ev.x, ev.y)
        kind = self._drag[0]
        if kind == "new":
            x0, y0 = self._drag[1], self._drag[2]
            x1, y1 = self._clamp(fx, fy)
            self._preview = (min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        elif kind == "move":
            ox, oy, snapshot = self._drag[1], self._drag[2], self._drag[3]
            dx, dy = fx - ox, fy - oy
            for i, z in snapshot.items():
                nx = min(1.0 - z.w, max(0.0, z.x + dx))
                ny = min(1.0 - z.h, max(0.0, z.y + dy))
                self.zones[i] = ZoneFrac(nx, ny, z.w, z.h, z.name)
        elif kind == "resize":
            i, h, orig = self._drag[1], self._drag[2], self._drag[3]
            cx, cy = self._clamp(fx, fy)
            x0, y0 = orig.x, orig.y
            x1, y1 = orig.x + orig.w, orig.y + orig.h
            if h in (0, 4, 6):
                x0 = min(cx, x1 - MIN_FRACTION)
            if h in (1, 4, 7):
                x1 = max(cx, x0 + MIN_FRACTION)
            if h in (0, 2, 4):
                y0 = min(cy, y1 - MIN_FRACTION)
            if h in (1, 3, 5):
                y1 = max(cy, y0 + MIN_FRACTION)
            if h == 5:
                y1 = max(cy, y0 + MIN_FRACTION)
            self.zones[i] = ZoneFrac(x0, y0, x1 - x0, y1 - y0, orig.name)
        self.queue_draw()
        return True

    def _on_release(self, _w, ev):
        if self._drag is None:
            return False
        if self._drag[0] == "new":
            x0, y0 = self._drag[1], self._drag[2]
            x1, y1 = self._clamp(*self.to_frac(ev.x, ev.y))
            w, h = abs(x1 - x0), abs(y1 - y0)
            if w >= MIN_FRACTION and h >= MIN_FRACTION:
                self.zones.append(ZoneFrac(min(x0, x1), min(y0, y1), w, h))
                self.selected = {len(self.zones) - 1}
        self._preview = None
        self._drag = None
        self.notify_change()
        self.queue_draw()
        return True

    def _set_cursor(self, ev) -> None:
        win = self.get_window()
        if win is None:
            return
        hit = self._hit(ev.x, ev.y)
        name = "crosshair"
        if hit[0] == "handle":
            name = CURSOR_FOR_HANDLE[hit[2]]
        elif hit[0] == "zone":
            name = "move"
        win.set_cursor(Gdk.Cursor.new_from_name(self.get_display(), name))

    # -------------------------------------------------------------- operations
    def push_undo(self) -> None:
        self.undo_stack.append(list(self.zones))
        if len(self.undo_stack) > 80:
            self.undo_stack.pop(0)

    def undo(self) -> None:
        if self.undo_stack:
            self.zones = self.undo_stack.pop()
            self.selected = {i for i in self.selected if i < len(self.zones)}
            self.notify_change()
            self.queue_draw()

    def delete_selected(self) -> None:
        if not self.selected:
            return
        self.push_undo()
        self.zones = [z for i, z in enumerate(self.zones) if i not in self.selected]
        self.selected = set()
        self.notify_change()
        self.queue_draw()

    def duplicate_selected(self) -> None:
        if not self.selected:
            return
        self.push_undo()
        for i in sorted(self.selected):
            z = self.zones[i]
            self.zones.append(ZoneFrac(
                min(1 - z.w, z.x + 0.05), min(1 - z.h, z.y + 0.05), z.w, z.h, z.name
            ))
        self.selected = {len(self.zones) - 1}
        self.notify_change()
        self.queue_draw()

    def select_all(self) -> None:
        self.selected = set(range(len(self.zones)))
        self.queue_draw()

    def split_selected(self) -> None:
        """Cut each selected zone in half along its longer axis."""
        if not self.selected:
            return
        self.push_undo()
        out: list[ZoneFrac] = []
        for i, z in enumerate(self.zones):
            if i in self.selected:
                if z.w >= z.h:
                    out += [ZoneFrac(z.x, z.y, z.w / 2, z.h, z.name),
                            ZoneFrac(z.x + z.w / 2, z.y, z.w / 2, z.h)]
                else:
                    out += [ZoneFrac(z.x, z.y, z.w, z.h / 2, z.name),
                            ZoneFrac(z.x, z.y + z.h / 2, z.w, z.h / 2)]
            else:
                out.append(z)
        self.zones = out
        self.selected = set()
        self.notify_change()
        self.queue_draw()

    def arrange(self, horizontal: bool) -> None:
        """Stack the selection into equal rows or columns inside its own bounds."""
        if len(self.selected) < 2:
            return
        self.push_undo()
        sel = [self.zones[i] for i in sorted(self.selected)]
        x0 = min(z.x for z in sel)
        y0 = min(z.y for z in sel)
        x1 = max(z.x + z.w for z in sel)
        y1 = max(z.y + z.h for z in sel)
        n = len(sel)
        keep = {i: z for i, z in enumerate(self.zones) if i not in self.selected}
        rebuilt: list[ZoneFrac | None] = [None] * len(self.zones)
        for i, z in keep.items():
            rebuilt[i] = z
        slots = []
        for k in range(n):
            if horizontal:
                slots.append(ZoneFrac(x0, y0 + k * (y1 - y0) / n, x1 - x0, (y1 - y0) / n))
            else:
                slots.append(ZoneFrac(x0 + k * (x1 - x0) / n, y0, (x1 - x0) / n, y1 - y0))
        idx = sorted(self.selected)
        for pos, i in enumerate(idx):
            rebuilt[i] = slots[pos]
        self.zones = [z for z in rebuilt if z is not None]
        self.selected = set()
        self.notify_change()
        self.queue_draw()

    def nudge(self, dx: float, dy: float) -> None:
        if not self.selected:
            return
        self.push_undo()
        for i in self.selected:
            z = self.zones[i]
            self.zones[i] = ZoneFrac(
                min(1 - z.w, max(0.0, z.x + dx)),
                min(1 - z.h, max(0.0, z.y + dy)),
                z.w, z.h, z.name,
            )
        self.notify_change()
        self.queue_draw()

    def grow(self, factor: float) -> None:
        if not self.selected:
            return
        self.push_undo()
        for i in self.selected:
            z = self.zones[i]
            w = min(1.0, max(MIN_FRACTION, z.w * factor))
            h = min(1.0, max(MIN_FRACTION, z.h * factor))
            self.zones[i] = ZoneFrac(
                min(1 - w, max(0.0, z.x)), min(1 - h, max(0.0, z.y)), w, h, z.name
            )
        self.notify_change()
        self.queue_draw()

    def apply_grid(self, cols: int, rows: int) -> None:
        self.push_undo()
        self.zones = grid(cols, rows)
        self.selected = set()
        self.notify_change()
        self.queue_draw()

    def clear_zones(self) -> None:
        self.push_undo()
        self.zones = []
        self.selected = set()
        self.notify_change()
        self.queue_draw()

    def build_layout(self) -> Layout:
        return Layout(
            name=self.name, zones=list(self.zones), gap=self.gap_px,
            margin=self.margin_px, workarea_only=self.workarea_only, note=self.note,
        )

    def notify_change(self) -> None:
        if self.on_change:
            self.on_change(self)


class EditorWindow(Gtk.Window):
    def __init__(self, cfg: Config):
        super().__init__(title=f"{APP_NAME} - layout editor")
        self.cfg = cfg
        # GTK fires "switch-page" and SpinButton "value-changed" while we are
        # still constructing the window, so every callback bails out until the
        # last widget exists.
        self._ready = False
        self.monitors = list_monitors()
        if not self.monitors:
            raise SystemExit("fancy-pants editor: no displays found")
        seed(self.cfg, self.monitors)

        self.set_default_size(1100, 780)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(root)
        # Everything that only makes sense while drawing zones; hidden on the
        # Settings tab so its shortcuts cannot act on a layout you are not looking
        # at. Show it once, then refuse show_all(): no_show_all makes show_all()
        # skip this widget *entirely*, so calling it later would never bring the
        # bar back - and without the flag, win.show_all() would undo the hide.
        self.layout_chrome = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.layout_chrome.pack_start(self._build_toolbar(), False, False, 0)
        self.layout_chrome.pack_start(self._build_options(), False, False, 0)
        root.pack_start(self.layout_chrome, False, False, 0)
        self.layout_chrome.show_all()
        self.layout_chrome.set_no_show_all(True)

        self.notebook = Gtk.Notebook()
        self.notebook.connect("switch-page", self._on_page)
        root.pack_start(self.notebook, True, True, 0)

        self.canvases: dict[str, ZoneCanvas] = {}
        for m in self.monitors:
            canvas = ZoneCanvas(m, self._base_layout(m), on_change=self._mark_dirty,
                                edge_full=self.cfg.settings.edge_gap == "full")
            scrolled = Gtk.ScrolledWindow()
            scrolled.add(canvas)
            self.notebook.append_page(scrolled, Gtk.Label(label=m.name))
            self.canvases[m.key] = canvas

        # Behaviour, shortcuts and defaults live on their own tab: the display
        # tabs are for drawing zones and nothing else.
        self.settings_page = SettingsPage(self.cfg, on_change=self._mark_dirty)
        self.notebook.append_page(self.settings_page,
                                  Gtk.Label(label="Settings"))
        # Which tab is showing. Tracked by hand because GTK emits "switch-page"
        # *before* the change lands, so get_current_page() inside that handler -
        # and everywhere downstream of it - still reports the tab being left.
        self._page = 0
        #: Last display tab that was visible. Settings has no canvas of its own, so
        #: everything that still needs a target while it is showing uses this - and
        #: it has to start at 0, because the very first tab may be left without the
        #: switch-page handler ever having run.
        self._display_page = 0
        self._dirty = False

        self.status = Gtk.Label(xalign=0, margin=8)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.pack_start(self.status, True, True, 0)
        # Which display is which, answered on the display itself: the tab says
        # "DP-4", the panel in front of you does not. The zone preview rides along,
        # because "which one is DP-4" is usually followed by "and what is on it".
        self._button("Identify", self._identify_here, row,
                     "Name this display on the display itself and preview its "
                     "zones  (I)")
        self._button("Identify all", self._identify_all, row,
                     "Name every display at once, each with its own zones")
        root.pack_start(row, False, False, 0)
        self.connect("key-press-event", self._on_key)
        self.connect("delete-event", lambda *_a: (close_badges(), Gtk.main_quit(),
                                                  True)[1])
        self._ready = True
        self._sync_controls()
        self._refresh_status()

    @property
    def on_settings(self) -> bool:
        """Is the Settings tab the visible one?"""
        return self._page >= len(self.monitors)

    # ------------------------------------------------------------------ chrome
    def _button(self, label: str, fn, box: Gtk.Box, tip: str | None = None) -> None:
        btn = Gtk.Button(label=label)
        btn.set_tooltip_text(tip or label)
        btn.connect("clicked", lambda _w: fn())
        box.pack_start(btn, False, False, 0)

    def _build_toolbar(self) -> Gtk.Box:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, margin=8)
        self._button("2 x 2", lambda: self._canvas().apply_grid(2, 2), bar)
        self._button("3 x 2", lambda: self._canvas().apply_grid(3, 2), bar)
        self._button("2 x 3", lambda: self._canvas().apply_grid(2, 3), bar)
        self._button("1 x 4", lambda: self._canvas().apply_grid(1, 4), bar)
        bar.pack_start(Gtk.Separator(), False, False, 6)
        self._button("Rows", lambda: self._canvas().arrange(True), bar)
        self._button("Columns", lambda: self._canvas().arrange(False), bar)
        self._button("Split", lambda: self._canvas().split_selected(), bar)
        self._button("Duplicate", lambda: self._canvas().duplicate_selected(), bar)
        self._button("Delete", lambda: self._canvas().delete_selected(), bar)
        self._button("Clear", lambda: self._canvas().clear_zones(), bar)
        self._button("Undo", lambda: self._canvas().undo(), bar)
        self._button("Reset layout", self._reset_layout, bar)
        bar.pack_end(Gtk.Separator(), False, False, 6)
        save = Gtk.Button(label="Save")
        save.get_style_context().add_class("suggested-action")
        save.set_tooltip_text("Write config.json and close (Enter)")
        save.connect("clicked", lambda *_a: (self.save(), Gtk.main_quit()))
        bar.pack_end(save, False, False, 0)
        apply_btn = Gtk.Button(label="Apply")
        apply_btn.set_tooltip_text("Write config.json and keep editing; a running "
                                   "daemon reloads within two seconds")
        apply_btn.connect("clicked", lambda *_a: self.save())
        bar.pack_end(apply_btn, False, False, 0)
        return bar

    def _build_options(self) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10,
                      margin_start=10, margin_bottom=6)
        row.pack_start(Gtk.Label(label="Gap (px)"), False, False, 0)
        self.gap_spin = Gtk.SpinButton.new_with_range(0, 64, 1)
        self.gap_spin.connect("value-changed", self._on_gap)
        row.pack_start(self.gap_spin, False, False, 0)
        row.pack_start(Gtk.Label(label="Margin (px)"), False, False, 0)
        self.margin_spin = Gtk.SpinButton.new_with_range(0, 160, 1)
        self.margin_spin.connect("value-changed", self._on_margin)
        row.pack_start(self.margin_spin, False, False, 0)
        self.workarea_check = Gtk.CheckButton(label="Fit work area (skip panels)")
        self.workarea_check.connect("toggled", self._on_workarea)
        row.pack_start(self.workarea_check, False, False, 0)
        return row

    # ------------------------------------------------------------------ helpers
    def _canvas(self) -> ZoneCanvas:
        """The canvas the display tabs are editing.

        The Settings tab has no canvas of its own, so it keeps acting on the last
        display that was visible - which matters because its shortcuts are inert
        there anyway (see _on_key), but the toolbar buttons still need a target.
        """
        idx = self._display_page if self.on_settings else self._page
        return self.canvases[self.monitors[idx].key]

    def _on_page(self, _notebook, _page, index: int) -> None:
        if not self._ready:
            return          # GTK emits switch-page while pages are being added
        self._page = index              # see the note where it is initialised
        settings = index >= len(self.monitors)
        if not settings:
            self._display_page = index
            self.layout_chrome.show()
        else:
            self.layout_chrome.hide()
            self.settings_page.refresh_status()
        self._sync_controls()
        self._refresh_status()

    def _mark_dirty(self, _canvas=None) -> None:
        """Called by canvases (with themselves) and the settings page (without)."""
        self._dirty = True
        self._refresh_status()

    def _base_layout(self, monitor: Monitor) -> Layout:
        lay = self.cfg.layout_for(monitor.key)
        if lay is not None:
            return lay
        name = ("Portrait · 2 x 3 grid" if monitor.portrait
                else "Landscape · 3 x 2 grid")
        return Layout(name=f"{monitor.name} zones",
                      zones=list(templates().get(name, [])))

    def _sync_controls(self) -> None:
        if not self._ready:
            return
        c = self._canvas()
        self.gap_spin.set_value(c.gap_px)
        self.margin_spin.set_value(c.margin_px)
        self.workarea_check.set_active(c.workarea_only)

    def _refresh_status(self, _canvas=None) -> None:
        if not self._ready:
            return
        if self.on_settings:
            self.status.set_text(
                "settings  ·  nothing is written until you Apply or Save"
                f"  ·  {config_path()}"
                + ("  ·  unsaved changes" if self._dirty else "")
            )
            return
        c = self._canvas()
        selected = f"  ·  {len(c.selected)} selected" if c.selected else ""
        self.status.set_text(
            f"{c.monitor.name}: {len(c.zones)} zone(s){selected}"
            f"  ·  gap {c.gap_px}px  margin {c.margin_px}px"
            "  ·  drag to draw, edges to resize"
            + ("  ·  unsaved changes" if self._dirty else "")
            + f"  ·  Enter saves to {config_path()}"
        )

    # ------------------------------------------------------------------ actions
    def _identify_here(self) -> None:
        """Name the display this tab belongs to, on that display."""
        self._identify([self.monitors[self._display_page if self.on_settings
                                      else self._page]])

    def _identify_all(self) -> None:
        """Name every display at once - the quickest way to map profiles to glass."""
        self._identify(list(self.monitors))

    def _identify(self, monitors: list[Monitor]) -> None:
        """Flash a chip on each of ``monitors``, previewing that display's zones.

        The profile name is what the display is *assigned* in the config; the zones
        come from the canvas, so unsaved edits are what gets shown - if you are
        mid-redesign of DP-4's grid, the flash shows what you are looking at, not
        what was last saved. They are resolved by the same function a drop uses, so
        the preview cannot disagree with the snap.
        """
        chips = []
        for m in monitors:
            lay = self.cfg.layout_for(m.key)
            canvas = self.canvases.get(m.key)
            # The canvas is the truth while editing; it holds zones that were never
            # written out. With no tab for the display, the config is.
            fracs = canvas.zones if canvas else (lay.zones if lay else [])
            gap = canvas.gap_px if canvas else (lay.gap if lay else 0)
            margin = canvas.margin_px if canvas else (lay.margin if lay else 0)
            work = (canvas.workarea_only if canvas
                    else (lay.workarea_only if lay else True))
            zones = resolve_zones(fracs, m.work if work else m.geom, gap, margin,
                                  self.cfg.settings.edge_gap == "full")
            chips.append(Chip(m, badge_lines(m, lay.name if lay else None,
                                             len(zones)), zones))
        flash(chips, colors=self.cfg.settings.colors,
              show_numbers=self.cfg.settings.show_zone_numbers)
        self.status.set_text(
            f"identified {', '.join(m.name for m in monitors)}"
            "  ·  the preview shows this layout; the chip dismisses on click, or "
            "after a few seconds")

    def _on_gap(self, *_a) -> None:
        if not self._ready:
            return
        self._canvas().gap_px = int(self.gap_spin.get_value())
        self._canvas().queue_draw()
        self._refresh_status()

    def _on_margin(self, *_a) -> None:
        if not self._ready:
            return
        self._canvas().margin_px = int(self.margin_spin.get_value())
        self._canvas().queue_draw()
        self._refresh_status()

    def _on_workarea(self, *_a) -> None:
        if not self._ready:
            return
        self._canvas().workarea_only = self.workarea_check.get_active()
        self._canvas().queue_draw()
        self._refresh_status()

    def _reset_layout(self) -> None:
        """Back to the stock grid for this display - undoable like anything else."""
        c = self._canvas()
        name = ("Portrait · 2 x 3 grid" if c.monitor.portrait
                else "Landscape · 3 x 2 grid")
        zones = list(templates().get(name, []))
        if not zones:
            return
        c.push_undo()
        c.zones = zones
        c.selected.clear()
        c.queue_draw()
        self._mark_dirty()

    def save(self) -> int:
        for m in self.monitors:
            canvas = self.canvases[m.key]
            if not canvas.zones:
                continue          # never wipe a working layout by accident
            self.cfg.assign(m.key, canvas.build_layout())
        path = self.cfg.save()
        self._dirty = False
        if self._ready:
            self.status.set_text(f"saved to {path}  ·  a running daemon reloads "
                                 "within two seconds")
        return 0

    def _on_key(self, _w, ev) -> bool:
        if not self._ready:
            return False
        c = self._canvas()
        state = ev.state & Gtk.accelerator_get_default_mod_mask()
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        name = Gdk.keyval_name(ev.keyval) or ""

        # The Settings tab owns its keys: a recorder needs the raw keypress, and
        # none of the shortcuts below may touch zones the user is not looking at.
        if self.settings_page.capturing:
            return False
        if name == "Escape":
            Gtk.main_quit()
            return True
        if not ctrl and name.lower() == "i":
            # Which display is which - useful on the Settings tab too, where the
            # question is exactly "which screen does this profile belong to".
            self._identify_all()
            return True
        if self.on_settings:
            return False

        if ev.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.save()
            Gtk.main_quit()
            return True
        if ctrl and name.lower() == "z":
            c.undo()
            return True
        if ctrl and name.lower() == "a":
            c.select_all()
            return True
        if ctrl and name.lower() == "d":
            c.duplicate_selected()
            return True
        if ev.keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            c.delete_selected()
            return True
        if not ctrl and name.lower() == "g":
            self.gap_spin.set_value(0 if self.gap_spin.get_value() else 8)
            return True
        if not ctrl and name.lower() == "x":
            c.split_selected()
            return True
        if not ctrl and name.lower() == "r":
            c.arrange(True)
            return True
        if not ctrl and name.lower() == "c":
            c.arrange(False)
            return True
        if name in ("plus", "equal"):
            c.grow(1.1)
            return True
        if name in ("minus", "underscore"):
            c.grow(1 / 1.1)
            return True
        step = 0.05 if shift else 0.01
        deltas = {"Left": (-step, 0), "Right": (step, 0),
                  "Up": (0, -step), "Down": (0, step)}
        if name in deltas:
            c.nudge(*deltas[name])
            return True
        return False


def _use_app_icon() -> None:
    """Give this process's windows the app icon, installed or not.

    A taskbar shows whatever ``WM_CLASS`` resolves to through the icon theme, so a
    past ``install`` is normally enough. Running straight from a checkout was the gap:
    the window got the generic application icon, which is how "it works but looks like
    nothing" happens during a first run. Adding the checkout's own ``icons/`` tree to
    the theme's search path closes it, and the installed copy still wins because the
    theme picks the best size match rather than the first hit.
    """
    theme = Gtk.IconTheme.get_default()
    tree = repo_root() / "icons"
    if tree.is_dir() and str(tree) not in theme.get_search_path():
        theme.append_search_path(str(tree))
    Gtk.Window.set_default_icon_name(APP_ID)


def run_editor() -> int:
    _use_app_icon()
    win = EditorWindow(Config.load())
    win.show_all()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(run_editor())
