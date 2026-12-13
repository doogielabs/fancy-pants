#!/usr/bin/env python3
"""What we believe about a window's decoration - no display required.

Two properties describe how much of a window is decoration, and both can mislead in
opposite directions:

* ``_NET_FRAME_EXTENTS`` is a claim about a decoration the window manager never drew.
  Orca Slicer is the real case: it publishes 32 px on top while sitting as a direct
  child of the root, reparented by nobody, because it paints its own title bar inside
  its client area. Trusting the number placed it a titlebar *below* the top of every
  zone - and since the same number verifies the placement, the daemon logged
  "off by 0px" while the user watched a gap.
* ``_GTK_FRAME_EXTENTS`` is a margin GTK paints *inside* the window as its drop
  shadow. Discord sets 16,16,10,32 with no frame at all, so its client is bigger than
  what you see: placing the client on the tile left the visible window inset by those
  margins - it "sits smaller than the zone".

The rules under test: a WM decoration only counts when there is a frame window that
could paint it, and a client-side margin counts with a **negative** sign so that
placement overshoots. Everything else - where a snap puts a window, how the drop is
verified, which rect a drag is hit-tested against - derives from that one number.

    ./tools/test_xwin.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancypants.geometry import Rect  # noqa: E402
from fancypants.xwin import (WindowInfo, XWin, client_for_visible,  # noqa: E402
                             visible_for)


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

    Deliberately narrow: only what :meth:`XWin.extents` asks for. Anything else
    raises, so a change that starts asking new questions has to say why here.
    """

    def __init__(self, table: dict[int, tuple[list[int] | None, int | None,
                                              list[int] | None]]) -> None:
        self.table = table
        self._frame_cache: dict[int, int] = {}
        self._move_method: dict[int, str] = {}

    def win(self, xid: int) -> int:
        return xid

    def _cardinals(self, w, name: str) -> list[int]:
        net, _frame, gtk = self.table[w]
        if name == "_NET_FRAME_EXTENTS":
            return list(net or [])
        if name == "_GTK_FRAME_EXTENTS":
            return list(gtk or [])
        raise AssertionError(f"unexpected property read: {name}")

    def frame_of(self, xid: int) -> int | None:
        return self.table[xid][1]


