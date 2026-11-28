"""Monitor discovery.

Gdk already speaks RandR and knows the work area (panel/dock excluded), so we
use it for geometry instead of reimplementing ``_NET_WORKAREA`` parsing. Only
this module imports Gdk; the rest of the app works on plain ``Monitor`` values.
"""

from __future__ import annotations

from dataclasses import dataclass

from .geometry import Rect


@dataclass(frozen=True)
class Monitor:
    name: str
    geom: Rect          # full display, in root coordinates
    work: Rect          # work area (panels excluded), in root coordinates
    primary: bool = False

    @property
    def key(self) -> str:
        """Stable-ish identity: connector + current mode.

        Rotating or changing resolution yields a new key, so each physical
        arrangement keeps its own layout.
        """
        return f"{self.name}|{self.geom.w}x{self.geom.h}"

    @property
    def portrait(self) -> bool:
        return self.geom.h > self.geom.w

    @property
    def label(self) -> str:
        rot = "portrait" if self.portrait else "landscape"
        star = " *" if self.primary else ""
        return f"{self.name}{star} {self.geom.w}x{self.geom.h} {rot} @({self.geom.x},{self.geom.y})"

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "key": self.key,
            "geom": self.geom.to_json(),
            "work": self.work.to_json(),
            "primary": self.primary,
        }


def list_monitors() -> list[Monitor]:
    """All active displays, ordered left to right."""
    from ._gi import Gdk

    display = Gdk.Display.get_default()
    if display is None:  # headless / wayland / no display
        return []
    out: list[Monitor] = []
    for i in range(display.get_n_monitors()):
        mon = display.get_monitor(i)
        if mon is None:
            continue
        g, w = mon.get_geometry(), mon.get_workarea()
        name = ""
        try:
            name = mon.get_model() or ""
        except Exception:  # pragma: no cover - very old gdk
            pass
        if not name:
            name = f"MONITOR-{i}"
        out.append(
            Monitor(
                name=name,
                geom=Rect(g.x, g.y, g.width, g.height),
                work=Rect(w.x, w.y, w.width, w.height),
                primary=bool(mon.is_primary()),
            )
        )
    out.sort(key=lambda m: (m.geom.x, m.geom.y))
    return out


def monitor_at(monitors: list[Monitor], x: int, y: int) -> Monitor | None:
    """Display containing a point; falls back to the nearest one."""
    for m in monitors:
        if m.geom.contains(x, y):
            return m
    if not monitors:
        return None
    # Nearest by distance from the point to the display rect.
    def dist(m: Monitor) -> int:
        dx = max(m.geom.x - x, 0, x - m.geom.right)
        dy = max(m.geom.y - y, 0, y - m.geom.bottom)
        return dx * dx + dy * dy

    return min(monitors, key=dist)


def virtual_bounds(monitors: list[Monitor]) -> Rect:
    if not monitors:
        return Rect(0, 0, 1, 1)
    x0 = min(m.geom.x for m in monitors)
    y0 = min(m.geom.y for m in monitors)
    x1 = max(m.geom.right for m in monitors)
    y1 = max(m.geom.bottom for m in monitors)
    return Rect(x0, y0, x1 - x0, y1 - y0)
