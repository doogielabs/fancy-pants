#!/usr/bin/env python3
"""What we believe about a window's decoration - no display required.

``_NET_FRAME_EXTENTS`` is a claim made by the client, and for some clients it
describes a decoration the window manager never drew. Orca Slicer is the real case:
it publishes 32 px on top while sitting as a direct child of the root, reparented by
nobody, because it paints its own title bar inside its client area. Trusting the
number placed it a titlebar below the top of every zone - and since the same number
verifies the placement, the daemon logged "off by 0px" while the user watched a gap.

The rule under test: a decoration only counts when there is a frame window that
could paint it. Everything else - where a snap puts the window, how the drop is
verified, which rect a drag is hit-tested against - is derived from that one number.

    ./tools/test_xwin.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancyzones.geometry import Rect  # noqa: E402
from fancyzones.xwin import WindowInfo, XWin  # noqa: E402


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


class Stub(XWin):
    """An XWin whose property reads and tree walks come from a table.

    Deliberately narrow: only the two calls :meth:`XWin.extents` makes. Anything
    else raises, so a change that starts asking new questions has to say why here.
    """

    def __init__(self, table: dict[int, tuple[list[int], int | None]]) -> None:
        self.table = table
        self._frame_cache: dict[int, int] = {}
        self._move_method: dict[int, str] = {}

    def win(self, xid: int) -> int:
        return xid

    def _cardinals(self, w, name: str) -> list[int]:
        assert name == "_NET_FRAME_EXTENTS", f"unexpected property read: {name}"
        return list(self.table[w][0])

    def frame_of(self, xid: int) -> int | None:
        return self.table[xid][1]


def main() -> int:
    r = Report()
    CLIENT, FRAME = 0x100, 0x200

    print("\ndecoration is trusted only when a frame exists to paint it")
    reparented = Stub({CLIENT: ([0, 0, 32, 0], FRAME)})
    r.check("a reparented window claiming a 32 px titlebar is believed",
            reparented.extents(CLIENT) == (0, 0, 32, 0),
            str(reparented.extents(CLIENT)))

    orca = Stub({CLIENT: ([0, 0, 32, 0], CLIENT)})
    r.check("the same claim from a window that is its own frame is refused",
            orca.extents(CLIENT) == (0, 0, 0, 0), str(orca.extents(CLIENT)))

    unknown = Stub({CLIENT: ([0, 0, 32, 0], None)})
    r.check("and so is a claim from a window whose tree cannot be read",
            unknown.extents(CLIENT) == (0, 0, 0, 0), str(unknown.extents(CLIENT)))

    print("\nthe property itself")
    none = Stub({CLIENT: ([], FRAME)})
    r.check("absent property means no decoration", none.extents(CLIENT) == (0, 0, 0, 0))
    wrong = Stub({CLIENT: ([0, 0, 32], FRAME)})
    r.check("a malformed property is ignored rather than trusted",
            wrong.extents(CLIENT) == (0, 0, 0, 0), str(wrong.extents(CLIENT)))
    neg = Stub({CLIENT: ([-1, -1, -1, -1], FRAME)})
    r.check("a client storing -1 for 'no decoration' does not place at -1",
            neg.extents(CLIENT) == (0, 0, 0, 0), str(neg.extents(CLIENT)))
    wild = Stub({CLIENT: ([0, 0, 999999, 0], FRAME)})
    r.check("a wild value is clamped, not packed into an unsigned request",
            wild.extents(CLIENT) == (0, 0, 4096, 0), str(wild.extents(CLIENT)))

    print("\nwhat the rest of the app derives from it")
    client = Rect(2168, 1365, 1269, 1016)

    def info(stub: Stub, xid: int, rect: Rect) -> WindowInfo:
        return WindowInfo(xid=xid, frame=stub.frame_of(xid) or xid, rect=rect,
                          extents=stub.extents(xid), wclass=("orca-slicer", "orcaslicer"),
                          title="Untitled - OrcaSlicer", minimized=False,
                          outer=Rect(rect.x - stub.extents(xid)[2], rect.y,
                                     rect.w, rect.h))

    csd = info(orca, CLIENT, client)
    r.check("a self-decorating window's visible rect is its client rect",
            csd.visible == client, f"{csd.visible.as_tuple()} vs {client.as_tuple()}")
    r.check("and a drag on it is hit-tested against the same rect",
            csd.frame_rect == client, csd.frame_rect.as_tuple())

    ssd = info(reparented, CLIENT, client)
    r.check("a WM-decorated window still counts its titlebar as visible",
            ssd.visible == Rect(2168, 1333, 1269, 1048), ssd.visible.as_tuple())

    print("\nmemory of a window that went away")
    stub = Stub({CLIENT: ([0, 0, 32, 0], FRAME), 0x300: ([0, 0, 0, 0], 0x300)})
    stub._move_method[CLIENT] = "configure"
    stub.forget(CLIENT)
    r.check("forgetting a client drops its frame and the route that worked for it",
            CLIENT not in stub._frame_cache and CLIENT not in stub._move_method)
    stub2 = Stub({CLIENT: ([0, 0, 32, 0], FRAME)})
    stub2._frame_cache[CLIENT] = FRAME
    stub2.forget(FRAME)          # the decoration usually dies just before its client
    r.check("forgetting a frame drops every client that pointed at it",
            CLIENT not in stub2._frame_cache, str(stub2._frame_cache))

    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
