"""Detecting an interactive window drag that the window manager owns.

X11 gives a client no way to watch another client's user drag: while Muffin
moves a window it has an active pointer **grab**, so button and motion events go
to the WM, not to us. What still reaches us is the ``ConfigureNotify`` stream for
the frame windows (selected on the root with ``SubstructureNotifyMask``) plus the
*logical* pointer state from ``QueryPointer``, which keeps reporting the held
button even during a grab.

So a drag is inferred from three corroborating signals:

1. button 1 is logically down,
2. a window's **geometry** changed within the last ``MOVE_LAG_S`` seconds,
3. the topmost window under the pointer **is that window**, was already mapped
   when the button went down, and is not one we moved ourselves.

"That combination" is what makes it safe. Plenty of things reaching us look like
a move: browsers and Electron apps reconfigure a handful of 1x1 helper windows in
bursts, menus and tooltips appear, a torn-off tab is created under the pointer and
then driven by its own application. Attributing a drag to "the topmost window
where the pointer happens to be" therefore snaps windows nobody touched - which it
did, until the mover had to be the window being claimed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from Xlib import X

from .display import Monitor, monitor_at
from .geometry import Rect, rect_containing, span_group
from .xwin import WindowInfo, XWin, modifier_mask_for

#: How stale a frame-move event may be and still count as "user is dragging".
MOVE_LAG_S = 0.20
#: Extra pixels around the decoration when hit-testing the pointer.
HIT_SLOP = 24


def xid_of(value) -> int:
    """Window ids arrive as ints or as python-xlib Window objects."""
    return int(getattr(value, "id", value))


@dataclass
class Drag:
    info: WindowInfo
    monitor: Monitor
    zones: list[Rect]
    start_pointer: tuple[int, int]
    pointer: tuple[int, int]
    highlight: int | None = None
    #: Two zone indices when the pointer sits on the border between them.
    span: tuple[int, ...] | None = None
    #: Modifier mask from the last tick. The WM owns the pointer for the whole
    #: drag, so the ButtonRelease never reaches us; whatever was held at the last
    #: motion is what the drop is judged on - stack, or swap with the occupant.
    mods: int = 0
    started: float = field(default_factory=time.monotonic)

    @property
    def xid(self) -> int:
        return self.info.xid

    @property
    def target_zones(self) -> tuple[int, ...]:
        """Which zones the drop should fill: one, or several when spanning."""
        if self.span is not None:
            return self.span
        return (self.highlight,) if self.highlight is not None else ()


class DragWatcher:
    """Polls pointer + configure traffic and reports drag lifecycle events."""

    def __init__(
        self,
        xw: XWin,
        monitors_fn: Callable[[], list[Monitor]],
        zones_fn: Callable[[Monitor], list[Rect]],
        trigger: str = "shift",
        on_start: Callable[[Drag], None] | None = None,
        on_update: Callable[[Drag], None] | None = None,
        on_end: Callable[[Drag, int | None], None] | None = None,
        allow_spanning: bool = True,
        span_px: int = 26,
    ):
        self.xw = xw
        self.monitors_fn = monitors_fn
        self.zones_fn = zones_fn
        self.trigger = trigger
        self.on_start = on_start
        self.on_update = on_update
        self.on_end = on_end
        #: Drop on the line between two neighbours to claim both.
        self.allow_spanning = allow_spanning
        self.span_px = span_px

        self.enabled = True
        self._last_move: tuple[int, float] | None = None   # (xid, monotonic)
        self._self_moves: dict[int, float] = {}            # frames we moved
        #: Last geometry seen per window, so a configure that changed nothing is
        #: not mistaken for a move.
        self._geom: dict[int, tuple[int, int, int, int]] = {}
        #: When each window was created or mapped - see ``_begin``.
        self._born: dict[int, float] = {}
        #: Last moment the button was seen released. Windows mapped after that
        #: appeared while the button was held.
        self._button_up = time.monotonic()
        self.drag: Drag | None = None
        #: Window the detector must never claim as "being dragged" (our overlay).
        self.drag_xid_ignore: int | None = None

    # --------------------------------------------------------------- external
    def note_self_move(self, frame_xid: int,
                       client_xid: "int | None" = None) -> None:
        """Suppress detection for a window we just placed ourselves.

        Both ids, because Muffin configures the frame *and* the client (seen in
        the raw event stream), and either could otherwise be read as the start of
        a user drag on the window we have just snapped.
        """
        until = time.monotonic() + 0.6
        self._self_moves[frame_xid] = until
        if client_xid:
            self._self_moves[client_xid] = until

    def handle_x_event(self, ev) -> None:
        """Feed root events (from :meth:`XWin.next_event`) into the detector."""
        etype = ev.type
        now = time.monotonic()
        if etype == X.ConfigureNotify:
            xid = xid_of(ev.window)
            expiry = self._self_moves.get(xid)
            if expiry is not None:
                if expiry > now:
                    return
                del self._self_moves[xid]
            geom = (ev.x, ev.y, ev.width, ev.height)
            # Only a change of position or size counts. A configure also arrives
            # for a pure restack and for the first map of a window, and on this
            # desktop a burst of them accompanies *someone else's* activity -
            # mapping one window reconfigured five unrelated 1x1 helpers nearby.
            seen = self._geom.get(xid)
            self._geom[xid] = geom
            if seen is None or seen == geom:
                return
            self._last_move = (xid, now)
        elif etype in (X.MapNotify, X.CreateNotify):
            # Both the frame and its client are reported; _begin checks either.
            self._born[xid_of(ev.window)] = now
        elif etype in (X.DestroyNotify, X.UnmapNotify):
            xid = xid_of(ev.window)
            self._self_moves.pop(xid, None)
            if etype == X.DestroyNotify:
                self._geom.pop(xid, None)
                self._born.pop(xid, None)
            if self.drag and xid in (self.drag.xid, self.drag.info.frame):
                self.cancel()

    # ------------------------------------------------------------------- tick
    def tick(self) -> None:
        """Call at ~8-15 ms intervals from the main loop."""
        if not self.enabled:
            return
        px, py, mask = self.xw.pointer()
        button_down = bool(mask & X.Button1Mask)

        if self.drag is None:
            if not button_down:
                # Recorded on every idle tick, so "this window appeared while the
                # button was held" has a reference point a few milliseconds old.
                self._button_up = time.monotonic()
                return
            if not self._last_move:
                return
            age = time.monotonic() - self._last_move[1]
            if age > MOVE_LAG_S:
                return
            if not self._trigger_held(mask):
                return
            self._begin(px, py)
            return

        # Drag in progress.
        drag = self.drag
        drag.pointer = (px, py)
        # Recorded every tick, including the one where the button goes up, so a
        # drop reads the modifier state as it actually was at release.
        drag.mods = mask
        if not button_down:
            zone = drag.highlight
            if zone is None and drag.span is not None:
                # Released on the line, or dead centre in a crossing, where the
                # pointer is in the gap and inside no zone at all.
                zone = drag.span[0]
            self.drag = None
            if self.on_end:
                self.on_end(drag, zone)
            return
        if not self.xw.is_viewable(drag.xid):
            self.cancel()
            return
        self._update_highlight(drag, px, py)

    def cancel(self) -> None:
        drag, self.drag = self.drag, None
        if drag and self.on_end:
            self.on_end(drag, None)

    # --------------------------------------------------------------- internals
    def _trigger_held(self, mask: int) -> bool:
        if self.trigger == "none":
            return True
        want = modifier_mask_for(self.trigger)
        return bool(mask & want) if want else True

    def _begin(self, px: int, py: int) -> None:
        monitors = self.monitors_fn()
        if not monitors:
            return
        mon = monitor_at(monitors, px, py)
        zones = self.zones_fn(mon) if mon else []
        if not zones:
            return
        hit = self.xw.topmost_at(px, py, slop=HIT_SLOP)
        if hit is None or hit.xid == self.drag_xid_ignore:
            return
        # The window under the pointer is the one being dragged - but only if it is
        # also the window that moved. "Topmost here" says where the pointer is, not
        # who is being held: during someone else's drag (a Firefox tab tearing off,
        # a menu, a tooltip, a browser reconfiguring its helper windows) something
        # nearby moves, while the topmost window at the pointer may be one that was
        # already sitting there. Claiming it snaps an untouched window into a zone.
        # Muffin configures frame and client alike, so either id counts.
        if not self._last_move or self._last_move[0] not in (hit.frame, hit.xid):
            return
        # A window that came into existence while the button was held is not
        # something the user grabbed: tearing a tab out creates its window under
        # the pointer and Firefox goes on moving it with its own drag. Snapping it
        # here fights that, and the two disagree about where it ends up - the
        # symptom being a new window dumped over everything else. Let the
        # application finish; the tab can be zoned from its titlebar afterwards.
        born = max(self._born.get(hit.frame, 0.0), self._born.get(hit.xid, 0.0))
        if born > self._button_up:
            return
        self.drag = Drag(
            info=hit,
            monitor=mon,
            zones=zones,
            start_pointer=(px, py),
            pointer=(px, py),
        )
        self._update_highlight(self.drag, px, py)
        if self.on_start:
            self.on_start(self.drag)

    def _update_highlight(self, drag: Drag, px: int, py: int) -> None:
        # Follow the pointer across displays, like FancyZones does.
        monitors = self.monitors_fn()
        mon = monitor_at(monitors, px, py)
        if mon is not None and mon.key != drag.monitor.key:
            zones = self.zones_fn(mon)
            if zones:
                drag.monitor, drag.zones = mon, zones
        drag.highlight = rect_containing(drag.zones, px, py)
        drag.span = (
            span_group(drag.zones, px, py, self.span_px)
            if self.allow_spanning else None
        )
        if self.on_update:
            self.on_update(drag)
