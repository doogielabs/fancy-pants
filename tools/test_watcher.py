#!/usr/bin/env python3
"""Who is being dragged? Regression tests for the watcher's attribution.

The detector cannot see the button press (the window manager owns the pointer
during a move), so it infers the dragged window from a few signals, and every one
of them can be satisfied by something the user never touched:

  * browsers and Electron apps reconfigure small helper windows in bursts,
  * menus, tooltips and drag images appear under the pointer,
  * tearing a tab out of Firefox creates a brand-new window there and the browser
    keeps driving it,
  * a configure also arrives for a pure restack, where nothing moved at all.

These drive the watcher with synthetic events and a stub X connection - no display
and no pointer, because the question is purely "which window did you pick, and
why". Two cases matter most:

  * the Firefox case that started this: a window created while the button is held
    must never be claimed, and must still be zoned later;
  * the tear-off, where the gesture produces a window instead of moving one. Firefox
    makes it after the release and moves nothing while the button is held; Chromium
    makes it partway through the drag and moves it itself. Both must land in the zone
    the gesture ended over, and neither may be claimed as a drag - which is why birth
    is judged against the start of the press, not its end.

The timed rules are waited out for real rather than with a fake clock: a settle
delay that only exists against ``time.monotonic()`` is worth testing that way.

    ./tools/test_watcher.py
"""

from __future__ import annotations

import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X  # noqa: E402

from fancypants.display import Monitor  # noqa: E402
from fancypants.geometry import Rect  # noqa: E402
from fancypants.watcher import DragWatcher  # noqa: E402
from fancypants.xwin import WindowInfo  # noqa: E402


class StubXWin:
    """Just what the watcher asks an :class:`XWin` for - keep it in step with the
    real class, or a change to one of those calls only fails against a display."""

    def __init__(self) -> None:
        self.pointer_state = (0, 0, 0)
        #: Windows hit-testable by topmost_at, bottom of the stack first.
        self.stack: list[WindowInfo] = []
        #: frame xid -> where it is now. Where a window is belongs to the
        #: connection, not to the description of it: scenarios share window
        #: objects, and mutating those would leak one scenario's moves into the
        #: next - which then read as "this window moved" for a restack.
        self.pos: dict[int, Rect] = {}

    def add(self, info: WindowInfo) -> None:
        self.stack.append(info)
        self.pos[info.frame] = info.frame_rect

    def relocate(self, info: WindowInfo, rect: Rect) -> None:
        """The window is somewhere else now, because the WM moved it."""
        self.pos[info.frame] = rect

    def pointer(self) -> tuple[int, int, int]:
        return self.pointer_state

    def topmost_at(self, x, y, windows=None, slop=0):
        for inf in reversed(windows or self.stack):
            # Mirror the real class: minimized windows are invisible and must
            # not pose as the window under the pointer.
            if inf.minimized:
                continue
            if self.pos.get(inf.frame, inf.frame_rect).contains(x, y, slop):
                return inf
        return None

    def is_viewable(self, xid: int) -> bool:
        return any(i.xid == xid for i in self.stack)

    def forget(self, xid: int) -> None:
        """The real XWin drops its frame/method caches; this stub keeps none."""


def window(xid: int, frame: int, rect: Rect, title: str) -> WindowInfo:
    return WindowInfo(xid=xid, frame=frame, rect=rect, extents=(0, 0, 0, 0),
                      wclass=("fztest", "Fztest"), title=title, minimized=False)


def configure(xid: int, x: int, y: int, w: int, h: int):
    return types.SimpleNamespace(type=X.ConfigureNotify, window=xid,
                                 x=x, y=y, width=w, height=h)


def mapped(xid: int):
    return types.SimpleNamespace(type=X.MapNotify, window=xid)


