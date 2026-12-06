#!/usr/bin/env python3
"""End-to-end tests for fancy-pants against the live window manager.

These run against your real display: they create throwaway windows, simulate a
titlebar drag with the XTEST extension (so Muffin sees exactly what it would see
from a hand), and assert the window ends up inside the expected zone.

    ./tools/test_drag.py            # all scenarios
    ./tools/test_drag.py -v         # verbose, slow enough to watch
    ./tools/test_drag.py keyboard   # single scenario

Scenarios:
    math       zone fraction -> pixel resolution, gap handling
    placement  exact fit in every zone of every display, plus border spanning
    keyboard   Super+Alt+N style snap of the focused window
    drag       simulated pointer drag with overlay
    swap       dropping onto an occupied zone swaps both windows
    stack      dropping onto an occupied zone stacks instead of swapping
    cycle      raising the windows stacked in one zone (Super+Alt+[ ])
    span       dragging onto the line between zones fills both
    junction   a corner where three or four zones meet fills all of them
    status     the daemon's shortcut report, including a real grab refusal
    workarea   the panel strut settling after login: stale zones self-heal and
               windows snapped against them reflow into place
    guard      the drift-checker leaving a window alone while the user's hand
               is back on the pointer

`placement`, `math`, `stack`, `cycle`, `junction`, `status`, `workarea` and
`guard` never touch the pointer. `keyboard` moves the focused window; `drag`, `swap` and `span` drive a
real drag with XTEST and take over the mouse for a couple of seconds.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X, XK, Xatom  # noqa: E402
from Xlib.ext import xtest  # noqa: E402,F401  (registers d.xtest_fake_input)

from fancypants._gi import GLib, Gtk  # noqa: E402
from fancypants.config import Config  # noqa: E402
from fancypants.defaults import seed  # noqa: E402
from fancypants.display import list_monitors  # noqa: E402
from fancypants.engine import Engine, Placement  # noqa: E402
from fancypants.geometry import Rect, ZoneFrac, bounding_box, span_group  # noqa: E402
from fancypants.hotkeys import Hotkeys  # noqa: E402
from fancypants.overlay import OverlaySet  # noqa: E402
from fancypants.xwin import XWin  # noqa: E402

TOL = 12          # px tolerance when comparing geometry
STEP_DELAY_S = 0.012


class Results:
    def __init__(self, verbose: bool = False):
        self.passed = 0
        self.failed: list[str] = []
        self.verbose = verbose

    def ok(self, name: str, detail: str = "") -> None:
        self.passed += 1
        print(f"  PASS  {name}" + (f"  ({detail})" if detail else ""))

    def fail(self, name: str, detail: str) -> None:
        self.failed.append(name)
        print(f"  FAIL  {name}: {detail}")

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.ok(name, detail)
        else:
            self.fail(name, detail or "condition false")
        return bool(cond)

    def summary(self) -> int:
        total = self.passed + len(self.failed)
        print(f"\n{self.passed}/{total} passed")
        if self.failed:
            print("failed: " + ", ".join(self.failed))
            return 1
        return 0

    def skip(self, name: str, why: str) -> None:
        """Not run, and not a failure - the desktop did not allow it."""
        print(f"  SKIP  {name}  ({why})")


# --------------------------------------------------------------------- fixtures
class Harness:
    """X connection, config, engine and a pool of throwaway windows."""

    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.cfg = Config.load()
        self.xw = XWin()
        # Without this the WM's configure traffic never reaches us and drag
        # detection cannot work.
        self.xw.select_events(key_events=True)
        self.monitors = list_monitors()
        if not self.monitors:
            raise SystemExit("no monitors found")
        seed(self.cfg, self.monitors)
        self.cfg.save()
        self.overlay = OverlaySet(
            self.cfg.settings.colors, self.cfg.settings.show_zone_numbers,
            self.cfg.settings.dim_others, xwin=self.xw,
        )
        self.engine = Engine(self.cfg, self.xw, self.overlay)
        self._made: list[int] = []

    # -- throwaway windows -------------------------------------------------
    def make_window(self, rect: Rect, title: str,
                    inc: tuple[int, int] = (0, 0),
                    base: tuple[int, int] = (0, 0)) -> int:
        """Create a throwaway managed window.

        ``inc`` sets ICCCM resize increments and ``base`` the fixed overhead on
        top of them - together exactly what a terminal advertises, so the tests
        can reproduce its "any size I ask for gets rounded" behaviour.
        """
        w = self.xw.root.create_window(
            x=rect.x, y=rect.y, width=rect.w, height=rect.h, border_width=0,
            depth=self.xw.screen.root_depth,
            background_pixel=self.xw.screen.white_pixel,
            event_mask=X.ExposureMask | X.StructureNotifyMask | X.ButtonPressMask,
        )
        w.set_wm_name(title)
        w.set_wm_class("fztest", "Fztest")
        flags = 1 | 4                      # USPosition | USSize
        if inc != (0, 0):
            flags |= 16                    # PResizeInc
        if base != (0, 0):
            flags |= 64                    # PBaseSize
        hints = [flags, rect.x, rect.y, rect.w, rect.h,
                 0, 0, 0, 0, inc[0], inc[1],
                 0, 0, 0, 0, base[0], base[1], 0] + [0] * 4
        w.change_property(
            self.xw.d.intern_atom("WM_NORMAL_HINTS"),
            self.xw.d.intern_atom("WM_SIZE_HINTS"), 32, hints,
        )
        w.map()
        self.xw.d.flush()
        xid = int(w.id)
        self._made.append(xid)
        # Wait for Muffin to finish managing and mapping it.
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if self.xw.is_viewable(xid) and xid in self.xw.client_list():
                break
            time.sleep(0.02)
            self.xw.d.flush()
        # Place it exactly where the test expects (Muffin's own placement would
        # otherwise cascade the window wherever it likes).
        if not self.xw.move_resize(xid, rect):
            raise RuntimeError(
                f"could not place test window {title!r} at {rect.as_tuple()}"
            )
        return xid

    def destroy_windows(self) -> None:
        for xid in self._made:
            try:
                self.xw.win(xid).destroy()
            except Exception:
                pass
        self._made.clear()
        self.xw.d.flush()

    # -- assertions --------------------------------------------------------
    def rect_of(self, xid: int) -> Rect | None:
        """Visible bounds of a window - the space zones are defined in."""
        return self.xw.visible_rect(xid)

    def matches(self, got: Rect | None, want: Rect) -> bool:
        if got is None:
            return False
        return (
            abs(got.x - want.x) <= TOL
            and abs(got.y - want.y) <= TOL
            and abs(got.w - want.w) <= TOL
            and abs(got.h - want.h) <= TOL
        )

    def settle(self, seconds: float = 0.25) -> None:
        """Let the WM apply pending moves while GTK keeps painting.

        ``Gtk.main_iteration()`` blocks until an event arrives, so drain only
        what is already queued and spend the rest of the time sleeping.
        """
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
            time.sleep(0.004)

    # -- XTEST -------------------------------------------------------------
    def warp(self, x: int, y: int) -> None:
        self.xw.d.xtest_fake_input(
            X.MotionNotify, x=x, y=y, root=int(self.xw.root.id)
        )
        self.xw.d.flush()

    def press(self, button: int = 1) -> None:
        self.xw.d.xtest_fake_input(X.ButtonPress, detail=button)
        self.xw.d.flush()

    def release(self, button: int = 1) -> None:
        self.xw.d.xtest_fake_input(X.ButtonRelease, detail=button)
        self.xw.d.flush()

    def key(self, keysym: int, down: bool) -> None:
        """Hold or release a key, so tests can drive the modifier trigger."""
        code = self.xw.d.keysym_to_keycode(keysym)
        if not code:
            raise RuntimeError(f"keysym {keysym} is not on this keyboard")
        self.xw.d.xtest_fake_input(X.KeyPress if down else X.KeyRelease, detail=code)
        self.xw.d.flush()


# ---------------------------------------------------------------------- scenarios
def test_math(h: Harness, r: Results) -> None:
    print("math: zone resolution")
    mon = h.monitors[0]
    from fancypants.config import Layout

    lay = Layout(
        name="t",
        zones=[ZoneFrac(0, 0, 0.5, 1), ZoneFrac(0.5, 0, 0.5, 1)],
        gap=0,
        margin=0,
    )
    rects = h.engine.zones_px(mon, lay)
    r.check("two half-width zones", len(rects) == 2, str([x.as_tuple() for x in rects]))
    r.check(
        "zones tile the work area exactly",
        rects[0].right == rects[1].x and rects[1].right == mon.work.right,
        f"{rects[0].as_tuple()} {rects[1].as_tuple()} work={mon.work.as_tuple()}",
    )

    lay.gap = 10
    g = h.engine.zones_px(mon, lay)
    r.check(
        "gap separates neighbours by exactly gap px",
        g[1].x - g[0].right == 10,
        f"delta={g[1].x - g[0].right}",
    )
    # The frame of desktop around the grid: "full" makes it the same thickness as
    # the seam between zones, which is what reads as deliberate against a panel.
    saved_edge = h.cfg.settings.edge_gap
    try:
        h.cfg.settings.edge_gap = "full"
        full = h.engine.zones_px(mon, lay)
        left = full[0].x - mon.work.x
        right = mon.work.right - full[-1].right
        below = mon.work.bottom - full[0].bottom
        r.check("edge_gap full: outer frame matches the seam between zones",
                left == 10 and right == 10 and below == 10,
                f"left={left} right={right} bottom={below}, seam=10")

        h.cfg.settings.edge_gap = "half"
        half = h.engine.zones_px(mon, lay)
        r.check("edge_gap half: outer frame is half the seam",
                half[0].x - mon.work.x == 5, f"left={half[0].x - mon.work.x}")

        r.check("seams between zones are unaffected by edge_gap",
                full[1].x - full[0].right == 10 and half[1].x - half[0].right == 10,
                f"full={full[1].x - full[0].right} half={half[1].x - half[0].right}")
    finally:
        h.cfg.settings.edge_gap = saved_edge

    lay.gap, lay.margin = 0, 40
    m = h.engine.zones_px(mon, lay)
    r.check("margin shrinks the usable area", m[0].x == mon.work.x + 40, str(m[0].as_tuple()))


def test_keyboard(h: Harness, r: Results) -> None:
    print("keyboard: snap focused window to zone")
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 3:
        r.fail("keyboard", f"layout on {mon.name} has fewer than 3 zones")
        return
    start = Rect(mon.work.x + 120, mon.work.y + 120, 900, 600)
    xid = h.make_window(start, "fz-keyboard-test")
    h.settle(0.2)

    h.xw.activate(xid)
    h.settle(0.35)
    if not r.check("the test window really has focus", h.xw.active() == xid,
                   f"active={h.xw.active() and hex(h.xw.active())}"):
        # The action snaps *whatever is focused*: continuing without our own
        # window focused would move one of the user's windows.
        h.destroy_windows()
        return
    ok = h.engine.snap_active_to_zone(2)          # zone 3
    h.settle(0.35)
    got = h.rect_of(xid)
    r.check("snap reported success", ok)
    r.check(
        "window landed in zone 3",
        h.matches(got, zones[2]),
        f"got={got and got.as_tuple()} want={zones[2].as_tuple()}",
    )

    # Undo should put it back where the test started it.
    h.engine.restore(xid)
    h.settle(0.35)
    undone = h.rect_of(xid)
    r.check(
        "restore returns to the pre-snap geometry",
        undone is not None and abs(undone.w - start.w) <= TOL
        and abs(undone.h - start.h) <= TOL,
        f"got={undone and undone.as_tuple()} want~{start.as_tuple()}",
    )
    h.destroy_windows()


def test_drag(h: Harness, r: Results) -> None:
    print("drag: simulated titlebar drag with overlay")
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 4:
        r.fail("drag", f"layout on {mon.name} has fewer than 4 zones")
        return
    start = Rect(mon.work.x + 200, mon.work.y + 200, 1000, 700)
    xid = h.make_window(start, "fz-drag-test")
    h.settle(0.25)
    info = h.xw.info(xid)
    if info is None:
        r.fail("drag", "test window never became manageable")
        return

    # Grab point: middle of Muffin's titlebar (client top minus half its height).
    l, _rt, top, _b = info.extents
    grab = (info.rect.x + info.rect.w // 2, info.rect.y - max(8, top // 2))
    target_index = 3
    tc = zones[target_index]
    drop = (tc.x + tc.w // 2, tc.y + tc.h // 2)

    watcher = h.engine.watcher
    events: list[str] = []
    watcher.trigger = "shift"          # exercise the production trigger path
    # Wrap (not replace) the engine handlers, otherwise the drop never reaches
    # the code that actually snaps the window.
    watcher.on_start = lambda d: (
        events.append(f"start:{d.info.xid == xid}"), h.engine._on_drag_start(d)
    )[-1]
    watcher.on_update = lambda d: (
        events.append(f"hl:{d.highlight}"), h.engine._on_drag_update(d)
    )[-1]
    watcher.on_end = lambda d, z: (
        events.append(f"end:{z}"), h.engine._on_drag_end(d, z)
    )[-1]

    h.warp(*grab)
    h.settle(0.15)
    h.key(XK.XK_Shift_L, True)         # hold the modifier like a user would
    h.press()
    # Move in small steps so Muffin generates the configure traffic we detect on.
    steps = 26
    seen_drag = False
    for i in range(1, steps + 1):
        t = i / steps
        x = int(grab[0] + (drop[0] - grab[0]) * t)
        y = int(grab[1] + (drop[1] - grab[1]) * t)
        h.warp(x, y)
        while h.xw.pending():
            watcher.handle_x_event(h.xw.next_event())
        watcher.tick()
        if watcher.drag is not None:
            seen_drag = True
        time.sleep(STEP_DELAY_S)

    r.check("drag was detected", seen_drag, f"events={events[:4]}")
    if seen_drag:
        r.check(
            "overlay highlighted the zone under the pointer",
            watcher.drag is not None and watcher.drag.highlight == target_index,
            f"highlight={watcher.drag.highlight if watcher.drag else None} want={target_index}",
        )
    h.release()
    h.key(XK.XK_Shift_L, False)
    while h.xw.pending():
        watcher.handle_x_event(h.xw.next_event())
    watcher.tick()
    h.settle(0.4)

    got = h.rect_of(xid)
    r.check(
        "window snapped into the dropped zone",
        h.matches(got, zones[target_index]),
        f"got={got and got.as_tuple()} want={zones[target_index].as_tuple()}",
    )
    r.check("overlay hidden after drop", not any(
        ov.get_visible() for ov in h.overlay.overlays.values()
    ))
    watcher.on_start = h.engine._on_drag_start
    watcher.on_update = h.engine._on_drag_update
    watcher.on_end = h.engine._on_drag_end
    h.destroy_windows()


def test_recycled(h: Harness, r: Results) -> None:
    """A window that inherits another window's id must not inherit its undo.

    X recycles client ids and Muffin recycles the frame windows with them, so both
    can come back identical - the drag suite produced exactly that, twice, and undo
    then restored a dead window's geometry. The frame check in ``_placement_of``
    cannot see this case, because the frame matched too, so the engine additionally
    asks whether the window is still anywhere near where the record says we left it.

    This forces the situation rather than waiting for the race: a record carrying the
    live window's own id and frame, describing a place that window has never been.
    """
    from fancypants.engine import Placement

    print("recycled: a window wearing a dead window's id and frame")
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 2:
        r.fail("recycled", f"layout on {mon.name} has fewer than 2 zones")
        return
    xid = h.make_window(Rect(mon.work.x + 150, mon.work.y + 150, 700, 450),
                        "fz-recycled")
    h.settle(0.3)
    where_it_was = h.rect_of(xid)
    info = h.xw.info(xid)
    if where_it_was is None or info is None:
        r.fail("recycled", "the test window vanished before it could be snapped")
        return

    ghost = Rect(zones[-1].x, zones[-1].y, 640, 400)
    h.engine.placements[xid] = Placement(
        xid=xid, monitor_key=mon.key, zones=(len(zones) - 1,),
        rect=ghost, restore_rect=ghost, frame=info.frame)

    h.engine.snap(xid, mon, 1)
    h.settle(0.35)
    place = h.engine.placements.get(xid)
    r.check(
        "a record from a recycled id is not carried forward",
        place is not None and place.restore_rect is not None
        and not h.matches(place.restore_rect, ghost),
        f"undo would restore "
        f"{place and place.restore_rect and place.restore_rect.as_tuple()}, "
        f"which is where some other window was ({ghost.as_tuple()})",
    )
    r.check(
        "and undo puts the window back where it actually was",
        h.engine.restore(xid) and h.matches(h.rect_of(xid), where_it_was),
        f"got={h.rect_of(xid) and h.rect_of(xid).as_tuple()} "
        f"want={where_it_was.as_tuple()}",
    )
    h.destroy_windows()


def test_swap(h: Harness, r: Results) -> None:
    """The swap contract itself: exchanging two windows, asked for directly.

    Deliberately no pointer and no timing - see ``test_swap_by_drag`` for the version
    that drives a real drag through the watcher, which is a different question (does
    detection end the gesture) and one that cannot be answered reliably while a human
    is on the mouse. What belongs here is whether the engine exchanges the pair when
    a swap is decided, because that is what a user's drop depends on.
    """
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 2:
        r.fail("swap", f"layout on {mon.name} has fewer than 2 zones")
        return
    a = h.make_window(Rect(mon.work.x + 100, mon.work.y + 100, 800, 500), "fz-swap-a")
    b = h.make_window(Rect(mon.work.x + 300, mon.work.y + 300, 800, 500), "fz-swap-b")
    h.settle(0.2)
    h.engine.snap(a, mon, 0)
    h.engine.snap(b, mon, 1)
    h.settle(0.3)

    occupant = h.engine.window_in_zones(mon, (1,), exclude=a)
    r.check("the target zone reports its occupant",
            occupant is not None and occupant.xid == b,
            f"found {occupant and hex(occupant.xid)}, B is {hex(b)}")

    h.engine.snap_zones(a, mon, (1,), swap=True)
    h.settle(0.45)
    ra, rb = h.rect_of(a), h.rect_of(b)
    r.check("A moved into zone 2", h.matches(ra, zones[1]),
            f"got={ra and ra.as_tuple()} want={zones[1].as_tuple()}")
    r.check("B was swapped into zone 1", h.matches(rb, zones[0]),
            f"got={rb and rb.as_tuple()} want={zones[0].as_tuple()}")

    # --- where the occupant goes is the gesture's origin, not the release point.
    # Carry B somewhere its record does not describe (exactly what a drag does to
    # every record), then drop it onto zone 1 claiming the origin the gesture
    # would have had. The old code sent A to wherever B happened to sit at
    # release - a different spot every time; the origin is where a swap means.
    p0 = Rect(zones[1].x + 120, zones[1].y + 90, 700, 450)    # grabbed here
    p1 = Rect(zones[1].x + 350, zones[1].y + 250, 700, 450)   # released here
    h.xw.move_resize(b, p1)
    h.settle(0.3)
    h.engine.snap_zones(b, mon, (1,), swap=True, origin=p0)
    h.settle(0.45)
    ra2 = h.rect_of(a)
    r.check("the occupant lands at the gesture's origin",
            h.matches(ra2, p0),
            f"A got={ra2 and ra2.as_tuple()} want={p0.as_tuple()}"
            f" (release was {p1.as_tuple()})")

    # --- dropping a window back onto the zone it came from is an identity
    # exchange: the occupant must not be shuffled around for nothing. Measured in
    # the field as "the swap did nothing at all", twice, one second apart.
    # Observed through the log rather than through B's position: B sits exactly
    # on the target rect, so an unguarded exchange would "move" it nowhere
    # visible - and displacing it first needs a bare re-move onto its own
    # footprint, which is exactly the near-identity move Muffin transforms
    # (measured: a +25/+20 request landing 17 px left and a titlebar off, via
    # both routes; see platform-notes).
    # The logger level matters: nothing calls basicConfig in a test process, so
    # the root sits at WARNING and an INFO "swapping" line would never be
    # emitted - a capture that stays empty proves nothing. Set the level, and
    # assert the guard's own skip line rather than only the absence of the
    # swap line: absence passes vacuously when there was no occupant to begin
    # with, which is how this check once passed under mutation.
    class Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.lines: list[str] = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    cap = Capture()
    eng_log = logging.getLogger("fancypants.engine")
    saved_level = eng_log.level
    eng_log.setLevel(logging.DEBUG)
    eng_log.addHandler(cap)
    try:
        h.engine.snap_zones(a, mon, (1,), swap=True, origin=zones[1])
    finally:
        eng_log.removeHandler(cap)
        eng_log.setLevel(saved_level)
    h.settle(0.45)
    r.check("identity drop is recognised and skipped, not exchanged",
            any("swap skipped" in ln for ln in cap.lines)
            and not any("swapping" in ln for ln in cap.lines),
            f"engine said: {cap.lines}")
    rb3 = h.rect_of(b)
    r.check("the occupant is still where it was",
            h.matches(rb3, zones[1]),
            f"B got={rb3 and rb3.as_tuple()} want={zones[1].as_tuple()}")
    ra3 = h.rect_of(a)
    r.check("and the dragged window still fills its zone",
            h.matches(ra3, zones[1]),
            f"A got={ra3 and ra3.as_tuple()} want={zones[1].as_tuple()}")

    # --- tiles exchange, not pixels. B is grabbed from inside its own tile but
    # not exactly on it - how a hand actually grabs - and dropped onto A's zone.
    # The occupant must take the WHOLE tile, not the ragged grab rectangle:
    # origin-only made every swap land on wherever the window happened to be
    # held, and a field session showed those offsets feeding back into the next
    # swap until windows accumulated inside tiles without filling them.
    h.engine.snap_zones(a, mon, (0,))
    h.settle(0.35)
    near = Rect(zones[1].x + 30, zones[1].y + 25,
                zones[1].w - 60, zones[1].h - 50)
    h.xw.move_resize(b, near)
    h.settle(0.3)
    h.engine.snap_zones(b, mon, (0,), swap=True, origin=near)
    h.settle(0.45)
    ra4 = h.rect_of(a)
    r.check("the occupant takes the whole tile, not the grab rectangle",
            h.matches(ra4, zones[1]),
            f"A got={ra4 and ra4.as_tuple()} want={zones[1].as_tuple()}"
            f" (grab was {near.as_tuple()})")
    rb4 = h.rect_of(b)
    r.check("and the dragged window fills its new zone",
            h.matches(rb4, zones[0]),
            f"B got={rb4 and rb4.as_tuple()} want={zones[0].as_tuple()}")

    # --- a span record survives the swap that swaps it out. A spans both zones
    # while B still fills zone 0, and A is dropped onto B's zone claiming a grab
    # from inside its span; the occupant takes the whole span rect, and B's
    # record must name BOTH member zones. Deriving that record from geometry
    # (one zone_at at the rect's centre) gave one index or none - a span's
    # centre falls in the seam between its members or in a third zone - and
    # window_in_zones filters on recorded zones before it looks at pixels, so
    # the occupant went invisible to every future swap into the span. Measured
    # offline: even two-column split, 8 px gap, zone_at(bbox centre) -> None.
    h.engine.snap_zones(a, mon, (0, 1))
    h.settle(0.4)
    span = h.rect_of(a)
    r.check("A now spans both zones",
            span is not None and abs(span.x - min(zones[0].x, zones[1].x)) <= TOL
            and abs(span.right - max(zones[0].right, zones[1].right)) <= TOL,
            f"got={span and span.as_tuple()}")
    grab = Rect(span.x + 25, span.y + 20, span.w - 50, span.h - 40)
    h.engine.snap_zones(a, mon, (0,), swap=True, origin=grab)
    h.settle(0.45)
    rb5 = h.rect_of(b)
    r.check("the occupant takes the whole span",
            h.matches(rb5, span),
            f"B got={rb5 and rb5.as_tuple()} want={span and span.as_tuple()}")
    place_b = h.engine.placements.get(b)
    r.check("B's record names the whole span, not one zone or none",
            place_b is not None and place_b.zones == (0, 1),
            f"record zones={place_b and place_b.zones}")
    # exclude=a because A now legitimately fills zone 0 too - what this asks is
    # whether B's record names the zone at all, which is the half that broke.
    found = h.engine.window_in_zones(mon, (0,), exclude=a)
    r.check("a later drop into a member zone still finds the span's occupant",
            found is not None and found.xid == b,
            f"found {found and hex(found.xid)}, B is {hex(b)}")

    # The exchanged window keeps its own history: undoing B must return it to where
    # B was before any of this, not to wherever A's record says.
    h.destroy_windows()


def test_guard(h: Harness, r: Results) -> None:
    """The drift-checker must not fight a hand that is already on the pointer.

    A drop is snapped, and within milliseconds the user may be back on the
    button - too fast for the drag to have been classified yet, which is how the
    ``watcher.drag`` guard missed it. Re-placing into that hand produced the
    tug-of-war and the "snap refused" lines in the field log: whatever the user
    is doing now outranks where we thought this window belonged.
    """
    print("guard: re-assert vs. the next grab")
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 2:
        r.fail("guard", f"layout on {mon.name} has fewer than 2 zones")
        return
    if h.xw.button_down():
        r.skip("guard", "a human is holding the mouse button right now")
        return
    xid = h.make_window(Rect(zones[0].x + 100, zones[0].y + 80, 700, 460),
                        "fz-guard")
    try:
        h.settle(0.25)
        r.check("the window snaps into its zone", h.engine.snap(xid, mon, 0))
        h.settle(0.3)
        # Something moves it out - a trailing configure in the field; here a
        # direct move, which is the same thing as far as the checker is concerned.
        out = Rect(zones[0].x + 140, zones[0].y + 110, 700, 460)
        h.xw.move_resize(xid, out)
        h.settle(0.3)

        h.xw.button_down = lambda: True      # the hand is back on the pointer
        try:
            h.engine._reassert(xid, mon, (0,), zones)
        finally:
            del h.xw.button_down             # instance attr -> real method again
        h.settle(0.25)
        got = h.rect_of(xid)
        r.check("re-assert skips while the button is down",
                got is not None and abs(got.x - out.x) <= TOL
                and abs(got.y - out.y) <= TOL,
                f"got={got and got.as_tuple()} want~{out.as_tuple()}")

        h.engine._reassert(xid, mon, (0,), zones)
        h.settle(0.4)
        back = h.rect_of(xid)
        r.check("and re-places once the hand is off",
                h.matches(back, zones[0]),
                f"got={back and back.as_tuple()} want={zones[0].as_tuple()}")
    finally:
        h.destroy_windows()


def test_swap_by_drag(h: Harness, r: Results) -> None:
    """End to end: a simulated titlebar drag onto an occupied zone exchanges them.

    Not in the default set. The gesture has to survive Muffin's pointer grab, which
    yields only a handful of configure events per drag, so this intermittently never
    ends - which says something about scripted input, not about swapping. Run it by
    name with your hands off the mouse: ``tools/test_drag.py swap_drag``.
    """
    print("swap_drag: a simulated drag onto an occupied zone (needs a still mouse)")
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 2:
        r.fail("swap", f"layout on {mon.name} has fewer than 2 zones")
        return
    saved = h.cfg.settings.swap_on_drop
    h.cfg.settings.swap_on_drop = "always"     # this scenario is about swapping
    a = h.make_window(Rect(mon.work.x + 100, mon.work.y + 100, 800, 500), "fz-swap-a")
    b = h.make_window(Rect(mon.work.x + 300, mon.work.y + 300, 800, 500), "fz-swap-b")
    h.settle(0.2)
    h.engine.snap(a, mon, 0)
    h.engine.snap(b, mon, 1)
    h.settle(0.3)

    # Now drag A onto zone 2 (occupied by B): they should trade places.
    info = h.xw.info(a)
    if info is None:
        r.fail("swap", "window A disappeared")
        return
    l, _rt, top, _b = info.extents
    grab = (info.rect.x + info.rect.w // 2, info.rect.y - max(8, top // 2))
    tc = zones[1]
    drop = (tc.x + tc.w // 2, tc.y + tc.h // 2)

    watcher = h.engine.watcher
    watcher.trigger = "shift"
    h.warp(*grab)
    h.settle(0.1)
    h.key(XK.XK_Shift_L, True)
    h.press()
    for i in range(1, 21):
        t = i / 20
        h.warp(int(grab[0] + (drop[0] - grab[0]) * t),
               int(grab[1] + (drop[1] - grab[1]) * t))
        while h.xw.pending():
            watcher.handle_x_event(h.xw.next_event())
        watcher.tick()
        time.sleep(STEP_DELAY_S)
    h.release()
    h.key(XK.XK_Shift_L, False)
    while h.xw.pending():
        watcher.handle_x_event(h.xw.next_event())
    watcher.tick()
    h.settle(0.45)

    ra, rb = h.rect_of(a), h.rect_of(b)
    r.check(
        "A moved into zone 2",
        h.matches(ra, zones[1]),
        f"got={ra and ra.as_tuple()} want={zones[1].as_tuple()}",
    )
    r.check(
        "B was swapped into zone 1",
        h.matches(rb, zones[0]),
        f"got={rb and rb.as_tuple()} want={zones[0].as_tuple()}",
    )
    h.cfg.settings.swap_on_drop = saved
    h.destroy_windows()


def fake_drag(mods: int = 0, tearoff: bool = False) -> Any:
    """Only the parts of a :class:`Drag` that ``swap_wanted`` reads.

    A real Drag needs a live window; these questions are about the modifier mask
    and nothing else. Keep every field it touches here, so adding one to the rule
    fails in this file rather than in someone's drop.
    """
    return types.SimpleNamespace(mods=mods, tearoff=tearoff)


def test_stack(h: Harness, r: Results) -> None:
    """Two windows in one zone is a normal arrangement, not something to undo."""
    print("stack: occupied zones overlap unless a swap was asked for")
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 3:
        r.fail("stack", f"layout on {mon.name} has fewer than 3 zones")
        return
    a = h.make_window(Rect(mon.work.x + 60, mon.work.y + 60, 800, 500), "fz-stack-a")
    b = h.make_window(Rect(mon.work.x + 90, mon.work.y + 90, 800, 500), "fz-stack-b")
    c = h.make_window(Rect(mon.work.x + 120, mon.work.y + 120, 800, 500), "fz-stack-c")
    saved = h.cfg.settings.swap_on_drop
    saved_mod = h.cfg.settings.swap_modifier

    # One occupant: an explicit swap still exchanges them.
    h.cfg.settings.swap_on_drop = "always"
    h.engine.placements.clear()
    h.engine.snap(a, mon, 0)
    h.engine.snap(b, mon, 1)
    h.engine.snap(a, mon, 1)
    r.check("mode 'always' exchanges the two windows",
            h.matches(h.rect_of(a), zones[1]) and h.matches(h.rect_of(b), zones[0]),
            f"a={h.rect_of(a) and h.rect_of(a).as_tuple()} "
            f"b={h.rect_of(b) and h.rect_of(b).as_tuple()}")

    # Overlap mode: the occupant is left alone and both fill the zone.
    h.cfg.settings.swap_on_drop = "overlap"
    h.engine.placements.clear()
    h.engine.snap(a, mon, 0)
    h.engine.snap(b, mon, 1)
    h.engine.snap(a, mon, 1)
    r.check("mode 'overlap' leaves the occupant exactly where it was",
            h.matches(h.rect_of(b), zones[1]),
            f"b={h.rect_of(b) and h.rect_of(b).as_tuple()} want={zones[1].as_tuple()}")
    r.check("mode 'overlap' puts the dropped window in the same zone",
            h.matches(h.rect_of(a), zones[1]),
            f"a={h.rect_of(a) and h.rect_of(a).as_tuple()}")

    # Two windows now claim zone 2. Choosing one to swap with is arbitrary, so
    # nothing may be moved - this is what used to look random.
    h.cfg.settings.swap_on_drop = "always"
    h.engine.snap(c, mon, 1)
    r.check("a zone holding stacked windows is never swapped",
            h.matches(h.rect_of(a), zones[1]) and h.matches(h.rect_of(b), zones[1])
            and h.matches(h.rect_of(c), zones[1]),
            f"a={h.rect_of(a) and h.rect_of(a).as_tuple()} "
            f"b={h.rect_of(b) and h.rect_of(b).as_tuple()} "
            f"c={h.rect_of(c) and h.rect_of(c).as_tuple()}")

    # The modifier mode reads the mask recorded on the last pointer tick.
    h.cfg.settings.swap_on_drop = "modifier"
    h.cfg.settings.swap_modifier = "ctrl"
    r.check("mode 'modifier' swaps only while the configured key is held",
            h.engine.swap_wanted(fake_drag(mods=X.ControlMask))
            and not h.engine.swap_wanted(fake_drag(mods=0)))
    r.check("some other modifier does not trigger a swap",
            not h.engine.swap_wanted(fake_drag(mods=X.Mod1Mask)))
    # A torn-off tab has no space of its own to give back, so it stacks whatever
    # the mode or the hand says.
    r.check("a tear-off never swaps, whatever the modifier says",
            not h.engine.swap_wanted(fake_drag(mods=X.ControlMask, tearoff=True)))
    h.cfg.settings.swap_on_drop = "always"
    r.check("a tear-off never swaps even in 'always' mode",
            not h.engine.swap_wanted(fake_drag(tearoff=True)))
    h.cfg.settings.swap_on_drop = "modifier"

    # X recycles window ids, so a record left behind by a closed window can be
    # picked up by an unrelated one. Inherited, it would make that window's first
    # snap "undo" to a dead window's geometry, or make it look like the occupant
    # of a zone it has never seen.
    d = h.make_window(Rect(mon.work.x + 140, mon.work.y + 140, 700, 460),
                      "fz-stale-memory")
    ghost = Rect(0, 0, 333, 222)
    h.engine.placements[d] = Placement(
        xid=d, monitor_key=mon.key, zones=(2,), rect=zones[2],
        restore_rect=ghost, frame=0xDEADBEEF,
    )
    r.check("a stale record does not make a window look like a zone occupant",
            h.engine.window_in_zones(mon, (2,), exclude=a) is None)
    h.engine.snap(d, mon, 2)
    place = h.engine.placements[d]
    r.check("a new snap does not inherit a dead window's undo geometry",
            place.restore_rect != ghost
            and abs(place.restore_rect.w - 700) <= TOL
            and place.frame == h.xw.frame_of(d),
            f"restore={place.restore_rect and place.restore_rect.as_tuple()} "
            f"frame={place.frame:#x}")
    h.engine.restore(d)
    h.settle(0.3)
    undone = h.rect_of(d)
    r.check("undo returns the window to its own geometry",
            undone is not None and abs(undone.w - 700) <= TOL,
            f"got={undone and undone.as_tuple()}")

    h.cfg.settings.swap_on_drop = saved
    h.cfg.settings.swap_modifier = saved_mod
    h.destroy_windows()


def test_cycle(h: Harness, r: Results) -> None:
    """A stacked group is one window deep - only a key reaches what is beneath."""
    print("cycle: raising the windows stacked in one zone")
    # Two zones nobody is using: cycling raises whatever shares a zone, so doing
    # this in a zone holding one of the user's windows would raise that instead.
    free = [(m, i) for m in h.monitors for i in range(len(h.engine.zones_px(m)))
            if not h.engine.zone_mates(m, (i,))]
    if len(free) < 2:
        r.skip("cycle", "fewer than two empty zones on this desktop - testing "
                        "here would raise the user's own windows")
        return
    mon, zi = free[0]
    other_mon, other_zi = free[1]
    saved_cycle = h.cfg.settings.zone_cycle
    saved_swap = h.cfg.settings.swap_on_drop
    h.cfg.settings.zone_cycle = True
    h.cfg.settings.swap_on_drop = "overlap"      # stack them, don't exchange

    ids = [h.make_window(Rect(mon.work.x + 200, mon.work.y + 200, 900, 600),
                         f"fz-cycle-{n}") for n in "abc"]
    for xid in ids:
        h.engine.snap(xid, mon, zi)
    h.settle(0.4)

    mates = {m.xid for m in h.engine.zone_mates(mon, (zi,))}
    r.check("all three windows are seen as filling the same zone",
            set(ids) <= mates, f"zone_mates found {len(mates)}, want {len(ids)}")

    mine = set(ids)

    def top() -> int | None:
        """Topmost of our windows, in the WM's own stacking order."""
        stacked = [x for x in h.xw.client_list() if x in mine]
        return stacked[-1] if stacked else None

    def cycle(direction: int) -> int | None:
        h.engine.cycle_stack(direction)
        h.settle(0.3)
        return h.xw.active()

    # Start from a known top so the expected order is not left to chance. This
    # also proves activation really took: without it the test would drive whatever
    # window the user happened to have focused.
    h.xw.activate(ids[0])
    h.settle(0.35)
    r.check("activating focuses our window and puts it on top",
            h.xw.active() == ids[0] and top() == ids[0],
            f"active={_hex(h.xw.active())} top={_hex(top())}")

    first = cycle(1)
    r.check("cycling raises another window of the group",
            first in ids and first != ids[0], f"active={_hex(first)}")
    r.check("the raised window is now topmost", top() == first,
            f"top={_hex(top())} want={_hex(first)}")

    seen = [first]
    for _ in range(2):
        seen.append(cycle(1))
    r.check("walking the group visits every window exactly once",
            set(seen) == mine, f"order={[_hex(x) for x in seen]}")

    back = cycle(-1)
    r.check("the reverse binding undoes the last raise", back == seen[-2],
            f"back={_hex(back)} want={_hex(seen[-2])}")

    # A lone window has nothing to cycle: the key must not touch it, let alone
    # steal focus from wherever the user actually is.
    h.engine.snap(ids[1], other_mon, other_zi)
    h.settle(0.3)
    h.xw.activate(ids[1])
    h.settle(0.35)
    before = top()
    r.check("a zone with a single window refuses to cycle",
            not h.engine.cycle_stack(1) and h.xw.active() == ids[1],
            f"active={_hex(h.xw.active())}")

    # Turning the feature off must free the keys, not just ignore them.
    h.cfg.settings.zone_cycle = False
    h.engine.cycle_stack(1)
    h.settle(0.25)
    r.check("zone_cycle=false leaves focus and stacking alone",
            h.xw.active() == ids[1] and top() == before,
            f"active={_hex(h.xw.active())} top={_hex(top())}")

    hk = Hotkeys(h.xw, h.cfg)
    disabled = [a for a, _ in hk.planned()]        # zone_cycle is off here
    h.cfg.settings.zone_cycle = True
    enabled = [a for a, _ in hk.planned()]
    r.check("the two bindings exist only while zone_cycle is on",
            {"cycle_stack", "cycle_stack_back"} <= set(enabled)
            and not {"cycle_stack", "cycle_stack_back"} & set(disabled),
            f"off={disabled} on={enabled}")
    r.check("every configured binding parses to a real key",
            all(XWin.parse_binding(spec) for _, spec in hk.planned()),
            str(hk.planned()))

    h.cfg.settings.zone_cycle = saved_cycle
    h.cfg.settings.swap_on_drop = saved_swap
    h.destroy_windows()


