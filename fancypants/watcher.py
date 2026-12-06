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

The other half of the gesture is the **tear-off**: grab a browser tab, drag it out,
let go. Neither browser gives us anything to grab, in its own way. Firefox moves no
managed window at all and maps the tab window about 0.5 s *after* the button is
released. Chromium creates it about 0.25 s *into* the drag and then moves it itself, which must
not be treated as an ordinary grab: moving a window while the application is still
dragging it is how one ends up in two places at once. But the user was pointing at a
zone the whole time, so the tear-off is handled on two paths.

*If the window that is moving is one that came into existence during this press*, it
is followed as a drag with :attr:`Drag.tearoff` set - the zones light up as it
travels and nothing touches it until the button comes up. *Otherwise* the release
arms a tear-off, and a window born during or after that press which is under the
point where the button was released gets placed in the zone pointed at. Judging birth
against the start of the press rather than its end is what covers both browsers with
one rule. See :class:`TearOff`.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from Xlib import X

from .display import Monitor, monitor_at
from .geometry import Rect, rect_containing, span_group
from .xwin import WindowInfo, XWin, modifier_mask_for

log = logging.getLogger(__name__)

#: How stale a frame-move event may be and still count as "user is dragging".
MOVE_LAG_S = 0.20
#: Extra pixels around the decoration when hit-testing the pointer.
HIT_SLOP = 24
#: A press shorter than this is a click, not a drag: no tear-off is claimed from it.
TEAROFF_MIN_HOLD_S = 0.15
#: How long after a release a window may appear and still be the torn-off one.
#: Measured on this desktop: Firefox maps the tab window 537-575 ms *after* the
#: button comes up (its frame is mapped first, the client later, and the birth time
#: kept is the later of the two), Chromium about 260 ms into the drag. The window
#: has to stay open long enough for the late mapping, but nothing longer is needed.
TEAROFF_WINDOW_S = 1.2
#: Let the application finish placing the new window before moving it.
TEAROFF_SETTLE_S = 0.15
#: How far the pointer must travel during a press for it to be a drag gesture
#: rather than a hold: a tear-off always moves, resting the cursor on the desktop
#: with Shift down should not arm anything.
TEAROFF_MIN_TRAVEL_PX = 12


def xid_of(value) -> int:
    """Window ids arrive as ints or as python-xlib Window objects."""
    return int(getattr(value, "id", value))


def target_at(zones: list[Rect], px: int, py: int, allow_spanning: bool = True,
              span_px: int = 26) -> tuple[int, ...]:
    """Which zones a release at this point fills: one, or several when spanning.

    One rule for every kind of drop - a window drag and a tear-off alike - so the
    same pixel can never mean two different things depending on how it got here.
    Mirrors :attr:`Drag.target_zones`, which reads the same two signals computed
    per tick for the overlay.
    """
    if allow_spanning:
        group = span_group(zones, px, py, span_px)
        if group:
            return group
    i = rect_containing(zones, px, py)
    return () if i is None else (i,)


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
    #: Where the window was when the gesture started - its "original location"
    #: for a swap. Measured once, at classification, before the window has moved;
    #: the release point is not it, and using the release point made every swap
    #: land the occupant somewhere different depending on how the hand let go.
    origin: Rect | None = None
    #: This "drag" belongs to a window the application made while the button was
    #: held - a tab being torn out. The zones light up as it moves, but the window
    #: is not touched until the button comes up: the application is still dragging
    #: it, and two owners is what put windows in the wrong place before.
    tearoff: bool = False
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


@dataclass
class TearOff:
    """A window an application made while tearing a tab out of its own window.

    Reported instead of a drag when the gesture produced a window rather than moving
    one: the press travelled, lasted long enough to be a gesture and ended over a
    zone, and a window that came into existence during or after that press is under
    the point where the button was released. The application has finished placing it
    by then - the watcher waits out ``TEAROFF_SETTLE_S`` - so moving it now does not
    fight anything, which is the whole reason it is done here and not mid-drag.

    ``monitor``/``zones``/``indices`` are what the pointer was over at release,
    which is the zone the user meant even though their cursor never held a window
    there.
    """

    xid: int
    info: WindowInfo
    monitor: Monitor
    zones: list[Rect]
    indices: tuple[int, ...]
    pointer: tuple[int, int]