class Rig:
    """A watcher over one display with two zones, plus a stub connection."""

    def __init__(self) -> None:
        self.xw = StubXWin()
        self.mon = Monitor(name="TEST", geom=Rect(0, 0, 2000, 1200),
                           work=Rect(0, 0, 2000, 1200), primary=True)
        self.zones = [Rect(0, 0, 1000, 1200), Rect(1000, 0, 1000, 1200)]
        self.started: list[int] = []
        #: Releases of a tracked drag: (xid, zones the drop fills).
        self.ended: list[tuple[int, tuple[int, ...]]] = []
        #: Tear-offs the watcher reported, in order.
        self.torn: list = []
        self.w = DragWatcher(
            self.xw, lambda: [self.mon], lambda m: self.zones, trigger="shift",
            on_start=lambda d: self.started.append(d.xid),
            on_end=lambda d, z: self.ended.append((d.xid, d.target_zones)),
            on_tearoff=lambda t: self.torn.append(t),
        )

    def _register(self, info: WindowInfo) -> None:
        """Put a window on the fake connection and report it as X would.

        Mapping configures the window once at its initial position (measured in
        probe_events.py), for frame and client. That first sight matters: moves are
        judged against the last geometry seen, so a window that was never
        configured has nothing to move away from.
        """
        self.xw.add(info)
        self.w.handle_x_event(mapped(info.frame))
        self.w.handle_x_event(mapped(info.xid))
        self.w.handle_x_event(configure(info.frame, info.frame_rect.x,
                                        info.frame_rect.y,
                                        info.frame_rect.w, info.frame_rect.h))
        self.w.handle_x_event(configure(info.xid, info.rect.x, info.rect.y,
                                        info.rect.w, info.rect.h))

    def appear(self, info: WindowInfo) -> None:
        """A window that existed before we started watching."""
        self._register(info)

    def born_now(self, info: WindowInfo) -> None:
        """A window created and mapped right now - a tab being torn out."""
        self._register(info)

    def idle(self) -> None:
        """One tick with nothing held: fixes the 'button last released' moment."""
        self.xw.pointer_state = (0, 0, 0)
        self.w.tick()

    def hold(self, x: int, y: int, shift: bool = True) -> None:
        mask = X.Button1Mask | (X.ShiftMask if shift else 0)
        self.xw.pointer_state = (x, y, mask)
        self.w.tick()

    def move(self, info: WindowInfo, x: int, y: int) -> None:
        """Frame and client configure at a new position, as Muffin does."""
        self.w.handle_x_event(configure(info.frame, x, y,
                                        info.frame_rect.w, info.frame_rect.h))
        self.w.handle_x_event(configure(info.xid, x, y + 32,
                                        info.rect.w, info.rect.h))
        self.xw.relocate(info, Rect(x, y, info.frame_rect.w, info.frame_rect.h))

    def release(self, x: int, y: int) -> None:
        """The tick on which the button is no longer held, at this point."""
        self.xw.pointer_state = (x, y, 0)
        self.w.tick()

    def ticks_while_idle(self, seconds: float) -> None:
        """Keep ticking with nothing held, so timed rules get their chance.

        The watcher measures real time, so a tear-off has to wait out its settle
        delay the same way the daemon would; faking the clock would test something
        the running code never does.
        """
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.xw.pointer_state = (0, 0, 0)
            self.w.tick()
            time.sleep(0.01)

    def tear_off(self, from_pt: tuple[int, int], to_pt: tuple[int, int],
                 tab: WindowInfo | None = None, hold_for: float = 0.25,
                 shift: bool = True) -> None:
        """The whole Firefox gesture: press a tab, drag, release, window appears.

        Nothing managed moves while the button is held - that is what makes it a
        tear-off rather than a drag - and the new window is mapped only after the
        release, roughly where the cursor was.
        """
        self.hold(*from_pt, shift=shift)
        time.sleep(hold_for)
        self.release(*to_pt)
        if tab is not None:
            self.born_now(tab)


