#!/usr/bin/env python3
"""What structure events does X actually deliver for each kind of change?

The drag detector has to tell "the user moved this window" apart from "something
restacked", "a helper window twitched" and "a new window appeared". Those are not
spec-reading questions on a desktop - they depend on what the WM and neighbouring
clients actually send - so this maps one throwaway window and records the raw
event stream for each case separately.

Measured here on Linux Mint 22.3 / Muffin / Xorg, which is what the detector in
watcher.py is written against:

  * A move or resize arrives as ConfigureNotify for **both** the frame and the
    client, so either id may be the one that says "this window moved".
  * Mapping a window reconfigures it several times (Muffin places it) *and* makes
    a handful of unrelated 1x1 windows at -99,-99 configure themselves in the
    same burst. Those belong to browsers and Electron apps; they are not managed
    windows, and if "something was configured" counted as "a drag started", the
    topmost window under the pointer would get snapped for no reason.
  * MapNotify is reported for the frame and the client, which is how a window
    created mid-drag (a torn-off browser tab) is recognised and left alone.
  * A pure restack may arrive with unchanged geometry - or not at all - so
    geometry comparison, not event arrival, is what decides whether something
    moved.

    ./tools/probe_events.py             # primary display
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X, Xatom  # noqa: E402
from Xlib.display import Display  # noqa: E402

EVENT_NAMES = {
    X.ConfigureNotify: "ConfigureNotify",
    X.MapNotify: "MapNotify",
    X.UnmapNotify: "UnmapNotify",
    X.CreateNotify: "CreateNotify",
    X.DestroyNotify: "DestroyNotify",
    X.ReparentNotify: "ReparentNotify",
    X.MapRequest: "MapRequest",
    X.ClientMessage: "ClientMessage",
}


def xid(value) -> int:
    return int(getattr(value, "id", value) or 0)


def main() -> int:
    d = Display()
    root = d.screen().root
    root.change_attributes(event_mask=X.SubstructureNotifyMask)
    d.flush()

    def drain(label: str, seconds: float = 0.7) -> None:
        print(f"\n--- {label} ---")
        end = time.monotonic() + seconds
        seen = 0
        while time.monotonic() < end:
            while d.pending_events():
                ev = d.next_event()
                name = EVENT_NAMES.get(ev.type, f"type{ev.type}")
                if name == "PropertyNotify":
                    continue
                extra = ""
                if ev.type == X.ConfigureNotify:
                    extra = f" x={ev.x} y={ev.y} {ev.width}x{ev.height}"
                elif ev.type == X.CreateNotify:
                    extra = f" parent={xid(ev.parent)} {ev.width}x{ev.height}"
                print(f"  {name:17s} window={xid(ev.window):#x}{extra}")
                seen += 1
            time.sleep(0.01)
        if not seen:
            print("  (nothing)")

    drain("idle", 0.4)
    w = root.create_window(x=300, y=300, width=420, height=300, border_width=0,
                           depth=d.screen().root_depth,
                           background_pixel=d.screen().white_pixel,
                           event_mask=X.StructureNotifyMask)
    w.set_wm_name("fz-event-probe")
    w.set_wm_class("fzprobe", "Fzprobe")
    d.flush()
    drain("create window (client, 300x300, 420x300)")

    w.map()
    d.flush()
    drain("map it (Muffin reparents, places it, neighbours twitch)", 1.2)
    frame = w.query_tree().parent
    ext = w.get_full_property(d.intern_atom("_NET_FRAME_EXTENTS"), Xatom.CARDINAL)
    print(f"\nclient={xid(w.id):#x}  frame={xid(frame.id):#x}"
          f"  same={xid(frame.id) == xid(w.id)}"
          f"  _NET_FRAME_EXTENTS={ext.value if ext else None}")

    w.configure(x=700, y=500)
    d.flush()
    drain("MOVE the client to 700,500")

    w.configure(stack_mode=X.Above)
    d.flush()
    drain("RESTACK ONLY (raise, same geometry)")

    w.configure(width=520, height=360)
    d.flush()
    drain("RESIZE to 520x360")

    w.unmap()
    d.flush()
    drain("unmap")
    w.destroy()
    d.flush()
    drain("destroy", 0.5)
    d.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
