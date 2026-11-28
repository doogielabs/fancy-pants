#!/usr/bin/env python3
"""Watch the drag detector live and say why a gesture did or did not light up zones.

Run it beside the daemon - it paints nothing, moves no window and takes no lock, so
the desktop behaves exactly as it normally does while this prints:

    fancy-pants run &            # already started at login
    ./tools/diagnose_drag.py

Then drag a window by its title bar with the trigger held (Shift by default) and let
go. Every press that travelled, lasted a quarter second, or engaged the detector gets
one line saying what the detector saw, in the order it checks:

  grabbed    the window under the pointer when the button went down, and whether that
             point was in its decoration ("in title bar") or its content - a press in
             a browser's content area is a click on a web page, the window manager
             moves nothing, and no map can appear
  travel     how far the pointer moved during the press
  button     was button 1 logically down for the whole press (QueryPointer reports it
             even while the window manager owns the pointer)
  modifier   was the trigger held
  move       did any ConfigureNotify arrive for a window during the press - without
             one there is nothing to detect, because Muffin's grab means a drag is
             *inferred* from geometry traffic (see fancypants/watcher.py)
  fresh      did that traffic arrive inside MOVE_LAG_S of a poll
  topmost    the managed window under the pointer at the moment a drag could start
  match      is the window that moved the window under the pointer
  drag       whether DragWatcher started a drag, and so painted the zones

The usual reasons for "no zones appeared" are visible here as `move=none` (the window
manager never moved anything - the press was not on a title bar), `match=no` (something
else moved while the pointer sat over an untouched window) or `modifier=no`.

Press Ctrl-C to stop.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X                                  # noqa: E402

from fancypants._gi import GLib                     # noqa: E402
from fancypants.config import Config                # noqa: E402
from fancypants.display import list_monitors        # noqa: E402
from fancypants.engine import Engine                # noqa: E402
from fancypants.overlay import OverlaySet           # noqa: E402
from fancypants.watcher import MOVE_LAG_S, DragWatcher  # noqa: E402
from fancypants.xwin import XWin, modifier_mask_for  # noqa: E402


@dataclass
class Press:
    """One button-1 press and everything the detector had to work with."""

    started: float
    point: tuple[int, int] = (0, 0)
    #: What was under the pointer when the button went down, and whether that point
    #: was in the decoration (title bar) or in the client area. Pressing inside the
    #: content of a browser is a click on a web page: the window manager moves
    #: nothing, so no zone map can appear, and this is the line that says so.
    grab: str = "-"
    in_decoration: bool = False
    travel: int = 0
    trigger_seen: bool = False
    #: The mask seen on the tick the button went down, for the report only.
    mask: int = 0
    moved: list[str] = field(default_factory=list)
    fresh: bool = False
    topmost: str | None = None
    matched: bool = False
    drag_started: bool = False
    tearoff: bool = False
    ended: str = ""

    def report(self) -> str:
        parts = [
            f"held={time.monotonic() - self.started:.2f}s",
            f"travel={self.travel}px",
            f"at={self.point}",
            f"grabbed={self.grab}"
            + (" in title bar" if self.in_decoration else " in content"),
            f"modifier={'yes' if self.trigger_seen else 'NO'}",
            f"move={self.moved[0] if self.moved else 'none'}"
            + (f" (+{len(self.moved) - 1} more)" if len(self.moved) > 1 else ""),
            f"fresh={'yes' if self.fresh else 'NO'}",
            f"topmost={self.topmost or '-'}",
            f"match={'yes' if self.matched else 'no'}",
            f"drag={'yes' if self.drag_started else 'NO'}"
            + (" (torn-off tab)" if self.tearoff else ""),
        ]
        if self.ended:
            parts.append(self.ended)
        return "  ".join(parts)


class Tracer:
    def __init__(self) -> None:
        self.cfg = Config.load()
        self.xw = XWin()
        self.monitors = list_monitors()
        # A real Engine, so zones resolve exactly as the daemon resolves them - but
        # with an overlay that is never asked to paint, so nothing appears on screen.
        self.overlay = OverlaySet(self.cfg.settings.colors,
                                  self.cfg.settings.show_zone_numbers,
                                  self.cfg.settings.dim_others, xwin=self.xw)
        self.engine = Engine(self.cfg, self.xw, self.overlay)
        self.watcher: DragWatcher = self.engine.watcher
        self.press: Press | None = None
        self.button_was = False
        self.started_at = 0.0

    # ------------------------------------------------------------- wrapping
    def install(self) -> None:
        w = self.watcher
        orig_event = w.handle_x_event
        orig_begin = w._begin
        orig_start = w.on_start

        def handle_x_event(ev):
            if (ev.type == X.ConfigureNotify and self.press is not None
                    and self.button_was):
                xid = int(getattr(ev.window, "id", ev.window))
                age = time.monotonic() - self.press.started
                title = self.title_of(xid)
                self.press.moved.append(f"{xid:#x} {title} at +{age * 1000:.0f}ms")
                if age <= MOVE_LAG_S:
                    self.press.fresh = True
            orig_event(ev)

        def begin(px, py, trigger):
            # Sample the gates before the real _begin runs, then let it decide.
            if self.press is not None:
                self.press.trigger_seen |= bool(trigger)
                hit = self.xw.topmost_at(px, py, slop=24)
                self.press.topmost = (f"{hit.xid:#x} {hit.title[:24]}"
                                      if hit else "none")
                lm = w._last_move
                self.press.matched = bool(lm and hit and lm[0] in (hit.frame, hit.xid))
            orig_begin(px, py, trigger)
            if self.press is not None and w._armed is not None:
                # Set by the release path when a window appeared at the point the
                # button came up: it explains a window snapping into a zone a moment
                # after a press that never looked like a drag.
                self.press.ended = "armed a tear-off"
            if self.press is not None and w.drag is not None:
                if not self.press.drag_started:
                    print(f"  -> drag started on {w.drag.info.title[:30]!r} "
                          f"({'torn-off tab' if w.drag.tearoff else 'window drag'}); "
                          f"the daemon paints now", flush=True)
                self.press.drag_started = True
                self.press.tearoff = w.drag.tearoff

        def on_start(drag):
            # The daemon would paint here; recording is all this tool does, so the
            # desktop stays visually untouched while it watches.
            pass

        def on_tearoff(tear):
            print(f"  -> tear-off: {tear.info.title[:34]!r} placed in zone(s) "
                  f"{[i + 1 for i in tear.indices]} on {tear.monitor.name}",
                  flush=True)

        w.handle_x_event = handle_x_event
        w._begin = begin
        w.on_start = on_start
        w.on_update = lambda drag: None
        w.on_end = lambda drag, zone: self.finish(drag, zone)
        w.on_tearoff = on_tearoff

    def title_of(self, xid: int) -> str:
        for inf in self.xw.managed():
            if xid in (inf.xid, inf.frame):
                return inf.title[:28] or inf.key
        return "(unmanaged)"

    # ----------------------------------------------------------- lifecycle
    def finish(self, drag, zone) -> None:
        if self.press is None:
            return
        if drag is not None:
            self.press.ended = (f"released over zone "
                                f"{None if zone is None else zone + 1}")
        self.report_press()

    def report_press(self) -> None:
        press, self.press = self.press, None
        if press is None:
            return
        # A click on a link is noise; a press that travelled, lasted, or engaged the
        # detector is a gesture, and the whole point of this tool is that a gesture
        # which produced no zone map still gets a line explaining why.
        held = time.monotonic() - press.started
        if (press.moved or press.drag_started or press.trigger_seen
                or press.travel >= 12 or held >= 0.25):
            print(press.report(), flush=True)

    def _note_grab(self, px: int, py: int) -> None:
        """Record what the button went down on, before anything can move."""
        assert self.press is not None
        hit = self.xw.topmost_at(px, py, slop=24)
        if hit is None:
            self.press.grab = "nothing (desktop?)"
            return
        self.press.grab = f"{hit.title[:28] or hit.key}"
        # The decoration is the band between the frame top and the client top: for a
        # Firefox window under Muffin that is the 32 px title bar.
        self.press.in_decoration = py < hit.rect.y

    def tick(self) -> bool:
        before = self.xw.pointer()
        while self.xw.pending():
            try:
                self.watcher.handle_x_event(self.xw.next_event())
            except Exception:                       # server gone mid-drain
                return False
        px, py, mask = self.xw.pointer()
        down = bool(mask & X.Button1Mask)
        if down and not self.button_was:
            # A drag can start moving inside this same 8 ms window, so report where
            # the pointer was before the drain - otherwise a fast gesture looks like
            # it began 70 px away from where the button actually went down.
            px, py = before[0], before[1]
            self.press = Press(started=time.monotonic(), point=(px, py), mask=mask)
            self._note_grab(px, py)
        elif down and self.press is not None:
            want = modifier_mask_for(self.cfg.settings.trigger)
            if want and mask & want:
                self.press.trigger_seen = True
            x0, y0 = self.press.point
            self.press.travel = max(self.press.travel,
                                    abs(px - x0) + abs(py - y0))

        released = self.button_was and not down
        self.button_was = down
        self.watcher.tick()
        if released:
            # After the watcher's own pass, so a drag has reported through on_end and
            # `_armed` reflects a tear-off this release just armed.
            if self.press is not None and self.press.topmost is None:
                hit = self.xw.topmost_at(px, py, slop=24)
                self.press.topmost = (f"{hit.xid:#x} {hit.title[:24]}"
                                      if hit else "none")
            self.report_press()
        return True

    def run(self, seconds: float = 0.0) -> int:
        print(f"watching drags on {', '.join(m.name for m in self.monitors)} - "
              f"trigger is {self.cfg.settings.trigger!r}. Ctrl-C to stop.\n",
              flush=True)
        self.xw.select_events()
        loop = GLib.MainLoop()
        GLib.timeout_add(8, lambda: (self.tick(), True)[1])
        if seconds:
            GLib.timeout_add_seconds(int(seconds), lambda: (loop.quit(), False)[1])
        try:
            loop.run()
        except KeyboardInterrupt:
            pass
        return 0


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 0.0
    return Tracer().run(seconds)


if __name__ == "__main__":
    raise SystemExit(main())
