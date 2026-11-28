#!/usr/bin/env python3
"""Verify the identify flash reaches the screen: chip text inside its box, and the
zone grid where the layout says it is.

Same method as check_overlay.py - screenshots and pixel sampling - with one extra
capture, because this desktop has an *animated wallpaper*. Comparing "before" and
"during" reports every pixel the aurora moved as a defect: the first version of this
test failed on DP-0 for exactly that reason, with a band above the chip "leaking".
So four frames are taken:

    A  baseline
    B  baseline            (A vs B measures how fast the background drifts)
    C  flash up
    D  flash gone          (B vs D is the drift over roughly the flash's duration)

Then, per display:

  * inside the chip  - most sampled points differ from both baselines: it painted;
  * on a zone's edge - the stroke must land on the resolved rectangle, ±1 px for
    antialiasing. This is the check that a shifted overlay would fail: a window the
    WM moved by its invisible border paints every zone in the wrong place while the
    numbers on the chip stay perfectly readable;
  * inside no display at all - the flash is one window per monitor, so the dead
    space between three displays arranged in an L must not change. A flash sized to
    the whole virtual screen instead of to each monitor looks identical on the
    display you happen to be looking at.

The chip's own checks are unchanged from when it was the only thing drawn:

  * the ink itself   - rows and columns carrying enough changed points to be text
    must sit inside the rounded box and be centred on it;
  * between border and text - Pango pre-centres glyphs inside a fixed-width layout
    (measured: a short line reports ``logical.x`` ~294 px into a 700 px box), so
    centring on the measured text width slides every line off to the right, which is
    what this caught on the portrait panel where the chip is narrow.

Screenshots come from ``gnome-screenshot``; see check_overlay.py for why the usual
composited-capture shortcut must never be tried here.

    ./tools/check_identify.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancyzones._gi import Gtk  # noqa: E402
from fancyzones.config import Config  # noqa: E402
from fancyzones.display import list_monitors  # noqa: E402
from fancyzones.geometry import Rect, resolve_zones  # noqa: E402
from fancyzones.identify import (Chip, badge_lines, badge_rect, close_all,  # noqa: E402
                                 flash)

DIFF_THRESHOLD = 30      # summed channel change that counts as "changed"
STEP = 8                 # sampling stride in px
INK_ROW_FRACTION = 0.15  # share of a row/column that makes it "ink", not noise
ZONE_EDGE_INSET = 2      # paint_zones() strokes 2 px inside the zone rect
ZONE_RADIUS = 10.0       # ... as a rounded rect of this radius (inactive zone)


def pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.005)


def screenshot(path: str) -> None:
    subprocess.run(["gnome-screenshot", "-f", path], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def delta(p, q) -> int:
    return abs(p[0] - q[0]) + abs(p[1] - q[1]) + abs(p[2] - q[2])


def sample_points(rect: Rect, step: int = STEP):
    for y in range(rect.y + step // 2, rect.bottom, step):
        for x in range(rect.x + step // 2, rect.right, step):
            yield x, y


def changed_vs_both(a, b, c, points) -> tuple[float, int]:
    """Fraction of points where ``c`` differs from both A and B (live content out)."""
    counted = hit = 0
    for x, y in points:
        pa, pb, pc = a.getpixel((x, y)), b.getpixel((x, y)), c.getpixel((x, y))
        if delta(pa, pb) > DIFF_THRESHOLD:
            continue                    # already moving between baselines
        counted += 1
        if delta(pa, pc) > DIFF_THRESHOLD and delta(pb, pc) > DIFF_THRESHOLD:
            hit += 1
    return (hit / counted if counted else 0.0), counted


def changed_ratio(p, q, points) -> float:
    """Plain difference between two frames - the drift measure."""
    counted = hit = 0
    for x, y in points:
        counted += 1
        if delta(p.getpixel((x, y)), q.getpixel((x, y))) > DIFF_THRESHOLD:
            hit += 1
    return hit / counted if counted else 0.0


def ink_box(a, b, c, rect: Rect) -> Rect | None:
    """Bounding box of rows/columns dense enough in changed points to be text."""
    cols: dict[int, int] = {}
    rows: dict[int, int] = {}
    total_cols = max(1, (rect.w - STEP) // STEP)
    total_rows = max(1, (rect.h - STEP) // STEP)
    for x, y in sample_points(rect):
        pa, pb, pc = a.getpixel((x, y)), b.getpixel((x, y)), c.getpixel((x, y))
        if delta(pa, pb) > DIFF_THRESHOLD:
            continue
        if delta(pa, pc) > DIFF_THRESHOLD and delta(pb, pc) > DIFF_THRESHOLD:
            cols[x] = cols.get(x, 0) + 1
            rows[y] = rows.get(y, 0) + 1
    xs = [x for x, n in cols.items() if n >= INK_ROW_FRACTION * total_rows]
    ys = [y for y, n in rows.items() if n >= INK_ROW_FRACTION * total_cols]
    if not xs or not ys:
        return None
    return Rect(min(xs), min(ys), max(xs) - min(xs) + STEP, max(ys) - min(ys) + STEP)


def edge_points(z: Rect, step: int = 6):
    """Triples of points across the stroke a previewed zone is drawn with.

    The line is 2 px wide and centred on a path inset ``ZONE_EDGE_INSET`` from the
    zone, so the ink spans one pixel either side of it. Asking for three samples per
    nominal point and accepting any of them keeps the check honest about *which*
    rectangle was painted - a window shifted by Muffin's 40 px invisible border is
    nowhere near ±1 px - without failing on antialiasing.
    """
    x0, y0 = z.x + ZONE_EDGE_INSET, z.y + ZONE_EDGE_INSET
    x1, y1 = z.right - ZONE_EDGE_INSET, z.bottom - ZONE_EDGE_INSET
    margin = int(ZONE_RADIUS) + 6      # stay off the rounded corners
    trip: list[list[tuple[int, int]]] = []
    for x in range(x0 + margin, x1 - margin, step):
        trip.append([(x - 1, y0), (x, y0), (x + 1, y0)])
        trip.append([(x - 1, y1), (x, y1), (x + 1, y1)])
    for y in range(y0 + margin, y1 - margin, step):
        trip.append([(x0, y - 1), (x0, y), (x0, y + 1)])
        trip.append([(x1, y - 1), (x1, y), (x1, y + 1)])
    return trip


def main() -> int:
    if shutil.which("gnome-screenshot") is None:
        print("gnome-screenshot not installed; cannot verify pixels")
        return 0
    from PIL import Image

    cfg = Config.load()
    monitors = list_monitors()
    if not monitors:
        print("no displays found")
        return 1
    tmp = tempfile.mkdtemp(prefix="fz-identify-")
    pa, pb, pc, pd = (os.path.join(tmp, n) for n in ("a.png", "b.png",
                                                     "c.png", "d.png"))

    screenshot(pa)
    pump(0.25)
    screenshot(pb)

    chips = []
    grid: dict[str, list[Rect]] = {}
    for m in monitors:
        lay = cfg.layout_for(m.key)
        zones = resolve_zones(
            lay.zones, m.work if lay.workarea_only else m.geom,
            lay.gap, lay.margin, cfg.settings.edge_gap == "full") if lay else []
        grid[m.key] = zones
        chips.append(Chip(m, badge_lines(m, lay.name if lay else None, len(zones)),
                          zones))
    flash(chips, colors=cfg.settings.colors, seconds=8,
          show_numbers=cfg.settings.show_zone_numbers)
    pump(0.7)                            # let the flash actually paint
    screenshot(pc)
    close_all()
    pump(0.3)
    screenshot(pd)

    a, b, c, d = (Image.open(p).convert("RGB") for p in (pa, pb, pc, pd))
    print(f"capture {a.size}, {len(monitors)} displays\n")
    ok = True

    for m in monitors:
        r = badge_rect(m)
        ratio, n = changed_vs_both(a, b, c, sample_points(r.inflate(-6)))
        good = ratio >= 0.5 and n >= 20
        ok = ok and good
        print(f"  {'ok  ' if good else 'FAIL'} {m.name:10s} chip {r.as_tuple()}"
              f"  painted {ratio:.0%} of {n} points")

    # The grid. Every zone's outline has to sit on the rectangle the layout resolves
    # to, which is the only way to notice a preview painted at the wrong offset -
    # and the chip text tells you nothing, because it moves with the window.
    for m in monitors:
        zones = grid[m.key]
        if not zones:
            print(f"  --   {m.name:10s} no layout assigned, nothing to preview")
            continue
        chip = badge_rect(m).inflate(8)
        worst_rate, worst_zone = 1.0, None
        for i, z in enumerate(zones):
            hits = counted = 0
            for triple in edge_points(z):
                pts = [(x, y) for x, y in triple
                       if not chip.contains(x, y)
                       and 0 <= x < c.size[0] and 0 <= y < c.size[1]]
                if not pts:
                    continue
                counted += 1
                if any(delta(a.getpixel(p), c.getpixel(p)) > DIFF_THRESHOLD
                       and delta(b.getpixel(p), c.getpixel(p)) > DIFF_THRESHOLD
                       for p in pts):
                    hits += 1
            rate = hits / counted if counted else 0.0
            if counted >= 8 and rate < worst_rate:
                worst_rate, worst_zone = rate, (i + 1, z, counted)
        good = worst_zone is None or worst_rate >= 0.85
        ok = ok and good
        detail = (f"every zone's outline on its rect ({len(zones)} zones)"
                  if worst_zone is None else
                  f"zone {worst_zone[0]} {worst_zone[1].as_tuple()} painted only "
                  f"{worst_rate:.0%} of {worst_zone[2]} edge samples")
        print(f"  {'ok  ' if good else 'FAIL'} {m.name:10s} zones    {detail}")

    # Outside every display nothing may change. Three monitors in an L leave dead
    # space inside their bounding box, and that is where a flash sized to the whole
    # virtual screen rather than to each monitor shows up.
    outer = Rect(0, 0, c.size[0], c.size[1])
    covered = [m.geom for m in monitors]
    pts = [(x, y) for x, y in sample_points(outer, step=32)
           if not any(z.contains(x, y) for z in covered)]
    if len(pts) < 40:
        print(f"  --   (no dead space between the displays to test)")
    else:
        spill, n = changed_vs_both(a, b, c, pts)
        drift = max(changed_ratio(b, d, pts), changed_ratio(a, b, pts))
        limit = max(0.03, drift * 1.8 + 0.02)
        good = spill <= limit
        ok = ok and good
        print(f"  {'ok  ' if good else 'FAIL'} (off-screen) {spill:.0%} of {n} points "
              f"between displays changed (drift {drift:.0%}, limit {limit:.0%})")

    # Between the border and the text lies the chip's own opaque fill. It must still
    # read as fill: the only thing that can put bright pixels there is text running
    # past its box, which is what an unconstrained Pango layout does - the long
    # profile line is wider than a portrait panel's chip and simply carries on. Note
    # this cannot be a before/after comparison: the fill differs from the desktop
    # underneath it everywhere by definition, so the test is against the colour we
    # painted, with room for the 6% of background that 0.94 alpha lets through. The
    # bands stop short of the corners, where the rounded outline lets the desktop
    # through, and outside the stroke itself.
    from fancyzones.identify import _rgb

    # _rgb() gives 0..1 floats; screenshots are 0..255. Mixing the two makes every
    # fill pixel look like stray text. The 6% of background that 0.94 alpha lets
    # through moves a fill pixel by at most ~40 summed channels (measured: over a
    # bright wallpaper (30,49,60) against a pure (27,42,51)), while near-white glyphs
    # land some 600 away, so 90 separates them without ambiguity. The dim the zone
    # preview puts down first shifts this by ~1% of the wallpaper again - well inside
    # the same margin.
    fill_rgb = tuple(int(round(v * 255)) for v in
                     _rgb(cfg.settings.colors.get("fill", "#1b2a33")))

    def is_fill(px) -> bool:
        return sum(abs(u - v) for u, v in zip(px, fill_rgb)) <= 90

    for m in monitors:
        r = badge_rect(m)
        side = min(r.w, r.h)
        pad = max(6.0, side * 0.05)
        stroke = max(2.0, side * 0.012)
        inset = int(pad + stroke / 2 + 4)
        depth = 14
        bands = [
            Rect(r.x + inset, int(r.y + r.h * 0.3), depth, int(r.h * 0.4)),
            Rect(r.right - inset - depth, int(r.y + r.h * 0.3), depth, int(r.h * 0.4)),
            Rect(int(r.x + r.w * 0.3), r.y + inset, int(r.w * 0.4), depth),
            Rect(int(r.x + r.w * 0.3), r.bottom - inset - depth, int(r.w * 0.4), depth),
        ]
        for band in bands:
            pts = list(sample_points(band, step=4))
            if len(pts) < 40:
                continue
            stray = sum(1 for x, y in pts if not is_fill(c.getpixel((x, y))))
            if stray > 0.02 * len(pts):
                ok = False
                print(f"  FAIL {m.name:10s} text left the box: {stray}/{len(pts)} "
                      f"pixels are not fill colour in {band.as_tuple()}")

    # The ink itself, sampled inside the border (the rounded outline is dense with
    # changed points and would otherwise be measured as "text"): the block has to be
    # centred, which is what a wrong Pango offset breaks.
    for m in monitors:
        r = badge_rect(m)
        pad = max(6, min(r.w, r.h) * 0.05) + 14
        box = Rect(int(r.x + pad), int(r.y + pad),
                   int(r.w - 2 * pad), int(r.h - 2 * pad))
        ink = ink_box(a, b, c, box)
        if ink is None:
            ok = False
            print(f"  FAIL {m.name:10s} no readable ink inside the chip")
            continue
        centred = (abs(ink.cx - r.cx) <= r.w * 0.06
                   and abs(ink.cy - r.cy) <= r.h * 0.12)
        substantial = ink.w >= box.w * 0.25
        if not (centred and substantial):
            ok = False
            print(f"  FAIL {m.name:10s} text misplaced: ink {ink.as_tuple()} in "
                  f"chip {r.as_tuple()} interior {box.as_tuple()} "
                  f"(centred={centred} substantial={substantial})")

    print("flash names every display and previews every zone of it"
          if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
