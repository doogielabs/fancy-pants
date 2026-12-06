"""Command line interface.

    fancy-pants run            start the daemon (what autostart runs)
    fancy-pants stop           stop the running daemon
    fancy-pants status         what the daemon would see right now
    fancy-pants monitors       list displays, keys and assigned layouts
    fancy-pants layouts        list layouts
    fancy-pants assign MON LAYOUT
    fancy-pants snap [N]       snap the focused window into zone N (default 1)
    fancy-pants probe          live drag detector, for diagnosing detection
    fancy-pants doctor         environment sanity check
    fancy-pants set KEY VALUE  change one setting (no value prints it)
    fancy-pants wm-tile off    stop the WM tiling edge drops itself
    fancy-pants editor         graphical layout editor (Settings tab too)
    fancy-pants install ...    launcher on PATH, menu entry, icon, autostart
    fancy-pants autostart ...  install/remove the login autostart entry
"""

from __future__ import annotations

import argparse
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from Xlib import Xatom

from . import APP_ID, APP_NAME, __version__
from .config import Config, config_path, pid_alive, read_status
from .defaults import seed
from .display import list_monitors
from .xwin import XWin

#: A setting addressed by name: read it, or write a new value to it.
_Holder = tuple[Callable[[], object], Callable[[object], None]]


# --------------------------------------------------------------------- helpers
def _print_monitors(cfg: Config) -> None:
    monitors = list_monitors()
    if not monitors:
        print("no displays found")
        return
    for m in monitors:
        layout = cfg.layout_for(m.key)
        mark = "*" if m.primary else " "
        zones = len(layout.zones) if layout else 0
        print(f"{mark} {m.name:<10s} {m.geom.w:>5d}x{m.geom.h:<5d} "
              f"@({m.geom.x:>5d},{m.geom.y:>4d})  work {m.work.w}x{m.work.h}")
        print(f"    key     {m.key}")
        if layout:
            print(f"    layout  {layout.name}  ({zones} zones, gap {layout.gap})")
            for i, z in enumerate(layout.zones, 1):
                r = z.to_rect(m.work if layout.workarea_only else m.geom)
                print(f"      {i}. {r.w:>5d}x{r.h:<5d} @({r.x:>5d},{r.y:>4d})  "
                      f"{z.name or ''}")
        else:
            print("    layout  <none assigned>")


def _resolve_monitor(cfg: Config, token: str):
    monitors = list_monitors()
    for m in monitors:
        if token in (m.key, m.name):
            return m
    if token.isdigit() and 0 <= int(token) < len(monitors):
        return monitors[int(token)]
    return None


# ----------------------------------------------------------------------- probe
def _diagnose_drag(args) -> int:
    """Trace the detector without starting it. Imported lazily for a reason: the
    module pulls in GLib, Engine and OverlaySet, and a diagnostic must not be the
    reason ``fancy-pants --help`` needs a display."""
    from . import diagnose
    return diagnose.main(args.seconds)


def cmd_probe(args) -> int:
    """Show, live, whether a drag is being detected and which zone is targeted."""
    from ._gi import GLib, Gtk

    cfg = Config.load()
    xw = XWin()
    xw.select_events(key_events=True)
    monitors = list_monitors()
    seed(cfg, monitors)
    cfg.save()

    from .overlay import OverlaySet
    from .watcher import DragWatcher

    overlay = OverlaySet(cfg.settings.colors, cfg.settings.show_zone_numbers,
                         cfg.settings.dim_others, xwin=xw)

    def zones_for(mon):
        layout = cfg.layout_for(mon.key)
        if not layout:
            return []
        base = mon.work if layout.workarea_only else mon.geom
        return [z.to_rect(base) for z in layout.zones]

    last_line = [""]

    def report(text: str) -> None:
        if text != last_line[0]:
            last_line[0] = text
            print(text, flush=True)

    watcher = DragWatcher(
        xw, lambda: monitors, zones_for, trigger=cfg.settings.trigger,
        on_start=lambda d: report(f"START  {d.info.key} on {d.monitor.name}"),
        on_update=lambda d: report(
            f"  move ptr={d.pointer} zone={d.highlight + 1 if d.highlight is not None else '-'} "
            f"of {len(d.zones)}"
        ),
        on_end=lambda d, z: report(f"END    zone={z + 1 if z is not None else 'none'}"),
    )

    def drain():
        from Xlib import X, XK

        while xw.pending():
            ev = xw.next_event()
            watcher.handle_x_event(ev)
            if ev.type == X.KeyPress:
                code = xw.d.keycode_to_keysym(int(ev.detail), 0)
                if XK.keysym_to_string(code) in ("q", "\x1b"):
                    Gtk.main_quit()

    GLib.io_add_watch(
        xw.fd(), GLib.IO_IN | GLib.IO_HUP, lambda *_a: (drain(), True)[1]
    )
    GLib.timeout_add(8, lambda: (watcher.tick(), True)[1])
    print(
        f"probing on {', '.join(m.name for m in monitors)}\n"
        f"trigger: hold {cfg.settings.trigger.upper()} and drag a window titlebar. "
        "Press q to quit.",
        flush=True,
    )
    Gtk.main()
    return 0


# ------------------------------------------------------------------------ doctor
def cmd_identify(args) -> int:
    """Flash a chip on each display naming it, and preview the zones it uses.

    The editor has the same two buttons; this is for answering "which one is DP-0?"
    straight from a terminal, and "what layout does that one have?" in the same
    glance. Chips are ordinary GTK windows, so the default loop has to keep turning
    until they time out - otherwise this process exits and takes them with it before
    anything reaches the screen.
    """
    from ._gi import Gtk
    from .display import list_monitors
    from .geometry import resolve_zones
    from .identify import Chip, badge_lines, flash

    _claim_program_name()
    cfg = Config.load()
    monitors = list_monitors()
    if args.monitor:
        want = args.monitor.lower()
        picks = [m for m in monitors if m.name.lower() == want
                 or m.key.lower() == want]
        if not picks:
            print(f"no display named {args.monitor!r}. Known displays: "
                  + ", ".join(m.name for m in monitors), file=sys.stderr)
            return 2
        monitors = picks
    items = []
    for m in monitors:
        lay = cfg.layout_for(m.key)
        # Resolved the way a drop resolves them, so the preview is the layout.
        zones = resolve_zones(
            lay.zones, m.work if lay.workarea_only else m.geom,
            lay.gap, lay.margin, cfg.settings.edge_gap == "full") if lay else []
        items.append(Chip(m, badge_lines(m, lay.name if lay else None, len(zones)),
                          zones))
    flash(items, colors=cfg.settings.colors, seconds=args.seconds,
          show_numbers=cfg.settings.show_zone_numbers)
    # The chips are this process's own windows: when it exits they are gone, so the
    # loop has to outlast the timeout rather than race it.
    deadline = time.monotonic() + max(0.5, args.seconds) + 0.5
    while time.monotonic() < deadline:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.02)
    return 0


def _x_fd(xw) -> int | None:
    """The socket behind an X connection, when this python-xlib exposes one.

    Needed because ``next_event()`` blocks: without a way to wait *with a timeout*,
    a tool that promises to stop after N seconds waits for an event instead, and an
    idle window generates none. That is how ``test-window --seconds 3`` ended up
    running forever.
    """
    try:
        return xw.d.fileno()
    except Exception:
        return None


def _fmt_extents(e: tuple[int, int, int, int]) -> str:
    """`16,16,10,32` - left, right, top, bottom, the order GTK uses."""
    return ",".join(str(int(v)) for v in e)


def cmd_doctor(_args) -> int:
    problems: list[str] = []
    notes: list[str] = []
    print(f"platform      {sys.platform}")
    print(f"python        {sys.version.split()[0]}")
    if os.environ.get("WAYLAND_DISPLAY"):
        notes.append("Wayland session detected - this tool needs X11")
    if not os.environ.get("DISPLAY"):
        problems.append("DISPLAY is not set")

    try:
        import Xlib  # noqa: F401
    except ImportError:
        problems.append("python3-xlib missing: sudo apt install python3-xlib")
    try:
        from ._gi import Gtk  # noqa: F401
    except Exception as exc:
        problems.append(f"PyGObject/GTK3 missing: sudo apt install python3-gi gir1.2-gtk-3.0 ({exc})")
    try:
        import cairo  # noqa: F401
    except ImportError:
        problems.append("pycairo missing: sudo apt install python3-cairo")

    monitors = list_monitors()
    print(f"display       {os.environ.get('DISPLAY', '-')}")
    print(f"monitors      {len(monitors)}")
    for m in monitors:
        print(f"  - {m.label}   key={m.key}")
    try:
        xw = XWin()
        # The WM names itself via the window in _NET_SUPPORTING_WM_CHECK.
        wm_name = "unknown"
        check = xw.root.get_full_property(
            xw.d.intern_atom("_NET_SUPPORTING_WM_CHECK"), Xatom.WINDOW
        )
        if check and check.value:
            win = xw.d.create_resource_object("window", int(check.value[0]))
            nm = win.get_full_property(
                xw.d.intern_atom("_NET_WM_NAME"), xw.d.intern_atom("UTF8_STRING")
            )
            if nm and nm.value:
                wm_name = bytes(nm.value).decode("utf-8", "replace")
        print(f"window mgr    {wm_name}")

        supported = set()
        sup = xw.root.get_full_property(xw.d.intern_atom("_NET_SUPPORTED"), Xatom.ATOM)
        if sup and sup.value:
            supported = {int(v) for v in sup.value}
        if not xw.root.get_full_property(
            xw.d.intern_atom("_NET_CLIENT_LIST_STACKING"), Xatom.WINDOW
        ):
            problems.append("no _NET_CLIENT_LIST_STACKING - WM lacks EWMH support")
        moveresize = xw.d.intern_atom("_NET_MOVERESIZE_WINDOW")
        if moveresize not in supported:
            notes.append(
                "WM does not advertise _NET_MOVERESIZE_WINDOW; "
                "falls back to direct configure"
            )
        print(f"ewmh          {len(supported)} supported atoms")
        rgba = None
        try:
            from ._gi import Gdk

            screen = Gdk.Screen.get_default()
            rgba = screen.get_rgba_visual() is not None if screen else False
        except Exception:
            pass
        print(f"compositing   {'yes (RGBA overlay)' if rgba else 'unknown'}")

        # Decoration: the one thing that makes a snapped window look wrong in a way
        # the log cannot show, because "off by 0px" is measured with the same number
        # that placed it. Only printed when some window's claims and our belief
        # disagree - which is precisely the "it sits smaller than the tile" case.
        odd = []
        for info in xw.managed():
            claims, used = xw.decoration_claims(info.xid)
            if claims["net"] == used and not claims["gtk"]:
                continue
            why = []
            if any(claims["net"]) and claims["net"] != used:
                why.append(f"claims _NET_FRAME_EXTENTS {claims['net']}"
                           + ("" if claims["reparented"] else " but nothing reparents it"))
            if claims["gtk"]:
                why.append(f"a {_fmt_extents(claims['gtk'])} shadow painted "
                           "inside its own window")
            if not why:
                continue     # a zero net claim is not a claim
            title = info.title or hex(info.xid)
            odd.append(f"{title[:40]}{'…' if len(title) > 40 else ''}: "
                       + "; ".join(why))
        if odd:
            print(f"decoration    {len(odd)} window(s) describe their own decoration "
                  "differently from what we place by")
            for line in odd[:6]:
                print(f"  - {line}")
            if len(odd) > 6:
                print(f"  - … {len(odd) - 6} more")
    except Exception as exc:
        problems.append(f"cannot open X display: {exc}")

    cfg = Config.load()
    print(f"config        {config_path()}")
    print(f"layouts       {len(cfg.layouts)}, assigned monitors {len(cfg.monitors)}")
    for m in monitors:
        if not cfg.layout_for(m.key):
            problems.append(f"{m.name} has no layout assigned (run: fancy-pants seed)")

    tiling = _gsettings_get(*EDGE_TILING)
    if tiling == "true":
        notes.append(
            "WM edge tiling is ON: drops near screen edges and corners get tiled "
            "by Muffin itself, which fights zone placement "
            "(fix: fancy-pants wm-tile off)"
        )

    from . import installer

    inst = installer.status()
    where = str(inst["launcher"]) if inst["launcher"] else None
    print(f"installed     {where or 'no (run: fancy-pants install)'}")
    if inst["launcher"] and not inst["on_path"]:
        notes.append("~/.local/bin is not on PATH, so `fancy-pants` will not be "
                     "found in a terminal")
    if not inst["autostart"]:
        notes.append("no login autostart entry (fancy-pants autostart install)")

    report = read_status()
    if report and report.get("running") and pid_alive(report.get("pid")):
        # A note means a note: a binding that installed only for some lock-key
        # states is worth reporting even though it technically works.
        refused = [str(b.get("note")) for b in report.get("bindings", [])
                   if b.get("note") or not b.get("ok")]
        refused += [str(n) for n in report.get("zone_key_failures", [])]
        state = ("all bindings live" if not refused
                 else f"{len(refused)} shortcut(s) not fully bound: "
                      + "; ".join(refused))
        print(f"daemon        running (pid {report.get('pid')}), {state}")
        for note in refused:
            notes.append(f"shortcut: {note}")
    else:
        print("daemon        not running (fancy-pants run)")

    for n in notes:
        print(f"note          {n}")
    for p in problems:
        print(f"PROBLEM       {p}")
    print("\nOK" if not problems else f"\n{len(problems)} problem(s)")
    return 0 if not problems else 1


# ------------------------------------------------------- WM edge tiling conflict
#: Muffin's own "tile windows dropped on screen edges" switch.
EDGE_TILING = ("org.cinnamon.muffin", "edge-tiling")


def _gsettings_get(schema: str, key: str) -> str | None:
    try:
        out = subprocess.run(
            ["gsettings", "get", schema, key],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def _gsettings_set(schema: str, key: str, value: str) -> tuple[bool, str]:
    try:
        out = subprocess.run(
            ["gsettings", "set", schema, key, value],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return out.returncode == 0, (out.stderr or "").strip()


def _settable(settings) -> dict[str, _Holder]:
    """Every name ``set`` accepts, with a getter and a setter for it.

    Scalar settings are addressed by their own name; the two dicts that hold
    user-facing strings are addressed through them (``hotkeys.restore``,
    ``colors.fill``), because typing a whole dict on the command line is not
    something anyone should have to do.
    """
    out: dict[str, _Holder] = {}
    for key, val in vars(settings).items():
        if isinstance(val, (bool, int, str)):
            out[key] = (lambda k=key: getattr(settings, k),
                        lambda v, k=key: setattr(settings, k, v))
        elif isinstance(val, dict) and all(isinstance(v, str) for v in val.values()):
            for inner in val:
                out[f"{key}.{inner}"] = (
                    lambda k=key, i=inner: getattr(settings, k).get(i),
                    lambda v, k=key, i=inner: getattr(settings, k).__setitem__(i, v),
                )
    return out


def cmd_set(args) -> int:
    """Change one setting, or print it when no value is given.

    The value is coerced to the type already stored there and then pushed back
    through ``Settings.from_json``, so the same clamping the daemon applies at
    startup guards this path too - a typo lands on the default instead of
    disabling spanning or inverting the gap.
    """
    from .config import Settings

    cfg = Config.load()
    holders = _settable(cfg.settings)
    if not args.key:
        for key in sorted(holders):
            print(f"{key:26s} {holders[key][0]()!r}")
        return 0
    if args.key not in holders:
        print(f"unknown setting {args.key!r}. Known settings:", file=sys.stderr)
        for key in sorted(holders):
            print(f"  {key}", file=sys.stderr)
        return 2
    get, put = holders[args.key]
    current = get()
    if args.value is None:
        print(f"{args.key} = {current!r}")
        return 0

    value = args.value.strip()
    was = current
    try:
        if isinstance(was, bool):
            if value.lower() not in ("true", "false", "on", "off", "yes", "no"):
                raise ValueError("use true or false")
            value = value.lower() in ("true", "on", "yes")
        elif isinstance(was, int):
            value = int(value)
        elif not isinstance(was, str):
            raise ValueError(f"cannot set a {type(was).__name__} this way")
    except ValueError as exc:
        print(f"{args.key}: {exc}", file=sys.stderr)
        return 2

    put(value)
    cfg.settings = Settings.from_json(cfg.settings.to_json())
    path = cfg.save()
    got = get()
    note = "" if got == value else f"  (clamped from {value!r})"
    print(f"{args.key}: {was!r} -> {got!r}{note}")
    if args.key in ("gap", "margin"):
        # Layouts carry their own gap/margin, which win over these defaults.
        print("note: each layout keeps its own gap/margin - change those in the "
              "editor; this only sets the default for new layouts")
    elif args.key.startswith("hotkeys.") and got:
        # Say what the daemon will do with it, not just that it was written.
        print("note: quotes help - fancy-pants set hotkeys.restore '<Super><Alt>u'")
    print("saved; a running daemon picks this up within two seconds")
    return 0


def cmd_wm_tile(args) -> int:
    """Turn the WM's own edge tiling off (or back on).

    Muffin tiles windows that are dropped on a screen edge or corner - a quarter
    of the work area at the raw edge. That happens as part of the same drop we are
    handling, so the two fight and the window ends up wherever the last write
    won: the classic "corner drops come out wrong". FancyZones is the reason you
    run this program, so its tiling should win.
    """
    schema, key = EDGE_TILING
    current = _gsettings_get(schema, key)
    if current is None:
        print(f"{schema} {key} is not available on this desktop - nothing to do")
        return 0

    want = {"off": "false", "on": "true"}.get(args.action)
    if want is None:                                    # status
        print(f"{schema} {key} = {current}")
        if current == "true":
            print("  this steals drops near screen edges and corners from "
                  "fancy-pants; run: fancy-pants wm-tile off")
        return 0

    ok, err = _gsettings_set(schema, key, want)
    if not ok:
        print(f"could not change {schema} {key}: {err or 'gsettings failed'}")
        return 1
    now = _gsettings_get(schema, key)
    print(f"{schema} {key} = {now}")
    print("edge tiling off - fancy-pants now owns drops"
          if now == "false" else
          "edge tiling on again - drops near edges and corners may be hijacked")
    return 0


# --------------------------------------------------------------------- autostart
# The .desktop templates live in installer.py now, shared with `install`.


def cmd_autostart(args) -> int:
    """Start the daemon at login - through the launcher, so it really runs.

    Kept as its own command because it is the first thing to try after installing,
    but the file it writes comes from installer.py now: the old hand-written entry
    said ``Exec=/usr/bin/env python3 -m fancypants run``, which a login session
    cannot resolve, so autostart appeared to work and did nothing.
    """
    from . import installer

    if args.action == "remove":
        gone = [p for p in installer.remove(keep_autostart=False)
                if p.name == f"{installer.APP_ID}.desktop"
                and "autostart" in str(p.parent)]
        print(f"removed {gone[0]}" if gone else "no autostart entry was installed")
        return 0
    wrote = installer.install(autostart=True)
    print(f"autostart -> {wrote['autostart']}")
    print(f"  runs     {wrote['launcher']} run")
    print("Takes effect at the next login; start it now with "
          "`fancy-pants run` (or log out and back in).")
    return 0


def cmd_install(args) -> int:
    """Launcher on PATH, menu entry, icon, and optionally autostart."""
    from . import installer

    if args.action == "remove":
        gone = installer.remove()
        for path in gone:
            print(f"removed {path}")
        if not gone:
            print("nothing was installed")
        return 0

    # Look before installing, so the user is told what disappeared and not left
    # wondering whether the rename had silently deleted something of theirs.
    stale = [p for p in installer.legacy_paths().values() if p.exists()]
    wrote = installer.install(autostart=not args.no_autostart)
    for name, path in wrote.items():
        print(f"wrote {path}")
    for path in stale:
        if not path.exists():
            print(f"retired {path}  (installed under the old name)")
    print(f"\nproject: {installer.repo_root()}")
    st = installer.status()
    if not st["on_path"]:
        print("\n~/.local/bin is not on your PATH yet - add this to ~/.profile:")
        print('  export PATH="$HOME/.local/bin:$PATH"')
    print("\nThe menu entry opens the editor; the daemon starts at login"
          + ("" if not args.no_autostart else " (autostart skipped)"))
    return 0


def cmd_install_status(_args) -> int:
    from . import installer

    st = installer.status()
    for name in ("launcher", "menu", "icon", "autostart"):
        path = st.get(name)
        print(f"{name:10s} {path if path else '-  not installed'}")
    print(f"{'on PATH':10s} {'yes' if st['on_path'] else 'no - ~/.local/bin'}")
    return 0


# ------------------------------------------------------------------ test window
def cmd_test_window(args) -> int:
    """Map a plain window so tools/ tests can drag it around."""
    from Xlib import X, Xatom

    xw = XWin()
    w = xw.root.create_window(
        x=args.x, y=args.y, width=args.w, height=args.h, border_width=0,
        depth=xw.screen.root_depth,
        background_pixel=xw.screen.white_pixel,
        event_mask=X.ExposureMask | X.StructureNotifyMask | X.ButtonPressMask,
        override_redirect=False,
    )
    w.set_wm_name(args.title)
    w.set_wm_class("fztest", "Fztest")
    w.change_property(
        xw.d.intern_atom("WM_PROTOCOLS"), 4, 32,
        [xw.d.intern_atom("WM_DELETE_WINDOW")],
    )
    hints = bytearray(40)
    hints[0] = 1  # USPosition
    for off, val in ((4, args.x), (8, args.y)):
        hints[off : off + 4] = int(val).to_bytes(4, "little", signed=True)
    w.change_property(xw.d.intern_atom("WM_NORMAL_HINTS"),
                      xw.d.intern_atom("WM_SIZE_HINTS"), 32, bytes(hints))
    w.map()
    xw.d.flush()
    print(f"test window {hex(int(w.id))} title={args.title!r} "
          f"at ({args.x},{args.y}) {args.w}x{args.h}; Ctrl-C to close")
    try:
        # ``next_event()`` blocks until something arrives, so a window nobody
        # touches would sit here past its own deadline - the throwaway outlives
        # ``--seconds`` and the test that spawned it waits forever. Select on the
        # connection instead, with the remaining time as the timeout.
        deadline = time.time() + max(1.0, args.seconds)
        fd = _x_fd(xw)
        while time.time() < deadline:
            left = max(0.0, deadline - time.time())
            if fd is None:
                time.sleep(min(0.25, left))
                continue
            if select.select([fd], [], [], min(0.25, left))[0]:
                xw.d.next_event()
    except KeyboardInterrupt:
        pass
    w.destroy()
    xw.d.flush()
    return 0


# ------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=APP_ID, description="FancyZones-style zones for X11 desktops"
    )
    # A version worth printing: support questions ("which version was that?") are
    # otherwise unanswerable on a machine where the app was never pip-installed.
    p.add_argument("--version", action="version",
                   version=f"{APP_ID} {__version__}")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("run", help="start the daemon")
    sp.add_argument("-v", "--verbose", action="store_true")
    sp.set_defaults(func=lambda a: _run(a))

    sp = sub.add_parser("stop", help="stop the running daemon")
    sp.set_defaults(func=_stop)

    sp = sub.add_parser("status", help="show monitors and layouts")
    sp.set_defaults(func=lambda a: _status(a))

    sp = sub.add_parser("monitors", help="list displays with their config keys")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=lambda a: _monitors(a))

    sp = sub.add_parser("layouts", help="list layouts")
    sp.set_defaults(func=lambda a: _layouts(a))

    sp = sub.add_parser("assign", help="assign a layout to a display")
    sp.add_argument("monitor", help="display name, key or index")
    sp.add_argument("layout", help="layout name")
    sp.set_defaults(func=lambda a: _assign(a))

    sp = sub.add_parser("seed", help="create stock layouts for every display")
    sp.set_defaults(func=lambda a: _seed(a))

    sp = sub.add_parser("snap", help="snap the focused window into a zone")
    sp.add_argument("zone", nargs="?", type=int, default=1)
    sp.add_argument("--monitor", default=None)
    sp.set_defaults(func=lambda a: _snap(a))

    sp = sub.add_parser("probe", help="live drag detection diagnostics")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser(
        "diagnose-drag",
        help="explain, per press, why a gesture did or did not light up zones")
    sp.add_argument("--seconds", type=float, default=0.0,
                    help="stop after this long (default: until Ctrl-C)")
    sp.set_defaults(func=_diagnose_drag)

    sp = sub.add_parser("doctor", help="check the environment")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("editor", help="graphical layout editor")
    sp.set_defaults(func=lambda a: _editor(a))

    sp = sub.add_parser(
        "identify",
        help="name each display on the screen itself and preview its zones")
    sp.add_argument("monitor", nargs="?",
                    help="flash only this display, e.g. 'identify DP-0'")
    sp.add_argument("--seconds", type=float, default=3.0,
                    help="how long to show each chip (default 3)")
    sp.set_defaults(func=cmd_identify)

    sp = sub.add_parser("config", help="print the config file path")
    sp.set_defaults(func=lambda a: print(config_path()) or 0)

    sp = sub.add_parser(
        "set", help="change one setting, e.g. 'set swap_on_drop always'"
    )
    sp.add_argument("key", nargs="?")
    sp.add_argument("value", nargs="?")
    sp.set_defaults(func=cmd_set)

    sp = sub.add_parser(
        "wm-tile", help="stop the WM tiling drops itself (it fights zone drops)"
    )
    sp.add_argument("action", choices=["status", "off", "on"], nargs="?",
                    default="status")
    sp.set_defaults(func=cmd_wm_tile)

    sp = sub.add_parser("autostart", help="install/remove login autostart")
    sp.add_argument("action", choices=["install", "remove"], nargs="?", default="install")
    sp.set_defaults(func=cmd_autostart)

    sp = sub.add_parser(
        "install",
        help="launcher on PATH, menu entry and icon (and autostart)",
        description=(
            "The project stays a checkout; this writes ~/.local/bin/fancy-pants "
            "plus a menu entry and icon that call it. Re-run it after moving the "
            "project. No pip, no root."
        ),
    )
    sp.add_argument("action", choices=["install", "remove", "status"],
                    nargs="?", default="install")
    sp.add_argument("--no-autostart", action="store_true",
                    help="install the launcher and menu entry only")
    sp.set_defaults(func=lambda a: (cmd_install(a) if a.action != "status"
                                    else cmd_install_status(a)))

    sp = sub.add_parser("test-window", help="map a throwaway window for testing")
    sp.add_argument("--x", type=int, default=2300)
    sp.add_argument("--y", type=int, default=1400)
    sp.add_argument("--w", type=int, default=900)
    sp.add_argument("--h", type=int, default=600)
    sp.add_argument("--title", default="fancy-pants test window")
    sp.add_argument("--seconds", type=float, default=120.0)
    sp.set_defaults(func=cmd_test_window)
    return p


def _run(args) -> int:
    from .app import App

    _claim_program_name()
    return App(verbose=args.verbose).run()


def _claim_program_name() -> None:
    """Tell GLib - and through it X - who this process is, before any window exists.

    GTK builds ``WM_CLASS`` from the program name, and running the app as
    ``python3 -m fancypants editor`` makes that name ``__main__.py``. The result was
    a taskbar entry with no icon beside a launcher entry that did have one, plus an
    editor window that could only be found by class if you knew to search for
    ``__main__.py`` - which is exactly what the identify feature had to do while
    testing. Setting it here makes the class match ``StartupWMClass`` in the desktop
    file the installer writes.

    Guarded because not every command needs a display, and this must not be the
    reason `fancy-pants status` fails on a machine without GTK.
    """
    try:
        from ._gi import GLib, Gdk

        GLib.set_prgname(APP_ID)
        GLib.set_application_name(APP_NAME)
        # set_prgname only moves the *instance* half of WM_CLASS. Measured: with
        # just that, the editor reported ('fancy-pants', '__main__.py') - the class
        # GDK had already derived from the interpreter's entry point, which is the
        # half a taskbar matches on. Setting it explicitly is the difference between
        # StartupWMClass working and a generic icon beside the launcher's own.
        Gdk.set_program_class(APP_ID)
    except Exception:
        pass


def _stop(_args) -> int:
    """Ask the running daemon to quit.

    Worth having now that autostart exists: without it the only way to get rid of
    a daemon - before logging out, or instead of double-starting one by hand - is
    to go looking for its pid.
    """
    report = read_status()
    pid = report.get("pid") if report else None
    if not pid_alive(pid):
        print("no fancy-pants daemon is running")
        return 0
    pid = int(pid)
    try:
        os.kill(pid, signal.SIGTERM)     # the daemon's own clean shutdown
    except ProcessLookupError:
        print(f"daemon (pid {pid}) was already gone")
        return 0
    except PermissionError:
        print(f"pid {pid} is not ours to stop", file=sys.stderr)
        return 1
    for _ in range(50):                  # up to five seconds, then give up
        time.sleep(0.1)
        if not pid_alive(pid):
            print(f"stopped the daemon (pid {pid})")
            return 0
    print(f"daemon (pid {pid}) ignored SIGTERM", file=sys.stderr)
    return 1


def _display_path(p: "Path | str") -> str:
    """Home-relative, so status output is safe to screenshot or paste anywhere."""
    s = str(p)
    home = str(Path.home())
    return "~" + s[len(home):] if s.startswith(home + os.sep) else s


def _copy_report() -> list[str]:
    """Which copy of the app is running, and whether a second one shadows it.

    Two installs are easy to accumulate: a checkout's ``install`` writes a shim into
    ``~/.local/bin``, and that directory precedes ``/usr/bin`` on every PATH I have
    ever seen. So someone who installs the .deb over a checkout keeps running the
    checkout - including at login, because autostart resolves ``fancy-pants`` through
    PATH too - and concludes the upgrade did nothing. Naming both copies is most of
    the fix; the other half is one command.
    """
    import shutil

    here = Path(__file__).resolve().parent
    packaged = Path("/usr/lib/python3/dist-packages/fancypants").resolve()
    running_packaged = here == packaged
    lines = [f"this copy     {'packaged (/usr/lib/python3/dist-packages)' if running_packaged else f'checkout ({_display_path(here.parent)})'}"]

    shim = Path.home() / ".local" / "bin" / APP_ID
    system = Path("/usr/bin") / APP_ID
    if running_packaged and shim.exists():
        lines.append(f"              note: {_display_path(shim)} exists and comes first on PATH, so a")
        lines.append("              shell, the menu and autostart may still run that")
        lines.append("              checkout. Remove it with `python3 -m fancypants "
                     "install --remove`")
        lines.append("              from the checkout, or delete the file.")
    if not running_packaged and system.exists():
        found = shutil.which(APP_ID)
        if found and Path(found).resolve() != system.resolve():
            lines.append(f"              note: the .deb is installed at {system}, but "
                         f"`{APP_ID}`")
            lines.append(f"              resolves to {_display_path(found)}. Delete that shim to use "
                         "the packaged copy.")
    return lines


def _status(args) -> int:
    cfg = Config.load()
    _print_monitors(cfg)
    s = cfg.settings
    print(f"\ntrigger       hold {s.trigger.upper()} while dragging"
          if s.trigger != "none" else "\ntrigger       always on drag")
    print(f"overlay       {'on' if s.show_overlay_on_drag else 'off'}"
          f", numbers={'on' if s.show_zone_numbers else 'off'}")
    mode = s.swap_on_drop
    note = {
        "overlap": " - dropping on an occupied zone stacks them",
        "modifier": f" - hold {s.swap_modifier.upper()} at the moment of release",
        "always": " - always exchange the two windows",
    }.get(mode, "")
    print(f"swap on drop  {mode}{note}")
    if mode == "modifier" and s.swap_modifier == s.trigger:
        print("                warning: same key as the drag trigger,"
              " so every zone drop swaps")
    span_note = (f", within {s.span_tolerance_px}px of a line or corner"
                 if s.zone_spanning else "")
    print(f"span borders  {'yes' if s.zone_spanning else 'no'}{span_note}")
    print(f"hotkeys       {'on' if s.enable_hotkeys else 'off'} "
          f"({s.hotkeys.get('zone_prefix')}1-{s.hotkeys.get('zone_prefix')}9)")
    live = read_status() or {}
    if live.get("running"):
        seen = int(live.get("pressed", 0) or 0)
        hit = int(live.get("triggered", 0) or 0)
        wrong = int(live.get("mismatched", 0) or 0)
        print(f"key presses   {seen} since the daemon started: {hit} triggered a "
              f"shortcut, {wrong} landed on a bound key with other modifiers")
        if not seen:
            print("              none yet. Press a shortcut and run this again: "
                  "still none means the chord is taken before it reaches us.")
    prefix = str(s.hotkeys.get("zone_prefix", ""))

    def _key(name: str) -> str:
        """Binding without the repeated prefix, so '] / [' reads clearly."""
        spec = str(s.hotkeys.get(name) or "")
        return spec.replace(prefix, "") or "?"

    if s.zone_cycle:
        print(f"stack cycle   on  ({_key('cycle_stack')} / {_key('cycle_stack_back')}"
              " raise the windows stacked in one zone)")
    else:
        print("stack cycle   off (a window hidden beneath another stays unreachable)")
    for line in _copy_report():
        print(line)
    return 0


