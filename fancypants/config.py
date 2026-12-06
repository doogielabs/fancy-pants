"""Configuration model and persistence.

Layout on disk (``$XDG_CONFIG_HOME/fancy-pants/config.json``)::

    {
      "version": 1,
      "settings": { "trigger": "shift", "gap": 8, ... },
      "layouts":  { "<layout name>": { "zones": [ {x,y,w,h}, ... ] } },
      "monitors": { "DP-4|2160x3840": "<layout name>", ... }
    }

The monitor key embeds the current mode, so rotating or resizing a display
gives it a fresh layout instead of stretching an old one - while the previous
key keeps its zones if you rotate back.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import APP_ID, LEGACY_APP_ID
from .geometry import ZoneFrac

CONFIG_VERSION = 1


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / APP_ID


def config_path() -> Path:
    return config_dir() / "config.json"


def state_dir() -> Path:
    """Where runtime leftovers go: the daemon's log and its status file.

    XDG_STATE_HOME, as ``$HOME/.local/state`` - separate from config so wiping
    settings never takes the logs with it, and vice versa.
    """
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / APP_ID


def legacy_dirs() -> list[Path]:
    """The directories this app used under its previous name."""
    cfg_base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    state_base = (os.environ.get("XDG_STATE_HOME")
                  or Path.home() / ".local" / "state")
    return [Path(cfg_base) / LEGACY_APP_ID, Path(state_base) / LEGACY_APP_ID]


def migrate_legacy_dirs() -> list[tuple[Path, Path]]:
    """Move the old ``fancy-zones`` config and state to the new names.

    The rename happened because "fancy zones" reads as Microsoft's PowerToys
    feature; nobody should lose thirteen layouts over a change of label. So the
    move happens on first load rather than behind a migration command no one will
    find, and it only ever acts when the new directory does not exist - a setup
    made after the upgrade is never overwritten.

    A pointer is left at the old path - as a file, deliberately not a directory, so
    a backup script or dotfiles repo still referencing ``fancy-zones`` gets told
    where things went instead of silently backing up nothing, while a later run does
    not mistake the breadcrumb for a second setup to migrate. Returns
    ``(old, new)`` for what moved.
    """
    moved: list[tuple[Path, Path]] = []
    for old in legacy_dirs():
        if not old.is_dir():
            continue
        new = old.parent / APP_ID
        if new.exists():
            continue          # already migrated, or a fresh setup we must not clobber
        try:
            old.rename(new)
        except OSError:
            continue          # cross-device or permissions: leave it, defaults will seed
        moved.append((old, new))
        try:
            old.write_text(
                f"{LEGACY_APP_ID} was renamed to {APP_ID}.\n"
                f"Whatever lived in this directory is now in {new}.\n"
                "This file is a pointer, not a leftover - delete it if you like.\n")
        except OSError:
            pass              # the move worked; the breadcrumb is courtesy
    return moved


def status_path() -> Path:
    return state_dir() / "status.json"


def log_path() -> Path:
    """Where the daemon writes its log when nothing is reading stderr.

    Autostart and service managers give a daemon no terminal, and where plain
    stderr goes then is up to the session: Cinnamon catches it in
    ``.xsession-errors`` (private mode, truncated at every login), another might
    discard it entirely. The one time a log matters most - "why did snapping do
    nothing at login?" - is exactly when there is no terminal.
    """
    return state_dir() / "daemon.log"


def lock_path() -> Path:
    """The daemon's single-instance lock (see ``App.acquire_lock``)."""
    return state_dir() / "daemon.lock"


