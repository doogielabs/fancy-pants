"""Zone resolution and window placement.

The engine is the only place that mutates windows. It owns:

* resolving a monitor's layout to pixel rectangles (gap/margin applied),
* snapping a window into a zone, including un-maximising first,
* swapping two already-zoned windows when one lands on the other's zone,
* remembering enough state to undo a snap,
* keyboard actions (zone N, cycle, send to next display).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .config import Config, Layout
from ._gi import GLib
from .display import Monitor, list_monitors, monitor_at
from .geometry import Rect, bounding_box, resolve_zones
from .overlay import OverlaySet
from .watcher import Drag, DragWatcher, TearOff
from .xwin import WindowInfo, XWin, modifier_mask_for

log = logging.getLogger(__name__)


def _zone_label(indices: tuple[int, ...]) -> str:
    """``'zone 4'`` or ``'zones 4+5'``, for logs and messages."""
    if len(indices) == 1:
        return f"zone {indices[0] + 1}"
    return "zones " + "+".join(str(i + 1) for i in sorted(indices))


def rect_error(got: Rect, want: Rect) -> tuple[int, int, int, int]:
    """Signed difference between where a window is and where it belongs."""
    return (got.x - want.x, got.y - want.y, got.w - want.w, got.h - want.h)


#: How far a window may sit from the zone it was snapped to and still be counted
#: as belonging to it: generous for an app that re-sizes itself to a character
#: grid, tight enough that a hand-placed neighbour is not mistaken for an
#: occupant (which would make a swap or a stack cycle move the wrong window).
_STACK_TOL = 60


#: How much of the spot we left a window in it must still cover before a
#: carried-forward "before the snap" geometry is trusted. See
#: Placement.where_we_left_it().
RECOGNISABLE_OVERLAP = 0.5


@dataclass
class Placement:
    """What we remember about a window we placed."""

    xid: int
    monitor_key: str
    #: Zone(s) it fills - two entries when it was dropped on their border.
    zones: tuple[int, ...]
    rect: Rect                      # where we put it
    restore_rect: Rect | None = None  # geometry before the first snap
    #: The WM frame this client was inside when we placed it. Window ids get recycled,
    #: and frames get recycled with them - both can match a dead window's record, so
    #: this narrows the field but does not prove identity on its own. See
    #: _placement_of() and where_we_left_it().
    frame: int = 0

    @property
    def zone_index(self) -> int:
        """The primary zone, or the left/top one of a spanned group."""
        return self.zones[0] if self.zones else -1

    def where_we_left_it(self, visible: Rect | None) -> bool:
        """Is this window still sitting roughly where this record put it?

        Identity by id is not enough. X recycles client ids and Muffin recycles the
        frame windows along with them, so a window opened after its predecessor was
        destroyed can come back wearing *both* numbers - measured in the drag suite,
        where a test window inherited the xid and the frame of a window destroyed
        minutes earlier in the same run, and undo restored that dead window's
        geometry. Two ids matching is a coincidence; a window sitting somewhere else
        is proof that whatever this record describes, it is not this window's recent
        history.

        Overlap rather than equality because a WM that rounds a terminal to its cell
        leaves the window a few pixels off the rect we asked for, and that must not
        read as "the user moved it".
        """
        if not visible or not self.rect or self.rect.area <= 0:
            return False
        inter = visible.intersection(self.rect)
        return inter.area / max(visible.area, self.rect.area) >= RECOGNISABLE_OVERLAP


@dataclass
class EngineState:
    dragging: bool = False
    monitor: Monitor | None = None
    zone: int | None = None
    span: tuple[int, ...] | None = None
    window: str = ""


class Engine:
    def __init__(self, cfg: Config, xw: XWin, overlay: OverlaySet):
        self.cfg = cfg
        self.xw = xw
        self.overlay = overlay
        self.monitors: list[Monitor] = list_monitors()
        self.placements: dict[int, Placement] = {}
        self.state = EngineState()
        #: Set while we move a window so the watcher ignores our own work.
        self._placing = False

        self.watcher = DragWatcher(
            xw=xw,
            monitors_fn=lambda: self.monitors,
            zones_fn=self.zones_px,
            trigger=cfg.settings.trigger,
            on_start=self._on_drag_start,
            on_update=self._on_drag_update,
            on_end=self._on_drag_end,
            allow_spanning=cfg.settings.zone_spanning,
            span_px=cfg.settings.span_tolerance_px,
            on_tearoff=self._on_tearoff,
            tearoff=cfg.settings.snap_torn_off_tabs,
        )

    def apply_settings(self) -> None:
        """Push settings that the watcher holds by value (after a reload)."""
        self.watcher.trigger = self.cfg.settings.trigger
        self.watcher.allow_spanning = self.cfg.settings.zone_spanning
        self.watcher.span_px = self.cfg.settings.span_tolerance_px
        self.watcher.tearoff = self.cfg.settings.snap_torn_off_tabs

    # -------------------------------------------------------------- geometry
    def layout_for(self, monitor: Monitor) -> Layout | None:
        return self.cfg.layout_for(monitor.key)

    def zones_px(
        self,
        monitor: Monitor,
        layout: Layout | None = None,
        area: Rect | None = None,
    ) -> list[Rect]:
        """Resolve zone fractions to root pixels for one display.

        The arithmetic is :func:`~fancypants.geometry.resolve_zones`, shared with
        the editor's preview and the identify flash so that what is drawn is what a
        drop does.
        """
        layout = layout or self.layout_for(monitor)
        if layout is None or not layout.zones:
            return []
        base = area or (monitor.work if layout.workarea_only else monitor.geom)
        return resolve_zones(layout.zones, base, layout.gap, layout.margin,
                             self.cfg.settings.edge_gap == "full")

    def zone_at(self, monitor: Monitor, x: int, y: int) -> int | None:
        for i, r in enumerate(self.zones_px(monitor)):
            if r.contains(x, y):
                return i
        return None

    def fit_size(
        self,
        xid: int,
        monitor: Monitor,
        target: Rect,
        zones: list[Rect] | None = None,
    ) -> Rect:
        """Resize a target to a size the application can actually adopt.

        A terminal is measured in character cells (8x17 here): hand it a height of
        1020 and it floors to 57 rows, which leaves a strip of desktop above the
        panel - the "window shrinks a bit" complaint. Ask instead for a height
        that is already a whole number of cells and there is nothing left to
        round, so the window fills the zone.

        The extra cell is taken only while it stays inside the space that is
        genuinely free below and to the right - the work-area edge, or the next
        zone in that direction - so this can never bury a neighbour's titlebar or
        slide a window under the panel.
        """
        inc_w, inc_h = self.xw.size_increments(xid)
        if not (inc_w or inc_h):
            return target
        base_w, base_h = self.xw.size_base(xid)
        l, r, t, b = self.xw.extents(xid)

        right_limit = monitor.work.right
        bottom_limit = monitor.work.bottom
        for z in zones if zones is not None else self.zones_px(monitor):
            if z.as_tuple() == target.as_tuple():
                continue
            if z.x < target.right and z.right > target.x and z.y >= target.bottom:
                bottom_limit = min(bottom_limit, z.y)     # zone below this column
            if z.y < target.bottom and z.bottom > target.y and z.x >= target.right:
                right_limit = min(right_limit, z.x)       # zone right of this row

        w = self._nearest_step(target.w - l - r,
                               right_limit - target.x - l - r, base_w, inc_w)
        h = self._nearest_step(target.h - t - b,
                               bottom_limit - target.y - t - b, base_h, inc_h)
        return Rect(target.x, target.y, max(1, w + l + r), max(1, h + t + b))

    @staticmethod
    def _nearest_step(want: int, allowed: int, base: int, inc: int) -> int:
        """The achievable size closest to ``want``, never larger than ``allowed``."""
        if inc <= 0:
            return max(1, want)
        if want < base + inc or allowed < base + inc:
            return max(1, min(want, allowed))
        k = min(round((want - base) / inc), (allowed - base) // inc)
        return max(1, base + max(0, k) * inc)

    # ------------------------------------------------------------ placement
    def _placement_of(self, xid: int,
                      info: WindowInfo | None = None) -> Placement | None:
        """The remembered placement for this window, or None when it is stale.

        X recycles window ids. A record left behind by a closed window can be
        picked up by an unrelated one within milliseconds - long before the
        maintenance sweep notices - and then its first snap would "undo" back to
        a dead window's geometry, or a swap would chase a window that is gone.
        The WM frame belongs to the client and dies with it, so a different
        frame means a different window wearing the same number.
        """
        place = self.placements.get(xid)
        if place is None:
            return None
        info = info or self.xw.info(xid)
        if info is None or (place.frame and info.frame != place.frame):
            self.placements.pop(xid, None)
            return None
        return place

    def snap(
        self,
        xid: int,
        monitor: Monitor,
        index: int,
        zones: list[Rect] | None = None,
        info: WindowInfo | None = None,
        remember: bool = True,
    ) -> bool:
        """Place a window into ``index`` of ``monitor``."""
        return self.snap_zones(xid, monitor, (index,), zones, info, remember)

    def snap_zones(
        self,
        xid: int,
        monitor: Monitor,
        indices: tuple[int, ...],
        zones: list[Rect] | None = None,
        info: WindowInfo | None = None,
        remember: bool = True,
        swap: bool | None = None,
        origin: Rect | None = None,
    ) -> bool:
        """Place a window into one zone, or into several merged by their borders.

        A span is not a special kind of placement afterwards: the window simply
        fills the bounding box of the group, and we remember every index in it so
        the occupant can be found (and swapped) from any one of them.

        ``origin`` is where the window was when a drag gesture started, when
        there was one; a swap sends the occupant there rather than to wherever
        the hand happened to release.
        """
        zones = zones or self.zones_px(monitor)
        indices = tuple(sorted(set(indices)))
        if not zones or not indices:
            return False
        if any(not (0 <= i < len(zones)) for i in indices):
            return False
        target = bounding_box([zones[i] for i in indices])
        if swap is None:
            # Nobody decided (keyboard snap, cycle, move-to-monitor). Only an
            # explicit "always" swaps then: "alt" has no modifier state to read
            # outside a drag, and treating the mode name as truthy is how windows
            # started moving that nobody had touched.
            swap = self.cfg.settings.swap_on_drop == "always"
        if self.cfg.settings.fill_cell_sized:
            # Cell-sized applications floor whatever they are handed; give them a
            # size that needs no rounding so the zone is actually covered.
            target = self.fit_size(xid, monitor, target, zones)
        info = info or self.xw.info(xid)
        if info is None:
            return False

        # A maximised/fullscreen window refuses sensible moves; drop those states
        # first so the WM honours the request.
        if self.xw.is_fullscreen(xid):
            self.xw.exit_fullscreen(xid)
        if self.xw.is_maximized(xid):
            self.xw.unmaximize(xid)

        # Exchange places with the zone's occupant when the caller asked for it -
        # never while merely re-asserting a placement we already made.
        if swap:
            self._swap_if_needed(xid, monitor, indices, target, origin)

        frame = info.frame
        self._placing = True
        try:
            self.watcher.note_self_move(frame, xid)
            ok = self.xw.move_resize(xid, target)
        finally:
            self._placing = False

        # Always record what actually happened. "It returned True" is not the
        # same as "it is in the zone", and when a drop lands slightly wrong this
        # line is the only evidence of who moved it last.
        got = self.xw.visible_rect(xid)
        if not ok or got is None:
            log.warning(
                "snap refused: %s -> %s %s (want %s, got %s)",
                info.key, monitor.name, _zone_label(indices),
                target.as_tuple(), got and got.as_tuple(),
            )
            return False
        err = rect_error(got, target)
        log.info(
            "snapped %s -> %s %s: want %s got %s, off by %dpx (dx=%+d dy=%+d), via %s",
            info.key[:48], monitor.name, _zone_label(indices),
            target.as_tuple(), got.as_tuple(), max(abs(v) for v in err),
            err[0], err[1], self.xw.last_method(xid) or "?",
        )
        if remember:
            prev = self._placement_of(xid, info)
            if prev and not prev.where_we_left_it(info.visible):
                # Ids matched but the window is nowhere near where that record says we
                # left it, so the record is not this window's history - see the method.
                log.debug("dropping carried undo for %s: it is at %s, we left it at %s",
                          info.key[:40], info.visible and info.visible.as_tuple(),
                          prev.rect.as_tuple())
                prev = None
            self.placements[xid] = Placement(
                xid=xid,
                monitor_key=monitor.key,
                zones=indices,
                rect=target,
                # Remember what the user saw before the snap, so undo is exact -
                # carried across repeated snaps, but only while the record
                # demonstrably belongs to this window (see _placement_of).
                restore_rect=(prev.restore_rect if prev else info.visible),
                frame=info.frame,
            )
        return True

    def _swap_if_needed(self, xid: int, monitor: Monitor,
                        indices: tuple[int, ...], target: Rect,
                        origin: Rect | None = None) -> None:
        """Exchange the dropped window with a lone occupant of the target zone.

        Called only when the caller has already decided a swap is wanted (see
        ``snap_zones``); this merely works out where each half goes.

        The occupant is sent to where the dragged window *was* - and "was" means
        the tile, not the pixels. When the gesture started inside the zone this
        window's record describes, the occupant takes that zone's whole rect:
        a hand grabs from wherever it grabs, and exchanging ragged grab
        rectangles made every swap land on an offset position - measured in a
        field session where trailing configures and rapid re-grabs fed offsets
        from one swap into the next, and windows accumulated inside tiles
        without ever filling them. The origin is still the answer when there is
        no record to trust: grabbed far from the tile (hand-placed), or no
        record at all - then the occupant takes the exact rectangle the window
        was held in, which is the honest "where it was".
        """
        other = self.window_in_zones(monitor, indices, exclude=xid)
        if other is None:
            return
        info = self.xw.info(xid)
        place = self._placement_of(xid, info)
        dest: Rect | None = None
        #: Zones of dest when a trusted record describes it; None means derive.
        dest_zones: tuple[int, ...] | None = None
        dest_key: str = monitor.key
        if origin is not None:
            if place and place.where_we_left_it(origin):
                dest = place.rect          # exchange tiles, not pixels
                dest_zones = place.zones   # the record IS that rect's truth
                dest_key = place.monitor_key
            else:
                dest = origin              # the honest grab rectangle
        elif place and info is not None and place.where_we_left_it(info.visible):
            # No gesture (a keyboard snap under swap_on_drop="always"): the
            # record, while the window still sits where it was left.
            dest = place.rect
            dest_zones = place.zones
            dest_key = place.monitor_key
        if dest is None and info is not None:
            dest = info.visible
        if dest is None:
            return
        if all(abs(getattr(dest, a) - getattr(target, a)) <= _STACK_TOL
               for a in "xywh"):
            # The dragged window came from the very zone it is being dropped
            # into: exchanging would send the occupant to exactly where this
            # window is already going. Measured, not imagined - dropping a
            # window back onto its own zone "swapped" it with itself, which
            # looked like the drop had done nothing at all.
            log.debug("swap skipped: %s came from the zone it landed in",
                      (info.key[:40] if info else "?"))
            return
        other_place = self._placement_of(other.xid, other)
        if other_place and not other_place.where_we_left_it(other.visible):
            other_place = None      # as above: its undo is not this window's undo
        log.info(
            "swapping: %s leaves %s for the space %s came from %s",
            (other.title or other.key)[:40], _zone_label(indices),
            (info.key[:40] if info else "?"), dest.as_tuple(),
        )
        self.watcher.note_self_move(other.frame, other.xid)
        self.xw.move_resize(other.xid, dest)
        # The occupant's record describes where it actually is now. When dest
        # is a trusted record's own rect, inherit that record's zones whole:
        # they are the truth about that rectangle, and geometry cannot recover
        # them - a span's bounding box has no single zone to find, its centre
        # lands in the seam between the members or in some third zone, and
        # window_in_zones filters on the recorded zones before it ever looks at
        # pixels. A one-index (or (-1)) record there made the occupant invisible
        # to every future swap into that span - measured offline on the live
        # layout: an even two-column span's bbox centre falls in the 8 px seam,
        # zone_at returns None, and both member zones stop reporting it. For a
        # rectangle no record describes (a hand-placed grab, a window with no
        # history), derive honestly from where it lands - possibly on another
        # display, since a swap can send the occupant back across screens.
        if dest_zones is None:
            dest_mon = monitor_at(self.monitors, dest.cx, dest.cy) or monitor
            dest_key = dest_mon.key
            zi = self.zone_at(dest_mon, dest.cx, dest.cy)
            dest_zones = (zi,) if zi is not None else (-1,)
        self.placements[other.xid] = Placement(
            xid=other.xid,
            monitor_key=dest_key,
            zones=dest_zones,
            rect=dest,
            restore_rect=other_place.restore_rect if other_place else None,
            frame=other.frame,
        )

    def window_in_zones(
        self, monitor: Monitor, indices: tuple[int, ...],
        exclude: int | None = None
    ) -> WindowInfo | None:
        """A different window currently parked in one of these zones.

        Deliberately returns nothing when *several* windows claim the zone. Two
        windows sharing a zone is a legitimate arrangement - stacked, whichever
        is focused on top - and picking one of them out because it happened to
        come first in a dict made swaps look random. If it is ambiguous, do
        nothing and let the drop simply overlap them, which is what stacking
        means.
        """
        zones = self.zones_px(monitor)
        found: list[WindowInfo] = []
        for xid, place in list(self.placements.items()):
            if xid == exclude or place.monitor_key != monitor.key:
                continue
            if not set(indices) & set(place.zones):
                continue
            info = self.xw.info(xid)
            if info is None or self._placement_of(xid, info) is None:
                # Gone, or the id has been recycled and this record belongs to a
                # window that no longer exists.
                continue
            # Only count it when it still really sits there (not moved by hand).
            vis = info.visible
            for index in indices:
                if not (0 <= index < len(zones)):
                    continue
                zone = zones[index]
                if (abs(vis.x - zone.x) <= _STACK_TOL
                        and abs(vis.y - zone.y) <= _STACK_TOL):
                    found.append(info)
                    break
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            log.debug("zone %s holds %d stacked windows - not swapping any",
                      _zone_label(tuple(indices)), len(found))
        return None

    def window_in_zone(
        self, monitor: Monitor, index: int, exclude: int | None = None
    ) -> WindowInfo | None:
        """A different window currently parked in this zone."""
        return self.window_in_zones(monitor, (index,), exclude)

    def restore(self, xid: int | None = None) -> bool:
        """Undo the last snap (``Super+Alt+U``)."""
        xid = xid or self.xw.active()
        if xid is None:
            return False
        place = self.placements.get(xid)
        if place is None:
            return False
        # The id may have been recycled since the snap. Checked against the frame
        # rather than through _placement_of(), which needs a viewable window -
        # undoing a snap on a minimised window is a legitimate thing to ask for.
        frame = self.xw.frame_of(xid)
        if place.frame and frame and frame != place.frame:
            self.placements.pop(xid, None)
            return False
        place = self.placements.pop(xid)
        if place.restore_rect is None:
            return False
        self.watcher.note_self_move(frame or xid, xid)
        return self.xw.move_resize(xid, place.restore_rect)

    # ---------------------------------------------------------- drag wiring
    def swap_wanted(self, drag: Drag) -> bool:
        """Would releasing right now swap with the zone's occupant?

        Reads the modifier mask from the last pointer tick - the WM's grab means
        the release itself is never seen - so this answers the question the
        overlay is showing at the moment the button goes up.
        """
        if drag.tearoff:
            # A torn-off tab came from a tab, not from another zone. It has no
            # space to give back, so it stacks and never exchanges - whatever the
            # modifier or mode says.
            return False
        s = self.cfg.settings
        if s.swap_on_drop == "always":
            return True
        if s.swap_on_drop != "modifier":
            return False
        want = modifier_mask_for(s.swap_modifier)
        return bool(want and drag.mods & want)

    def _swap_preview(self, drag: Drag) -> bool:
        """True when a release here would exchange windows instead of stacking.

        Computed on every motion tick so the overlay can show it *before* the
        user lets go - a swap that only becomes visible afterwards is the thing
        that made this feature feel like it was moving windows behind their back.
        """
        if not self.swap_wanted(drag):
            return False
        indices = drag.target_zones
        if not indices:
            return False
        return self.window_in_zones(drag.monitor, indices, exclude=drag.xid) is not None

    def _on_drag_start(self, drag: Drag) -> None:
        if not self.cfg.settings.show_overlay_on_drag:
            # Nothing to draw. An ordinary drag then has nothing left to do, but a
            # tear-off still owes its window a drop when the button comes up.
            if not drag.tearoff:
                self.watcher.cancel()
            return
        self.state = EngineState(
            dragging=True, monitor=drag.monitor, zone=drag.highlight,
            span=drag.span, window=drag.info.key,
        )
        self.overlay.show(drag.monitor, drag.zones, drag.highlight,
                          drag.info.title, drag.span, self._swap_preview(drag))

    def _on_drag_update(self, drag: Drag) -> None:
        if not self.cfg.settings.show_overlay_on_drag:
            return
        self.state.zone = drag.highlight
        self.state.span = drag.span
        self.overlay.show(drag.monitor, drag.zones, drag.highlight,
                          drag.info.title, drag.span, self._swap_preview(drag))

    def _on_drag_end(self, drag: Drag, zone_index: int | None) -> None:
        self.overlay.hide_all()
        self.state = EngineState()
        indices = drag.target_zones
        px, py = drag.pointer
        log.debug(
            "drop at (%d,%d): %s rect=%s highlight=%s span=%s%s -> %s",
            px, py, drag.info.key[:36], drag.info.visible.as_tuple(),
            None if drag.highlight is None else drag.highlight + 1,
            drag.span, " tearoff" if drag.tearoff else "",
            _zone_label(indices) if indices else "nothing",
        )
        if not indices:
            return
        px, py = drag.pointer
        mon = monitor_at(self.monitors, px, py) or drag.monitor
        # Muffin finishes its own move a moment after the button goes up, which
        # would clobber an immediate snap. Wait for it to quiesce, place the
        # window, then re-assert twice in case a late configure still lands.
        GLib.timeout_add(
            70,
            lambda: self._apply_drop(drag.xid, mon, indices, drag.zones,
                                     self.swap_wanted(drag), drag.origin),
        )

    def _on_tearoff(self, tear: TearOff) -> None:
        """Place a window an application created at the end of the user's drag.

        Dragging a tab out of a browser ends with exactly what the user pointed at:
        a new window under the cursor, in the zone their hand was over. The browser
        has finished placing it by now - that is what the watcher waits for - so
        this is the one moment moving it cannot fight anybody.

        Never a swap. The window came from a tab, not from another zone, so it has
        no space to give back; it joins whatever already occupies the target.
        """
        mon = monitor_at(self.monitors, *tear.pointer) or tear.monitor
        zones = self.zones_px(mon) or tear.zones
        indices = tuple(i for i in tear.indices if 0 <= i < len(zones))
        if not indices:
            return
        log.info(
            "torn-off window %s -> %s on %s",
            (tear.info.title or tear.info.key)[:40], _zone_label(indices),
            mon.name,
        )
        self._apply_drop(tear.xid, mon, indices, zones, swap=False)

    def _apply_drop(self, xid: int, monitor: Monitor, indices: tuple[int, ...],
                    zones: list[Rect], swap: bool = True,
                    origin: Rect | None = None) -> bool:
        if self.watcher.drag is not None or self.xw.button_down():
            # A new drag started - or the hand is already back on the pointer,
            # a gesture too fast to have been classified yet. Either way this
            # drop is stale; the next one decides where the window goes.
            return False
        self.snap_zones(xid, monitor, indices, zones=zones, swap=swap,
                        origin=origin)
        for delay in (180, 420, 900):
            GLib.timeout_add(
                delay, lambda: self._reassert(xid, monitor, indices, zones)
            )
        return False

    def _reassert(self, xid: int, monitor: Monitor, indices: tuple[int, ...],
                  zones: list[Rect]) -> bool:
        """Re-place a window if the WM's trailing configure moved it out."""
        if self.watcher.drag is not None:
            return False
        if self.xw.button_down():
            # The hand is back on the pointer - possibly a gesture too fast to
            # have been classified yet, which is how the watcher.drag guard
            # missed it. Re-placing into that hand produced the tug-of-war and
            # the "snap refused" lines in the log: whatever the user is doing
            # now outranks where we thought this window belonged.
            return False
        want_indices = tuple(sorted(set(indices)))
        info = self.xw.info(xid)
        place = self._placement_of(xid, info)
        if place is None or place.zones != want_indices:
            return False          # the user has since put it somewhere else
        want = bounding_box([zones[i] for i in want_indices if 0 <= i < len(zones)])
        if self.xw.in_zone(xid, want):
            return False
        got = info.visible
        err = rect_error(got, want)
        # A few pixels off reads to the user as "it missed", so insist on a close
        # fit rather than only correcting a gross displacement. Size is allowed
        # one resize increment (a terminal cannot be any size it likes).
        log.info(
            "drifted out of %s after the drop (got %s, want %s, dy=%+d) - re-placing",
            _zone_label(want_indices), got.as_tuple(), want.as_tuple(), err[1],
        )
        self.snap_zones(xid, monitor, want_indices, zones=zones, info=info,
                        swap=False)
        return False

    # ------------------------------------------------------- keyboard actions
    def snap_active_to_zone(self, index: int) -> bool:
        """``Super+Alt+<n>`` - park the focused window in zone n."""
        xid = self.xw.active()
        if xid is None:
            return False
        info = self.xw.info(xid)
        if info is None:
            return False
        mon = monitor_at(self.monitors, int(info.rect.cx), int(info.rect.cy))
        if mon is None:
            return False
        zones = self.zones_px(mon)
        if not (0 <= index < len(zones)):
            return False
        ok = self.snap(xid, mon, index, zones=zones, info=info)
        if ok:  # brief flash of the overlay so the target is legible
            self.overlay.show(mon, zones, index, info.title)
            GLib.timeout_add(320, self.overlay.hide_all)
        return ok

    def cycle_active_zone(self, direction: int = 1) -> bool:
        """Move the focused window to the next zone on its display."""
        xid = self.xw.active()
        if xid is None:
            return False
        info = self.xw.info(xid)
        if info is None:
            return False
        mon = monitor_at(self.monitors, int(info.rect.cx), int(info.rect.cy))
        if mon is None:
            return False
        zones = self.zones_px(mon)
        if not zones:
            return False
        place = self._placement_of(xid, info)
        cur = place.zone_index if place and place.monitor_key == mon.key else -1
        nxt = (cur + direction) % len(zones)
        ok = self.snap(xid, mon, nxt, zones=zones, info=info)
        if ok:
            self.overlay.show(mon, zones, nxt, info.title)
            GLib.timeout_add(320, self.overlay.hide_all)
        return ok

    def zone_mates(
        self, monitor: Monitor, indices: tuple[int, ...]
    ) -> list[WindowInfo]:
        """Windows filling any of these zones, bottom-to-top as the WM stacks them.

        Judged from geometry, not from placement memory: a stacked group is by
        definition several windows on the same rect, and memory is lost when the
        daemon restarts, which would otherwise leave the hidden windows
        unreachable until the next drop. The tolerance is loose enough for an app
        that re-sizes itself to a character grid and tight enough that a
        hand-placed neighbour is not mistaken for a mate.
        """
        zones = self.zones_px(monitor)
        wanted = [zones[i] for i in indices if 0 <= i < len(zones)]
        if not wanted:
            return []
        out: list[WindowInfo] = []
        for info in self.xw.managed():
            vis = info.visible
            if any(
                all(abs(getattr(vis, a) - getattr(z, a)) <= _STACK_TOL
                    for a in "xywh")
                for z in wanted
            ):
                out.append(info)
        return out

    def cycle_stack(self, direction: int = 1) -> bool:
        """``Super+Alt+]`` / ``[`` - bring the next window of this zone forward.

        Exists because a stacked group is one window deep from the user's point of
        view: the topmost covers the rest completely, so clicking can never reach
        what is underneath. The order is the WM's own stacking order, which makes
        ``]`` walk the group and ``[`` walk it back.
        """
        if not self.cfg.settings.zone_cycle:
            return False
        xid = self.xw.active()
        info = self.xw.info(xid) if xid is not None else None
        if info is None:
            return False
        mon = monitor_at(self.monitors, int(info.rect.cx), int(info.rect.cy))
        if mon is None:
            return False
        zones = self.zones_px(mon)
        if not zones:
            return False

        place = self._placement_of(xid, info)
        if place and place.monitor_key == mon.key:
            indices = tuple(place.zones)
        else:
            # Placed by hand, or memory lost: fall back to where it sits now.
            only = self.zone_at(mon, int(info.visible.cx), int(info.visible.cy))
            indices = () if only is None else (only,)
        mates = self.zone_mates(mon, indices)
        if len(mates) < 2:
            log.debug("zone %s has nothing stacked to cycle", _zone_label(indices))
            return False

        order = [m.xid for m in mates]
        cur = order.index(xid) if xid in order else len(order) - 1
        target = order[(cur + direction) % len(order)]
        self.xw.activate(target)
        log.info(
            "cycled %s (%d stacked): raised %s",
            _zone_label(indices), len(order),
            (self.xw.title(target) or f"0x{target:x}")[:40],
        )
        # Same brief flash as a keyboard snap, so it is clear which group moved.
        self.overlay.show(mon, zones, indices[0] if indices else None,
                          self.xw.title(target) or "")
        GLib.timeout_add(320, self.overlay.hide_all)
        return True

    def move_active_monitor(self, direction: int = 1) -> bool:
        """Send the focused window to the neighbouring display, same proportions."""
        xid = self.xw.active()
        if xid is None:
            return False
        info = self.xw.info(xid)
        if info is None or not self.monitors:
            return False
        ordered = sorted(self.monitors, key=lambda m: m.geom.x)
        cur = monitor_at(self.monitors, int(info.rect.cx), int(info.rect.cy))
        if cur is None:
            return False
        i = ordered.index(cur)
        j = max(0, min(len(ordered) - 1, i + direction))
        if j == i:
            return False
        dst = ordered[j]
        zones = self.zones_px(dst)
        # Land in whichever zone of the target display matches its old position.
        rel_x = (info.rect.cx - cur.work.x) / max(1, cur.work.w)
        rel_y = (info.rect.cy - cur.work.y) / max(1, cur.work.h)
        idx = self.zone_at(
            dst,
            int(dst.work.x + rel_x * dst.work.w),
            int(dst.work.y + rel_y * dst.work.h),
        )
        if idx is None:
            return False
        return self.snap(xid, dst, idx, zones=zones, info=info)

    # ------------------------------------------------------------- lifecycle
    def forget_dead_windows(self) -> None:
        """Drop placement memory for windows that no longer exist."""
        alive = set(self.xw.client_list())
        for xid in list(self.placements):
            if xid not in alive:
                del self.placements[xid]
                self.xw.forget(xid)

    def refresh_monitors(self) -> bool:
        """Re-read displays; returns True when the topology or a work area changed.

        Compares geometry and work area, not just keys. A strut appearing after
        startup - Cinnamon's panel settling a beat behind an autostarted daemon -
        leaves ``name|WxH`` untouched while invalidating every zone row that
        touches it. Comparing keys alone kept that first stale read forever: on
        the first login after release, windows snapped under the panel for the
        whole session because nothing ever re-read what the panel had claimed.
        """
        fresh = list_monitors()
        if [(m.key, m.geom, m.work) for m in fresh] == \
                [(m.key, m.geom, m.work) for m in self.monitors]:
            return False
        previous = self.monitors
        self.monitors = fresh
        # A display that kept its identity but changed work area needs its
        # occupants moved. Pair by position (list_monitors orders left to right)
        # and reflow only when name and key match as well, so a genuine topology
        # change stays the business of seed() instead of dragging windows around.
        for old, mon in zip(previous, fresh):
            if (old.name == mon.name and old.key == mon.key
                    and old.work != mon.work):
                self.reflow_workarea(old, mon)
        return True

    def reflow_workarea(self, old: Monitor, new: Monitor) -> int:
        """Move windows sitting exactly where this display's old work area put them.

        Called when a work area changed without the display changing identity: the
        panel arriving after login, or being moved, hidden or resized. Matching is
        by geometry with the stacking tolerance - the same judgement
        :meth:`zone_mates` makes, for the same reason: placement memory is lost on
        restart, and this fires within seconds of a login restart in the case that
        matters. The zones are resolved from the *stale* monitor, so what we look
        for is precisely "where we would have put it with what we believed then".
        A hand-placed window does not match; a maximised one has already been
        re-fitted by Muffin and does not either. What does match was put there by
        us, or coincides with a zone to within the tolerance - and in both cases
        the same zone's new rect is where it was meant to be.
        """
        layout = self.layout_for(new)
        if layout is None or not layout.zones:
            return 0
        old_zones = self.zones_px(old, layout)
        new_zones = self.zones_px(new, layout)
        moved = 0
        for info in self.xw.managed():
            if self.xw.is_fullscreen(info.xid):
                continue
            vis = info.visible
            for i, z in enumerate(old_zones):
                if i >= len(new_zones) or z == new_zones[i]:
                    continue
                if not all(abs(getattr(vis, a) - getattr(z, a)) <= _STACK_TOL
                           for a in "xywh"):
                    continue
                target = new_zones[i]
                self._placing = True
                try:
                    self.watcher.note_self_move(info.frame, info.xid)
                    self.xw.move_resize(info.xid, target)
                finally:
                    self._placing = False
                place = self.placements.get(info.xid)
                if place is not None and place.rect == z:
                    # Keep the memory truthful: the record says where we put
                    # this window, and we just put it somewhere else. Gated on
                    # the record still matching the old zone, so a window whose
                    # history has since moved on keeps whatever it has.
                    place.rect = target
                log.info(
                    "work area on %s changed: reflowed %s %s -> %s",
                    new.name, info.key[:48], vis.as_tuple(), target.as_tuple(),
                )
                moved += 1
                break
        if moved:
            log.info("reflowed %d window(s) after work-area change on %s",
                     moved, new.name)
        return moved
