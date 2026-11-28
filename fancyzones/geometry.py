"""Rectangle math shared by layouts, overlays and window placement.

Two coordinate spaces are used throughout the app:

* **Work-area fractions** - a zone stored as ``x, y, w, h`` in ``0..1`` of its
  monitor's work area. Fractions survive resolution and rotation changes, which
  is why they are what gets written to config (FancyZones stores pixels and
  breaks when you rotate a monitor; we do not).
* **Root pixels** - absolute screen coordinates, used for painting and for
  moving windows. ``Rect`` lives in this space.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rect:
    """A rectangle in absolute root-window pixel coordinates."""

    x: int
    y: int
    w: int
    h: int

    # -- edges ------------------------------------------------------------
    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)

    # -- tests ------------------------------------------------------------
    def contains(self, px: int, py: int, slop: int = 0) -> bool:
        """Point test. ``slop`` grows the box in every direction."""
        return (
            self.x - slop <= px < self.right + slop
            and self.y - slop <= py < self.bottom + slop
        )

    def intersects(self, other: "Rect") -> bool:
        return not (
            self.right <= other.x
            or other.right <= self.x
            or self.bottom <= other.y
            or other.bottom <= self.y
        )

    def intersection(self, other: "Rect") -> "Rect":
        x1, y1 = max(self.x, other.x), max(self.y, other.y)
        x2, y2 = min(self.right, other.right), min(self.bottom, other.bottom)
        return Rect(x1, y1, max(0, x2 - x1), max(0, y2 - y1))

    # -- transforms -------------------------------------------------------
    def inflate(self, dx: int, dy: int | None = None) -> "Rect":
        """Grow (positive) or shrink (negative) the rectangle."""
        dy = dx if dy is None else dy
        return Rect(self.x - dx, self.y - dy, self.w + 2 * dx, self.h + 2 * dy)

    def offset(self, dx: int, dy: int) -> "Rect":
        return Rect(self.x + dx, self.y + dy, self.w, self.h)

    def clamp_size(self, min_w: int = 1, min_h: int = 1) -> "Rect":
        return Rect(self.x, self.y, max(min_w, self.w), max(min_h, self.h))

    # -- serialisation ----------------------------------------------------
    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    @classmethod
    def from_tuple(cls, t) -> "Rect":
        return cls(int(t[0]), int(t[1]), int(t[2]), int(t[3]))

    def to_json(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}

    @classmethod
    def from_json(cls, d: dict) -> "Rect":
        return cls(int(d["x"]), int(d["y"]), int(d["w"]), int(d["h"]))


@dataclass(frozen=True)
class ZoneFrac:
    """A zone as fractions of a monitor work area (all values ``0..1``)."""

    x: float
    y: float
    w: float
    h: float
    name: str = ""

    def to_rect(self, area: Rect) -> Rect:
        """Resolve to root pixels inside ``area``.

        Edges are rounded independently so a 3-zone split of an odd-width
        monitor never leaves a 1px seam or overlap between neighbours.
        """
        x0 = round(area.x + self.x * area.w)
        y0 = round(area.y + self.y * area.h)
        x1 = round(area.x + (self.x + self.w) * area.w)
        y1 = round(area.y + (self.y + self.h) * area.h)
        return Rect(x0, y0, max(1, x1 - x0), max(1, y1 - y0))

    def to_json(self) -> dict:
        d = {
            "x": round(self.x, 5),
            "y": round(self.y, 5),
            "w": round(self.w, 5),
            "h": round(self.h, 5),
        }
        if self.name:
            d["name"] = self.name
        return d

    @classmethod
    def from_json(cls, d: dict) -> "ZoneFrac":
        return cls(
            float(d["x"]), float(d["y"]), float(d["w"]), float(d["h"]),
            str(d.get("name", "")),
        )


def grid(cols: int, rows: int) -> list[ZoneFrac]:
    """Even grid as fractions, useful for defaults and the editor."""
    zones: list[ZoneFrac] = []
    for r in range(rows):
        for c in range(cols):
            zones.append(
                ZoneFrac(c / cols, r / rows, 1 / cols, 1 / rows,
                         f"R{r + 1}C{c + 1}")
            )
    return zones


def rect_containing(zones: list[Rect], px: int, py: int) -> int | None:
    """Index of the last (topmost) zone containing the point, else ``None``."""
    for i in range(len(zones) - 1, -1, -1):
        if zones[i].contains(px, py):
            return i
    return None


def bounding_box(rects: list[Rect]) -> Rect:
    """Smallest rectangle covering all of ``rects`` (empty rect if none)."""
    if not rects:
        return Rect(0, 0, 0, 0)
    x1 = min(r.x for r in rects)
    y1 = min(r.y for r in rects)
    x2 = max(r.right for r in rects)
    y2 = max(r.bottom for r in rects)
    return Rect(x1, y1, max(0, x2 - x1), max(0, y2 - y1))


def _closest_border(coords, p_perp: int, p_along: int,
                    tolerance: int, overlap_frac: float):
    """Scan one axis for the border nearest the pointer.

    ``coords`` holds each zone as ``(start, end, start2, end2)`` where the first
    pair runs perpendicular to the borders being tested and the second pair runs
    along them. Returns ``(distance, index_a, index_b)``.
    """
    best = None
    n = len(coords)
    for i in range(n):
        for j in range(i + 1, n):
            for first, second in ((i, j), (j, i)):
                s_a, e_a, a_lo, a_hi = coords[first]
                s_b, e_b, b_lo, b_hi = coords[second]
                # The pair must actually be neighbours: their edges nearly
                # touch, so two zones at opposite ends of the display never
                # combine just because a border between them exists.
                gap = s_b - e_a
                if not (-2 <= gap <= max(2, tolerance)):
                    continue
                border = (e_a + s_b) / 2.0
                if abs(border - p_perp) > tolerance:
                    continue
                # They must share a real stretch of that edge, and the pointer
                # must be level with it: touching at a corner is not a border.
                overlap = min(a_hi, b_hi) - max(a_lo, b_lo)
                shortest = min(a_hi - a_lo, b_hi - b_lo)
                if overlap < max(24, overlap_frac * shortest):
                    continue
                if not (max(a_lo, b_lo) <= p_along < min(a_hi, b_hi)):
                    continue
                dist = abs(border - p_perp)
                if best is None or dist < best[0]:
                    best = (dist, i, j)
    return best


def span_pair(zones: list[Rect], px: int, py: int, tolerance: int = 26,
              overlap_frac: float = 0.25) -> tuple[int, int] | None:
    """The two zones whose shared border the pointer is sitting on.

    FancyZones has no equivalent - Windows only tiles whole zones. Here,
    hovering *on* the line between two neighbours means "give me both", which
    turns a fine grid into a wide column without designing a second layout.

    A pair qualifies when it is genuinely adjacent (their edges are within
    ``tolerance`` of each other), the pointer is inside one of them and within
    ``tolerance`` of the border between them, and they share a meaningful length
    of that edge. The nearest border wins, so crossing a line flips cleanly from
    one zone to the merged pair.
    """
    if len(zones) < 2 or tolerance <= 0:
        return None
    # The pointer has to be *at* the border, which includes the narrow gap
    # between two zones - releasing inside it should still span.
    slop = max(2, tolerance // 4)
    if not any(z.contains(px, py, slop=slop) for z in zones):
        return None
    vertical = [(r.x, r.right, r.y, r.bottom) for r in zones]     # | borders
    horizontal = [(r.y, r.bottom, r.x, r.right) for r in zones]   # - borders
    candidates = [
        c for c in (
            _closest_border(vertical, px, py, tolerance, overlap_frac),
            _closest_border(horizontal, py, px, tolerance, overlap_frac),
        ) if c is not None
    ]
    if not candidates:
        return None
    _, i, j = min(candidates)
    return (i, j)

