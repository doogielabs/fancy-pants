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

These drive the watcher with synthetic events and a stub X connection - no
display, no pointer - because the question is purely "which window did you pick,
and why". The Firefox case that started this is scenario 4: a window created
while the button is held must never be claimed, and must still be zoned later.

    ./tools/test_watcher.py
"""

from __future__ import annotations

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X  # noqa: E402

from fancyzones.display import Monitor  # noqa: E402
from fancyzones.geometry import Rect  # noqa: E402
from fancyzones.watcher import DragWatcher  # noqa: E402
from fancyzones.xwin import WindowInfo  # noqa: E402


class StubXWin:
    """Just the three things the watcher asks an XWin for."""

    def __init__(self) -> None:
        self.pointer_state = (0, 0, 0)
        #: Windows hit-testable by topmost_at, bottom of the stack first.
        self.stack: list[WindowInfo] = []

    def add(self, info: WindowInfo) -> None:
        self.stack.append(info)

    def pointer(self) -> tuple[int, int, int]:
        return self.pointer_state

    def topmost_at(self, x, y, windows=None, slop=0):
        for inf in reversed(self.stack):
            if inf.frame_rect.contains(x, y, slop):
                return inf
        return None

    def is_viewable(self, xid: int) -> bool:
        return any(i.xid == xid for i in self.stack)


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
        self.w = DragWatcher(
            self.xw, lambda: [self.mon], lambda m: self.zones, trigger="shift",
            on_start=lambda d: self.started.append(d.xid),
        )

    def appear(self, info: WindowInfo) -> None:
        """A window that existed before we started watching."""
        self.xw.add(info)
        self.w.handle_x_event(mapped(info.frame))
        self.w.handle_x_event(mapped(info.xid))
        self.w.handle_x_event(configure(info.frame, info.frame_rect.x,
                                        info.frame_rect.y,
                                        info.frame_rect.w, info.frame_rect.h))

    def born_now(self, info: WindowInfo) -> None:
        """A window created and mapped right now, while the button is held."""
        self.xw.add(info)
        self.w.handle_x_event(mapped(info.frame))
        self.w.handle_x_event(mapped(info.xid))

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

    # --- tearing a tab out of Firefox -------------------------------------
    rig = Rig()
    rig.appear(a)
    rig.idle()
    tab = window(0xC0, 0xD0, Rect(280, 210, 500, 400), "torn-off tab")
    rig.hold(300, 220)            # button down on the tab strip of the browser
    rig.born_now(tab)             # Firefox creates the new window under the pointer
    rig.move(tab, 320, 240)       # and moves it itself as the drag continues
    rig.hold(340, 260)
    r.check("a window created during this press is never claimed",
            rig.w.drag is None,
            f"claimed {rig.w.drag.info.title if rig.w.drag else None}")

    # ... and once the browser has finished with it, it zones normally.
    rig.xw.pointer_state = (0, 0, 0)
    rig.w.tick()                  # released
    rig.move(tab, 360, 300)
    rig.hold(500, 420)
    r.check("the torn-off window can be dragged afterwards",
            rig.w.drag is not None and rig.w.drag.xid == tab.xid,
            f"drag={rig.w.drag.info.title if rig.w.drag else None}")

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
