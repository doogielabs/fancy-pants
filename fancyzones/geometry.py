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
