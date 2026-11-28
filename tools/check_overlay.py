#!/usr/bin/env python3
"""Verify the overlay paints where the zones actually are.

Approach: draw one bright zone with everything else transparent, screenshot
before and after, then check two things - pixels inside the zone changed toward
the accent colour, and pixels outside every zone did not change at all. Two
baselines are taken first so live content (video, clocks, terminal output) is
excluded from the comparison.

Three things have to reach the screen, and each is checked the same way: a
highlighted zone (what a drop will fill), the swap badge (the only warning that a
window you are *not* holding is about to move), and every tile gathered at a
corner when a drop spans three or four of them.

Caveat worth knowing: on Cinnamon, ``gnome-screenshot`` falls back to grabbing
the root window because Cinnamon does not implement GNOME Shell's screenshot
D-Bus API, so ordinary application windows are missing from the capture. That
does not affect this test: our overlay is unredirected and *is* captured, and we
only compare against the baseline of the same capture path.

.. warning::

   Do **not** try to get a composited screenshot by mapping the Composite
   overlay window (``XCompositeGetOverlayWindow``) - it belongs to the
   compositor, and destroying it crashes Cinnamon with a BadWindow in XFIXES.
   See docs/platform-notes.md. This tool deliberately sticks to
   ``gnome-screenshot``.

    ./tools/check_overlay.py            # primary display
    ./tools/check_overlay.py DP-0       # named display
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancypants._gi import Gtk  # noqa: E402
from fancypants.config import Config  # noqa: E402
from fancypants.defaults import seed  # noqa: E402
from fancypants.display import list_monitors  # noqa: E402
from fancypants.engine import Engine  # noqa: E402
from fancypants.geometry import Rect, span_group  # noqa: E402
from fancypants.overlay import OverlaySet  # noqa: E402
from fancypants.xwin import XWin  # noqa: E402

SHAPE_INPUT = 2          # X shape extension kind for the input region
DIFF_THRESHOLD = 24      # summed channel change that counts as "changed"
STEP = 8                 # sampling stride in px


def pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.005)


def screenshot(path: str) -> None:
    subprocess.run(
        ["gnome-screenshot", "-f", path], check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def delta(p, q) -> int:
    return abs(p[0] - q[0]) + abs(p[1] - q[1]) + abs(p[2] - q[2])


def sample_points(rect: Rect, step: int = STEP):
    for y in range(rect.y + step // 2, rect.bottom, step):
        for x in range(rect.x + step // 2, rect.right, step):
            yield x, y


def changed_ratio(a, b, c, points) -> tuple[float, int]:
    """Fraction of points where ``c`` differs from both baselines.

    Points that already differ between the two baselines are live content and
    are dropped from the denominator.
    """
    counted = hit = 0
    for x, y in points:
        pa, pb, pc = a.getpixel((x, y)), b.getpixel((x, y)), c.getpixel((x, y))
        if delta(pa, pb) > DIFF_THRESHOLD:
            continue
        counted += 1
        if delta(pa, pc) > DIFF_THRESHOLD and delta(pb, pc) > DIFF_THRESHOLD:
            hit += 1
    if not counted:
        return (0.0, 0)
    return (hit / counted, counted)


def input_rect_count(xw: XWin, xid: int) -> int | None:
    try:
        return len(xw.win(xid).shape_get_rectangles(SHAPE_INPUT).rectangles)
    except Exception:
        return None


def main() -> int:
    try:
        from PIL import Image
    except ImportError:
        print("SKIP  Pillow is required (sudo apt install python3-pil)")
        return 0
    if subprocess.run(["which", "gnome-screenshot"], capture_output=True).returncode:
        print("SKIP  gnome-screenshot not installed")
        return 0

    name = sys.argv[1] if len(sys.argv) > 1 else None
    cfg = Config.load()
    xw = XWin()
    monitors = list_monitors()
    seed(cfg, monitors)
    mon = next((m for m in monitors if m.name == name), None) or next(
        (m for m in monitors if m.primary), monitors[0]
    )

    # Bright opaque probe on an otherwise invisible overlay, and only for zones
    # that are *targeted* (highlighted or spanned): everything else stays nearly
    # clear, so a pixel that changed means the overlay lit that tile.
    probe = dict(cfg.settings.colors)
    probe.update({"backdrop_alpha": 0.0, "fill_alpha": 0.06,
                  "active_fill_alpha": 0.85, "accent": "#26f7d6"})
    overlay = OverlaySet(probe, show_numbers=False, dim_others=False, xwin=xw)
    eng = Engine(cfg, xw, overlay)
    zones = eng.zones_px(mon)
    if not zones:
        print(f"no layout assigned to {mon.name}; run: fancy-pants seed")
        return 2
    target = zones[len(zones) // 2]
    # Points that must stay untouched: the strip between display edge and work
    # area, plus the centres of every other zone (backdrop alpha is 0).
    outside = [z for i, z in enumerate(zones) if z != target]

    print(f"display   {mon.label}")
    print(f"probe zone {target.as_tuple()}")

    tmp = tempfile.mkdtemp(prefix="fancypants-check-")
    pa, pb, pc = f"{tmp}/a.png", f"{tmp}/b.png", f"{tmp}/after.png"
    screenshot(pa)
    pump(0.4)
    screenshot(pb)

    overlay.show(mon, [target], 0, "")
    pump(0.9)
    xid = int(overlay.overlays[mon.key].get_window().get_xid())
    g = xw.win(xid).get_geometry()
    placed = Rect(g.x, g.y, g.width, g.height)
    screenshot(pc)
    overlay.hide_all()
    pump(0.3)

    a, b, c = (Image.open(p).convert("RGB") for p in (pa, pb, pc))
    ok = True

    if placed == mon.geom:
        print(f"PASS  overlay window covers the display exactly {placed.as_tuple()}")
    else:
        print(f"FAIL  overlay at {placed.as_tuple()}, expected {mon.geom.as_tuple()}")
        ok = False

    inside_ratio, inside_n = changed_ratio(a, b, c, sample_points(target))
    detail = f"{inside_ratio:.0%} of {inside_n} sampled points"
    if inside_ratio >= 0.9 and inside_n > 20:
        print(f"PASS  zone interior is painted                     ({detail})")
    else:
        print(f"FAIL  zone interior not painted where expected     ({detail})")
        ok = False

    outside_points = [p for z in outside for p in sample_points(Rect(
        z.x + z.w // 2 - 16, z.y + z.h // 2 - 16, 32, 32))]
    # A strip just outside the work area (over the panel) must stay clean too.
    edge = Rect(mon.geom.x + 4, mon.geom.y + 4, min(200, mon.geom.w), 24)
    if not mon.work.contains(edge.x, edge.y):
        outside_points += list(sample_points(edge, step=16))
    leak_ratio, leak_n = changed_ratio(a, b, c, outside_points)
    detail = f"{leak_ratio:.0%} of {leak_n} points outside the zone"
    if leak_ratio <= 0.02:
        print(f"PASS  nothing painted outside the zone             ({detail})")
    else:
        print(f"WARN  unexpected paint outside the zone            ({detail})")

    n = input_rect_count(xw, xid)
    if n == 0:
        print("PASS  empty input shape - clicks fall through to real windows")
    elif n is None:
        print("WARN  could not read the input shape (SHAPE extension)")
    else:
        print(f"FAIL  input shape has {n} rectangle(s) - overlay would eat clicks")
        ok = False

    # The swap hint has to reach the screen: it is the only warning that a window
    # the user is *not* holding is about to move, so a draw that silently failed
    # would be a correctness problem, not a cosmetic one.
    pd = f"{tmp}/swap.png"
    overlay.show(mon, [target], 0, "", swap=True)
    pump(0.9)
    screenshot(pd)
    overlay.hide_all()
    pump(0.3)
    d = Image.open(pd).convert("RGB")
    # Where _draw_swap_hint puts the badge: top-right corner of the target.
    badge = Rect(target.right - 70, target.y + 12, 58, 58)
    hint_ratio, hint_n = changed_ratio(c, c, d, sample_points(badge, step=4))
    detail = f"{hint_ratio:.0%} of {hint_n} points over the badge"
    if hint_ratio >= 0.3:
        print(f"PASS  the swap hint is drawn while hovering        ({detail})")
    else:
        print(f"FAIL  swap hint not visible                        ({detail})")
        ok = False

    # A corner where several zones meet has to light every one of them: the drop
    # fills the whole block, so a tile that stayed dark would be a surprise after
    # the button was already released.
    tol = cfg.settings.span_tolerance_px
    group = None
    for z in zones:
        for corner in ((z.right, z.bottom), (z.x, z.y),
                       (z.right, z.y), (z.x, z.bottom)):
            found = span_group(zones, *corner, tolerance=tol)
            if found and len(found) >= 3:
                group = found
                break
        if group:
            break
    if not group:
        print(f"SKIP  {mon.name} has no corner where three or more zones meet")
    else:
        pe = f"{tmp}/span.png"
        overlay.show(mon, zones, None, "", span=group)
        pump(0.9)
        screenshot(pe)
        overlay.hide_all()
        pump(0.3)
        e = Image.open(pe).convert("RGB")
        dark = []
        for i in group:
            z = zones[i]
            inner = Rect(z.x + 24, z.y + 24, max(1, z.w - 48), max(1, z.h - 48))
            ratio, _n = changed_ratio(a, b, e, sample_points(inner, step=16))
            if ratio < 0.5:
                dark.append(f"zone {i + 1} only {ratio:.0%}")
        names = "+".join(str(i + 1) for i in group)
        if dark:
            print(f"FAIL  part of the crossing was not painted         "
                  f"({'; '.join(dark)})")
            ok = False
        else:
            print(f"PASS  every zone gathered at a corner is lit       "
                  f"(zones {names}, all {len(group)} painted)")

    overlay.destroy()
    print("\n" + ("OK" if ok else "problems found"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