def main() -> int:
    r = Report()
    CLIENT, FRAME = 0x100, 0x200

    print("\ndecoration is trusted only when a frame exists to paint it")
    reparented = Stub({CLIENT: ([0, 0, 32, 0], FRAME, None)})
    r.check("a reparented window claiming a 32 px titlebar is believed",
            reparented.extents(CLIENT) == (0, 0, 32, 0),
            str(reparented.extents(CLIENT)))

    orca = Stub({CLIENT: ([0, 0, 32, 0], CLIENT, None)})
    r.check("the same claim from a window that is its own frame is refused",
            orca.extents(CLIENT) == (0, 0, 0, 0), str(orca.extents(CLIENT)))

    unknown = Stub({CLIENT: ([0, 0, 32, 0], None, None)})
    r.check("and so is a claim from a window whose tree cannot be read",
            unknown.extents(CLIENT) == (0, 0, 0, 0), str(unknown.extents(CLIENT)))

    print("\nclient-side shadow counts with the opposite sign")
    discord = Stub({CLIENT: (None, CLIENT, [16, 16, 10, 32])})
    r.check("a GTK CSD margin is negative extents",
            discord.extents(CLIENT) == (-16, -16, -10, -32),
            str(discord.extents(CLIENT)))
    both = Stub({CLIENT: ([0, 0, 32, 0], FRAME, [16, 16, 10, 32])})
    r.check("a real titlebar wins when a window claims both",
            both.extents(CLIENT) == (0, 0, 32, 0), str(both.extents(CLIENT)))
    empty = Stub({CLIENT: (None, CLIENT, [0, 0, 0, 0])})
    r.check("an all-zero shadow is nothing, not a negative nothing",
            empty.extents(CLIENT) == (0, 0, 0, 0), str(empty.extents(CLIENT)))
    weird = Stub({CLIENT: (None, CLIENT, [16, 16, -5, 32])})
    r.check("a negative shadow value cannot make the window grow on that side",
            weird.extents(CLIENT) == (-16, -16, 0, -32), str(weird.extents(CLIENT)))

    print("\nthe property itself")
    none = Stub({CLIENT: ([], FRAME, None)})
    r.check("absent property means no decoration", none.extents(CLIENT) == (0, 0, 0, 0))
    wrong = Stub({CLIENT: ([0, 0, 32], FRAME, None)})
    r.check("a malformed property is ignored rather than trusted",
            wrong.extents(CLIENT) == (0, 0, 0, 0), str(wrong.extents(CLIENT)))
    neg = Stub({CLIENT: ([-1, -1, -1, -1], FRAME, None)})
    r.check("a client storing -1 for 'no decoration' does not place at -1",
            neg.extents(CLIENT) == (0, 0, 0, 0), str(neg.extents(CLIENT)))
    wild = Stub({CLIENT: ([0, 0, 999999, 0], FRAME, None)})
    r.check("a wild value is clamped, not packed into an unsigned request",
            wild.extents(CLIENT) == (0, 0, 4096, 0), str(wild.extents(CLIENT)))

    print("\nplacing and measuring are inverses of each other")
    zone = Rect(2168, 1333, 1269, 1048)
    for label, ext in (("WM titlebar", (0, 0, 32, 0)),
                       ("CSD shadow", (-16, -16, -10, -32)),
                       ("nothing", (0, 0, 0, 0))):
        got = visible_for(client_for_visible(zone, ext), ext)
        r.check(f"{label}: where we ask the client to go lands the visible rect "
                "on the zone", got == zone, got.as_tuple())

    # The CSD case in numbers, because the sign is the whole bug: the client has to
    # overshoot the tile on every side by its own shadow.
    want = client_for_visible(zone, (-16, -16, -10, -32))
    r.check("a CSD window is placed outside the tile and made larger than it",
            want == Rect(2152, 1323, 1301, 1090), want.as_tuple())

    print("\nwhat the rest of the app derives from it")
    client = Rect(2168, 1365, 1269, 1016)

    def info(stub: Stub, xid: int, rect: Rect) -> WindowInfo:
        return WindowInfo(xid=xid, frame=stub.frame_of(xid) or xid, rect=rect,
                          extents=stub.extents(xid), wclass=("orca-slicer", "orcaslicer"),
                          title="Untitled - OrcaSlicer", minimized=False,
                          outer=None)

    csd = info(orca, CLIENT, client)
    r.check("a self-decorating window's visible rect is its client rect",
            csd.visible == client, f"{csd.visible.as_tuple()} vs {client.as_tuple()}")
    r.check("and a drag on it is hit-tested against the same rect",
            csd.frame_rect == client, csd.frame_rect.as_tuple())

    ssd = info(reparented, CLIENT, client)
    r.check("a WM-decorated window still counts its titlebar as visible",
            ssd.visible == Rect(2168, 1333, 1269, 1048), ssd.visible.as_tuple())

    dclient = Rect(2168, 1333, 1269, 1048)
    disc = info(discord, CLIENT, dclient)
    r.check("a CSD window's visible rect is the client minus its shadow",
            disc.visible == Rect(2184, 1343, 1237, 1006), disc.visible.as_tuple())

    print("\nwhat doctor prints when the two disagree")
    _claims, used = reparented.decoration_claims(CLIENT)
    r.check("a window we believe is reported as believing it",
            _claims["net"] == used == (0, 0, 32, 0) and not _claims["gtk"],
            str(_claims))
    claims, used = discord.decoration_claims(CLIENT)
    r.check("a CSD window reports the shadow and the negative value we place by",
            claims["gtk"] == (16, 16, 10, 32) and used == (-16, -16, -10, -32)
            and not claims["reparented"],
            f"{claims} vs {used}")
    claims, used = orca.decoration_claims(CLIENT)
    r.check("a phantom titlebar reports the claim and the zero we use instead",
            claims["net"] == (0, 0, 32, 0) and used == (0, 0, 0, 0)
            and not claims["reparented"],
            f"{claims} vs {used}")

    print("\nmemory of a window that went away")
    stub = Stub({CLIENT: ([0, 0, 32, 0], FRAME, None),
                 0x300: ([0, 0, 0, 0], 0x300, None)})
    stub._move_method[CLIENT] = "configure"
    stub.forget(CLIENT)
    r.check("forgetting a client drops its frame and the route that worked for it",
            CLIENT not in stub._frame_cache and CLIENT not in stub._move_method)
    stub2 = Stub({CLIENT: ([0, 0, 32, 0], FRAME, None)})
    stub2._frame_cache[CLIENT] = FRAME
    stub2.forget(FRAME)          # the decoration usually dies just before its client
    r.check("forgetting a frame drops every client that pointed at it",
            CLIENT not in stub2._frame_cache, str(stub2._frame_cache))

    print("\nthe hit-test only answers with windows the user can see")
    # Minimized windows stay mapped and in Muffin's stacking list at their last
    # rectangle. Two invisible Firefox helpers (_NET_WM_STATE_HIDDEN, ~2000x1400)
    # answered topmost_at for every point inside their footprint, so no dragged
    # window ever matched the hit-test and tiles stayed dark across half a
    # monitor - while is_viewable() cheerfully reported them as fine.
    seen = WindowInfo(xid=CLIENT, frame=FRAME, rect=Rect(100, 100, 400, 300),
                      extents=(0, 0, 0, 0), wclass=("xterm", "XTerm"),
                      title="terminal", minimized=False)
    ghost = WindowInfo(xid=0x300, frame=0x301, rect=Rect(50, 50, 900, 800),
                       extents=(0, 0, 0, 0), wclass=("navigator", "Firefox"),
                       title="", minimized=True)
    stub = Stub({})              # an explicit list never touches the connection
    hit = stub.topmost_at(200, 200, windows=[seen, ghost])
    r.check("a minimized window stacked above the point does not answer",
            hit is seen, f"got {hit.title if hit else None}")
    hit = stub.topmost_at(700, 700, windows=[seen, ghost])
    r.check("and where only the ghost reaches, the answer is still nothing",
            hit is None, f"got {hit.title if hit else None}")

    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
