#!/usr/bin/env python3
"""Verify the identify chips reach the screen, and that their text stays inside.

Same method as check_overlay.py - screenshots and pixel sampling - with one extra
capture, because this desktop has an *animated wallpaper*. Comparing "before" and
"during" reports every pixel the aurora moved as a defect: the first version of this
test failed on DP-0 for exactly that reason, with a band above the chip "leaking".
So four frames are taken:

    A  baseline
    B  baseline            (A vs B measures how fast the background drifts)
    C  chips up
    D  chips gone          (B vs D is the drift over roughly the flash's duration)

Then, per display:

  * inside the chip  - most sampled points differ from both baselines: it painted;
  * around the chip  - the flash frame must not differ noticeably more than the
    drift does on its own, which is what a real overflow of our own would;
  * the ink itself   - rows and columns carrying enough changed points to be text
    must sit inside the rounded box and be centred on it.

That last check is the one worth having. Pango pre-centres glyphs inside a
fixed-width layout (measured: a short line reports ``logical.x`` ~294 px into a
700 px box), so centring on the measured text width slides every line off to the
right - which is what this caught, on the portrait panel where the chip is narrow.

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
from fancyzones.geometry import Rect  # noqa: E402
from fancyzones.identify import badge_lines, badge_rect, close_all, flash  # noqa: E402

DIFF_THRESHOLD = 30      # summed channel change that counts as "changed"
STEP = 8                 # sampling stride in px
INK_ROW_FRACTION = 0.15  # share of a row/column that makes it "ink", not noise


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

    items = []
    for m in monitors:
        lay = cfg.layout_for(m.key)
        items.append((m, badge_lines(m, lay.name if lay else None,
                                     len(lay.zones) if lay else 0)))
    flash(items, colors=cfg.settings.colors, seconds=8)
    pump(0.7)                            # let the chips actually paint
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

    # Around the chip: our paint must not appear there, but an animated background
    # moves on its own, so the bar is set by that drift rather than by zero.
    worst = None
    for m in monitors:
        r = badge_rect(m)
        for band in (Rect(r.x - 160, r.y, 150, r.h),
                     Rect(r.right + 10, r.y, 150, r.h),
                     Rect(r.x, r.y - 160, r.w, 150),
                     Rect(r.x, r.bottom + 10, r.w, 150)):
            band = band.intersection(Rect(0, 0, c.size[0], c.size[1]))
            if band.w <= 0 or band.h <= 0:
                continue
            pts = list(sample_points(band, step=16))
            flash_diff = changed_vs_both(a, b, c, pts)[0]
            drift = max(changed_ratio(b, d, pts), changed_ratio(a, b, pts))
            limit = max(0.03, drift * 1.8 + 0.02)
            if flash_diff > limit:
                ok = False
                print(f"  FAIL {m.name:10s} paint outside the chip: "
                      f"{flash_diff:.0%} changed (drift {drift:.0%}, limit "
                      f"{limit:.0%}) in {band.as_tuple()}")
            if worst is None or flash_diff - drift > worst[0]:
                worst = (flash_diff - drift, m.name)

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
    # land some 600 away, so 90 separates them without ambiguity.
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

    print(f"\nworst difference beyond background drift around a chip: "
          f"{worst[0]:+.0%} on {worst[1]}" if worst else "")
    print("chips land on every display and stay inside them" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