def _monitors(args) -> int:
    monitors = list_monitors()
    if args.json:
        print(json.dumps([m.to_json() for m in monitors], indent=2))
    else:
        for m in monitors:
            print(m.label, "|", m.key)
    return 0


def _layouts(args) -> int:
    cfg = Config.load()
    if not cfg.layouts:
        print("no layouts yet - run: fancy-pants seed")
    for name, lay in sorted(cfg.layouts.items()):
        used = [k for k, v in cfg.monitors.items() if v == name]
        suffix = f"  -> {', '.join(used)}" if used else ""
        print(f"{name:<40s} {len(lay.zones):>2d} zones gap={lay.gap}{suffix}")
    return 0


def _assign(args) -> int:
    cfg = Config.load()
    mon = _resolve_monitor(cfg, args.monitor)
    if mon is None:
        print(f"unknown display {args.monitor!r}; try: fancy-pants monitors")
        return 2
    if args.layout not in cfg.layouts:
        print(f"unknown layout {args.layout!r}; try: fancy-pants layouts")
        return 2
    cfg.monitors[mon.key] = args.layout
    cfg.save()
    print(f"{mon.key} -> {args.layout}")
    return 0


def _seed(args) -> int:
    cfg = Config.load()
    changed = seed(cfg, list_monitors())
    cfg.save()
    print("added stock layouts" if changed else "all displays already have layouts")
    _print_monitors(cfg)
    return 0


def _snap(args) -> int:
    """One-shot snap; used by scripts and for testing without the daemon."""
    from ._gi import GLib, Gtk

    from .engine import Engine
    from .overlay import OverlaySet

    cfg = Config.load()
    xw = XWin()
    overlay = OverlaySet(cfg.settings.colors, cfg.settings.show_zone_numbers,
                         cfg.settings.dim_others, xwin=xw)
    eng = Engine(cfg, xw, overlay)
    mon = _resolve_monitor(cfg, args.monitor) if args.monitor else None
    if args.monitor and mon is None:
        print(f"unknown display {args.monitor!r}")
        return 2
    if mon is None:
        rc = eng.snap_active_to_zone(max(0, args.zone - 1))
    else:
        xid = xw.active()
        rc = bool(xid) and eng.snap(xid, mon, max(0, args.zone - 1))
    print("snapped" if rc else "nothing snapped (is a window focused?)")
    if rc:  # let the overlay flash finish before exiting
        def _quit():
            overlay.hide_all()
            Gtk.main_quit()
            return False

        GLib.timeout_add(360, _quit)
        Gtk.main()
    return 0 if rc else 1


def _editor(args) -> int:
    try:
        from .editor import run_editor
    except ImportError as exc:
        # Not "the editor is not built yet" - it is, and that message sent people to
        # edit JSON by hand for what is always a missing system package.
        print(f"The layout editor could not start: {exc}\n"
              "It needs the GTK 3 bindings your desktop already ships:\n"
              "  sudo apt install python3-gi gir1.2-gtk-3.0 python3-cairo\n"
              "Zones can still be edited by hand in "
              f"{config_path()} while that is sorted out.")
        return 1
    _claim_program_name()
    return run_editor()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
