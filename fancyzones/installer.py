"""Installing the app into a desktop session.

The project stays a plain checkout - there is nothing to compile - but three
small files make it behave like an installed program:

``~/.local/bin/fancy-zones``
    A shell shim that puts the checkout on ``PYTHONPATH`` and runs the module.
    This is what makes ``fancy-zones`` work from a terminal without pip, and it
    is what the menu and autostart entries call.
``~/.local/share/applications/fancy-zones.desktop``
    The menu entry (opens the editor).
``~/.config/autostart/fancy-zones.desktop``
    Start the daemon at login.

Both desktop entries used to write ``Exec=/usr/bin/env python3 -m fancyzones
run``, which cannot work: nothing in a login session has the checkout on its
Python path, so autostart failed silently and the only sign was that snapping
did nothing. They go through the shim now, which also means moving the project
is a single ``fancy-zones install`` away from fixed.

Every path takes an explicit ``home`` so the whole thing is testable without
touching the real one.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

APP_ID = "fancy-zones"

LAUNCHER = """#!/bin/sh
# Written by `fancy-zones install`. Re-run that command if you move the project.
PROJECT="{project}"
if [ ! -d "$PROJECT/fancyzones" ]; then
    echo "fancy-zones: $PROJECT no longer holds the package" >&2
    exit 1
fi
PYTHONPATH="$PROJECT${{PYTHONPATH:+:$PYTHONPATH}}"
export PYTHONPATH
exec {python} -m fancyzones "$@"
"""

MENU_ENTRY = """[Desktop Entry]
Type=Application
Name=Fancy Zones
GenericName=Window zones
Comment=Design and apply custom window zones (X11)
Exec={launcher} editor
Icon={app_id}
Terminal=false
Categories=Utility;Settings;
Keywords=window;tiling;zones;snap;layout;
StartupNotify=false
"""

AUTOSTART_ENTRY = """[Desktop Entry]
Type=Application
Name=Fancy Zones daemon
Comment=Snap windows into custom zones
Exec={launcher} run
Icon={app_id}
Terminal=false
X-GNOME-Autostart-enabled=true
NoDisplay=true
"""

#: Two portrait panels and a landscape one, in the overlay's own colours.
ICON_SVG = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">
  <rect x="4" y="4" width="120" height="120" rx="18" fill="#12222a"/>
  <rect x="16" y="18" width="30" height="92" rx="5" fill="#39d0c3" opacity="0.85"/>
  <rect x="52" y="18" width="60" height="42" rx="5" fill="#39d0c3" opacity="0.55"/>
  <rect x="52" y="68" width="28" height="42" rx="5" fill="#7ef0e4" opacity="0.75"/>
  <rect x="86" y="68" width="26" height="42" rx="5" fill="#7ef0e4" opacity="0.35"/>
</svg>
"""


def repo_root() -> Path:
    """The checkout this code is running from."""
    return Path(__file__).resolve().parent.parent


def paths(home: "Path | str | None" = None) -> dict[str, Path]:
    """Everything install() writes, keyed by what it is."""
    base = Path(home) if home else Path.home()
    return {
        "launcher": base / ".local" / "bin" / APP_ID,
        "menu": base / ".local" / "share" / "applications" / f"{APP_ID}.desktop",
        "icon": (base / ".local" / "share" / "icons" / "hicolor" / "scalable"
                 / "apps" / f"{APP_ID}.svg"),
        "autostart": base / ".config" / "autostart" / f"{APP_ID}.desktop",
    }


def _write(path: Path, text: str, executable: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP
                   | stat.S_IXOTH)
    return path


def install(home: "Path | str | None" = None, *, autostart: bool = True,
            project: "Path | str | None" = None,
            python: "str | None" = None) -> dict[str, Path]:
    """Write the launcher, menu entry and icon; returns what was written.

    ``python`` defaults to the interpreter running this, not a bare ``python3``:
    the shim should keep working even if the system's default python changes, and
    the package's dependencies (GI, Xlib) belong to whichever interpreter they
    were installed for.
    """
    home = Path(home) if home else Path.home()
    project = Path(project) if project else repo_root()
    if not (project / "fancyzones").is_dir():
        raise SystemExit(f"{project} does not look like the fancy-zones project")
    python = python or sys.executable or "/usr/bin/python3"

    wrote: dict[str, Path] = {}
    dest = paths(home)
    wrote["launcher"] = _write(dest["launcher"],
                               LAUNCHER.format(project=project, python=python),
                               executable=True)
    launcher = str(dest["launcher"])
    wrote["menu"] = _write(dest["menu"],
                           MENU_ENTRY.format(launcher=launcher, app_id=APP_ID))
    wrote["icon"] = _write(dest["icon"], ICON_SVG)
    if autostart:
        wrote["autostart"] = _write(
            dest["autostart"], AUTOSTART_ENTRY.format(launcher=launcher,
                                                      app_id=APP_ID))
    _refresh_caches(home)
    return wrote


def remove(home: "Path | str | None" = None, *,
           keep_autostart: bool = False) -> list[Path]:
    """Delete what install() wrote. Missing files are not an error."""
    gone: list[Path] = []
    for name, path in paths(home).items():
        if name == "autostart" and keep_autostart:
            continue
        if path.exists():
            path.unlink()
            gone.append(path)
    return gone


def status(home: "Path | str | None" = None) -> dict[str, object]:
    """What is installed where - and whether the shell can actually find it."""
    found = {name: path if path.exists() else None
             for name, path in paths(home).items()}
    base = Path(home) if home else Path.home()
    bindir = str(base / ".local" / "bin")
    found["on_path"] = bindir in os.environ.get("PATH", "").split(os.pathsep)
    return found


def _refresh_caches(home: Path) -> None:
    """Best effort: menus and icons appear without waiting for a re-login.

    Both tools are optional; a desktop that lacks them simply picks the files up
    next time its caches refresh themselves.
    """
    for cmd in (
        ["update-desktop-database", str(home / ".local" / "share" / "applications")],
        ["gtk-update-icon-cache", "-qtf", str(home / ".local" / "share" / "icons")],
    ):
        if shutil.which(cmd[0]) is None:
            continue
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass
