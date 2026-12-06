#!/usr/bin/env python3
"""Headless tests for the layout editor's editing model.

Drives EditorWindow and ZoneCanvas programmatically - grids, split, arrange,
nudge, grow, delete, undo, save/reload - and checks the invariants that matter:
zones stay inside the display, survive a save, and never vanish silently.

Uses a throwaway config file, so your real ~/.config/fancy-pants is untouched.
No pixels are inspected; run it any time.
"""

from __future__ import annotations

import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancypants._gi import Gdk, Gtk  # noqa: E402
from fancypants.config import Config  # noqa: E402
from fancypants.editor import MIN_FRACTION, EditorWindow  # noqa: E402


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


def settings_tests(win, r: Report) -> None:
    """The Settings tab: does what is on screen match what gets written?"""
    from fancypants.config import Settings
    from fancypants.settingspage import SettingsPage

    print("\nsettings tab")
    page = win.settings_page
    cfg = win.cfg
    escape = types.SimpleNamespace(keyval=Gdk.KEY_Escape, state=0)

    r.check("Settings is one more tab, after the displays",
            win.notebook.get_n_pages() == len(win.monitors) + 1
            and win.notebook.get_tab_label(
                win.notebook.get_nth_page(len(win.monitors))).get_text() == "Settings")

    # GTK emits switch-page *before* the change lands, which is why the editor
    # tracks the index itself; get_current_page() would still say the old tab.
    win.notebook.set_current_page(len(win.monitors))
    pump(4)
    r.check("showing Settings hides the zone toolbar and is noticed",
            win.on_settings and not win.layout_chrome.get_visible())
    zones_before = len(win._canvas().zones)
    handled = win._on_key(win, types.SimpleNamespace(keyval=Gdk.KEY_x, state=0))
    r.check("zone shortcuts do nothing while Settings is visible",
            not handled and len(win._canvas().zones) == zones_before)
    win.notebook.set_current_page(0)
    pump(4)
    r.check("going back to a display brings the toolbar back",
            not win.on_settings and win.layout_chrome.get_visible())

    # --- loading: Xlib and Gdk number the same modifiers differently ---------
    cfg.settings.hotkeys["zone_prefix"] = "<Super><Alt>"
    page.sync()
    state = {n: c.get_active() for n, c in page.prefix_checks.items()}
    r.check("the prefix checkboxes read <Super><Alt> correctly",
            state["Super"] and state["Alt"] and not state["Ctrl"]
            and not state["Shift"], str(state))

    # --- recording ------------------------------------------------------------
    btn = page.binds["editor"]
    original = cfg.settings.hotkeys["editor"]
    btn._begin()
    r.check("clicking a binding starts capturing", page.capturing)
    btn._on_key(btn, types.SimpleNamespace(keyval=Gdk.KEY_Shift_L,
                                           state=Gdk.ModifierType.SHIFT_MASK))
    r.check("a bare modifier does not finish it",
            page.capturing and cfg.settings.hotkeys["editor"] == original)

    # The editor's own shortcuts must stay out of the way mid-recording: 'x'
    # would otherwise split a zone on a tab where no zones are even visible.
    handled = win._on_key(win, types.SimpleNamespace(keyval=Gdk.KEY_x, state=0))
    r.check("the window's shortcuts defer to the recorder",
            not handled and len(win._canvas().zones) == zones_before)

    btn._on_key(btn, types.SimpleNamespace(
        keyval=Gdk.KEY_q, state=0))
    r.check("a key with no modifier is refused",
            cfg.settings.hotkeys["editor"] == original and page.capturing,
            f"label={btn.get_label()!r}")
    # GTK delivers Super as SUPER_MASK (1<<26), not the X Mod4 bit or Gdk's own
    # MOD4_MASK - using those leaves the recorder seeing only <Alt>.
    super_alt = Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.MOD1_MASK
    btn._on_key(btn, types.SimpleNamespace(keyval=Gdk.KEY_c, state=super_alt))
    r.check("a combination another action already owns is refused",
            cfg.settings.hotkeys["editor"] == original and page.capturing,
            f"label={btn.get_label()!r}")
    alt_ctrl = Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.CONTROL_MASK
    btn._on_key(btn, types.SimpleNamespace(keyval=Gdk.KEY_j, state=alt_ctrl))
    r.check("a free combination is stored and shown",
            cfg.settings.hotkeys["editor"] == "<Alt><Ctrl>j"
            and btn.get_label() == "<Alt><Ctrl>j" and not page.capturing,
            f"stored={cfg.settings.hotkeys['editor']}")
    r.check("editing a shortcut marks the window unsaved", win._dirty)

    btn._begin()
    btn._on_key(btn, escape)
    r.check("Escape cancels without changing anything",
            not page.capturing and cfg.settings.hotkeys["editor"] == "<Alt><Ctrl>j")

    # --- behaviour controls ---------------------------------------------------
    page.w_zone_spanning.set_active(False)
    r.check("unticking spanning reaches the config",
            cfg.settings.zone_spanning is False)
    page.w_zone_spanning.set_active(True)

    page.w_span_tolerance_px.set_value(999)
    r.check("the tolerance spinner cannot exceed what the daemon accepts",
            cfg.settings.span_tolerance_px <= 120,
            f"value={cfg.settings.span_tolerance_px}")

    page.radios["overlap"].set_active(True)
    r.check("the swap modifier is inert when nothing swaps on a key",
            cfg.settings.swap_on_drop == "overlap"
            and not page.w_swap_modifier.get_sensitive())
    page.radios["modifier"].set_active(True)
    r.check("and live again for the mode that needs it",
            page.w_swap_modifier.get_sensitive())

    page.w_zone_cycle.set_active(False)
    r.check("turning stack cycling off greys out its two shortcuts",
            not page.binds["cycle_stack"].get_sensitive()
            and not page.binds["cycle_stack_back"].get_sensitive())
    page.w_zone_cycle.set_active(True)

    for c in page.prefix_checks.values():
        c.set_active(False)
    r.check("an empty zone prefix is refused (it would eat the number row)",
            cfg.settings.hotkeys["zone_prefix"] != "",
            repr(cfg.settings.hotkeys["zone_prefix"]))
    page.prefix_checks["Super"].set_active(True)
    page.prefix_checks["Alt"].set_active(True)
    r.check("a valid prefix is written",
            cfg.settings.hotkeys["zone_prefix"] == "<Super><Alt>",
            cfg.settings.hotkeys["zone_prefix"])

    # --- restore defaults ------------------------------------------------------
    cfg.settings.gap = 33
    cfg.settings.hotkeys["editor"] = "<Alt><Ctrl>j"
    page.reset_behaviour()
    r.check("restore behaviour resets the values",
            cfg.settings.gap == Settings.defaults().gap)
    r.check("but leaves the shortcuts you just made",
            cfg.settings.hotkeys["editor"] == "<Alt><Ctrl>j")
    page.reset_shortcuts()
    r.check("restore shortcuts puts every binding back",
            cfg.settings.hotkeys == Settings.defaults().hotkeys)
    r.check("and the buttons show the defaults",
            page.binds["editor"].get_label() == "<Super><Alt>z",
            page.binds["editor"].get_label())

    # --- what the daemon reports ----------------------------------------------
    fake = {"running": True, "pid": os.getpid(), "hotkeys_on": True,
            "bindings": [{"action": "editor", "label": "open editor",
                          "spec": "<Super><Alt>z", "ok": False,
                          "note": "already bound by another program"}],
            "zone_key_failures": []}
    probe = SettingsPage(cfg, status_reader=lambda: fake)
    pump(2)
    r.check("a binding the daemon could not install is flagged",
            "⚠" in probe.binds["editor"].get_label(),
            probe.binds["editor"].get_label())
    r.check("with the reason on the tooltip",
            "another program" in (probe.binds["editor"].get_tooltip_text() or ""))

    dead = dict(fake, pid=2147483647)
    probe2 = SettingsPage(cfg, status_reader=lambda: dead)
    r.check("a status file left by a dead daemon is not trusted",
            "not running" in probe2.daemon_label.get_text(),
            probe2.daemon_label.get_text())

    live = dict(fake, bindings=[])
    probe3 = SettingsPage(cfg, status_reader=lambda: live)
    r.check("a clean report says so",
            "every binding is live" in probe3.daemon_label.get_text(),
            probe3.daemon_label.get_text())

    # --- the version stamp ----------------------------------------------------
    from fancypants import APP_NAME, __version__
    r.check("the settings tab says which version of itself it is",
            f"{APP_NAME} {__version__}" in probe.version_label.get_text(),
            probe.version_label.get_text())


def identify_tests(win, r: Report) -> None:
    """The "which display is which" chips - text, placement, and the live flash."""
    from fancypants import identify
    from fancypants.display import Monitor
    from fancypants.geometry import Rect
    from fancypants.identify import badge_lines, badge_rect

    print("\nidentify")
    big = Monitor(name="DP-4", geom=Rect(0, 103, 2160, 3840),
                  work=Rect(0, 103, 2160, 3840), primary=True)
    other = Monitor(name="DP-0", geom=Rect(6000, 0, 2160, 3840),
                    work=Rect(6000, 0, 2160, 3840))
    lines = badge_lines(big, "Portrait · Sidebar + 3 rows", 6)
    r.check("a chip names the display and says which is primary",
            lines[0] == "DP-4 · primary", lines[0])
    r.check("its geometry line gives size and position - what separates two "
            "identical panels", lines[1] == "2160x3840 at 0,103", lines[1])
    r.check("the profile and zone count are on the chip",
            "Portrait · Sidebar + 3 rows" in lines[-1] and "6 zones" in lines[-1],
            lines[-1])
    plain = badge_lines(other)
    r.check("a display with nothing assigned says so rather than inventing one",
            plain[0] == "DP-0" and "no profile" in plain[-1],
            f"{plain[0]} / {plain[-1]}")

    rect = badge_rect(big)
    cx, cy = big.geom.x + big.geom.w / 2, big.geom.y + big.geom.h / 2
    r.check("the chip is centred on its own display",
            abs(rect.x + rect.w / 2 - cx) <= 1 and abs(rect.y + rect.h / 2 - cy) <= 1,
            f"{rect.as_tuple()} centre ({cx:.0f},{cy:.0f})")
    r.check("and never leaves it", big.geom.contains(rect.x, rect.y)
            and big.geom.contains(rect.right - 1, rect.bottom - 1),
            f"{rect.as_tuple()} in {big.geom.as_tuple()}")
    tiny = badge_rect(Monitor(name="VGA-0", geom=Rect(0, 0, 640, 480),
                              work=Rect(0, 0, 640, 480)))
    r.check("even a small display is not covered by it",
            tiny.w <= 640 and tiny.h <= 480, tiny.as_tuple())

    # The live path: real chips on real displays, destroyed again immediately.
    win._identify_all()
    pump()
    names = sorted(b.monitor.name for b in identify._open)
    r.check("Identify all puts one chip on every display",
            names == sorted(m.name for m in win.monitors), f"{names}")

    # The preview. A display whose zones are drawn somewhere else than the rect the
    # layout resolves to is worse than no preview at all, so this asks for the real
    # thing: rects, on the right display, for every display.
    spilled = [(b.monitor.name, z.as_tuple()) for b in identify._open for z in b.zones
               if not b.monitor.geom.contains(z.x, z.y)
               or not b.monitor.geom.contains(z.right - 1, z.bottom - 1)]
    r.check("every chip previews zones, and none of them leave their display",
            all(b.zones for b in identify._open) and not spilled,
            str(spilled[:2]) or f"{[len(b.zones) for b in identify._open]}")

    # What the preview is built from decides whether it is worth looking at: the
    # canvas, so a grid that exists only on screen - never saved - is what shows.
    page = win._display_page if win.on_settings else win._page
    mon = win.monitors[page]
    canvas = win.canvases[mon.key]
    canvas.apply_grid(2, 1)
    canvas.gap_px = 0
    canvas.margin_px = 0
    win._identify_here()
    pump()
    badge = identify._open[0]
    work, half = mon.work, round(mon.work.w / 2)
    r.check("a grid drawn but never saved is previewed anyway, at the right size",
            badge.zones == [Rect(work.x, work.y, half, work.h),
                            Rect(work.x + half, work.y, work.w - half, work.h)],
            str([z.as_tuple() for z in badge.zones]))
    r.check("and the chip counts exactly what it draws",
            f"{len(badge.zones)} zones" in badge.lines[-1], badge.lines[-1])

    win._identify_here()
    pump()
    r.check("a second press replaces what was showing instead of stacking",
            [b.monitor.name for b in identify._open] == [win.monitors[0].name],
            f"{[b.monitor.name for b in identify._open]}")
    r.check("and it reports what it identified",
            "identified" in win.status.get_text(), win.status.get_text()[:60])
    identify.close_all()
    pump()
    r.check("close_all leaves nothing on screen", not identify._open,
            f"{len(identify._open)} still up")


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
    from fancypants.engine import Engine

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

    settings_tests(win, r)
    identify_tests(win, r)

    win.destroy()
    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
