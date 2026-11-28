"""Zone overlay painting.

One borderless, click-through, always-on-top window per display. It is only
mapped while a drag is in progress, so at rest the app draws nothing and costs
nothing.

Two things make this work under a reparenting WM:

* an **empty input shape** - the overlay never receives pointer events, so the
  WM's drag grab keeps working and drops land on the real window underneath;
* an RGBA visual with ``app_paintable``, so the dimming and zone fills composite
  over whatever is already on screen.
"""

from __future__ import annotations

import math

import cairo

from ._gi import Gdk, GLib, Gtk, Pango, PangoCairo
from .display import Monitor
from .geometry import Rect, bounding_box


def _rgb(hex_str: str) -> tuple[float, float, float]:
    s = hex_str.lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    n = int(s, 16)
    return ((n >> 16 & 255) / 255.0, (n >> 8 & 255) / 255.0, (n & 255) / 255.0)


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def paint_backdrop(cr, colors: dict | None = None) -> None:
    """Dim whatever is underneath so zone outlines read clearly."""
    c = colors or {}
    fill = _rgb(c.get("fill", "#1b2a33"))
    cr.set_source_rgba(fill[0], fill[1], fill[2],
                       float(c.get("backdrop_alpha", 0.18)))
    cr.paint()


def paint_zones(cr, zones: list[Rect], origin: tuple[int, int] = (0, 0),
                colors: dict | None = None, show_numbers: bool = True,
                highlight: int | None = None, span: tuple[int, ...] | None = None,
                dim_others: bool = True, focused: bool | None = None) -> None:
    """Draw a zone grid. One function because two features draw the same grid.

    The drag overlay shows these rectangles while a window is in the air; the
    identify flash shows them at rest so a layout can be seen without grabbing
    anything. Keeping the fills, radii and number chips in one place is what makes
    "the preview looked nothing like the drop" impossible to happen.

    ``zones`` are root-pixel rectangles and ``origin`` the top-left of the window
    being painted - both callers paint a whole display from its own ``(0, 0)``.
    """
    c = colors or {}
    ox, oy = origin
    accent = _rgb(c.get("accent", "#39d0c3"))
    fill = _rgb(c.get("fill", "#1b2a33"))
    stroke = _rgb(c.get("stroke", "#7ef0e4"))
    label_fg = _rgb(c.get("label", "#08151a"))
    if focused is None:
        focused = highlight is not None or span is not None

    for i, z in enumerate(zones):
        x, y = z.x - ox, z.y - oy
        active = i == highlight or (span is not None and i in span)
        r = 14.0 if active else 10.0
        alpha = float(c.get("active_fill_alpha", 0.62)) if active else float(
            c.get("fill_alpha", 0.42)
        )
        if dim_others and focused and not active:
            alpha *= 0.55

        _rounded_rect(cr, x + 2, y + 2, z.w - 4, z.h - 4, r)
        src = accent if active else fill
        cr.set_source_rgba(src[0], src[1], src[2], alpha)
        cr.fill_preserve()
        cr.set_line_width(4.0 if active else 2.0)
        cr.set_source_rgba(
            stroke[0], stroke[1], stroke[2],
            0.95 if active else (0.35 if dim_others and focused else 0.6),
        )
        cr.stroke()

        if show_numbers:
            paint_zone_number(cr, x, y, z, i + 1, active, accent, label_fg)


def paint_zone_number(cr, x, y, z: Rect, number: int, active: bool,
                      accent, fg) -> None:
    """The number a hotkey takes this zone - centred in it."""
    box = 62 if active else 48
    cx, cy = x + z.w / 2, y + z.h / 2
    _rounded_rect(cr, cx - box / 2, cy - box / 2, box, box, box / 3)
    cr.set_source_rgba(accent[0], accent[1], accent[2], 0.95 if active else 0.55)
    cr.fill()
    layout = PangoCairo.create_layout(cr)
    layout.set_text(str(number), -1)
    desc = Pango.FontDescription()
    desc.set_weight(Pango.Weight.BOLD)
    desc.set_absolute_size((box * 0.52) * Pango.SCALE)
    layout.set_font_description(desc)
    _ink, logical = layout.get_pixel_extents()
    cr.set_source_rgba(fg[0], fg[1], fg[2], 1.0)
    cr.move_to(cx - logical.width / 2, cy - logical.height / 2)
    PangoCairo.show_layout(cr, layout)