class Report:
    def __init__(self) -> None:
        self.ok = 0
        self.bad: list[str] = []

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.ok += 1
            print(f"  PASS  {name}" + (f"  ({detail})" if detail else ""))
        else:
            self.bad.append(name)
            print(f"  FAIL  {name}: {detail or 'condition false'}")
        return bool(cond)


def main() -> int:
    r = Report()
    a = window(0xA0, 0xF0, Rect(100, 100, 400, 300), "browser")
    b = window(0xB0, 0xE0, Rect(900, 500, 400, 300), "terminal")

    # --- a real drag is still detected ------------------------------------
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.move(a, 120, 110)
    rig.hold(300, 200)
    r.check("a window that moved under the held button is dragged",
            rig.w.drag is not None and rig.w.drag.xid == a.xid,
            f"drag={rig.w.drag.info.title if rig.w.drag else None}")

    # --- something else moving must not drag what is merely under the pointer
    rig = Rig()
    rig.appear(a)
    rig.appear(b)
    rig.idle()
    helper = 0x999                # a 1x1 helper window: unmanaged, always moving
    rig.w.handle_x_event(configure(helper, -99, -99, 1, 1))
    rig.w.handle_x_event(configure(helper, 250, 300, 1, 1))
    rig.hold(300, 200)            # pointer over the browser, which never moved
    r.check("another window's configure does not drag the one under the pointer",
            rig.w.drag is None,
            f"claimed {rig.w.drag.info.title if rig.w.drag else None}")
    rig.move(a, 130, 120)         # now the browser really moves
    rig.hold(300, 200)
    r.check("and the same press starts as soon as it does move",
            rig.w.drag is not None and rig.w.drag.xid == a.xid,
            f"drag={rig.w.drag.info.title if rig.w.drag else None}")

    # --- a configure that changed nothing is not a move -------------------
    rig = Rig()
    rig.appear(a)
    rig.idle()
    for _ in range(3):            # restacks, focus raises: same geometry
        rig.w.handle_x_event(configure(a.frame, 100, 100, 400, 300))
    rig.hold(300, 200)
    r.check("a restack (same geometry) is not a move", rig.w.drag is None,
            f"claimed {rig.w.drag.info.title if rig.w.drag else None}")

    # --- a minimized window parked above the drag must not block it -------
    # Firefox keeps invisible helpers of ~2000x1400 mapped and on top of the
    # stacking list; a hit-test that answered for one of them starved every
    # gesture whose pointer crossed that old footprint.
    rig = Rig()
    rig.appear(a)
    ghost = window(0xC0, 0xD0, Rect(0, 0, 2000, 1200), "")
    ghost.minimized = True
    rig.appear(ghost)            # stacked above the browser, but invisible
    rig.idle()
    rig.move(a, 120, 110)
    rig.hold(300, 200)
    r.check("a minimized window stacked on top does not steal the gesture",
            rig.w.drag is not None and rig.w.drag.xid == a.xid,
            f"drag={rig.w.drag.info.title if rig.w.drag else None}")

    # --- tearing a tab out: the window appears mid-press -------------------
    rig = Rig()
    rig.appear(a)
    rig.idle()
    tab = window(0xC0, 0xD0, Rect(280, 210, 500, 400), "torn-off tab")
    rig.hold(300, 220)            # button down on the tab strip of the browser
    rig.born_now(tab)             # the browser makes the new window under it...
    rig.move(tab, 320, 240)       # ...and moves it itself as the drag continues
    rig.hold(340, 260)
    r.check("a window created during this press is followed as a tear-off",
            rig.w.drag is not None and rig.w.drag.tearoff,
            f"drag={rig.w.drag.info.title if rig.w.drag else None}")

    # ... and once the browser has finished with it, it zones normally.
    rig.xw.pointer_state = (0, 0, 0)
    rig.w.tick()                  # released
    rig.move(tab, 360, 300)
    rig.hold(500, 420)
    r.check("the torn-off window is an ordinary drag afterwards",
            rig.w.drag is not None and rig.w.drag.xid == tab.xid
            and not rig.w.drag.tearoff,
            f"drag={rig.w.drag.info.title if rig.w.drag else None},"
            f"tearoff={getattr(rig.w.drag, 'tearoff', None)}")

    # --- our own placement is not a user drag -----------------------------
    rig = Rig()
    rig.appear(b)
    rig.idle()
    rig.w.note_self_move(b.frame, b.xid)
    rig.move(b, 1010, 520)        # the snap itself
    rig.hold(1100, 600)
    r.check("a window we just snapped does not look like a drag",
            rig.w.drag is None,
            f"claimed {rig.w.drag.info.title if rig.w.drag else None}")

    # --- the trigger still has to be held ---------------------------------
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.move(a, 140, 130)
    rig.hold(300, 200, shift=False)
    r.check("without the trigger held, nothing starts", rig.w.drag is None)

    # --- a window that died mid-drag cancels it ---------------------------
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.move(a, 150, 140)
    rig.hold(300, 200)
    if rig.w.drag:
        rig.w.handle_x_event(types.SimpleNamespace(type=X.DestroyNotify,
                                                   window=a.xid))
        r.check("the drag is cancelled when its window dies", rig.w.drag is None)
    else:
        r.check("the drag is cancelled when its window dies", False,
                "no drag to cancel")

    # --- tearing a tab out: nothing to drag, but a zone was pointed at -------
    rig = Rig()
    rig.appear(a)
    rig.idle()
    tab = window(0xC0, 0xD0, Rect(420, 820, 600, 300), "torn-off tab")
    rig.tear_off((300, 200), (500, 900), tab)      # released over zone 1
    rig.ticks_while_idle(0.25)
    r.check("a window appearing after a Shift press goes in the zone pointed at",
            len(rig.torn) == 1 and rig.torn[0].xid == tab.xid
            and rig.torn[0].indices == (0,),
            f"{[(t.info.title, t.indices) for t in rig.torn]}")

    # ... without the trigger held it still works in "always" mode - Chromium
    #     cancels its own tab drag when a key is pressed mid-flight, so a gesture
    #     that needed the trigger could never be completed there.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.tear_off((300, 200), (500, 900),
                 window(0xC1, 0xD1, Rect(420, 820, 600, 300), "tab, no trigger"),
                 shift=False)
    rig.ticks_while_idle(0.25)
    r.check("always mode needs no modifier", len(rig.torn) == 1,
            f"{len(rig.torn)} reported")

    # ... and the conservative mode does require it.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.w.tearoff = "trigger"
    rig.tear_off((300, 200), (500, 900),
                 window(0xC7, 0xD7, Rect(420, 820, 600, 300), "tab, no trigger"),
                 shift=False)
    rig.ticks_while_idle(0.25)
    r.check("trigger mode leaves it alone without the trigger", not rig.torn)

    # ... a click is not a gesture, however briefly a window appears after it.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.tear_off((300, 200), (500, 900),
                 window(0xC2, 0xD2, Rect(420, 820, 600, 300), "popup"),
                 hold_for=0.0)
    rig.ticks_while_idle(0.25)
    r.check("a quick Shift-click does not arm anything", not rig.torn)

    # ... released in the gap between zones: no target, so nothing to do.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.zones = [Rect(0, 0, 900, 1200), Rect(1100, 0, 900, 1200)]
    rig.tear_off((300, 200), (1000, 900),
                 window(0xC3, 0xD3, Rect(1000, 820, 600, 300), "tab in the gap"))
    rig.ticks_while_idle(0.25)
    r.check("released between zones: nothing is claimed", not rig.torn)

    # ... released on the line: same spanning rule as a normal drop.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.tear_off((300, 200), (1000, 900),
                 window(0xC5, 0xD5, Rect(960, 820, 600, 300), "tab on the line"))
    rig.ticks_while_idle(0.25)
    r.check("released on the line, a tear-off takes both zones",
            len(rig.torn) == 1 and rig.torn[0].indices == (0, 1),
            f"{[t.indices for t in rig.torn]}")

    # ... nothing appears at all (a text selection): the arm expires rather than
    #     blaming the window that was already under the cursor.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.tear_off((300, 200), (300, 350), None)
    rig.ticks_while_idle(0.9)
    r.check("when no window appears, the one already there is not blamed",
            not rig.torn, f"{[(t.info.title, t.indices) for t in rig.torn]}")

    # ... a real drag owns its release: only the dragged window moves.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.hold(300, 200)
    rig.move(a, 200, 700)             # the browser itself is being dragged
    rig.hold(500, 900)                # ... now over zone 1
    started = rig.w.drag is not None and rig.w.drag.xid == a.xid
    rig.release(500, 900)
    rig.born_now(window(0xC4, 0xD4, Rect(420, 820, 600, 300), "late window"))
    rig.ticks_while_idle(0.25)
    r.check("a real drag still starts", started)
    r.check("and its release does not also place something else", not rig.torn)

    # --- Chromium's timing, no keys held --------------------------------------
    # Measured on Chromium 157: the tab window appears about a quarter of the way
    # into the press and the browser moves it itself. It is followed, so the zones
    # light up while the tab travels, but never held - nothing moves until release.
    # No modifier is involved, because pressing one mid-drag cancels Chromium's own
    # drag; that is what "always" mode is for.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    tab = window(0xC8, 0xD8, Rect(900, 300, 1230, 1066), "New Tab - Chromium")
    rig.hold(950, 350, shift=False)         # press on the tab strip, no keys held
    rig.born_now(tab)                       # Chromium makes the window mid-drag...
    rig.move(tab, 500, 700)                 # ...and moves it with the cursor
    rig.hold(620, 820, shift=False)
    tracked = rig.w.drag is not None and rig.w.drag.tearoff
    time.sleep(0.2)                         # the drag goes on for a moment
    rig.release(600, 800)                   # over zone 1
    rig.ticks_while_idle(0.3)
    r.check("a mid-drag window is followed without any key held", tracked)
    r.check("its release places it in the zone the drag ended over",
            rig.ended == [(tab.xid, (0,))], f"{rig.ended}")
    r.check("and the post-release path does not also fire", not rig.torn)

    # ... in conservative mode a tear-off with no key is left to the browser.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.w.tearoff = "trigger"
    tab2 = window(0xC9, 0xD9, Rect(900, 300, 1230, 1066), "New Tab - Chromium")
    rig.hold(950, 350, shift=False)
    rig.born_now(tab2)
    rig.move(tab2, 500, 700)
    rig.hold(620, 820, shift=False)
    time.sleep(0.2)
    rig.release(600, 800)
    rig.ticks_while_idle(0.3)
    r.check("trigger mode leaves a keyless tear-off entirely alone",
            rig.w.drag is None and not rig.ended and not rig.torn,
            f"drag={rig.w.drag} ended={rig.ended} torn={len(rig.torn)}")

    # ... the setting turns the whole thing off.
    rig = Rig()
    rig.appear(a)
    rig.idle()
    rig.w.tearoff = "off"
    rig.tear_off((300, 200), (500, 900),
                 window(0xC6, 0xD6, Rect(420, 820, 600, 300), "tab, setting off"))
    rig.ticks_while_idle(0.25)
    r.check("snap_torn_off_tabs=false leaves torn-off tabs alone", not rig.torn)

    # --- bookkeeping is pruned when windows go away ------------------------
    rig = Rig()
    rig.appear(a)
    helper = 0x777
    rig.w.handle_x_event(configure(helper, 10, 10, 40, 40))
    rig.w.handle_x_event(mapped(helper))
    rig.w.handle_x_event(types.SimpleNamespace(type=X.DestroyNotify, window=helper))
    r.check("bookkeeping for a destroyed window is dropped",
            helper not in rig.w._geom and helper not in rig.w._born,
            f"geom={len(rig.w._geom)} born={len(rig.w._born)}")

    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