# --------------------------------------------------------------------------
# Layouts
# --------------------------------------------------------------------------
@dataclass
class Layout:
    """A named set of zones for one monitor.

    Zones are fractions of the work area; ``gap`` and ``margin`` are pixels and
    are applied when resolving to rectangles, so zones never touch.
    """

    name: str
    zones: list[ZoneFrac] = field(default_factory=list)
    gap: int = 8
    margin: int = 0
    workarea_only: bool = True
    note: str = ""

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "gap": self.gap,
            "margin": self.margin,
            "workarea_only": self.workarea_only,
            "note": self.note,
            "zones": [z.to_json() for z in self.zones],
        }

    @classmethod
    def from_json(cls, name: str, d: dict) -> "Layout":
        return cls(
            name=name,
            zones=[ZoneFrac.from_json(z) for z in d.get("zones", [])],
            gap=int(d.get("gap", 8)),
            margin=int(d.get("margin", 0)),
            workarea_only=bool(d.get("workarea_only", True)),
            note=str(d.get("note", "")),
        )


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
#: Modifier that must be held while dragging for the zone overlay to appear.
TRIGGERS = ("shift", "ctrl", "alt", "super", "none")


@dataclass
class Settings:
    trigger: str = "shift"            # see TRIGGERS
    show_overlay_on_drag: bool = True
    #: What dropping onto an occupied zone does.
    #:   "overlap"  - both windows fill the zone; the focused one is on top.
    #:   "modifier" - overlap normally, swap while ``swap_modifier`` is held at
    #:                the moment of release.
    #:   "always"   - always exchange the two windows (FancyZones' behaviour).
    swap_on_drop: str = "modifier"
    #: Modifier that turns a drop into a swap when ``swap_on_drop`` is "modifier".
    #: Not Alt: Cinnamon ships ``mouse-button-modifier`` as ``<Alt>``, so Alt+button
    #: is already the WM's move gesture. Must differ from ``trigger`` to mean
    #: anything - if they match, showing the zones would swap on every drop.
    swap_modifier: str = "ctrl"
    #: Snap the focused window with keyboard hotkeys (Super+Alt+<n>).
    enable_hotkeys: bool = True
    show_zone_numbers: bool = True
    #: Fade the inactive zones so the target reads clearly.
    dim_others: bool = True
    gap: int = 8
    margin: int = 0
    #: Pixels of pointer travel before a press counts as a drag.
    drag_threshold: int = 4
    #: Drop a window on the line between neighbours and it takes them all: two on
    #: an edge, three or four where zones meet at a corner.
    zone_spanning: bool = True
    #: How close to that border (px) counts as "on the border".
    span_tolerance_px: int = 26
    #: Give cell-sized apps (terminals) a size they can adopt exactly, so they
    #: fill the zone instead of flooring to a row and leaving a strip of desktop.
    fill_cell_sized: bool = True
    #: How much desktop is left between the outer zones and the display edge.
    #: ``"half"`` insets by half a gap; ``"full"`` insets by a whole gap, so the
    #: frame around the grid is as thick as the seam between two zones.
    edge_gap: str = "full"
    #: Cycle through the windows stacked in one zone (``Super+Alt+]``).
    zone_cycle: bool = True
    #: Tearing a tab out of a browser creates a window - Chromium makes it about a
    #: quarter of the way into the drag and moves it itself, Firefox waits until the
    #: button is released. What to do with the result:
    #:   "off"      - leave it exactly where the browser put it.
    #:   "always"   - place it in the zone the gesture ended over, no modifier held.
    #:                Not "hold the trigger": Chromium cancels its own drag the
    #:                moment the modifier mask changes mid-flight, so a gesture that
    #:                needs Shift is one that never finishes. Safety comes from what
    #:                has to be true anyway - a window appeared under the cursor
    #:                during this press and the press ended over a zone.
    #:   "trigger"  - only when the drag trigger was held throughout: the
    #:                conservative choice, and enough for Firefox.
    snap_torn_off_tabs: str = "always"
    #: Ignore windows whose WM_CLASS matches any of these (case-insensitive).
    excluded_classes: list[str] = field(
        default_factory=lambda: ["xd-desktop", "desktop_window", "plank"]
    )
    colors: dict = field(
        default_factory=lambda: {
            "accent": "#39d0c3",
            "fill": "#1b2a33",
            "stroke": "#7ef0e4",
            "label": "#08151a",
            #: drawn when a drop would swap with the zone's occupant
            "swap": "#f0b45e",
            "backdrop_alpha": 0.18,
            "fill_alpha": 0.42,
            "active_fill_alpha": 0.62,
        }
    )
    hotkeys: dict = field(
        default_factory=lambda: {
            "zone_prefix": "<Super><Alt>",
            "next_monitor": "<Super><Alt>Right",
            "prev_monitor": "<Super><Alt>Left",
            "cycle_zone": "<Super><Alt>c",
            #: Raise the next / previous window stacked in the same zone.
            "cycle_stack": "<Super><Alt>]",
            "cycle_stack_back": "<Super><Alt>[",
            "editor": "<Super><Alt>z",
            "restore": "<Super><Alt>u",
        }
    )

    def to_json(self) -> dict:
        return {
            "trigger": self.trigger,
            "show_overlay_on_drag": self.show_overlay_on_drag,
            "swap_on_drop": self.swap_on_drop,
            "swap_modifier": self.swap_modifier,
            "enable_hotkeys": self.enable_hotkeys,
            "show_zone_numbers": self.show_zone_numbers,
            "dim_others": self.dim_others,
            "gap": self.gap,
            "margin": self.margin,
            "drag_threshold": self.drag_threshold,
            "zone_spanning": self.zone_spanning,
            "span_tolerance_px": self.span_tolerance_px,
            "fill_cell_sized": self.fill_cell_sized,
            "edge_gap": self.edge_gap,
            "zone_cycle": self.zone_cycle,
            "snap_torn_off_tabs": self.snap_torn_off_tabs,
            "excluded_classes": self.excluded_classes,
            "colors": self.colors,
            "hotkeys": self.hotkeys,
        }

    @classmethod
    def from_json(cls, d: dict) -> "Settings":
        s = cls()
        known = {f for f in s.__dataclass_fields__}  # type: ignore[attr-defined]
        for k, v in d.items():
            if k not in known:
                continue
            if k == "colors":
                merged = dict(s.colors)
                merged.update(v or {})
                v = merged
            elif k == "hotkeys":
                merged = dict(s.hotkeys)
                merged.update(v or {})
                v = merged
            setattr(s, k, v)
        if s.trigger not in TRIGGERS:
            s.trigger = "shift"
        try:
            s.span_tolerance_px = max(0, min(120, int(s.span_tolerance_px)))
        except (TypeError, ValueError):
            s.span_tolerance_px = 26
        if s.edge_gap not in ("half", "full"):
            s.edge_gap = "full"
        # Older configs stored a plain true/false for swapping; one intermediate
        # build named the modifier mode after the only modifier it supported.
        if isinstance(s.swap_on_drop, bool):
            s.swap_on_drop = "always" if s.swap_on_drop else "overlap"
        if s.swap_on_drop == "alt":
            s.swap_on_drop = "modifier"
        if s.swap_on_drop not in ("overlap", "modifier", "always"):
            s.swap_on_drop = "modifier"
        if s.swap_modifier not in ("shift", "ctrl", "alt", "super"):
            s.swap_modifier = "ctrl"
        # First written as a true/false, before Chromium needed a third choice.
        if isinstance(s.snap_torn_off_tabs, bool):
            s.snap_torn_off_tabs = "always" if s.snap_torn_off_tabs else "off"
        if s.snap_torn_off_tabs not in ("off", "always", "trigger"):
            s.snap_torn_off_tabs = "always"
        return s

    @classmethod
    def defaults(cls) -> "Settings":
        """A pristine set of defaults, for the editor's restore buttons.

        Built from the dataclass itself: a new field is part of "restore
        defaults" automatically, instead of living in a second list somewhere
        that quietly falls behind.
        """
        return cls()