class ZoneOverlay(Gtk.Window):
    """Overlay for a single display.

    Built as a GTK ``POPUP``, which is an **override-redirect** window: the WM
    never touches it. That matters - with a normal toplevel, Muffin applied its
    frame gravity and shifted the overlay 40 px up (the invisible border), so
    every zone painted in the wrong place. A POPUP lands exactly where we ask
    and is raised explicitly on each update.
    """

    def __init__(self, monitor: Monitor, colors: dict, show_numbers: bool = True,
                 dim_others: bool = True, layer: str = "popup", xwin=None):
        super().__init__(
            type=Gtk.WindowType.POPUP if layer == "popup" else Gtk.WindowType.TOPLEVEL
        )
        self.monitor = monitor
        self.colors = colors
        self.show_numbers = show_numbers
        self.dim_others = dim_others
        self.layer = layer
        #: Our own X connection, used to force override_redirect. GTK's POPUP is
        #: supposed to be override-redirect but on this stack it sometimes maps
        #: as an ordinary managed window, and then Muffin applies its frame
        #: gravity and shifts the overlay up by the invisible border (40 px),
        #: which puts every zone in the wrong place. Setting the attribute
        #: ourselves before mapping removes the WM from the equation entirely.
        self.xwin = xwin

        self.zones: list[Rect] = []
        self.highlight: int | None = None
        self.span: tuple[int, ...] | None = None
        self.window_title_hint = ""

        self.set_decorated(False)
        self.set_resizable(False)
        self.set_accept_focus(False)
        self.set_app_paintable(True)
        if layer != "popup":
            # Only meaningful for a managed window; a POPUP is unmanaged.
            self.set_skip_taskbar_hint(True)
            self.set_skip_pager_hint(True)
            self.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
            self.set_keep_above(True)

        visual = self.screen_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.connect("draw", self._on_draw)

    # ------------------------------------------------------------------ setup
    @staticmethod
    def screen_rgba_visual():
        screen = Gdk.Screen.get_default()
        if screen is None:
            return None
        rgba = screen.get_rgba_visual()
        return rgba

    def apply_geometry(self) -> None:
        g = self.monitor.geom
        self.set_size_request(g.w, g.h)
        self.move(g.x, g.y)
        gw = self.get_window()
        if gw is not None:
            gw.move_resize(g.x, g.y, g.w, g.h)
        self._x_force_geometry()

    def _overlay_xid(self) -> int | None:
        gw = self.get_window()
        return int(gw.get_xid()) if gw is not None else None

    def _x_force_geometry(self) -> None:
        """Place the window exactly, through our own X connection."""
        if self.xwin is None:
            return
        xid = self._overlay_xid()
        if xid is None:
            return
        g = self.monitor.geom
        try:
            self.xwin.win(xid).configure(
                x=g.x, y=g.y, width=g.w, height=g.h, border_width=0
            )
            self.xwin.flush()
        except Exception:
            pass    # GTK's own placement is still approximately right

    def _map_unmanaged(self) -> None:
        """Realize, opt out of window-manager control, then map.

        Order matters: override_redirect must be set *before* the map, or Muffin
        has already placed the window by the time it takes effect.
        """
        if not self.get_realized():
            self.realize()
        xid = self._overlay_xid()
        if self.xwin is not None and xid is not None:
            try:
                self.xwin.win(xid).change_attributes(override_redirect=True)
                self.xwin.flush()
            except Exception:
                pass
        self.show()

    def _make_click_through(self) -> None:
        """Empty input shape: pointer events fall through to real windows."""
        try:
            self.input_shape_combine_region(cairo.Region())
        except Exception:
            pass

    # ------------------------------------------------------------------ state
    def present_zones(self, zones: list[Rect], highlight: int | None,
                      label: str = "", span: tuple[int, ...] | None = None,
                      swap: bool = False) -> None:
        self.zones = zones
        self.highlight = highlight
        #: Two indices when the pointer is on their shared border.
        self.span = span
        #: Releasing now would swap with the zone's occupant, not stack on it.
        self.swap = swap
        self.window_title_hint = label
        if not self.get_visible():
            self._map_unmanaged()
            self.apply_geometry()
            self._make_click_through()
            if self.layer != "popup":
                self.set_keep_above(True)
        gw = self.get_window()
        if gw is not None:
            if self.layer == "popup":
                # An explicit move keeps it exactly on the display after any
                # restacking; POPUP windows are placed by us, not the WM.
                gw.move(self.monitor.geom.x, self.monitor.geom.y)
            gw.raise_()  # stay above the window being dragged
        self._x_force_geometry()
        self.queue_draw()

    def hide_overlay(self) -> None:
        if self.get_visible():
            self.hide()

    # ------------------------------------------------------------------ paint
    def _on_draw(self, _widget, cr) -> bool:
        g = self.monitor.geom
        # Something is targeted when a zone or a spanned group is lit.
        focused = self.highlight is not None or self.span is not None
        paint_backdrop(cr, self.colors)
        paint_zones(cr, self.zones, (g.x, g.y), self.colors, self.show_numbers,
                    self.highlight, self.span, self.dim_others, focused)

        if self.span is not None:
            self._draw_span_outline(cr, g)

        if self.swap:
            self._draw_swap_hint(cr, g)

        if self.window_title_hint and focused:
            self._draw_caption(cr, g)
        return False

    def _target_rect(self, g: Rect) -> Rect | None:
        """The area a release would fill, in overlay-local coordinates."""
        picked = []
        if self.span is not None:
            picked = [self.zones[i] for i in self.span if 0 <= i < len(self.zones)]
        elif self.highlight is not None and 0 <= self.highlight < len(self.zones):
            picked = [self.zones[self.highlight]]
        if not picked:
            return None
        u = bounding_box(picked)
        return Rect(u.x - g.x, u.y - g.y, u.w, u.h)

    def _draw_swap_hint(self, cr, g: Rect) -> None:
        """Mark that the drop exchanges windows rather than stacking them.

        Amber, and deliberately loud: swapping moves a window the user is *not*
        holding, so it must never be a surprise after the button is released.
        """
        r = self._target_rect(g)
        if r is None:
            return
        amber = _rgb(self.colors.get("swap", "#f0b45e"))

        _rounded_rect(cr, r.x + 1, r.y + 1, r.w - 2, r.h - 2, 16.0)
        cr.set_line_width(5.0)
        cr.set_dash([14, 9])
        cr.set_source_rgba(amber[0], amber[1], amber[2], 0.95)
        cr.stroke()
        cr.set_dash([])

        box = 54
        cx, cy = r.x + r.w - box / 2 - 14, r.y + box / 2 + 14
        _rounded_rect(cr, cx - box / 2, cy - box / 2, box, box, box / 4)
        cr.set_source_rgba(amber[0], amber[1], amber[2], 0.95)
        cr.fill()
        layout = PangoCairo.create_layout(cr)
        layout.set_text("\u21c4", -1)          # ⇄
        desc = Pango.FontDescription()
        desc.set_weight(Pango.Weight.BOLD)
        desc.set_absolute_size((box * 0.56) * Pango.SCALE)
        layout.set_font_description(desc)
        _ink, logical = layout.get_pixel_extents()
        cr.set_source_rgb(0.12, 0.08, 0.02)
        cr.move_to(cx - logical.width / 2, cy - logical.height / 2)
        PangoCairo.show_layout(cr, layout)

    def _draw_span_outline(self, cr, g: Rect) -> None:
        """Outline the merged area so 'this drop takes all of these' is obvious.

        The outline goes around the bounding box rather than around each tile,
        because the bounding box is exactly what the engine places against - three
        or four tiles included.
        """
        picked = [self.zones[i] for i in self.span if 0 <= i < len(self.zones)]
        if len(picked) < 2:
            return
        u = bounding_box(picked)
        c = self.colors
        stroke = _rgb(c.get("stroke", "#7ef0e4"))
        _rounded_rect(cr, u.x - g.x + 1, u.y - g.y + 1, u.w - 2, u.h - 2, 18.0)
        cr.set_line_width(7.0)
        cr.set_source_rgba(stroke[0], stroke[1], stroke[2], 0.95)
        cr.stroke()

    def _draw_caption(self, cr, g: Rect) -> None:
        """Small chip naming the window that will be snapped."""
        text = self.window_title_hint
        if len(text) > 48:
            text = text[:47] + "…"
        layout = PangoCairo.create_layout(cr)
        layout.set_text(text, -1)
        desc = Pango.FontDescription()
        desc.set_absolute_size(20 * Pango.SCALE)
        layout.set_font_description(desc)
        _ink, logical = layout.get_pixel_extents()
        pad = 14
        w = logical.width + pad * 2
        h = logical.height + pad
        x = max(8.0, (g.w - w) / 2)
        y = 28.0
        accent = _rgb(self.colors.get("accent", "#39d0c3"))
        fill = _rgb(self.colors.get("fill", "#1b2a33"))
        _rounded_rect(cr, x, y, w, h, h / 2)
        cr.set_source_rgba(fill[0], fill[1], fill[2], 0.85)
        cr.fill()
        cr.set_line_width(2)
        cr.set_source_rgba(accent[0], accent[1], accent[2], 0.9)
        cr.stroke()
        cr.set_source_rgba(1, 1, 1, 0.95)
        cr.move_to(x + pad, y + (h - logical.height) / 2)
        PangoCairo.show_layout(cr, layout)


