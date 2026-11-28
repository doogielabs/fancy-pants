#!/usr/bin/env python3
"""Does the identify flash leave the desktop clickable? Measure it, do not assume.

The flash now covers a whole display, and unlike the drag overlay it takes input -
clicking the chip has to dismiss it. Left at that, it would also mean three seconds
during which nothing on that display can be clicked, so the window's *input shape*
is cut down to the chip. This checks the three things that have to be true at once:

  1. a click on a zone, away from the chip, reaches the window underneath;
  2. that click does not dismiss the flash (it was not for us);
  3. a click on the chip dismisses it and does not reach the window underneath.

Method: an override-redirect probe window covering the display, selected for button
presses, raised above Cinnamon's own desktop window - which covers every monitor and
would otherwise take the click first, making any result look like "eaten". Clicks are
synthesised with XTEST, so **this moves the real pointer for a few seconds**. It is
harmless in one specific way worth knowing: the probe sits under every click it makes,
so no application on the desktop receives them.

Two traps here cost a debugging session each, and both are in
``docs/platform-notes.md``:

  * python-xlib buffers events, so ``select()`` on the connection fd can report
    nothing while events sit queued - drain with ``pending_events()``;
  * ``query_pointer().child`` answers which window is really under the pointer, and
    is the only way to know the probe was where it should have been.

    ./tools/check_click_through.py [MONITOR]
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X  # noqa: E402
from Xlib.display import Display  # noqa: E402
from Xlib.ext import xtest  # noqa: E402  (registers Display.xtest_fake_input)

from fancypants import identify  # noqa: E402
from fancypants._gi import Gtk  # noqa: E402
from fancypants.config import Config  # noqa: E402
from fancypants.display import list_monitors  # noqa: E402
from fancypants.geometry import resolve_zones  # noqa: E402
from fancypants.identify import Chip, badge_lines, badge_rect, flash  # noqa: E402


def main() -> int:
    monitors = list_monitors()
    if not monitors:
        print("no displays found")
        return 1
    want = sys.argv[1].lower() if len(sys.argv) > 1 else None
    m = next((x for x in monitors if not want or x.name.lower() == want), monitors[0])

    cfg = Config.load()
    conn = Display()
    root = conn.screen().root
    probe = root.create_window(m.geom.x, m.geom.y, m.geom.w, m.geom.h, 0,
                               root.get_geometry().depth, X.InputOutput,
                               event_mask=X.ButtonPressMask,
                               override_redirect=True)
    probe.map()
    conn.flush()
    # Without this the desktop's own window is the topmost one and takes every click.
    probe.configure(stack_mode=X.Above)
    conn.flush()

    def pump(seconds: float) -> None:
        """Run the GTK loop (the badge lives on it) and drain X events."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
            while conn.pending_events():
                conn.next_event()
            time.sleep(0.01)

    def click(x: int, y: int) -> bool:
        """Click at root (x, y); True when the probe underneath received it."""
        conn.xtest_fake_input(X.MotionNotify, x=x, y=y)
        conn.flush()
        time.sleep(0.2)
        conn.xtest_fake_input(X.ButtonPress, detail=1, x=x, y=y)
        conn.flush()
        time.sleep(0.05)
        conn.xtest_fake_input(X.ButtonRelease, detail=1, x=x, y=y)
        conn.flush()
        hits = 0
        end = time.monotonic() + 0.45
        while time.monotonic() < end:
            while conn.pending_events():
                ev = conn.next_event()
                if ev.type == X.ButtonPress and int(ev.window.id) == int(probe.id):
                    hits += 1
            time.sleep(0.01)
        return bool(hits)

    lay = cfg.layout_for(m.key)
    zones = resolve_zones(
        lay.zones, m.work if lay.workarea_only else m.geom,
        lay.gap, lay.margin, cfg.settings.edge_gap == "full") if lay else []
    flash([Chip(m, badge_lines(m, lay.name if lay else None, len(zones)), zones)],
          colors=cfg.settings.colors, seconds=12)
    pump(0.8)

    chip = badge_rect(m)
    # Somewhere on the display, inside a zone if there is one, and clear of the chip:
    # that is the pixel a user would actually try to click during those seconds.
    away = (m.geom.x + 150, m.geom.y + 400)
    for z in zones:
        if not chip.contains(z.x + 40, z.y + 40):
            away = (z.x + 40, z.y + 40)
            break
    while chip.contains(*away):
        away = (away[0] + 200, away[1] + 120)

    def verdict(good: bool, done: str, bad: str) -> bool:
        print(f"  {'ok  ' if good else 'FAIL'} {done if good else bad}")
        return good

    print(f"{m.name}: flash up with {len(zones)} zones, chip {chip.as_tuple()}\n"
          f"  moving the real pointer to click - the probe covers the display")

    through = verdict(click(*away),
                      f"a click at {away} reaches the window underneath",
                      f"a click at {away} was eaten by the flash")
    pump(0.2)
    survived = verdict(bool(identify._open),
                       "the flash is still up after it",
                       "the flash dismissed itself on an unrelated click")

    leaked = click(int(chip.cx), int(chip.cy))
    pump(0.4)        # the destroy runs on the GTK loop, not while draining X events
    dismissed = verdict(not identify._open,
                        "a click on the chip dismisses the flash",
                        "a click on the chip did not dismiss it")
    no_leak = verdict(not leaked,
                      "and it does not reach through to the window below",
                      "and it also reached the window underneath")

    identify.close_all()
    probe.destroy()
    conn.close()
    ok = through and survived and dismissed and no_leak
    print("\nthe flash shows a whole display and still leaves it clickable"
          if ok else "\nFAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
