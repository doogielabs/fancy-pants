"""X11 window manipulation for fancy-pants (python-xlib, EWMH only).

Everything the app needs from the display server lives here: enumerating managed
windows, resolving their geometry in root coordinates, moving/resizing them, and
the small amount of event plumbing used to notice an interactive drag.

Design notes worth knowing before editing:

* Cinnamon's Muffin **reparents** windows into a frame window. ``_NET_FRAME_EXTENTS``
  reports the decoration size (on stock Cinnamon: ``0 left, 0 right, 32 top, 0 bottom``),
  and client coordinates are relative to the frame, not the root.
* ``Display.translate_coords`` in python-xlib does not do what its name suggests
  here, so root coordinates are computed by walking the parent chain and summing
  ``configure`` offsets (see :meth:`XWin.rect_in_root`).
* Moves go through ``_NET_MOVERESIZE_WINDOW`` so the window manager stays in
  charge of struts, maximised state and work-area clamping; direct ``configure``
  is only a fallback for windows the WM will not move that way.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass

from Xlib import X, XK, Xatom, display, error, protocol

from .geometry import Rect

# Window types we never snap: panels, desktops, popups, tooltips.
_SKIP_TYPES = {
    "_NET_WM_WINDOW_TYPE_DESKTOP",
    "_NET_WM_WINDOW_TYPE_DOCK",
    "_NET_WM_WINDOW_TYPE_TOOLBAR",
    "_NET_WM_WINDOW_TYPE_MENU",
    "_NET_WM_WINDOW_TYPE_TOOLTIP",
    "_NET_WM_WINDOW_TYPE_SPLASH",
    "_NET_WM_WINDOW_TYPE_DROPDOWN_MENU",
    "_NET_WM_WINDOW_TYPE_POPUP_MENU",
    "_NET_WM_WINDOW_TYPE_COMBO",
    "_NET_WM_WINDOW_TYPE_DND",
    "_NET_WM_WINDOW_TYPE_NOTIFICATION",
}

# _NET_MOVERESIZE_WINDOW flag bits (EWMH 1.4).
_MW_X, _MW_Y, _MW_W, _MW_H = 1 << 8, 1 << 9, 1 << 10, 1 << 11
_GRAVITY_NORTH_WEST = X.NorthWestGravity  # 1
#: WM_NORMAL_HINTS flag: the width/height increment fields are meaningful.
_P_RESIZE_INC = 1 << 4
#: WM_NORMAL_HINTS flag: the base width/height fields are meaningful.
_P_BASE_SIZE = 1 << 6


def visible_for(rect: Rect, extents: tuple[int, int, int, int]) -> Rect:
    """What the user sees, given the client rect and :meth:`XWin.extents`.

    Extents are positive when the decoration is painted *outside* the client (a WM
    titlebar) and negative when the client carries its own margin *inside* it (a
    GTK CSD shadow), so one formula covers both: the visible rect is the client
    moved out by the left/top amount and grown by the total.
    """
    l, r, t, b = extents
    return Rect(rect.x - l, rect.y - t, rect.w + l + r, rect.h + t + b)


def client_for_visible(target: Rect, extents: tuple[int, int, int, int]) -> Rect:
    """Inverse of :func:`visible_for`: where the client must go for ``target``.

    A CSD window therefore has to be placed *outside* the zone and made larger than
    it - the only way its visible bounds can end up exactly on the zone.
    """
    l, r, t, b = extents
    return Rect(target.x + l, target.y + t,
                max(1, target.w - l - r), max(1, target.h - t - b))


@dataclass
class WindowInfo:
    xid: int
    frame: int
    rect: Rect              # client area in root coordinates
    extents: tuple[int, int, int, int]  # left, right, top, bottom
    wclass: tuple[str, str]
    title: str
    minimized: bool
    outer: Rect | None = None  # decoration-inclusive rect, measured from the frame

    @property
    def frame_rect(self) -> Rect:
        """The whole decoration including invisible resize borders.

        Used for hit-testing drags: the pointer can sit in the border Muffin
        uses for edge resizing, which ``_NET_FRAME_EXTENTS`` does not report.
        """
        if self.outer is not None:
            return self.outer
        return visible_for(self.rect, self.extents)

    @property
    def visible(self) -> Rect:
        """What the user sees: client area plus the reported decoration."""
        return visible_for(self.rect, self.extents)

    @property
    def key(self) -> str:
        return f"{self.title} <{self.wclass[0] or '?'}>"


class XWin:
    """Single-connection facade over the X server."""

    def __init__(self, dpy: str | None = None):
        self.d = display.Display(dpy)
        self.screen = self.d.screen()
        self.root = self.screen.root
        names = [
            "_NET_CLIENT_LIST_STACKING",
            "_NET_ACTIVE_WINDOW",
            "_NET_MOVERESIZE_WINDOW",
            "_NET_FRAME_EXTENTS",
            "_GTK_FRAME_EXTENTS",
            "_NET_WM_NAME",
            "_NET_WM_WINDOW_TYPE",
            "_NET_WM_STATE",
            "_NET_WM_STATE_MAXIMIZED_VERT",
            "_NET_WM_STATE_MAXIMIZED_HORZ",
            "_NET_WM_STATE_FULLSCREEN",
            "_NET_WM_STATE_HIDDEN",
            "_NET_WM_STATE_ABOVE",
            "UTF8_STRING",
            "WM_PROTOCOLS",
            "WM_DELETE_WINDOW",
        ]
        names += sorted(_SKIP_TYPES)
        self.a = {n: self.d.intern_atom(n) for n in names}
        self._skip_atoms = {self.a[n] for n in _SKIP_TYPES}
        self._frame_cache: dict[int, int] = {}
        #: xid -> which move route worked last ("ewmh", "ewmh2", "configure").
        self._move_method: dict[int, str] = {}
        self._x_errors: list = []
        self.d.set_error_handler(self._on_x_error)

    # ------------------------------------------------------------------ errors
    def _on_x_error(self, err: Exception, request=None) -> None:
        """Collect asynchronous X errors instead of printing them.

        An X failure does not raise where the request was made - it arrives
        whenever the server gets around to it. python-xlib's default handler
        prints to stderr, which buries the signal in noise and, worse, makes it
        impossible to ask "did that grab fail?". So we keep them and let the
        caller check after a sync via :meth:`drain_x_errors`.
        """
        self._x_errors.append(err)

    def drain_x_errors(self) -> list:
        """Return (and forget) every X error received since the last call."""
        try:
            self.d.sync()
        except Exception:      # connection already gone
            pass
        out, self._x_errors = self._x_errors, []
        return out

    def forget(self, xid: int) -> None:
        """Drop cached knowledge about a window that went away."""
        self._frame_cache.pop(xid, None)
        self._move_method.pop(xid, None)

    def last_method(self, xid: int) -> str | None:
        """Which placement route worked for this window last ("ewmh"/"configure")."""
        return self._move_method.get(xid)

    # ----------------------------------------------------------- size hints
    def size_increments(self, xid: int) -> tuple[int, int]:
        """The resize granularity a window insists on.

        Terminals advertise one character cell (typically 8x17 px) and refuse any
        other size, which matters enormously when verifying a placement: an
        exact-fit check is not strictness there, it is a test that can never
        pass, so every snap looks like a failure.
        """
        p = self.win(xid).get_full_property(
            Xatom.WM_NORMAL_HINTS, Xatom.WM_SIZE_HINTS
        )
        if p is None:
            return (0, 0)
        v = list(p.value)
        # ICCCM WM_NORMAL_HINTS: flags, x, y, w, h, min_w, min_h, max_w, max_h,
        # width_inc, height_inc, ... - and PResizeInc (16) says those two are set.
        if len(v) < 11 or not int(v[0]) & _P_RESIZE_INC:
            return (0, 0)
        return (max(0, int(v[9])), max(0, int(v[10])))

    def size_base(self, xid: int) -> tuple[int, int]:
        """Fixed overhead a window adds on top of its resize increments.

        For a terminal this is the padding around the character grid, so an exact
        size is ``base + rows * increment``.
        """
        p = self.win(xid).get_full_property(
            Xatom.WM_NORMAL_HINTS, Xatom.WM_SIZE_HINTS
        )
        if p is None:
            return (0, 0)
        v = list(p.value)
        if len(v) < 17 or not int(v[0]) & _P_BASE_SIZE:
            return (0, 0)
        return (max(0, int(v[15])), max(0, int(v[16])))

    def size_tolerance(self, xid: int) -> int:
        """How far a window's size may legitimately miss its zone.

        Two resize increments, not one. Measured in the field: a terminal asked
        for 765 px settled at 799 - it rounds to its character grid *after* our
        move lands, and the overshoot ran to two increments. Refusing that read
        as "not in the zone" started a correction cycle that could never win,
        because the app simply rounded again; a position-perfect window that is
        one app-rounding tall is in its zone, and saying so ends the fight.
        """
        inc_w, inc_h = self.size_increments(xid)
        return max(self.SETTLE_TOL, 2 * inc_w, 2 * inc_h)

    def button_down(self) -> bool:
        """Is button 1 logically pressed right now?

        Stays valid while the WM owns the pointer for a drag - which is exactly
        when it matters: a release we inferred can be followed within
        milliseconds by the user pressing again, and nothing that moves windows
        should do so against that hand.
        """
        return bool(self.pointer()[2] & X.Button1Mask)

    # ------------------------------------------------------------------ util
    def win(self, xid: int):
        return self.d.create_resource_object("window", xid)

    @contextlib.contextmanager
    def _guard(self):
        """Swallow X errors from touching a window that just died."""
        self.d.sync()
        try:
            yield
        except error.XError:
            pass
        finally:
            self.d.sync()

    def flush(self):
        self.d.flush()

    def fd(self) -> int:
        return self.d.display.fileno()

    # -------------------------------------------------------------- properties
    def _cardinals(self, w, atom: str) -> list[int]:
        p = w.get_full_property(self.a[atom], Xatom.CARDINAL)
        return list(p.value) if p and p.value else []

    def _atoms(self, w, atom: str) -> list[int]:
        p = w.get_full_property(self.a[atom], Xatom.ATOM)
        return list(p.value) if p and p.value else []

    def title(self, xid: int) -> str:
        w = self.win(xid)
        p = w.get_full_property(self.a["_NET_WM_NAME"], self.a["UTF8_STRING"])
        if p is None or not p.value:
            p = w.get_full_property(Xatom.WM_NAME, Xany := 0)
        if p is None or not p.value:
            return ""
        raw = bytes(p.value)
        return raw.decode("utf-8", "replace").strip()

    def wm_class(self, xid: int) -> tuple[str, str]:
        try:
            c = self.win(xid).get_wm_class()
        except error.XError:
            return ("", "")
        return (c[0].lower(), c[1].lower()) if c else ("", "")

    # ------------------------------------------------------------ geometry
    def rect_in_root(self, xid: int) -> Rect | None:
        """**Client-area** rectangle in root coordinates.

        Walks the parent chain summing configure offsets. The size must come
        from the client itself: a Muffin frame is larger than its client by the
        decoration *and* invisible resize borders (measured here: +20 px wide,
        +50 px tall), so taking the outermost geometry would be wrong.
        """
        cur = self.win(xid)
        root_id = int(self.root.id)
        x = y = 0
        w = h = None
        for _ in range(12):  # frames are never deeper than this in practice
            try:
                g = cur.get_geometry()
                parent = cur.query_tree().parent
            except error.XError:
                return None
            if w is None:  # the client defines the size we care about
                w, h = g.width, g.height
            x += g.x
            y += g.y
            if int(parent.id) == root_id:
                break
            cur = parent
        if w is None:
            return None
        return Rect(x, y, w, h)

    def outer_rect(self, xid: int) -> Rect | None:
        """Decoration-inclusive rectangle, from the frame window itself."""
        frame = self.frame_of(xid)
        if frame is None or frame == xid:
            rect = self.rect_in_root(xid)
            if rect is None:
                return None
            return visible_for(rect, self.extents(xid))
        return self.rect_in_root(frame)

    def visible_rect(self, xid: int) -> Rect | None:
        """The rectangle the user actually sees (titlebar included).

        This is the client area expanded by ``_NET_FRAME_EXTENTS`` - the
        invisible resize borders Muffin adds on top of that are deliberately
        excluded, because zones should describe what is visible, exactly like
        FancyZones does.
        """
        rect = self.rect_in_root(xid)
        if rect is None:
            return None
        return visible_for(rect, self.extents(xid))

    def frame_offset(self, xid: int) -> tuple[int, int] | None:
        """Where the client sits inside its parent frame, in pixels.

        Used by tests and diagnostics; Muffin reports this as ``(10, 40)`` for a
        32 px titlebar plus invisible resize borders.
        """
        try:
            g = self.win(xid).get_geometry()
            return (g.x, g.y)
        except error.XError:
            return None

    def forget(self, xid: int) -> None:
        """Drop what we remembered about a window that is going away.

        Ids come back. A client that reuses an id would otherwise inherit the old
        window's frame - and with :meth:`extents` that is the difference between a
        titlebar's height of error and none. Dropping entries whose *frame* is this
        id covers the case where the decoration dies just before its client.
        """
        self._frame_cache.pop(xid, None)
        self._move_method.pop(xid, None)
        for client, frame in [kv for kv in self._frame_cache.items() if kv[1] == xid]:
            self._frame_cache.pop(client, None)

    def frame_of(self, xid: int) -> int | None:
        """Ancestor that is a direct child of the root window."""
        cached = self._frame_cache.get(xid)
        if cached is not None:
            return cached
        cur = self.win(xid)
        root_id = int(self.root.id)
        for _ in range(12):
            try:
                parent = cur.query_tree().parent
            except error.XError:
                return None
            if int(parent.id) == root_id:
                self._frame_cache[xid] = int(cur.id)
                return int(cur.id)
            cur = parent
        return None

    def extents(self, xid: int) -> tuple[int, int, int, int]:
        """The decoration a placement has to allow for - **only if there is a window
        that can paint it**, and signed by which side of the client it sits on.

        Two ways these properties mislead, both measured on this desktop:

        * **a decoration that does not exist.** Orca Slicer publishes 32 px on top
          while sitting as a direct child of the root, reparented by nobody: it
          draws its own title bar inside its client area. Believing the number put
          the window a titlebar below the top of its zone - and because the same
          number is what verifies the placement, the daemon logged "off by 0px"
          while the user watched the gap.
        * **a margin on the inside of the client.** Discord reports no frame at all
          but ``_GTK_FRAME_EXTENTS = 16,16,10,32``: GTK draws its drop shadow
          *within* the window, so the client is bigger than what you see. Treating
          that as nothing left the visible window inset by those margins inside
          every tile - it "sits smaller than the zone".

        So trust ``_NET_FRAME_EXTENTS`` only when a frame window exists to draw it,
        and let a client-side margin count **negative**, because growing the client
        past the zone is what makes the visible bounds match. Everything downstream -
        placement, drop verification, drag hit-testing - derives from this one
        number, which is why the check belongs here rather than at each call site.
        Values are clamped too: a wild one could not even be packed into the
        unsigned ``_NET_MOVERESIZE_WINDOW`` payload.
        """
        raw = self._raw_extents(xid)
        frame = self.frame_of(xid)
        if any(raw) and frame not in (None, xid):
            return raw
        shadow = self._shadow_extents(xid)
        if shadow is not None:
            return (-shadow[0], -shadow[1], -shadow[2], -shadow[3])
        return (0, 0, 0, 0)

    def _shadow_extents(self, xid: int) -> tuple[int, int, int, int] | None:
        """``_GTK_FRAME_EXTENTS`` - left, right, top, bottom of client-side shadow."""
        e = self._cardinals(self.win(xid), "_GTK_FRAME_EXTENTS")
        if len(e) != 4:
            return None
        vals = [max(0, min(int(v), 4096)) for v in e]
        if not any(vals):
            return None
        return (vals[0], vals[1], vals[2], vals[3])

    def _raw_extents(self, xid: int) -> tuple[int, int, int, int]:
        e = self._cardinals(self.win(xid), "_NET_FRAME_EXTENTS")
        if len(e) != 4:
            return (0, 0, 0, 0)

        def clamp(v: int) -> int:
            v = int(v)
            if v < 0:      # some clients store -1 for "no decoration"
                return 0
            return min(v, 4096)
        return (clamp(e[0]), clamp(e[1]), clamp(e[2]), clamp(e[3]))

    def decoration_claims(self, xid: int) -> tuple[dict, tuple[int, int, int, int]]:
        """What the window *claims* about its decoration, next to what we believe.

        Only ever used for reporting: ``{"net": ..., "gtk": ..., "frame": ...}``
        with the raw property values and whether a frame window exists to paint
        them. When those disagree with :meth:`extents`, the reason is one of the two
        lies documented there, and `doctor` can say so instead of the user guessing.
        """
        net = self._raw_extents(xid)
        gtk = self._shadow_extents(xid)
        frame = self.frame_of(xid)
        return ({"net": net, "gtk": gtk,
                 "frame": None if frame is None else int(frame),
                 "reparented": frame not in (None, xid)},
                self.extents(xid))

    def is_viewable(self, xid: int) -> bool:
        try:
            return self.win(xid).get_attributes().map_state == X.IsViewable
        except error.XError:
            return False

    # -------------------------------------------------------------- enumeration
    def client_list(self) -> list[int]:
        """Managed windows, bottom of the stack first."""
        p = self.root.get_full_property(
            self.a["_NET_CLIENT_LIST_STACKING"], Xatom.WINDOW
        )
        return [int(v) for v in (p.value if p and p.value else [])]

    def info(self, xid: int) -> WindowInfo | None:
        if not self.is_viewable(xid):
            return None
        w = self.win(xid)
        try:
            return self._info(w, xid)
        except error.XError:
            # The window died between the viewability check and a property read.
            # A sweep touches dozens of them, and one that closes mid-read must not
            # take the whole tick - or a queued re-assert - down with it.
            self.forget(xid)
            return None

    def _info(self, w, xid: int) -> WindowInfo | None:
        types = set(self._atoms(w, "_NET_WM_WINDOW_TYPE"))
        if types & self._skip_atoms:
            return None
        rect = self.rect_in_root(xid)
        if rect is None or rect.w < 20 or rect.h < 20:
            return None
        states = set(self._cardinals(w, "_NET_WM_STATE"))
        # "Hidden" is the WM's own iconified flag. Do not judge minimization by
        # map_state instead: Muffin leaves minimized windows mapped (Firefox
        # keeps invisible helper windows that way too), so they stay viewable,
        # stay in _NET_CLIENT_LIST_STACKING, and would otherwise pose as the
        # topmost window at any point inside their rectangle.
        minimized = self.a["_NET_WM_STATE_HIDDEN"] in states
        return WindowInfo(
            xid=xid,
            frame=self.frame_of(xid) or xid,
            rect=rect,
            extents=self.extents(xid),
            wclass=self.wm_class(xid),
            title=self.title(xid),
            minimized=minimized,
            outer=self.outer_rect(xid),
        )

    def managed(self, excluded_classes: list[str] | None = None) -> list[WindowInfo]:
        """Snappable windows, bottom-to-top."""
        bad = {c.lower() for c in (excluded_classes or [])}
        out: list[WindowInfo] = []
        for xid in self.client_list():
            inf = self.info(xid)
            if inf is None:
                continue
            if bad and (inf.wclass[0] in bad or inf.wclass[1] in bad):
                continue
            out.append(inf)
        return out

    def active(self) -> int | None:
        p = self.root.get_full_property(self.a["_NET_ACTIVE_WINDOW"], Xatom.WINDOW)
        if not p or not p.value:
            return None
        xid = int(p.value[0])
        return xid if xid and self.is_viewable(xid) else None

    def topmost_at(
        self,
        x: int,
        y: int,
        windows: list[WindowInfo] | None = None,
        slop: int = 0,
    ) -> WindowInfo | None:
        """Topmost managed window whose decoration contains the point.

        During a titlebar drag the pointer sits above the client area, so the
        frame rect (not ``rect``) is the right thing to test.

        Minimized windows are skipped. They remain in the stacking list with
        their last rectangle, and invisible - answering this hit-test with one
        attributes a ghost to the pointer, which starved every drag whose
        pointer crossed a minimized window's old footprint (the Firefox case:
        two hidden 2000x1400 helpers blocked tiles across half a monitor).
        """
        for inf in reversed(windows or self.managed()):
            if inf.minimized:
                continue
            if inf.frame_rect.contains(x, y, slop):
                return inf
        return None

    # -------------------------------------------------------------- mutation
    def _send_moveresize(self, xid: int, at: Rect) -> None:
        """Send ``_NET_MOVERESIZE_WINDOW`` for ``xid``.

        Two details that are easy to get wrong (both cost me an hour):

        * the **destination** of the SendEvent is the root window, but the
          ``window`` field *inside* the ClientMessage must be the target client -
          set both to root and the WM silently ignores you;
        * Muffin treats the coordinates as the **frame** position, so a 32 px
          titlebar shows up as a vertical offset unless we compensate.
        """
        ev = protocol.event.ClientMessage(
            window=self.win(xid),
            client_type=self.a["_NET_MOVERESIZE_WINDOW"],
            data=(
                32,
                (
                    # The payload is unsigned; clamp so a window parked at a
                    # negative offset cannot overflow the request.
                    max(0, _GRAVITY_NORTH_WEST | _MW_X | _MW_Y | _MW_W | _MW_H),
                    max(0, at.x),
                    max(0, at.y),
                    max(1, at.w),
                    max(1, at.h),
                ),
            ),
        )
        with self._guard():
            self.root.send_event(
                ev,
                propagate=False,
                event_mask=X.SubstructureNotifyMask | X.StructureNotifyMask,
            )
            self.d.flush()

    #: How closely a placed window must match its zone before we stop nudging.
    SETTLE_TOL = 2

    def move_resize(self, xid: int, target: Rect, timeout: float = 0.25) -> bool:
        """Place a window so its **visible** bounds (titlebar included) fill ``target``.

        Two stages: :meth:`_move_attempt` gets there by whichever route the window
        responds to, then :meth:`_settle` measures the result and corrects the
        residual. Both judge position strictly and size permissively, because a
        window may be physically unable to match a zone exactly - a terminal is
        sized in character cells. Insisting otherwise made every such snap report
        failure, which left the window wherever the last of several contradictory
        requests happened to drop it: occasionally a titlebar's height off.
        """
        self._move_attempt(xid, target, timeout)
        self._settle(xid, target)
        return self.in_zone(xid, target)

    def in_zone(self, xid: int, target: Rect) -> bool:
        """Is the window's visible rect where ``target`` asked for it to be?"""
        got = self.visible_rect(xid)
        if got is None:
            return False
        tol_size = self.size_tolerance(xid)
        return (
            abs(got.x - target.x) <= self.SETTLE_TOL
            and abs(got.y - target.y) <= self.SETTLE_TOL
            and abs(got.w - target.w) <= tol_size
            and abs(got.h - target.h) <= tol_size
        )

    def _settle(self, xid: int, target: Rect, tries: int = 2) -> None:
        """Correct the leftover error of a placement that "succeeded"."""
        tol_size = self.size_tolerance(xid)
        inc_w, inc_h = self.size_increments(xid)
        best: int | None = None
        for _ in range(tries):
            got = self.visible_rect(xid)
            if got is None:
                return
            dx, dy = got.x - target.x, got.y - target.y
            dw, dh = got.w - target.w, got.h - target.h
            err = max(abs(dx), abs(dy), min(abs(dw), tol_size), min(abs(dh), tol_size))
            if err <= self.SETTLE_TOL:
                return
            if best is not None and err >= best:
                return          # not converging; leave it rather than oscillate
            best = err
            # Re-request the target shifted by the observed error, so whatever
            # systematic offset this WM applies cancels itself out. Size is only
            # compensated when the window is free to take any size; otherwise we
            # would walk it one character cell at a time without ever converging.
            if inc_w or inc_h:
                w, h = target.w, target.h
            else:
                w, h = max(60, target.w - dw), max(60, target.h - dh)
            self._configure_frame(xid, Rect(target.x - dx, target.y - dy, w, h))
            time.sleep(0.03)

    def _move_attempt(self, xid: int, target: Rect, timeout: float = 0.25) -> bool:
        """First-effort placement, without the verification pass.

        * Muffin treats the coordinates as the **frame** position (so a 32 px
          titlebar appears as a vertical offset) but takes the size for the
          **client** area. Requesting ``h`` therefore makes a window 32 px taller
          than the zone unless we subtract the decoration first.
        * Other WMs place the client directly.

        Rather than hard-coding one, we try each interpretation and keep the one
        that actually produces the requested visible rectangle, then fall back to
        configuring the frame ourselves.
        """
        if self.rect_in_root(xid) is None:
            return False
        l, r, t, b = self.extents(xid)
        candidates = (
            # Frame-position WM (Muffin/Cinnamon): position is the frame's top
            # left, size is the client's.
            Rect(target.x, target.y, target.w, max(60, target.h - t - b)),
            # Client-position WM: see client_for_visible() - the same inverse used
            # by the direct-configure fallback, so the two cannot drift apart.
            client_for_visible(target, (l, r, t, b)).clamp_size(60, 60),
        )
        # Windows differ in which route works, and finding out costs a timeout.
        # Remember what worked for this window and try that first.
        method = self._move_method.get(xid)
        if method == "configure":
            if self._configure_frame(xid, target) and self.await_rect(
                xid, target, 0.25, space="visible"
            ):
                return True
            self._move_method.pop(xid, None)   # fall through and re-learn
        before = self.rect_in_root(xid)
        for req in (candidates if method != "ewmh2" else tuple(reversed(candidates))):
            self._send_moveresize(xid, req)
            if self.await_rect(xid, target, timeout, space="visible"):
                self._move_method[xid] = "ewmh" if req is candidates[0] else "ewmh2"
                return True
            if self.rect_in_root(xid) == before:
                # The WM ignored the request outright (Muffin does this for
                # windows it decorates without reparenting); asking again in a
                # different interpretation cannot help, so stop wasting a
                # timeout before the direct-configure fallback.
                break
        if self._configure_frame(xid, target) and self.await_rect(
            xid, target, 0.25, space="visible"
        ):
            self._move_method[xid] = "configure"
            return True
        return False

    def await_rect(
        self,
        xid: int,
        want: Rect,
        timeout: float = 0.3,
        tol: int = 4,
        space: str = "client",
        tol_size: int | None = None,
    ) -> bool:
        """Wait until the window's rectangle matches ``want``.

        ``space`` selects which rectangle to compare: the raw client area or the
        visible (decoration-inclusive) bounds. Position and size are judged
        separately - see :meth:`size_tolerance` for why a window may never reach
        the requested size exactly.
        """
        if tol_size is None:
            tol_size = self.size_tolerance(xid)
        read = self.visible_rect if space == "visible" else self.rect_in_root
        deadline = time.monotonic() + timeout
        while True:
            got = read(xid)
            if got is not None and (
                abs(got.x - want.x) <= tol
                and abs(got.y - want.y) <= tol
                and abs(got.w - want.w) <= tol_size
                and abs(got.h - want.h) <= tol_size
            ):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.008)

    def _configure_frame(self, xid: int, target: Rect) -> bool:
        """Non-EWMH fallback: move so the visible bounds match ``target``.

        Handles both shapes of window a WM gives us:

        * **reparented** (normal): configure the frame that is a direct child of
          the root. Configuring the client instead only slides it inside the
          decoration and leaves the frame where it was;
        * **client-side decorated** (frame == client, e.g. Discord, GTK CSD):
          there is no parent to compensate for, so configure the window itself
          in root coordinates. Applying frame offsets here would fling it off
          screen, since its geometry is already root-relative.
        """
        try:
            client = self.win(xid)
            frame_id = self.frame_of(xid)
            if frame_id is None:
                return False
            l, r, t, b = self.extents(xid)
            if frame_id == xid:
                # Not reparented: either true client-side decoration (extents
                # are zero) or Muffin drawing a titlebar outside the client of
                # a root-level window. In both cases the window's own geometry
                # is root-relative, and to make the *visible* bounds match the
                # target the client must sit inside it by the decoration size.
                want = client_for_visible(target, (l, r, t, b))
                client.configure(x=want.x, y=want.y,
                                 width=want.w, height=want.h)
            else:
                frame = self.win(frame_id)
                fg = frame.get_geometry()
                cg = client.get_geometry()
                # Client's offset inside the frame minus the visible decoration
                # gives where the frame root must sit for the visible top-left
                # to land on target.
                off_x, off_y = cg.x, cg.y
                extra_w, extra_h = fg.width - cg.width, fg.height - cg.height
                frame.configure(
                    x=target.x + l - off_x,
                    y=target.y + t - off_y,
                    width=max(1, target.w - l - r + extra_w),
                    height=max(1, target.h - t - b + extra_h),
                )
            self.d.flush()
            return True
        except error.XError:
            return False

    def is_maximized(self, xid: int) -> bool:
        states = set(self._cardinals(self.win(xid), "_NET_WM_STATE"))
        return {self.a["_NET_WM_STATE_MAXIMIZED_VERT"],
                self.a["_NET_WM_STATE_MAXIMIZED_HORZ"]} <= states

    def is_fullscreen(self, xid: int) -> bool:
        states = set(self._cardinals(self.win(xid), "_NET_WM_STATE"))
        return self.a["_NET_WM_STATE_FULLSCREEN"] in states

    def _change_state(self, xid: int, action: int, *state_atoms: str) -> None:
        atoms = [self.a[s] for s in state_atoms]
        payload = [action, atoms[0], atoms[1] if len(atoms) > 1 else 0, 1, 0]
        ev = protocol.event.ClientMessage(
            window=self.win(xid),
            client_type=self.a["_NET_WM_STATE"],
            data=(32, tuple(payload)),
        )
        with self._guard():
            self.win(xid).send_event(
                ev, propagate=False, event_mask=X.StructureNotifyMask
            )
            self.d.flush()

    def unmaximize(self, xid: int) -> None:
        self._change_state(
            xid, 0, "_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"
        )

    def exit_fullscreen(self, xid: int) -> None:
        self._change_state(xid, 0, "_NET_WM_STATE_FULLSCREEN")

    def activate(self, xid: int) -> None:
        """Raise and focus a window through ``_NET_ACTIVE_WINDOW``.

        The ClientMessage's ``window`` field has to be the **target client**, not
        root - the same rule as ``_NET_MOVERESIZE_WINDOW``, and with the same
        failure mode: sent from root, Muffin ignores the request without an X
        error. It stayed hidden because a freshly mapped window is already the
        active one, so the only caller so far appeared to work.
        """
        ev = protocol.event.ClientMessage(
            window=self.win(xid),
            client_type=self.a["_NET_ACTIVE_WINDOW"],
            #: source indication 1 = user action, timestamp, window, 0, 0
            data=(32, (1, X.CurrentTime, int(xid), 0, 0)),
        )
        with self._guard():
            self.root.send_event(
                ev, propagate=False,
                event_mask=X.SubstructureNotifyMask | X.StructureNotifyMask,
            )
            self.d.flush()

    def close(self, xid: int) -> None:
        """Ask a window to close (used by tests and the editor preview)."""
        ev = protocol.event.ClientMessage(
            window=self.win(xid),
            client_type=self.a["WM_PROTOCOLS"],
            data=(32, (self.a["WM_DELETE_WINDOW"], X.CurrentTime, 0, 0, 0)),
        )
        with self._guard():
            self.win(xid).send_event(
                ev, propagate=False, event_mask=X.NoEventMask
            )
            self.d.flush()

    # ------------------------------------------------------------- pointer
    def pointer(self) -> tuple[int, int, int]:
        """``(root_x, root_y, state_mask)``; mask stays valid during WM grabs."""
        p = self.root.query_pointer()
        return int(p.root_x), int(p.root_y), int(p.mask)

    # --------------------------------------------------------------- events
    def select_events(self, key_events: bool = False) -> None:
        mask = (
            X.SubstructureNotifyMask  # frame create/destroy/move/resize
            | X.PropertyChangeMask   # _NET_ACTIVE_WINDOW etc.
            | X.StructureNotifyMask  # root size changes
        )
        if key_events:
            mask |= X.KeyPressMask
        self.root.change_attributes(event_mask=mask)
        self.d.flush()

    def pending(self) -> int:
        return self.d.pending_events()

    def next_event(self):
        return self.d.next_event()

    # ----------------------------------------------------------- key bindings
    def grab_key(self, keysym: int, mods: int) -> bool:
        code = self.d.keysym_to_keycode(keysym)
        if not code:
            return False
        for extra in (0, X.LockMask, X.Mod2Mask):  # caps/num lock tolerance
            with self._guard():
                self.root.grab_key(
                    code, mods | extra, True, X.GrabModeAsync, X.GrabModeAsync
                )
        self.d.sync()
        return True

    def ungrab_all_keys(self) -> None:
        with self._guard():
            self.root.ungrab_key(X.AnyKey, X.AnyModifier)
        self.d.flush()

    #: Modifier tokens a binding may start with. Kept as a table rather than
    #: inline so an unknown one can be rejected instead of ignored.
    MOD_TOKENS = {
        "shift": X.ShiftMask,
        "ctrl": X.ControlMask,
        "control": X.ControlMask,
        "alt": X.Mod1Mask,
        "super": X.Mod4Mask,
        "meta": X.Mod4Mask,
        "hyper": X.Mod4Mask,
    }

    @staticmethod
    def parse_binding(text: str) -> tuple[int, int] | None:
        """``'<Super><Alt>1'`` -> ``(keysym, modifier_mask)``.

        An unrecognised ``<...>`` token makes the whole binding invalid. Treating
        it as no modifier would be worse than refusing it: ``<Super><F12>`` - a
        plausible typo, since the key looks like the modifiers - would quietly
        bind a bare ``F12``, swallowing it from every application.
        """
        mods = 0
        rest = text.strip()
        while rest.startswith("<"):
            end = rest.find(">")
            if end < 0:
                return None
            token = rest[1:end].lower()
            if token not in XWin.MOD_TOKENS:
                return None
            mods |= XWin.MOD_TOKENS[token]
            rest = rest[end + 1 :]
        if not rest:
            return None
        key = rest[-1] if len(rest) == 1 else rest
        ks = XK.string_to_keysym(key) or XK.string_to_keysym(key.lower())
        if not ks:
            # python-xlib only knows keysym *names*, so a bare symbol such as "]"
            # comes back 0. For Latin-1 characters the keysym equals the code
            # point, which makes "[", ",", "-" and friends usable in config.
            single = ord(key) if len(key) == 1 else 0
            ks = single if 0x20 < single <= 0xFF else 0
        if not ks:
            return None
        # A shifted symbol (e.g. '+') implies ShiftMask.
        if key in "!@#$%^&*()_+{}:\"<>?|~":
            mods |= X.ShiftMask
        return ks, mods


def modifier_mask_for(name: str) -> int:
    return {
        "shift": X.ShiftMask,
        "ctrl": X.ControlMask,
        "alt": X.Mod1Mask,
        "super": X.Mod4Mask,
    }.get(name, 0)