@dataclass
class _Press:
    """One button-1 press, as far as the watcher can see it."""

    at: float
    point: tuple[int, int]
    trigger: bool


@dataclass
class _ArmedTearOff:
    """A release that looks like the end of a tear-off, waiting for its window."""

    released_at: float
    #: When the press began. The window must have appeared after this, not after the
    #: release: Chromium makes it mid-drag and Firefox only when you let go.
    press_at: float
    point: tuple[int, int]
    monitor: Monitor
    zones: list[Rect]
    indices: tuple[int, ...]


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
        on_tearoff: Callable[[TearOff], None] | None = None,
        tearoff: str = "always",
    ):
        self.xw = xw
        self.monitors_fn = monitors_fn
        self.zones_fn = zones_fn
        self.trigger = trigger
        self.on_start = on_start
        self.on_update = on_update
        self.on_end = on_end
        #: A press that moved nothing we could grab, ending over a zone, followed by
        #: a new window at that point: place it there (see :class:`TearOff`).
        #: "off", "always", or "trigger" for only while the trigger was held.
        self.on_tearoff = on_tearoff
        self.tearoff = tearoff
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
        #: Most recent window creation or map anywhere: 0 until something new appears.
        self._last_born = 0.0
        self.drag: Drag | None = None
        #: The press in progress while no drag has started, and the tear-off its
        #: release armed. See :meth:`_release_press` and :meth:`_check_tearoff`.
        self._press: _Press | None = None
        self._armed: _ArmedTearOff | None = None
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
            xid = xid_of(ev.window)
            self._born[xid] = now
            #: Scalar "has anything new appeared lately", so a press can ask that
            #: without hit-testing through every window on every idle tick.
            self._last_born = max(self._last_born, now)
        elif etype in (X.DestroyNotify, X.UnmapNotify):
            xid = xid_of(ev.window)
            self._self_moves.pop(xid, None)
            if etype == X.DestroyNotify:
                self._geom.pop(xid, None)
                self._born.pop(xid, None)
                # An id the server recycles must not inherit a decoration.
                self.xw.forget(xid)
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
                now = time.monotonic()
                if self._press is not None:
                    self._release_press(now, px, py)
                    self._press = None
                self._button_up = now
                self._check_tearoff(now)
                return
            if self._press is None:
                # The first tick that sees the button held. It went down at most
                # one poll earlier, which is when _button_up was last stamped.
                self._press = _Press(at=self._button_up, point=(px, py),
                                     trigger=self._trigger_held(mask))
            elif self._trigger_held(mask):
                # Latch it: if the modifier shows up a tick after the button, the
                # gesture was still made with the trigger held.
                self._press.trigger = True
            if not self._last_move:
                return
            age = time.monotonic() - self._last_move[1]
            if age > MOVE_LAG_S:
                return
            trigger = self._trigger_held(mask)
            if not trigger and not (self.tearoff != "off"
                                    and self._last_born > self._press.at):
                # Without the trigger, only a window that appeared after this press
                # began - a tab being torn out - can start anything, and that is
                # settled without touching the X connection.
                return
            self._begin(px, py, trigger)
            if self.drag is not None:
                # A window is being dragged; that owns the gesture. A tear-off must
                # not also fire when it ends, or two windows move for one release.
                self._press = None
                self._armed = None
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
            # Same reason as the idle branch: the next press must be able to tell
            # what was on screen before it, and this window's birth predates now.
            self._button_up = time.monotonic()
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

    def _begin(self, px: int, py: int, trigger: bool) -> None:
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
        # who is being held: during someone else's drag (a tab tearing off, a menu,
        # a tooltip, a browser reconfiguring its helper windows) something nearby
        # moves, while the topmost window at the pointer may be one that was already
        # sitting there. Claiming it snaps an untouched window into a zone.
        # Muffin configures frame and client alike, so either id counts.
        if not self._last_move or self._last_move[0] not in (hit.frame, hit.xid):
            return
        # A window that came into existence while the button was held is not
        # something the user grabbed - nobody had it in their hand yet. Chromium
        # tears a tab out exactly this way: it makes the window partway through the
        # drag and moves it itself. So it is followed, not held: the zones light up
        # as it travels and nothing is touched until the button comes up, which is
        # after the application has let go. Claiming it as an ordinary drag was the
        # bug that dumped new windows over everything else.
        born = max(self._born.get(hit.frame, 0.0), self._born.get(hit.xid, 0.0))
        tearoff = born > self._button_up
        if tearoff:
            if self.tearoff == "off":
                return
            if self.tearoff == "trigger" and not trigger:
                return
        elif not trigger:
            return
        self.drag = Drag(
            info=hit,
            monitor=mon,
            zones=zones,
            start_pointer=(px, py),
            pointer=(px, py),
            origin=hit.visible,
            tearoff=tearoff,
        )
        self._update_highlight(self.drag, px, py)
        if self.on_start:
            self.on_start(self.drag)

    def _release_press(self, now: float, px: int, py: int) -> None:
        """The button came up without a drag ever starting. A tear-off?

        What makes this the end of a tab drag rather than a click, a text selection,
        or someone resting the cursor with Shift down:

        * the pointer travelled - tearing a tab out always moves it,
        * the press lasted long enough to be a gesture,
        * it ended over a zone, which is where the user meant to put it,
        * and, unless ``tearoff`` is "always", the trigger was held throughout.

        "always" is the default because Chromium cancels its own tab drag the moment
        the modifier mask changes mid-flight: requiring a key that makes the gesture
        impossible is not a rule worth having. What is left is specific anyway -
        :meth:`_check_tearoff` also demands that a window came into existence during
        this very press and is sitting under the point it ended on.
        """
        self._armed = None
        press = self._press
        if press is None or self.tearoff == "off":
            return
        if self.tearoff == "trigger" and not press.trigger:
            return
        if now - press.at < TEAROFF_MIN_HOLD_S:
            return
        if abs(px - press.point[0]) + abs(py - press.point[1]) \
                < TEAROFF_MIN_TRAVEL_PX:
            return
        mon = monitor_at(self.monitors_fn(), px, py)
        if mon is None:
            return
        zones = self.zones_fn(mon)
        indices = target_at(zones, px, py, self.allow_spanning, self.span_px)
        if not indices:
            return                      # released outside every zone
        self._armed = _ArmedTearOff(released_at=now, press_at=press.at,
                                    point=(px, py), monitor=mon, zones=zones,
                                    indices=indices)

    def _check_tearoff(self, now: float) -> None:
        """Has the window an armed release was waiting for appeared under the cursor?

        Checked from an idle tick, once the application has had ``TEAROFF_SETTLE_S``
        to place it. The candidate must be the managed window at the release point
        *and* have come into existence during or after this press: a window that was
        already there says nothing happened, and windows mapped before this daemon
        started have no birth time at all, so they can never be mistaken for
        torn-off tabs. Comparing against the start of the press is what admits both
        Chromium's window (made mid-drag) and Firefox's (made after the release).
        """
        arm = self._armed
        if arm is None:
            return
        if now - arm.released_at > TEAROFF_WINDOW_S:
            self._armed = None          # nothing appeared; it was not a tear-off
            return
        if now - arm.released_at < TEAROFF_SETTLE_S:
            return
        hit = self.xw.topmost_at(arm.point[0], arm.point[1], slop=HIT_SLOP)
        if hit is None or hit.xid == self.drag_xid_ignore:
            return
        born = max(self._born.get(hit.frame, 0.0), self._born.get(hit.xid, 0.0))
        if born <= arm.press_at:
            return        # this window predates the gesture; keep waiting for a new one
        self._armed = None
        log.info(
            "torn-off window %s at (%d,%d), made %.0f ms after the press began, "
            "%.0f ms after its release",
            (hit.title or hit.key)[:40], arm.point[0], arm.point[1],
            (born - arm.press_at) * 1000, (born - arm.released_at) * 1000,
        )
        if self.on_tearoff:
            self.on_tearoff(TearOff(xid=hit.xid, info=hit, monitor=arm.monitor,
                                    zones=arm.zones, indices=arm.indices,
                                    pointer=arm.point))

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