class OverlaySet:
    """Keeps one :class:`ZoneOverlay` alive per connected display."""

    def __init__(self, colors: dict, show_numbers: bool, dim_others: bool,
                 layer: str = "popup", xwin=None):
        self.overlays: dict[str, ZoneOverlay] = {}
        self.colors = colors
        self.show_numbers = show_numbers
        self.dim_others = dim_others
        self.layer = layer
        #: X connection used to force override_redirect and exact geometry.
        self.xwin = xwin
        self.active_key: str | None = None

    def get(self, monitor: Monitor) -> ZoneOverlay | None:
        ov = self.overlays.get(monitor.key)
        if ov is None:
            ov = ZoneOverlay(
                monitor, self.colors, self.show_numbers, self.dim_others,
                self.layer, xwin=self.xwin,
            )
            ov.set_default_size(monitor.geom.w, monitor.geom.h)
            self.overlays[monitor.key] = ov
        elif ov.monitor.geom != monitor.geom:
            ov.monitor = monitor
            ov.apply_geometry()
        return ov

    def show(self, monitor: Monitor, zones: list[Rect], highlight: int | None,
             label: str = "", span: tuple[int, ...] | None = None,
             swap: bool = False) -> None:
        if self.active_key and self.active_key != monitor.key:
            self.hide_all()
        self.active_key = monitor.key
        ov = self.get(monitor)
        if ov is not None:
            ov.present_zones(zones, highlight, label, span, swap)

    def hide_all(self) -> None:
        for ov in self.overlays.values():
            ov.hide_overlay()
        self.active_key = None

    def refresh_style(self, colors: dict, show_numbers: bool, dim_others: bool) -> None:
        self.colors = colors
        self.show_numbers = show_numbers
        self.dim_others = dim_others
        for ov in self.overlays.values():
            ov.colors = colors
            ov.show_numbers = show_numbers
            ov.dim_others = dim_others
            ov.queue_draw()

    def destroy(self) -> None:
        for ov in self.overlays.values():
            ov.destroy()
        self.overlays.clear()
