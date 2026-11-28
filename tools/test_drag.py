#!/usr/bin/env python3
"""End-to-end tests for fancy-zones against the live window manager.

These run against your real display: they create throwaway windows, simulate a
titlebar drag with the XTEST extension (so Muffin sees exactly what it would see
from a hand), and assert the window ends up inside the expected zone.

    ./tools/test_drag.py            # all scenarios
    ./tools/test_drag.py -v         # verbose, slow enough to watch
    ./tools/test_drag.py keyboard   # single scenario

Scenarios:
    math       zone fraction -> pixel resolution, gap handling
    keyboard   Super+Alt+N style snap of the focused window
    drag       simulated pointer drag with overlay
    swap       dropping onto an occupied zone swaps both windows
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X, XK, Xatom  # noqa: E402
from Xlib.ext import xtest  # noqa: E402,F401  (registers d.xtest_fake_input)

from fancyzones._gi import GLib, Gtk  # noqa: E402
from fancyzones.config import Config  # noqa: E402
from fancyzones.defaults import seed  # noqa: E402
from fancyzones.display import list_monitors  # noqa: E402
from fancyzones.engine import Engine  # noqa: E402
from fancyzones.geometry import Rect, ZoneFrac  # noqa: E402
from fancyzones.overlay import OverlaySet  # noqa: E402
from fancyzones.xwin import XWin  # noqa: E402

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
    def make_window(self, rect: Rect, title: str) -> int:
        w = self.xw.root.create_window(
            x=rect.x, y=rect.y, width=rect.w, height=rect.h, border_width=0,
            depth=self.xw.screen.root_depth,
            background_pixel=self.xw.screen.white_pixel,
            event_mask=X.ExposureMask | X.StructureNotifyMask | X.ButtonPressMask,
        )
        w.set_wm_name(title)
        w.set_wm_class("fztest", "Fztest")
        hints = [1 | 4, rect.x, rect.y, rect.w, rect.h] + [0] * 7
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
    from fancyzones.config import Layout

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
    r.check(
        "gap insets the outer edge by half",
        g[0].x - mon.work.x == 5,
        f"delta={g[0].x - mon.work.x}",
    )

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
    h.settle(0.3)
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


def test_swap(h: Harness, r: Results) -> None:
    print("swap: dropping onto an occupied zone exchanges windows")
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
    h.destroy_windows()


SCENARIOS = {
    "math": test_math,
    "keyboard": test_keyboard,
    "drag": test_drag,
    "swap": test_swap,
}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("names", nargs="*", help="scenarios to run (default: all)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    names = list(args.names) or list(SCENARIOS)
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
