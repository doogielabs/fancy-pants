#!/usr/bin/env python3
"""Naming a display on the glass - and showing the grid it uses.

The editor has one tab per display and the tab is labelled with the connector name,
which tells you nothing useful about the panel in front of you: with three displays
and a profile assigned to each, "which one is HDMI-0?" can only be answered by
trial and error. ``flash()`` paints a chip in the middle of each display naming it,
giving its size and position, and stating which profile it uses - and, because the
answer people act on is usually "so *this* is the one with the wrong layout", it
previews that display's zones in the same colours a drag shows. For a few seconds,
then it is gone.

Built the way the drag overlay is: a GTK ``POPUP``, forced **override-redirect
before it maps**, so Muffin never touches it. A managed window here gets moved by
the frame gravity (see docs/platform-notes.md) and lands tens of pixels off where
asked, which matters more now that the window covers a whole display: zones drawn
against a shifted window are zones in the wrong place.

Unlike the drag overlay it *does* take input - clicking the chip should make it go
away - but only where the chip is, so the rest of the display stays clickable for
those few seconds. See :meth:`IdentifyBadge._click_only_the_chip`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import cairo

from ._gi import Gdk, GLib, Gtk, Pango, PangoCairo
from .display import Monitor
from .geometry import Rect
from .overlay import paint_backdrop, paint_zones


def _rgb(hex_str: str) -> tuple[float, float, float]:
    s = hex_str.lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    try:
        return (int(s[0:2], 16) / 255, int(s[2:4], 16) / 255, int(s[4:6], 16) / 255)
    except ValueError:
        return (0.22, 0.82, 0.76)


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def badge_lines(monitor: Monitor, profile: str | None = None,
                zone_count: int = 0) -> list[str]:
    """What the chip says, largest line first.

    Pure, and worth keeping that way: this is the part a test can check, and the
    part that has to be right - the geometry line is what tells a portrait panel on
    the left from a portrait panel on the right when both are named ``DP-*``.
    """
    g = monitor.geom
    name = monitor.name + (" · primary" if monitor.primary else "")
    lines = [name, f"{g.w}x{g.h} at {g.x},{g.y}"]
    lines.append(profile if profile else "no profile")
    if zone_count:
        lines[-1] += f"  ·  {zone_count} zones"
    return lines


def badge_rect(monitor: Monitor) -> Rect:
    """Where to paint the chip: centred on the display, sized off it.

    A fixed pixel size would be a postage stamp on a 4K panel and cover half of a
    small one, so the chip is a fraction of the display with sane bounds.
    """
    g = monitor.geom
    w = int(max(520, min(g.w * 0.42, 1200)))
    h = int(max(260, min(g.h * 0.30, 620)))
    w = min(w, g.w)
    h = min(h, g.h)
    return Rect(g.x + (g.w - w) // 2, g.y + (g.h - h) // 2, w, h)


@dataclass
class Chip:
    """One display's contribution to a flash.

    ``zones`` are root-pixel rectangles - resolved by the caller, because only the
    caller knows whether they should come from the saved config or from an editor
    canvas holding changes that have not been written yet.
    """

    monitor: Monitor
    lines: list[str]
    zones: list[Rect] = field(default_factory=list)


class IdentifyBadge(Gtk.Window):
    """The chip, and the zone preview behind it, over one display."""

    def __init__(self, monitor: Monitor, lines: list[str],
                 colors: dict | None = None, seconds: float = 3.0, xwin=None,
                 zones: list[Rect] | None = None, show_numbers: bool = True):
        super().__init__(type=Gtk.WindowType.POPUP)
        self.monitor = monitor
        self.lines = lines or [""]
        self.colors = colors or {}
        self.xwin = xwin
        #: The layout to preview behind the chip; empty paints just the chip.
        self.zones = list(zones or [])
        self.show_numbers = show_numbers
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_accept_focus(False)
        self.set_app_paintable(True)
        visual = self.screen_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.connect("draw", self._on_draw)
        # Click to dismiss. Possible at all because this window keeps an input
        # shape - the chip's own rectangle, unlike the click-through drag overlay.
        self.connect("button-press-event", lambda *_a: (self.destroy(), True)[1])
        self.connect("destroy", lambda *_a: _retire(self))
        if seconds > 0:
            GLib.timeout_add(int(seconds * 1000), self._expire)

    @staticmethod
    def screen_rgba_visual():
        screen = Gdk.Screen.get_default()
        return screen.get_rgba_visual() if screen is not None else None

    def _expire(self) -> bool:
        self.destroy()
        return False

    # ------------------------------------------------------------------ mapping
    def present_now(self) -> None:
        """Cover the display exactly, opt out of the WM, then map and raise.

        Order matters, and it is the order the drag overlay uses for the same
        reason: override_redirect has to be in place before the map, or Muffin has
        already managed the window by then.
        """
        g = self.monitor.geom
        self.set_size_request(g.w, g.h)
        if not self.get_realized():
            self.realize()
        xid = self._xid()
        if self.xwin is not None and xid is not None:
            try:
                self.xwin.win(xid).change_attributes(override_redirect=True)
                self.xwin.flush()
            except Exception:
                pass
        self.move(g.x, g.y)
        self.show()
        gw = self.get_window()
        if gw is not None:
            gw.move_resize(g.x, g.y, g.w, g.h)
            gw.raise_()
        if self.xwin is not None and xid is not None:
            try:
                self.xwin.win(xid).configure(x=g.x, y=g.y, width=g.w, height=g.h,
                                             border_width=0)
                self.xwin.flush()
            except Exception:
                pass    # GTK's own placement is still approximately right
        self._click_only_the_chip()

    def _click_only_the_chip(self) -> None:
        """Make every pixel outside the chip transparent to the pointer.

        The window covers a whole display, and unlike the drag overlay it takes
        input, because clicking the chip should dismiss the flash. Left alone that
        would mean three seconds during which nothing on the display can be
        clicked, so the input shape is cut down to the chip. If building the region
        fails the window goes fully click-through instead: a chip that cannot be
        dismissed by clicking it is a nuisance, a desktop that cannot be clicked is
        worse.
        """
        g, b = self.monitor.geom, badge_rect(self.monitor)
        try:
            self.input_shape_combine_region(cairo.Region(cairo.RectangleInt(
                b.x - g.x, b.y - g.y, b.w, b.h)))
        except Exception:
            try:
                self.input_shape_combine_region(cairo.Region())
            except Exception:
                pass

    def _xid(self) -> int | None:
        gw = self.get_window()
        return int(gw.get_xid()) if gw is not None else None

    # ------------------------------------------------------------------ painting
    def _on_draw(self, _widget, cr):
        alloc = self.get_allocation()
        # Fully transparent outside what we paint; SOURCE so an RGBA window does not
        # accumulate what was painted on the previous frame.
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        g = self.monitor.geom
        if self.zones:
            # The layout itself, in the overlay's own colours and with its own
            # numbers: this is the same picture a drag draws, which is the point of
            # showing it here - what you identify is what you would get.
            paint_backdrop(cr, self.colors)
            paint_zones(cr, self.zones, (g.x, g.y), self.colors, self.show_numbers)

        b = badge_rect(self.monitor)
        cr.save()
        cr.translate(b.x - g.x, b.y - g.y)
        self._paint_chip(cr, float(b.w), float(b.h))
        cr.restore()
        return False

    def _paint_chip(self, cr, w: float, h: float) -> None:
        """The chip at the current origin: box, then text laid out inside it."""
        c = self.colors
        fill = _rgb(c.get("fill", "#1b2a33"))
        stroke = _rgb(c.get("stroke", "#7ef0e4"))
        pad = max(6.0, min(w, h) * 0.05)
        _rounded_rect(cr, pad, pad, w - 2 * pad, h - 2 * pad, min(w, h) * 0.14)
        cr.set_source_rgba(fill[0], fill[1], fill[2], 0.94)
        cr.fill_preserve()
        cr.set_line_width(max(2.0, min(w, h) * 0.012))
        cr.set_source_rgba(stroke[0], stroke[1], stroke[2], 0.95)
        cr.stroke()

        # Text is laid out inside the chip, not beside it. A profile name like
        # "Portrait · 2 x 3 grid (DP-4) · 6 zones" is wider than a portrait panel's
        # chip, and unconstrained Pango happily runs past both edges - so give the
        # layout the chip's width, let it wrap, and shrink the type if the wrapped
        # block still will not fit.
        inset = pad + max(14.0, min(w, h) * 0.07)
        inner_w = max(60.0, w - 2 * inset)
        inner_h = max(60.0, h - 2 * inset)
        gap = h * 0.035

        def build(k: float) -> list:
            out = []
            for i, text in enumerate(self.lines):
                lay = PangoCairo.create_layout(cr)
                lay.set_text(text, -1)
                lay.set_width(int(inner_w * Pango.SCALE))
                lay.set_wrap(Pango.WrapMode.WORD_CHAR)
                lay.set_alignment(Pango.Alignment.CENTER)
                desc = Pango.FontDescription()
                desc.set_weight(Pango.Weight.BOLD if i == 0 else Pango.Weight.NORMAL)
                desc.set_absolute_size(
                    h * (0.17 if i == 0 else 0.082) * k * Pango.SCALE)
                lay.set_font_description(desc)
                out.append(lay)
            return out

        def height_of(items) -> float:
            return sum(l.get_pixel_extents()[1].height for l in items) \
                + gap * max(0, len(items) - 1)

        # One fact per line reads better than a wrapped one, so try shrinking
        # before accepting a wrap; only a name long enough to need it at any
        # readable size is allowed to break across lines.
        layouts = None
        k = 1.0
        while layouts is None and k >= 0.55:
            trial = build(k)
            if all(l.get_line_count() == 1 for l in trial) \
                    and height_of(trial) <= inner_h:
                layouts = trial
            else:
                k *= 0.9
        if layouts is None:
            layouts = build(0.7)

        y = (h - height_of(layouts)) / 2
        for i, lay in enumerate(layouts):
            _ink, logical = lay.get_pixel_extents()
            if i == 0:
                cr.set_source_rgba(stroke[0], stroke[1], stroke[2], 1.0)
            else:
                cr.set_source_rgba(0.93, 0.96, 0.97, 0.94)
            # Place the *box*, not the glyphs: with set_width() and centre
            # alignment Pango already offsets the text inside it (measured: a short
            # line reports logical.x ~294 in a 700 px box), so centring on
            # logical.width would slide every line off to the right.
            cr.move_to((w - inner_w) / 2, y)
            PangoCairo.show_layout(cr, lay)
            y += logical.height + gap


# --------------------------------------------------------------------- registry
#: Chips need a Python reference to survive: a POPUP has no parent widget, so
#: without this the object dies (and its window with it) as soon as flash() returns.
_open: list[IdentifyBadge] = []
_xwin = None


def _connector():
    """One X connection for forcing override_redirect, or None if it cannot open."""
    global _xwin
    if _xwin is None:
        try:
            from .xwin import XWin
            _xwin = XWin()
        except Exception:
            _xwin = False
    return _xwin or None


def _retire(badge: IdentifyBadge) -> None:
    if badge in _open:
        _open.remove(badge)


def close_all() -> int:
    """Hide every chip still showing. Returns how many went away."""
    n = len(_open)
    for badge in list(_open):
        try:
            badge.destroy()
        except Exception:
            pass
    _open.clear()
    return n


def flash(chips, colors: dict | None = None, seconds: float = 3.0,
          show_numbers: bool = True) -> int:
    """Show a chip - and a zone preview - on each display in ``chips``.

    ``chips`` is an iterable of :class:`Chip`. Zones are filled in by the caller
    because only the caller knows which layout applies: the config file's, or the
    editor canvas's, which may hold changes that were never saved. Any chips still
    up are replaced, so pressing the button again re-labels rather than stacking.
    """
    close_all()
    xwin = _connector()
    shown = 0
    for chip in chips:
        badge = None
        try:
            badge = IdentifyBadge(chip.monitor, chip.lines, colors, seconds, xwin,
                                  zones=chip.zones, show_numbers=show_numbers)
            _open.append(badge)
            badge.present_now()
            shown += 1
        except Exception:
            # Identification is a convenience: it must never break the editor.
            if badge is not None:
                _retire(badge)
                try:
                    badge.destroy()
                except Exception:
                    pass
    return shown