# --------------------------------------------------------------------------
# Root config
# --------------------------------------------------------------------------
@dataclass
class Config:
    version: int = CONFIG_VERSION
    settings: Settings = field(default_factory=Settings)
    layouts: dict[str, Layout] = field(default_factory=dict)
    #: monitor key -> layout name
    monitors: dict[str, str] = field(default_factory=dict)
    path: Path | None = None

    # -- lookup -----------------------------------------------------------
    def layout_for(self, monitor_key: str) -> Layout | None:
        name = self.monitors.get(monitor_key)
        if name and name in self.layouts:
            return self.layouts[name]
        return None

    def assign(self, monitor_key: str, layout: Layout) -> None:
        self.layouts[layout.name] = layout
        self.monitors[monitor_key] = layout.name

    def unique_layout_name(self, base: str) -> str:
        if base not in self.layouts:
            return base
        i = 2
        while f"{base} {i}" in self.layouts:
            i += 1
        return f"{base} {i}"

    def renamed_layout(self, old: Layout, new_name: str) -> Layout:
        """Rename a layout and fix every monitor pointing at it."""
        new = replace(old, name=new_name)
        self.layouts.pop(old.name, None)
        self.layouts[new_name] = new
        for k, v in list(self.monitors.items()):
            if v == old.name:
                self.monitors[k] = new_name
        return new

    # -- io ---------------------------------------------------------------
    @classmethod
    def load(cls, path: "Path | str | None" = None) -> "Config":
        if path is None:
            # Load has to move the pre-rename setup before it decides there is no
            # config at all - otherwise upgrading looks exactly like the app ate
            # thirteen layouts. An explicit path (every test does this) means the
            # caller knows where its config is, so nothing is touched.
            migrate_legacy_dirs()
        path = Path(path) if path else config_path()
        if not path.exists():
            cfg = cls(path=path)
            cfg.save()
            return cfg
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            backup = path.with_suffix(".json.bad")
            try:
                path.replace(backup)
            except OSError:
                pass
            raise SystemExit(
                f"fancy-pants: {path} is not readable JSON ({exc}); "
                f"moved it aside to {backup}"
            )
        layouts = {
            name: Layout.from_json(name, d)
            for name, d in (raw.get("layouts") or {}).items()
        }
        return cls(
            version=int(raw.get("version", CONFIG_VERSION)),
            settings=Settings.from_json(raw.get("settings") or {}),
            layouts=layouts,
            monitors=dict(raw.get("monitors") or {}),
            path=path,
        )

    def save(self, path: "Path | str | None" = None) -> Path:
        path = Path(path) if path else (self.path or config_path())
        self.version = CONFIG_VERSION
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.version,
            "settings": self.settings.to_json(),
            "layouts": {n: l.to_json() for n, l in sorted(self.layouts.items())},
            "monitors": dict(sorted(self.monitors.items())),
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        tmp.replace(path)
        return path


# --------------------------------------------------------------------------
# What the running daemon reports about itself
# --------------------------------------------------------------------------
def write_status(payload: dict, path: "Path | str | None" = None) -> Path | None:
    """Publish the daemon's view of its own shortcuts for the editor to read.

    X offers no way to ask who holds a root-window grab, so the editor cannot
    check a binding by trying it: the daemon already holds the current ones, and
    a refusal would look like a conflict. The daemon states plainly which
    bindings installed and which were refused instead. Atomic, because the editor
    reads this whenever the Settings tab opens.
    """
    dest = Path(path) if path else status_path()
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        tmp.replace(dest)
        return dest
    except OSError:
        return None          # a missing status file must never stop the daemon


def read_status(path: "Path | str | None" = None) -> dict | None:
    """The daemon's last report, or None when there isn't a usable one."""
    src = Path(path) if path else status_path()
    try:
        data = json.loads(src.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def pid_alive(pid) -> bool:
    """Is this process still around? A status file outlives a crashed daemon."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True              # exists, just not ours to signal
    return True
