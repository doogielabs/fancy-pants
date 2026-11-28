#!/usr/bin/env python3
"""Pure geometry tests for border spanning - no display required.

``span_group`` decides what a drop on the line between zones should fill: the two
either side of a border, or three and four where zones meet at a corner. Those
rules are real (the zones must be genuine neighbours, must share a stretch of
edge, must actually reach the crossing) and all of them are testable without
touching the window manager - including the exact points, which is the part that
is easy to get wrong and impossible to notice without trying it.

    ./tools/test_geometry.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancyzones.geometry import Rect, bounding_box, grid, span_group  # noqa: E402

TOL = 26          # matches Settings.span_tolerance_px


class Report:
    def __init__(self) -> None:
        self.ok = 0
        self.bad: list[str] = []

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.ok += 1
            print(f"  PASS  {name}" + (f"  ({detail})" if detail else ""))
        else:
            self.bad.append(name)
            print(f"  FAIL  {name}: {detail or 'condition false'}")
        return bool(cond)


def layout(cols: int, rows: int, area: Rect = Rect(0, 0, 2000, 1000),
           gap: int = 8) -> list[Rect]:
    """A grid resolved to pixels with a gap applied, like Engine.zones_px."""
    rects = []
    half = gap / 2.0
    for z in grid(cols, rows):
        r = z.to_rect(area)
        rects.append(Rect(round(r.x + half), round(r.y + half),
                          max(1, r.w - gap), max(1, r.h - gap)))
    return rects


def main() -> int:
    r = Report()

    # A 2x2 grid over 2000x1000: zones are [top-left, top-right, bot-left, bot-right]
    zs = layout(2, 2)
    a, b, c, d = zs
    border_v = (a.right + b.x) / 2          # the vertical line between a and b
    border_h = (a.bottom + c.y) / 2

    r.check("centre of a zone spans nothing",
            span_group(zs, int(a.cx), int(a.cy), tolerance=TOL) is None,
            f"got {span_group(zs, int(a.cx), int(a.cy), tolerance=TOL)}")

    got = span_group(zs, a.right - 5, int(a.cy), tolerance=TOL)
    r.check("just inside a right edge spans to the neighbour", got == (0, 1),
            f"got {got}, border at x={border_v}")

    got = span_group(zs, b.x + 5, int(b.cy), tolerance=TOL)
    r.check("approaching from the other side gives the same pair", got == (0, 1),
            f"got {got}")

    got = span_group(zs, int(a.cx), a.bottom - 5, tolerance=TOL)
    r.check("just above a bottom edge spans downward", got == (0, 2),
            f"got {got}, border at y={border_h}")

    # Distance is measured to the border *line*, which sits in the middle of
    # the gap, so it is a few pixels outside the zone's own edge.
    got = span_group(zs, int(border_v) - TOL + 2, int(a.cy), tolerance=TOL)
    r.check("still spans at the edge of the tolerance", got == (0, 1), f"got {got}")

    got = span_group(zs, int(border_v) - TOL - 6, int(a.cy), tolerance=TOL)
    r.check("too far from the border: no span", got is None, f"got {got}")

    # Zones that are not neighbours must never combine.
    far = [Rect(0, 0, 400, 1000), Rect(1600, 0, 400, 1000)]
    r.check("zones across the display do not pair",
            span_group(far, 395, 500, tolerance=TOL) is None,
            f"got {span_group(far, 395, 500, tolerance=TOL)}")

    # Corner contact is not a shared border.
    corner = [Rect(0, 0, 500, 500), Rect(508, 508, 500, 500)]
    r.check("zones meeting only at a corner do not pair",
            span_group(corner, 495, 495, tolerance=TOL) is None,
            f"got {span_group(corner, 495, 495, tolerance=TOL)}")

    # Partially overlapping neighbours: the border exists only where they overlap.
    partial = [Rect(0, 0, 600, 300), Rect(608, 200, 600, 800)]
    inside_overlap = span_group(partial, 595, 250, tolerance=TOL)
    outside_overlap = span_group(partial, 595, 50, tolerance=TOL)
    r.check("shared border works where the zones overlap",
            inside_overlap == (0, 1), f"got {inside_overlap}")
    r.check("no span where only one zone reaches", outside_overlap is None,
            f"got {outside_overlap}")

    # Pointer outside every zone means no intent to span.
    r.check("releasing inside the gap still spans",
            span_group(zs, a.right + 4, int(a.cy), tolerance=TOL) == (0, 1),
            "the pointer is between the zones, on the line")
    r.check("pointer far outside all zones spans nothing",
            span_group(zs, 5000, 5000, tolerance=TOL) is None)

    # Nearest border wins when two borders are in range.
    narrow = layout(4, 1, Rect(0, 0, 800, 1000))     # four 200px columns
    got = span_group(narrow, narrow[1].right - 4, 500, tolerance=TOL)
    r.check("the closest border wins", got == (1, 2), f"got {got}")

    # Disabled spanning.
    r.check("tolerance 0 disables spanning",
            span_group(zs, a.right - 1, int(a.cy), tolerance=0) is None)
    r.check("a single zone cannot span", span_group([zs[0]], int(zs[0].cx),
                                                   int(zs[0].cy), tolerance=TOL) is None)

    # bounding_box, which is what the engine places against.
    u = bounding_box([zs[0], zs[1]])
    r.check("bounding box covers both zones exactly",
            (u.x, u.y) == (zs[0].x, zs[0].y) and u.right == zs[1].right,
            f"{u.as_tuple()}")
    r.check("bounding box keeps the gap inside",
            u.w == zs[1].right - zs[0].x, f"w={u.w}")
    r.check("empty input yields an empty box", bounding_box([]).area == 0)

    # --- where three or four zones meet ------------------------------------
    print("\njunctions")
    zs = layout(2, 2)
    cross_x = int((zs[0].right + zs[1].x) / 2)
    cross_y = int((zs[0].bottom + zs[2].y) / 2)

    got = span_group(zs, cross_x, cross_y, tolerance=TOL)
    r.check("a cross takes all four zones", got == (0, 1, 2, 3), f"got {got}")

    # Exactly at the crossing the pointer is in the gap, inside neither zone's
    # overlap band, so a rule that only looked at the nearest border would find
    # nothing - or worse, three of the four depending which side you came from.
    seen = {(cross_x + dx, cross_y + dy): span_group(zs, cross_x + dx,
                                                     cross_y + dy, tolerance=TOL)
            for dx, dy in ((-10, -10), (10, -10), (-10, 10), (10, 10))}
    r.check("the same four from every side of the crossing",
            set(seen.values()) == {(0, 1, 2, 3)}, str(seen))

    got = span_group(zs, zs[0].right - 5, int(zs[0].cy), tolerance=TOL)
    r.check("a border away from a crossing still takes two", got == (0, 1),
            f"got {got}")

    # A T: one full-height zone beside a column split in two.
    tee = [Rect(4, 4, 992, 992), Rect(1004, 4, 992, 492), Rect(1004, 504, 992, 492)]
    got = span_group(tee, 1000, 500, tolerance=TOL)
    r.check("a T takes all three zones", got == (0, 1, 2), f"got {got}")
    got = span_group(tee, 994, 200, tolerance=TOL)
    r.check("that same border away from the T takes two", got == (0, 1),
            f"got {got}")

    # A cross inside a finer grid: four of the six, and only those.
    g32 = layout(3, 2)                       # [t1 t2 t3 / b1 b2 b3]
    cx = int((g32[0].right + g32[1].x) / 2)
    cy = int((g32[0].bottom + g32[3].y) / 2)
    got = span_group(g32, cx, cy, tolerance=TOL)
    r.check("a cross in a 3x2 grid takes the four around it",
            got == (0, 1, 3, 4), f"got {got}")
    got = span_group(g32, cx + TOL - 4, cy, tolerance=TOL)
    r.check("still all four at the edge of the tolerance", got == (0, 1, 3, 4),
            f"got {got}")
    got = span_group(g32, cx + TOL + 8, cy, tolerance=TOL)
    r.check("past the crossing it falls back to the two on that line",
            got == (1, 4), f"got {got}")

    # The drop fills the bounding box, so a tile inside that box is covered even
    # when it touches nothing at the crossing. Include it: what is lit must be
    # what you get. Here three zones meet at (1004,304) and their box swallows the
    # bottom-left zone whole.
    pin = [Rect(0, 0, 1000, 600), Rect(1008, 0, 992, 300),
           Rect(1008, 308, 992, 692), Rect(0, 608, 1000, 392)]
    got = span_group(pin, 1004, 304, tolerance=TOL)
    r.check("a tile inside the merged box is included too",
            got == (0, 1, 2, 3), f"got {got}")

    # Nothing to gather: a single split has no crossing anywhere, so no drop can
    # ever take more than the two zones either side of its one border.
    two = layout(2, 1)
    worst = max(len(span_group(two, x, y, tolerance=TOL) or ())
                for x in range(0, 2000, 7) for y in range(0, 1000, 7))
    r.check("a layout with one border never takes more than two", worst <= 2,
            f"largest group {worst}")

    r.check("tolerance 0 disables junctions too",
            span_group(zs, cross_x, cross_y, tolerance=0) is None)

    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