def _hex(xid: int | None) -> str:
    return f"{xid:#x}" if xid else "none"


def test_span(h: Harness, r: Results) -> None:
    print("span: dropping on a border takes every zone it touches")
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    if len(zones) < 2:
        r.fail("span", f"layout on {mon.name} has fewer than 2 zones")
        return

    # Find a border to aim at, without assuming anything about the layout: step
    # just inside each zone's right and bottom edge and ask what groups up. It may
    # be two zones or more - the assertions below work either way.
    group = None
    drop = None
    tol = h.cfg.settings.span_tolerance_px
    for i, z in enumerate(zones):
        for probe in ((z.right - 5, z.y + z.h // 2), (z.x + z.w // 2, z.bottom - 5)):
            found = span_group(zones, *probe, tolerance=tol)
            if found:
                group, drop = found, probe
                break
        if group:
            break
    if not group:
        r.fail("span", "no adjacent pair of zones found to test against")
        return
    want = bounding_box([zones[i] for i in group])
    names = "+".join(str(i + 1) for i in group)
    r.check("a shared border was found", True, f"zones {names} -> {want.as_tuple()}")

    start = Rect(mon.work.x + 150, mon.work.y + 150, 900, 600)
    xid = h.make_window(start, "fz-span-test")
    h.settle(0.25)
    info = h.xw.info(xid)
    if info is None:
        r.fail("span", "test window never became manageable")
        return
    l, _rt, top, _b = info.extents
    grab = (info.rect.x + info.rect.w // 2, info.rect.y - max(8, top // 2))

    watcher = h.engine.watcher
    watcher.trigger = "shift"
    watcher.allow_spanning = True
    seen_span: tuple[int, ...] | None = None

    def watch_update(drag):
        nonlocal seen_span
        if drag.span:
            seen_span = drag.span
        h.engine._on_drag_update(drag)

    watcher.on_update = watch_update

    h.warp(*grab)
    h.settle(0.15)
    h.key(XK.XK_Shift_L, True)
    h.press()
    steps = 24
    for i in range(1, steps + 1):
        t = i / steps
        h.warp(int(grab[0] + (drop[0] - grab[0]) * t),
               int(grab[1] + (drop[1] - grab[1]) * t))
        while h.xw.pending():
            watcher.handle_x_event(h.xw.next_event())
        watcher.tick()
        time.sleep(STEP_DELAY_S)

    live = watcher.drag
    r.check("the drag reported the spanning group",
            live is not None and live.span == group,
            f"span={live.span if live else None} want={group}")
    r.check("and the overlay was told while the button was still down",
            bool(seen_span), f"seen={seen_span}")
    h.release()
    h.key(XK.XK_Shift_L, False)
    while h.xw.pending():
        watcher.handle_x_event(h.xw.next_event())
    watcher.tick()
    h.settle(0.6)

    got = h.rect_of(xid)
    r.check(
        f"window covers all {len(group)} zones",
        h.matches(got, want),
        f"got={got and got.as_tuple()} want={want.as_tuple()}",
    )
    place = h.engine.placements.get(xid)
    r.check("placement remembers every zone it spanned",
            place is not None and place.zones == tuple(sorted(group)),
            f"zones={place.zones if place else None}")
    watcher.on_update = h.engine._on_drag_update
    h.destroy_windows()


def test_placement(h: Harness, r: Results) -> None:
    """Snap a throwaway window into every zone of every display and measure."""
    print("placement: exact fit in every zone of every display")
    worst_overall = 0
    for mon in h.monitors:
        zones = h.engine.zones_px(mon)
        if not zones:
            r.fail(f"{mon.name}: no zones", "layout missing")
            continue
        xid = h.make_window(
            Rect(mon.work.x + 120, mon.work.y + 120, 900, 600), "fz-place"
        )
        worst = 0
        misses: list[str] = []
        for i, want in enumerate(zones):
            if not h.engine.snap(xid, mon, i):
                misses.append(f"zone {i + 1}: move refused")
                continue
            got = h.rect_of(xid)
            if got is None:
                misses.append(f"zone {i + 1}: window vanished")
                continue
            err = max(
                abs(got.x - want.x), abs(got.y - want.y),
                abs(got.w - want.w), abs(got.h - want.h),
            )
            worst = max(worst, err)
            if err > TOL:
                misses.append(f"zone {i + 1}: off by {err}px "
                              f"got={got.as_tuple()} want={want.as_tuple()}")
        r.check(f"{mon.name}: all {len(zones)} zones exact", not misses,
                f"worst {worst}px" if not misses else "; ".join(misses))
        worst_overall = max(worst_overall, worst)
        h.destroy_windows()

    # What actually broke in real use: an application (a terminal, sizing to its
    # character cell) resizes itself *after* we place it. That must not be taken
    # for a failed placement - the old code retried, and the retry's second
    # interpretation left the window a titlebar too high.
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    inc_win = h.make_window(
        Rect(mon.work.x + 200, mon.work.y + 200, 900, 600), "fz-increment",
        inc=(8, 17),
    )
    got_inc = h.xw.size_increments(inc_win)
    r.check("resize increments are read from WM_NORMAL_HINTS", got_inc == (8, 17),
            f"inc={got_inc}")

    want = zones[1]
    h.engine.snap(inc_win, mon, 1)
    r.check("window starts in its zone", h.xw.in_zone(inc_win, want),
            f"got={h.xw.visible_rect(inc_win).as_tuple()}")

    # The app re-sizes itself to a cell multiple: same place, size off by ~one row.
    cur = h.xw.rect_in_root(inc_win)
    h.xw.win(inc_win).configure(width=cur.w - 2, height=cur.h - 17)
    h.xw.d.flush()
    time.sleep(0.15)
    r.check("a self-resize is not mistaken for a missed zone",
            h.xw.in_zone(inc_win, want),
            f"visible={h.xw.visible_rect(inc_win).as_tuple()} want={want.as_tuple()}")

    # The WM's bad trailing configure: 32 px up, which must be caught.
    cur = h.xw.rect_in_root(inc_win)
    h.xw.win(inc_win).configure(y=cur.y - 32)
    h.xw.d.flush()
    time.sleep(0.15)
    r.check("a titlebar-sized displacement IS detected",
            not h.xw.in_zone(inc_win, want),
            f"visible={h.xw.visible_rect(inc_win).as_tuple()}")
    h.destroy_windows()

    # Cell-sized apps floor whatever size they are handed, which is what left a
    # strip of desktop above the taskbar. fit_size must hand them a size that
    # needs no rounding - without covering the panel or the zone underneath.
    cell = h.make_window(Rect(mon.work.x + 300, mon.work.y + 300, 900, 600),
                         "fz-cell", inc=(8, 17), base=(14, 2))
    r.check("cell hints are readable",
            h.xw.size_increments(cell) == (8, 17)
            and h.xw.size_base(cell) == (14, 2),
            f"inc={h.xw.size_increments(cell)} base={h.xw.size_base(cell)}")

    bottom_zone = max(zones, key=lambda z: z.bottom)
    fit = h.engine.fit_size(cell, mon, bottom_zone)
    _l, _r, top_ext, bot_ext = h.xw.extents(cell)
    inner_h = fit.h - top_ext - bot_ext
    r.check("fitted height is a whole number of rows", (inner_h - 2) % 17 == 0,
            f"client height {inner_h}px")
    r.check("fitted window reaches the zone bottom (no strip above the panel)",
            fit.bottom >= bottom_zone.bottom - 1 and fit.bottom <= mon.work.bottom,
            f"fitted bottom {fit.bottom}, zone {bottom_zone.bottom}, "
            f"work area ends {mon.work.bottom}")

    top_zone = min(zones, key=lambda z: z.y)
    below = [z for z in zones if z.y >= top_zone.bottom
             and z.x < top_zone.right and z.right > top_zone.x]
    if below:
        fit_top = h.engine.fit_size(cell, mon, top_zone)
        limit = min(z.y for z in below)
        r.check("growing never covers the zone below", fit_top.bottom <= limit,
                f"fitted bottom {fit_top.bottom}, next zone starts {limit}")

    plain = h.make_window(Rect(mon.work.x + 100, mon.work.y + 100, 800, 500),
                          "fz-plain")
    r.check("windows without resize increments are left exactly as asked",
            h.engine.fit_size(plain, mon, bottom_zone) == bottom_zone)
    h.destroy_windows()

    # Spanning: the window must fill the bounding box of a neighbouring pair.
    mon = next((m for m in h.monitors if not m.portrait), h.monitors[0])
    zones = h.engine.zones_px(mon)
    pair = None
    for i, z in enumerate(zones):
        found = span_group(zones, z.right - 5, int(z.cy),
                          tolerance=h.cfg.settings.span_tolerance_px)
        if found:
            pair = found
            break
    if pair is None:
        r.fail("span placement", f"no adjacent pair on {mon.name} to test")
        return
    want = bounding_box([zones[pair[0]], zones[pair[1]]])
    xid = h.make_window(Rect(mon.work.x + 80, mon.work.y + 80, 700, 500), "fz-span")
    ok = h.engine.snap_zones(xid, mon, tuple(sorted(pair)))
    got = h.rect_of(xid)
    r.check(
        f"spanning zones {pair[0] + 1}+{pair[1] + 1} fills both",
        ok and h.matches(got, want),
        f"got={got and got.as_tuple()} want={want.as_tuple()}",
    )
    h.destroy_windows()
    print(f"  worst residual anywhere: {worst_overall}px")


def test_status(h: Harness, r: Results) -> None:
    """What the daemon publishes about its own shortcuts - including refusals.

    The editor cannot test a binding by trying it (X has no query for who holds a
    root-window grab), so it trusts this file. That only works if the report is
    right about keys someone else owns, which needs a second client to own one:
    ``<Super>F12`` is grabbed here on its own connection, in three states -

      all four lock-key variants taken   -> refused, "another program"
      only the plain combination taken   -> installed but "partly bound", because
                                            it then depends on Caps/Num Lock
      released                           -> installs cleanly again

    Nothing here touches the running daemon: it grabs one key nobody else uses,
    writes a status file in a temporary directory, and puts both back.
    """
    print("status: the report the editor reads")
    from Xlib import error
    from Xlib.display import Display

    from fancypants.config import read_status, write_status
    from fancypants.hotkeys import mods_of

    want_keys = {"running", "pid", "hotkeys_on", "zone_prefix",
                 "bindings", "zone_key_failures", "config",
                 "pressed", "mismatched", "triggered"}
    other = Display()
    keycode = other.keysym_to_keycode(XK.XK_F12)
    super_mask = mods_of("<Super>")
    hk = Hotkeys(h.xw, Config.load())
    hk.cfg.settings.hotkeys = {"zone_prefix": "", "restore": "<Super>F12"}
    try:
        if not keycode or not super_mask:
            r.skip("a shortcut owned elsewhere is reported refused",
                   "no Super or F12 on this keyboard")
            return
        root = other.screen().root
        # Every lock-key variant, because that is what Hotkeys grabs: a program
        # that owns a shortcut normally holds all four. Owning only some of them
        # turns out to be its own interesting case - see below.
        variants = [super_mask | extra for extra in
                    (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask)]

        def hold(masks: list[int]) -> list[int]:
            """Grab these variants on the other connection; return what we got."""
            got = []
            for mask in masks:
                root.grab_key(keycode, mask, True, X.GrabModeAsync, X.GrabModeAsync)
                try:
                    other.sync()          # BadAccess, if anyone else holds it
                except error.BadAccess:
                    continue
                got.append(mask)
            return got

        def release(masks: list[int]) -> None:
            for mask in masks:
                try:
                    root.ungrab_key(keycode, mask)
                except Exception:
                    pass
            other.sync()

        held = hold(variants)
        if super_mask not in held:
            r.skip("a shortcut another client owns is reported refused",
                   "<Super>F12 is already grabbed by something else")
            return

        hk.install()
        row = next((b for b in hk.report() if b["action"] == "restore"), None)
        r.check("a shortcut fully owned elsewhere is reported refused",
                row is not None and not row["ok"]
                and "another program" in row["note"],
                row and f"{row['spec']} -> {row['note']!r}")
        r.check("and it is not counted as installed",
                "restore" not in {a for _m, a in hk.by_keycode.values()})

        # The shape that caused this: a key written like a modifier. Dropping the
        # unknown token would grab a bare F12 from every application instead.
        r.check("an unknown modifier token invalidates the binding",
                XWin.parse_binding("<Super><F12>") is None
                and XWin.parse_binding("<Super>F12") is not None)

        # Release all but the plain combination. X still lets the lock-key
        # variants be grabbed, so the binding installs - but it then fires in some
        # keyboard states only, which the user needs to be told about rather than
        # being shown a clean tick.
        release([m for m in held if m != super_mask])
        held = [super_mask]
        hk.install()
        row = next((b for b in hk.report() if b["action"] == "restore"), None)
        r.check("a binding that only partly installed says so",
                row is not None and row["ok"] and "partly bound" in row["note"],
                row and str(row))

        # An empty prefix takes out all nine digits with one note; the editor
        # should hear about it once, not nine times.
        fails = hk.zone_key_failures()
        r.check("nine identical digit failures are reported as one line",
                len(fails) == 1 and "zone keys 1 2 3 4 5 6 7 8 9" in fails[0],
                str(fails))

        payload = hk.status_payload()
        r.check("the payload has exactly the fields the Settings tab reads",
                set(payload) == want_keys,
                str(sorted(set(payload) ^ want_keys)) or "match")
        tmp = Path(tempfile.mkdtemp(prefix="fz-status-")) / "status.json"
        wrote = write_status(payload, tmp)
        back = read_status(tmp)
        r.check("it survives the file it is published through",
                wrote == tmp and back == payload)
        r.check("and the reason travels with it",
                bool(back) and "partly bound" in back["bindings"][0]["note"],
                str(back and back["bindings"][0]))

        # Counting what arrives. "My shortcut does nothing" is three different
        # bugs - the chord never reached us, it reached a bound key with the wrong
        # modifiers, or it fired - and only the third leaves a snap in the log.
        fired: list[str] = []
        counted = Hotkeys(h.xw, Config.load(), on_action=fired.append)
        counted.by_keycode[64] = (X.Mod4Mask | X.Mod1Mask, "zone1")

        def press(detail: int, state: int):
            return types.SimpleNamespace(type=X.KeyPress, detail=detail, state=state)

        counted.handle(press(64, X.Mod4Mask | X.Mod1Mask))          # the binding
        counted.handle(press(64, X.Mod1Mask))                # right key, wrong mods
        counted.handle(press(65, X.Mod4Mask | X.Mod1Mask))          # unbound key
        counted.handle(types.SimpleNamespace(type=X.KeyRelease, detail=64, state=0))
        r.check("presses are counted as arrived, mistyped and fired",
                (counted.pressed, counted.mismatched, counted.triggered) == (3, 1, 1),
                str((counted.pressed, counted.mismatched, counted.triggered)))
        r.check("only the matching press ran its action", fired == ["zone1"], str(fired))
        r.check("and the counts travel with the status payload",
                (counted.status_payload()["pressed"],
                 counted.status_payload()["triggered"]) == (3, 1))

        # Let go entirely: the very same call must now succeed, or a refusal would
        # be permanent rather than a fact about that moment.
        release(held)
        held = []
        hk.install()
        row = next((b for b in hk.report() if b["action"] == "restore"), None)
        r.check("the same binding installs cleanly once it is free",
                row is not None and row["ok"] and not row["note"],
                row and str(row))
        # The empty prefix still keeps the digits unbound, on purpose; nothing may
        # be claimed against the shortcut that was just released.
        r.check("and nothing is left claimed against that shortcut",
                "restore" not in hk.refused
                and all(a.startswith("zone") for a in hk.refused),
                str(sorted(hk.refused)))
    finally:
        hk.uninstall()
        other.close()


def _reaches(z: Rect, x: int, y: int, reach: int) -> bool:
    """Does this zone come within ``reach`` pixels of the point?"""
    return (z.x - reach <= x <= z.right + reach
            and z.y - reach <= y <= z.bottom + reach)


def _crossings(zones: list[Rect], tol: int) -> list[tuple[int, int, tuple[int, ...]]]:
    """Points where three or more zones gather, found from their own edges.

    Probing every corner of every zone rather than inventing coordinates: the
    layouts are whatever the user drew, and a crossing is defined by the tiles,
    not by a grid.
    """
    xs = sorted({z.x for z in zones} | {z.right for z in zones})
    ys = sorted({z.y for z in zones} | {z.bottom for z in zones})
    out = []
    for x in xs:
        for y in ys:
            group = span_group(zones, x, y, tolerance=tol)
            if group and len(group) >= 3:
                out.append((x, y, group))
    return out


def test_junction(h: Harness, r: Results) -> None:
    """A corner where three or four zones meet takes all of them.

    Pointer-free: it asks the geometry what a drop at each crossing would fill,
    then places a throwaway window there and measures. Running it on every display
    matters - the layouts are hand-drawn, so one display has crosses, another T
    junctions and another none at all.
    """
    print("junction: a corner takes every zone gathered there")
    tol = h.cfg.settings.span_tolerance_px
    for mon in h.monitors:
        zones = h.engine.zones_px(mon)
        crossings = _crossings(zones, tol)
        if not crossings:
            r.skip(f"{mon.name}: a corner takes more than two zones",
                   "its layout has no point where three zones meet")
            continue
        x, y, group = crossings[0]
        names = "+".join(str(i + 1) for i in group)
        r.check(f"{mon.name}: a corner takes more than two zones",
                len(group) >= 3, f"{len(group)} zones ({x},{y}): {names}")

        # A zone belongs in the group only if it reaches the corner, or if it sits
        # inside the block the others make (the drop fills the bounding box, so it
        # is covered either way). Anything else was swept in by accident.
        stray = []
        for i in group:
            if _reaches(zones[i], x, y, tol):
                continue
            z = zones[i]
            box = bounding_box([zones[j] for j in group if j != i])
            if not (box.x <= z.x and z.right <= box.right
                    and box.y <= z.y and z.bottom <= box.bottom):
                stray.append(i + 1)
        r.check(f"{mon.name}: nothing far from the corner is taken",
                not stray, f"stray zones {stray}")

        missed = [i + 1 for i, z in enumerate(zones)
                  if i not in group and _reaches(z, x, y, 2)]
        r.check(f"{mon.name}: nothing touching the corner is left out",
                not missed, f"missed zones {missed}")

        want = bounding_box([zones[i] for i in group])
        xid = h.make_window(Rect(mon.work.x + 140, mon.work.y + 140, 800, 500),
                            "fz-junction")
        h.settle(0.25)
        ok = h.engine.snap_zones(xid, mon, tuple(group))
        got = h.rect_of(xid)
        r.check(f"{mon.name}: the window fills the whole corner block",
                ok and h.matches(got, want),
                f"got={got and got.as_tuple()} want={want.as_tuple()}")
        h.destroy_windows()

        # Ordinary spanning must survive the new rule: away from a crossing, a
        # drop on a line still takes exactly two.
        widest = 0
        for z in zones:
            for probe in ((z.right - 5, int(z.cy)), (int(z.cx), z.bottom - 5)):
                if any(max(abs(cx - probe[0]), abs(cy - probe[1])) <= tol
                       for cx, cy, _g in crossings):
                    continue
                got_group = span_group(zones, *probe, tolerance=tol) or ()
                widest = max(widest, len(got_group))
        r.check(f"{mon.name}: a line away from a corner still takes two",
                widest <= 2, f"largest mid-edge group {widest}")


def test_workarea(h: Harness, r: Results) -> None:
    """The panel settling after login must not leave zones - or windows - wrong.

    Reproduces the boot race without rebooting: cache a monitor whose work area is
    its full geometry - exactly what Gdk reports before Cinnamon's panel has
    reserved its strut - snap a window into the bottom row with that stale belief,
    then let refresh_monitors() re-read reality. Comparing `name|WxH` alone (the
    original bug) found "nothing changed", so every drop kept the stale row for
    the session; the fix must notice the work area moved under an unchanged key,
    and pull the hung window up into what its zone actually is now.
    """
    print("workarea: panel settling after login")
    fresh = list_monitors()
    real = next((m for m in fresh if m.work != m.geom), None)
    if real is None:
        r.skip("workarea", "no display here has a strut eating into its work area")
        return
    layout = h.engine.layout_for(real)
    if layout is None or not layout.zones:
        r.skip("workarea", f"no layout assigned to {real.key}")
        return

    stale = dataclasses.replace(real, work=real.geom)
    old_zones = h.engine.zones_px(stale, layout)
    new_zones = h.engine.zones_px(real, layout)
    changed = [i for i in range(min(len(old_zones), len(new_zones)))
               if old_zones[i] != new_zones[i]]
    if not r.check("the strut actually moves some zones", bool(changed),
                   f"{real.name}: work={real.work.as_tuple()} geom={real.geom.as_tuple()}"):
        return

    # Pretend the daemon started before the panel had claimed its space.
    h.engine.monitors = [stale if m.key == real.key else m
                         for m in h.engine.monitors]
    idx = max(changed, key=lambda i: old_zones[i].bottom)

    xid = h.make_window(Rect(real.work.x + 300, real.work.y + 120, 900, 600),
                        "fz-reflow")
    by: int | None = None
    try:
        h.settle(0.25)
        # The stale drop may land clamped: Muffin refuses to leave a window
        # overlapping a strut it already knows about - in the login race it did
        # not know yet, which is how real windows ended up covered. Either way
        # the precondition is the same: the window sits where the STALE zones
        # put it (plus or minus that clamp), and not where the true zones would.
        h.engine.snap_zones(xid, stale, (idx,))
        h.settle(0.3)
        hung = h.rect_of(xid)
        near_stale = hung is not None and all(
            abs(getattr(hung, a) - getattr(old_zones[idx], a)) <= 60
            for a in "xywh")
        r.check("window sits where the stale zones put it, not the true ones",
                near_stale and not h.matches(hung, new_zones[idx]),
                f"got={hung and hung.as_tuple()} stale={old_zones[idx].as_tuple()}"
                f" true={new_zones[idx].as_tuple()}")

        # In a real login race Muffin does not know the strut yet, the drop
        # succeeds, and a placement record exists for the reflow to update.
        # Here it clamps instead, and the engine correctly records nothing for
        # a refused snap - so seed the record the race would have left behind.
        # An existing record is either what our own snap wrote (keep it) or a
        # ghost inherited from a recycled xid of an earlier scenario (replace
        # it): the correct state for this test is a record pointing at the old
        # zone rect, whichever way it got there.
        place = h.engine.placements.get(xid)
        if place is None or place.rect != old_zones[idx]:
            info = h.xw.info(xid)
            h.engine.placements[xid] = Placement(
                xid=xid, monitor_key=stale.key, zones=(idx,),
                rect=old_zones[idx], frame=info.frame if info else 0)

        # A hand-placed window must survive the reflow untouched.
        side = Rect(real.work.x + 137, real.work.y + 91, 517, 331)
        zone_like = any(
            all(abs(getattr(side, a) - getattr(z, a)) <= 60 for a in "xywh")
            for zs in (old_zones, new_zones) for z in zs)
        by_before: Rect | None = None
        if zone_like:
            r.skip("bystander safety",
                   "the bystander rect happens to coincide with a zone")
        else:
            by = h.make_window(side, "fz-bystander")
            h.settle(0.2)
            by_before = h.rect_of(by)

        r.check("refresh_monitors notices a work-area change under the same key",
                h.engine.refresh_monitors() is True)
        h.settle(0.4)
        after = h.rect_of(xid)
        r.check("window reflowed into its zone as the work area really is",
                h.matches(after, new_zones[idx]),
                f"got={after and after.as_tuple()} want={new_zones[idx].as_tuple()}")
        # The record says where we put the window; if it still points at the old
        # zone rect, swap and undo stop recognising this placement (where_we_left_it
        # would judge the moved window against a rect nobody is in any more).
        place = h.engine.placements.get(xid)
        r.check("placement record follows the reflow",
                place is not None and place.rect == new_zones[idx],
                f"record={place and place.rect.as_tuple()}")
        if by is not None:
            r.check("hand-placed window untouched",
                    h.matches(h.rect_of(by), by_before),
                    f"{by_before and by_before.as_tuple()}")
        r.check("a second look finds nothing more to do",
                h.engine.refresh_monitors() is False)
    finally:
        h.destroy_windows()


SCENARIOS = {
    "math": test_math,
    "placement": test_placement,
    "keyboard": test_keyboard,
    "drag": test_drag,
    "swap": test_swap,
    "recycled": test_recycled,
    "stack": test_stack,
    "cycle": test_cycle,
    "span": test_span,
    "junction": test_junction,
    "status": test_status,
    "workarea": test_workarea,
    "guard": test_guard,
    # Runs on demand only: see test_swap_by_drag's docstring. `python3
    # tools/test_drag.py swap_drag` is how to run it, and a failure there means the
    # scripted gesture never reached the watcher, not that swapping is broken.
    "swap_drag": test_swap_by_drag,
}

#: Everything except the scenarios that need a human's hands off the mouse.
DEFAULT_SCENARIOS = tuple(n for n in SCENARIOS if n != "swap_drag")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("names", nargs="*", help="scenarios to run (default: all)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    names = list(args.names) or list(DEFAULT_SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        ap.error(f"unknown scenario(s): {', '.join(unknown)} "
                 f"(choose from {', '.join(SCENARIOS)})")

    print(f"display {os.environ.get('DISPLAY')}  monitors: "
          f"{', '.join(m.name for m in list_monitors())}\n")
    h = Harness(verbose=args.verbose)
    results = Results(verbose=args.verbose)
    try:
        for name in names:
            try:
                SCENARIOS[name](h, results)
            except Exception as exc:  # keep going, report at the end
                results.fail(name, f"exception: {exc.__class__.__name__}: {exc}")
                if args.verbose:
                    import traceback

                    traceback.print_exc()
    finally:
        h.destroy_windows()
        h.overlay.destroy()
    return results.summary()


if __name__ == "__main__":
    raise SystemExit(main())
