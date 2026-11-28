#!/usr/bin/env python3
"""Headless tests for the layout editor's editing model.

Drives EditorWindow and ZoneCanvas programmatically - grids, split, arrange,
nudge, grow, delete, undo, save/reload - and checks the invariants that matter:
zones stay inside the display, survive a save, and never vanish silently.

Uses a throwaway config file, so your real ~/.config/fancy-zones is untouched.
No pixels are inspected; run it any time.
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancyzones._gi import Gtk  # noqa: E402
from fancyzones.config import Config  # noqa: E402
from fancyzones.editor import MIN_FRACTION, EditorWindow  # noqa: E402


def pump(times: int = 3) -> None:
    for _ in range(times):
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)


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


def invariants(canvas, label: str, r: Report) -> None:
    for i, z in enumerate(canvas.zones):
        if not (0.0 <= z.x and 0.0 <= z.y
                and z.x + z.w <= 1.0001 and z.y + z.h <= 1.0001):
            r.check(f"{label}: zone {i + 1} inside the display", False,
                    f"{z.x:.3f},{z.y:.3f} {z.w:.3f}x{z.h:.3f}")
            return
        if z.w < MIN_FRACTION - 1e-6 or z.h < MIN_FRACTION - 1e-6:
            r.check(f"{label}: zone {i + 1} has a sane size", False,
                    f"{z.w:.3f}x{z.h:.3f}")
            return
    r.check(f"{label}: {len(canvas.zones)} zone(s) all inside the display", True)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="fz-editor-test-")
    cfg_path = os.path.join(tmp, "config.json")
    cfg = Config.load(cfg_path)
    win = EditorWindow(cfg)
    win.show_all()
    pump()
    r = Report()

    r.check("editor opens with one tab per display",
            len(win.canvases) == len(win.monitors),
            f"{len(win.canvases)} canvases")

    canvas = win._canvas()
    print(f"\ncanvas: {canvas.monitor.name}")

    # --- grids -------------------------------------------------------------
    canvas.apply_grid(3, 2)
    pump()
    r.check("3x2 grid produces 6 zones", len(canvas.zones) == 6, str(len(canvas.zones)))
    invariants(canvas, "after grid", r)
    covered = sum(z.w * z.h for z in canvas.zones)
    r.check("grid tiles the work area", abs(covered - 1.0) < 0.01, f"coverage={covered:.3f}")

    # --- split -------------------------------------------------------------
    canvas.selected = {0}
    before = len(canvas.zones)
    canvas.split_selected()
    pump()
    r.check("split adds one zone", len(canvas.zones) == before + 1,
            f"{before} -> {len(canvas.zones)}")
    invariants(canvas, "after split", r)

    # --- arrange -----------------------------------------------------------
    canvas.apply_grid(4, 1)
    canvas.select_all()
    canvas.arrange(horizontal=True)
    pump()
    stacked = sorted(canvas.zones, key=lambda z: z.y)
    touching = all(
        abs(stacked[i].y + stacked[i].h - stacked[i + 1].y) < 1e-6
        for i in range(len(stacked) - 1)
    )
    r.check("arrange stacks zones into contiguous rows", touching,
            " ".join(f"{z.y:.2f}+{z.h:.2f}" for z in stacked))

    # --- nudge and grow ----------------------------------------------------
    canvas.apply_grid(2, 2)
    canvas.selected = {0}
    x0 = canvas.zones[0].x
    canvas.nudge(0.05, 0)
    pump()
    r.check("nudge moves the selection", abs(canvas.zones[0].x - (x0 + 0.05)) < 1e-6,
            f"{x0:.3f} -> {canvas.zones[0].x:.3f}")
    w0 = canvas.zones[0].w
    canvas.grow(1.1)
    pump()
    r.check("grow enlarges the selection", canvas.zones[0].w > w0,
            f"{w0:.3f} -> {canvas.zones[0].w:.3f}")
    invariants(canvas, "after nudge/grow", r)

    # --- undo --------------------------------------------------------------
    for _ in range(4):
        canvas.undo()
    pump()
    r.check("undo rewinds edits", len(canvas.zones) >= 2, f"{len(canvas.zones)} zones")

    # --- delete ------------------------------------------------------------
    canvas.apply_grid(2, 2)
    canvas.selected = {0}
    canvas.delete_selected()
    pump()
    r.check("delete removes exactly one zone", len(canvas.zones) == 3,
            str(len(canvas.zones)))

    # --- clear never wipes on save ----------------------------------------
    canvas.clear_zones()
    win.save()
    reloaded = Config.load(cfg_path)
    lay = reloaded.layout_for(canvas.monitor.key)
    r.check("saving an empty canvas keeps the previous layout",
            lay is not None and len(lay.zones) > 0,
            f"{len(lay.zones) if lay else 0} zones survived")

    # --- save round-trip ---------------------------------------------------
    canvas.apply_grid(2, 3)
    canvas.gap_px = 12
    win.save()
    reloaded = Config.load(cfg_path)
    lay = reloaded.layout_for(canvas.monitor.key)
    r.check("saved layout reloads with the same zone count",
            lay is not None and len(lay.zones) == 6,
            f"{len(lay.zones) if lay else 0}")
    r.check("saved gap survives the round-trip",
            lay is not None and lay.gap == 12, f"gap={lay.gap if lay else None}")

    # --- screen <-> fraction round-trip ------------------------------------
    canvas.apply_grid(3, 2)
    worst = 0.0
    for z in canvas.zones:
        rct = canvas.to_screen(z)
        fx, fy = canvas.to_frac(rct.x, rct.y)
        worst = max(worst, abs(fx - z.x), abs(fy - z.y))
    r.check("screen <-> fraction mapping round-trips", worst < 0.01,
            f"worst error {worst:.4f}")

    # --- what the editor draws must be what the daemon places ---------------
    from fancyzones.engine import Engine

    canvas.apply_grid(3, 2)
    canvas.gap_px = 8
    canvas.margin_px = 0
    win.save()
    pump(6)                       # let the canvas draw so _scale is real
    eng = Engine(cfg, None, None)
    engine_zones = eng.zones_px(canvas.monitor, canvas.build_layout())
    ox, oy = canvas._origin()
    g = canvas.monitor.geom
    scale = canvas._scale
    worst = 0.0
    for z, ez in zip(canvas.zones, engine_zones):
        s = canvas.to_screen(z)
        # Compare in the editor's own screen space: mapping back to display
        # pixels would divide by a ~0.16 scale and turn sub-pixel rounding into
        # a several-pixel "difference" that means nothing.
        expect = (ox + (ez.x - 4 - g.x) * scale, oy + (ez.y - 4 - g.y) * scale,
                  (ez.w + 8) * scale, (ez.h + 8) * scale)
        worst = max(worst, *(abs(a - b) for a, b in zip(s.as_tuple(), expect)))
    r.check("editor cells match the zones the daemon will use", worst <= 1.5,
            f"worst difference {worst:.2f}px over {len(canvas.zones)} zones")

    win.destroy()
    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
