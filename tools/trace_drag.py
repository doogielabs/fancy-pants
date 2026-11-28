#!/usr/bin/env python3
"""Watch the raw signals the drag detector uses, without acting on any of them.

Purely observational: no overlay, no snapping, nothing claimed. Prints a timeline
of the three things the detector cares about - button 1 down and up, geometry
changes, windows appearing - and classifies every window it sees:

  managed   a client in ``_NET_CLIENT_LIST_STACKING`` - something that can be dragged
  frame     the decoration around such a client. This is what a real drag moves,
            so treating frames as "helpers" would hide exactly the events that
            matter; Muffin configures frame and client together
  helper    override-redirect or unmanaged: drag images, tooltips, menus, and the
            1x1 utility windows browsers and Electron apps twitch constantly

That distinction is the whole story when an application does its own dragging. A
Firefox tab tear-off moves no managed window at all - the tab image is a helper that
follows the cursor, and the new window is not mapped until the button is released.
Chromium maps it partway through the drag and moves it itself. Either way this says
what moved, when, and who owned it - the facts the detector's rules are built on.

    ./tools/trace_drag.py                 # 30 seconds
    ./tools/trace_drag.py --seconds 60    # longer
    ./tools/trace_drag.py --all           # every configure, not only real moves

This answers "what did X actually deliver". For "what did the detector make of it",
which is the question when no zones appeared, use ``fancy-pants diagnose-drag``.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X, Xatom  # noqa: E402
from Xlib.display import Display  # noqa: E402


def xid(value) -> int:
    return int(getattr(value, "id", value) or 0)


class Registry:
    """Which windows are managed, clients and frames alike.

    Refreshed at most twice a second, and on demand when an id we have never
    classified shows up - otherwise every configure would cost a round trip.
    """

    def __init__(self, d: Display) -> None:
        self.d = d
        self.rootwin = d.screen().root
        self.root = int(self.rootwin.id)
        #: Property the WM sets on every client it manages - see probe().
        self.wm_state = d.intern_atom("WM_STATE")
        self.clients: set[int] = set()
        self.frames: dict[int, int] = {}   # frame xid -> client xid
        self._at = 0.0
        #: xid -> (kind, client, monotonic). A helper that twitches 100 times a
        #: second must not cost a client list round trip each time.
        self._cache: dict[int, tuple[str, int, float]] = {}

    def refresh(self) -> None:
        now = time.monotonic()
        if now - self._at < 0.25:
            return
        prop = self.rootwin.get_full_property(
            self.d.intern_atom("_NET_CLIENT_LIST_STACKING"), Xatom.WINDOW)
        clients = {int(v) for v in (prop.value if prop and prop.value else [])}
        frames: dict[int, int] = {}
        for c in clients:
            try:
                parent = int(self.d.create_resource_object(
                    "window", c).query_tree().parent.id)
            except Exception:
                continue
            if parent != self.root:      # reparented by the WM
                frames[parent] = c
        self.clients, self.frames, self._at = clients, frames, now
        # Kinds change - a window becomes managed when the WM takes it - so the
        # answer is only trusted until the next refresh.
        self._cache.clear()

    def classify(self, x: int) -> tuple[str, int]:
        """``(kind, client_xid)``; the client is 0 for something unmanaged."""
        now = time.monotonic()
        hit = self._cache.get(x)
        # A "no" is worth less: a window becomes managed the moment the WM takes
        # it, and missing that would hide a real drag of a brand-new window.
        if hit and now - hit[2] < (2.0 if hit[1] else 0.3):
            return hit[0], hit[1]
        self.refresh()
        if x in self.clients:
            kind, client = "managed", x
        elif x in self.frames:
            kind, client = "frame", self.frames[x]
        else:
            kind, client = self.probe(x)
        self._cache[x] = (kind, client, now)
        return kind, client

    def probe(self, x: int) -> tuple[str, int]:
        """Identify a window the EWMH client list has not caught up with.

        A torn-off tab is configured within milliseconds of being mapped, long
        before it appears in ``_NET_CLIENT_LIST_STACKING`` - so a first-sight
        answer of "helper" would print the one event that matters as noise. The WM
        sets ``WM_STATE`` on every client it manages, and reparents clients into
        frames, which answers the question directly: this is a client, or it is the
        frame around one.
        """
        try:
            w = self.d.create_resource_object("window", x)
            if w.get_full_property(self.wm_state, self.wm_state) is not None:
                return "managed", x
            for child in w.query_tree().children[:4]:
                c = int(child.id)
                try:
                    if child.get_full_property(self.wm_state,
                                               self.wm_state) is not None:
                        self.frames[x] = c
                        return "frame", c
                except Exception:
                    continue
        except Exception:
            pass
        return "helper", 0


class Tracer:
    def __init__(self, show_all: bool = False) -> None:
        self.d = Display()
        self.root = self.d.screen().root
        self.root.change_attributes(event_mask=X.SubstructureNotifyMask)
        self.d.flush()
        self.t0 = time.monotonic()
        self.show_all = show_all
        self.reg = Registry(self.d)
        self.geom: dict[int, tuple[int, int, int, int]] = {}
        self.held_since: float | None = None
        self.moved: list[str] = []
        self.noise: set[str] = set()
        self.born: list[str] = []
        self._names: dict[int, str] = {}
        #: Modifier names at the last poll, to catch a key pressed mid-drag.
        self.last_mods = "-"

    # -- identification ----------------------------------------------------
    def mods(self, mask: int) -> str:
        """Modifier keys held, as a name - "Shift", "Ctrl+Alt", "-" for none."""
        names = ((X.ShiftMask, "Shift"), (X.ControlMask, "Ctrl"),
                 (X.Mod1Mask, "Alt"), (X.Mod4Mask, "Super"))
        return "+".join(n for m, n in names if mask & m) or "-"

    # -- identification ----------------------------------------------------
    def name(self, client: int) -> str:
        """Title or class for a client window, cached."""
        if client in self._names:
            return self._names[client]
        try:
            w = self.d.create_resource_object("window", client)
            cls = w.get_wm_class()
            title = ""
            nm = w.get_full_property(self.d.intern_atom("_NET_WM_NAME"),
                                     self.d.intern_atom("UTF8_STRING"))
            if nm and nm.value:
                title = bytes(nm.value).decode("utf-8", "replace")
            label = (title or (cls[0] if cls else "") or "?")[:42]
        except Exception:
            label = "?"
        self._names[client] = label
        return label

    # -- output ------------------------------------------------------------
    def say(self, kind: str, text: str) -> None:
        print(f"{time.monotonic() - self.t0:7.2f}s {kind:7s} {text}", flush=True)

    # -- one event ---------------------------------------------------------
    def handle(self, ev) -> None:
        et = ev.type
        if et == X.ConfigureNotify:
            x = xid(ev.window)
            geom = (ev.x, ev.y, ev.width, ev.height)
            first = x not in self.geom
            same = self.geom.get(x) == geom
            self.geom[x] = geom
            if (first or same) and not self.show_all:
                return                    # not a move, as the detector sees it
            kind, client = self.reg.classify(x)
            why = "first sight" if first else ("restack" if same else "MOVED")
            where = f"{geom[0]:6d},{geom[1]:6d} {geom[2]:4d}x{geom[3]:<4d}"
            if client:
                self.say(kind, f"{x:#x} {where} {why:11s} {self.name(client)}")
                if why == "MOVED" and self.held_since is not None:
                    self.moved.append(self.name(client))
            else:
                self.say(kind, f"{x:#x} {geom[0]},{geom[1]} "
                               f"{geom[2]}x{geom[3]} {why}")
                if why == "MOVED" and self.held_since is not None:
                    label = self.name(x)
                    self.noise.add(label if label != "?" else f"{x:#x}")
        elif et in (X.MapNotify, X.CreateNotify):
            x = xid(ev.window)
            kind, client = self.reg.classify(x)
            if et == X.MapNotify and client:
                during = "   <-- while button1 was held" \
                    if self.held_since is not None else ""
                # python-xlib's MapNotify carries no position (X11's xEvent has one,
                # the event class does not), so ask for it. A frame is a child of
                # root, which makes this root-relative - where to look for it. A
                # torn-off tab is mapped mid-drag by Chromium and only on release by
                # Firefox, and its client usually maps well after its frame.
                try:
                    g = self.d.create_resource_object("window", x).get_geometry()
                    where = f"{g.x:6d},{g.y:6d} {g.width}x{g.height}"
                except Exception:
                    where = " " * 18
                self.say("map", f"{kind:8s} {x:#x} {where} new: "
                                f"{self.name(client)}{during}")
                if self.held_since is not None:
                    self.born.append(self.name(client))
            elif self.show_all:
                self.say("map" if et == X.MapNotify else "create",
                         f"helper   {x:#x}")
        elif et == X.DestroyNotify:
            self.geom.pop(xid(ev.window), None)

    # -- main --------------------------------------------------------------
    def run(self, seconds: float) -> None:
        print(f"tracing for {seconds:.0f}s - reproduce the problem now "
              "(hold Shift, tear a tab out)\n")
        end = time.monotonic() + seconds
        button = False
        while time.monotonic() < end:
            while self.d.pending_events():
                ev = self.d.next_event()
                try:
                    self.handle(ev)
                except Exception as exc:
                    # A diagnostic that dies on one odd event loses the whole
                    # reproduction, which is the one thing it must not do.
                    self.say("error", f"skipped {ev.type}: {exc}")
            p = self.root.query_pointer()
            px, py, mask = int(p.root_x), int(p.root_y), int(p.mask)
            down = bool(mask & X.Button1Mask)
            mods = self.mods(mask)
            if down and button and mods != self.last_mods:
                # Worth a line of its own: Chromium cancels its own tab drag when a
                # modifier changes mid-flight, so "I pressed Shift and it stopped"
                # is visible here as the moment the window stopped moving.
                self.say("mods", f"{self.last_mods} -> {mods} during the press")
            self.last_mods = mods
            if down and not button:
                self.held_since = time.monotonic()
                self.moved.clear()
                self.noise.clear()
                self.born.clear()
                self.say("press", f"button1 down at {px},{py}")
            elif not down and button:
                held = time.monotonic() - (self.held_since or time.monotonic())
                self.say("release", f"button1 up at {px},{py} after {held:.2f}s")
                if self.moved:
                    self.say("verdict", "a drag should start: managed windows "
                                        "moved - "
                             + ", ".join(sorted(set(self.moved))[:4]))
                else:
                    self.say("verdict", "nothing managed moved - the detector "
                                        "must claim nothing")
                if self.born:
                    self.say("verdict", "created during this press (never "
                                        "grabbed): " + ", ".join(self.born[:4]))
                if self.noise:
                    self.say("note", f"{len(self.noise)} unmanaged window(s) "
                                     "moved - drag images and app helpers")
                self.held_since = None
            button = down
            time.sleep(0.01)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=30.0)
    ap.add_argument("--all", action="store_true",
                    help="print every configure, not only real geometry changes")
    args = ap.parse_args()
    Tracer(show_all=args.all).run(args.seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
