"""Installing the app into a desktop session.

The project stays a plain checkout - there is nothing to compile - but four small
things make it behave like an installed program:

``~/.local/bin/fancy-pants``
    A shell shim that puts the checkout on ``PYTHONPATH`` and runs the module.
    This is what makes ``fancy-pants`` work from a terminal without pip, and it
    is what the menu and autostart entries call.
``~/.local/share/applications/fancy-pants.desktop``
    The menu entry (opens the editor).
``~/.local/share/icons/hicolor/<N>x<N>/apps/fancy-pants.png``
    One file per size bucket, copied from ``icons/`` in the checkout. Generated ahead
    of time by ``tools/make_icons.py``, because nothing here can rescale: a stock
    install has GTK and Xlib but no Pillow.
``~/.config/autostart/fancy-pants.desktop``
    Start the daemon at login.

Both desktop entries used to write ``Exec=/usr/bin/env python3 -m fancypants
run``, which cannot work: nothing in a login session has the checkout on its
Python path, so autostart failed silently and the only sign was that snapping
did nothing. They go through the shim now, which also means moving the project
is a single ``fancy-pants install`` away from fixed.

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

# One source for every name: config dirs, the shim, the icon and WM_CLASS agree.
from . import APP_ID, APP_NAME, LEGACY_APP_ID

LAUNCHER = """#!/bin/sh
# Written by `fancy-pants install`. Re-run that command if you move the project.
PROJECT="{project}"
if [ ! -d "$PROJECT/fancypants" ]; then
    echo "fancy-pants: $PROJECT no longer holds the package" >&2
    exit 1
fi
PYTHONPATH="$PROJECT${{PYTHONPATH:+:$PYTHONPATH}}"
export PYTHONPATH
exec {python} -m fancypants "$@"
"""

#: ``StartupWMClass`` has to match what the app tells X its class is, or the taskbar
#: shows a second, generic entry beside the editor: with nothing setting it, GTK
#: derives the class from the program name, which for `python3 -m fancypants` was
#: ``__main__.py``. cli._claim_program_name() sets it to APP_ID to agree with this.
#:
#: ``Categories`` carries exactly one of the spec's *main* categories on purpose. It had
#: "Utility;Settings;", both of which are main, and `desktop-file-validate` says so on a
#: real install: the menu then lists the application twice, once under Accessories and
#: once under Settings - and an entry is looked at hardest when it is being hunted for,
#: where appearing twice reads as two programs having been installed. "GTK" is a hint,
#: not a main category, so it may stay.
MENU_ENTRY = """[Desktop Entry]
Type=Application
Name={app_name}
GenericName=Window zones
Comment=Design and apply custom window zones (X11)
Exec={launcher} editor
Icon={app_id}
Terminal=false
Categories=Utility;GTK;
Keywords=window;tiling;zones;snap;layout;
StartupNotify=false
StartupWMClass={app_id}
"""

AUTOSTART_ENTRY = """[Desktop Entry]
Type=Application
Name={app_name} daemon
Comment=Snap windows into custom zones
Exec={launcher} run
Icon={app_id}
Terminal=false
X-GNOME-Autostart-enabled=true
NoDisplay=true
"""

#: The icon is real artwork, pre-scaled into size buckets by ``tools/make_icons.py``
#: rather than drawn in here. It ships as a hicolor tree because a stock install has no
#: Pillow to rescale with, and the desktop wants one file per size bucket:
#: ``icons/hicolor/<N>x<N>/apps/<app>.png``. The large source PNG stays out of git.
ICON_TREE = "icons/hicolor"

#: The size :func:`paths` reports and tests look for. The others are installed
#: alongside it; which one is used is the desktop's choice per pixel size.
ICON_PRIMARY = 512


def _icon_size(path: Path) -> int:
    """The N from ``.../hicolor/NxN/apps/x.png``; 0 when the name says nothing."""
    try:
        return int(path.parent.parent.name.split("x")[0])
    except (ValueError, IndexError):
        return 0


def icon_sources(project: "Path | str | None" = None) -> list[Path]:
    """Every generated icon in the checkout, largest first."""
    tree = (Path(project) if project else repo_root()) / ICON_TREE
    if not tree.is_dir():
        return []
    files = [p for p in tree.rglob("*.png") if p.parent.name == "apps"]
    return sorted(files, key=_icon_size, reverse=True)


def icon_dests(home: "Path | str | None" = None,
               project: "Path | str | None" = None) -> list[Path]:
    """Where each icon lands: the same hicolor layout under ``$home/.local/share``."""
    base = Path(home) if home else Path.home()
    tree = (Path(project) if project else repo_root()) / ICON_TREE
    dest = base / ".local" / "share" / "icons" / "hicolor"
    return [dest / p.relative_to(tree) for p in icon_sources(project)]


def installed_icons(home: "Path | str | None" = None) -> list[Path]:
    """What is under the user's icon tree right now, including the old SVG.

    Found by globbing rather than from the checkout, so uninstalling a version whose
    icon set has since changed still removes everything - and so the scalable SVG
    written before there was artwork goes too, which matters because a same-named SVG
    beats a PNG at large sizes and would keep showing the old hand-drawn one.
    """
    base = Path(home) if home else Path.home()
    root = base / ".local" / "share" / "icons" / "hicolor"
    if not root.is_dir():
        return []
    found = sorted(root.glob(f"*/apps/{APP_ID}.png"))
    svg = root / "scalable" / "apps" / f"{APP_ID}.svg"
    if svg.exists():
        found.append(svg)
    return found


def repo_root() -> Path:
    """The checkout this code is running from."""
    return Path(__file__).resolve().parent.parent


def paths(home: "Path | str | None" = None) -> dict[str, Path]:
    """Everything install() writes, keyed by what it is."""
    base = Path(home) if home else Path.home()
    return {
        "launcher": base / ".local" / "bin" / APP_ID,
        "menu": base / ".local" / "share" / "applications" / f"{APP_ID}.desktop",
        "icon": (base / ".local" / "share" / "icons" / "hicolor"
                 / f"{ICON_PRIMARY}x{ICON_PRIMARY}" / "apps" / f"{APP_ID}.png"),
        "autostart": base / ".config" / "autostart" / f"{APP_ID}.desktop",
    }


def _write(path: Path, text: str, executable: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP
                   | stat.S_IXOTH)
    return path


def _copy(src: Path, dest: Path) -> Path:
    """Copy bytes; the icon set is binary, so :func:`_write` cannot do it."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(src.read_bytes())
    return dest


def desktop_entry(launcher: str | None = None) -> str:
    """The menu entry as a string, for something other than :func:`install` to write.

    A package needs the same file with a system-wide ``Exec``; install() uses the
    per-user shim. Sharing the template is the point - a ``Comment`` edited in two
    places drifts, and the only symptom is two menu entries describing the app
    differently depending on how it was installed.
    """
    return MENU_ENTRY.format(launcher=launcher or APP_ID, app_id=APP_ID,
                             app_name=APP_NAME)


def autostart_entry(launcher: str | None = None) -> str:
    """The login entry as a string; same reason as :func:`desktop_entry`.

    ``/etc/xdg/autostart`` in the package and ``~/.config/autostart`` from install()
    want identical files with different ``Exec`` lines, and both are read by
    cinnamon-session exactly the same way.
    """
    return AUTOSTART_ENTRY.format(launcher=launcher or APP_ID, app_id=APP_ID,
                                  app_name=APP_NAME)


def legacy_paths(home: "Path | str | None" = None) -> dict[str, Path]:
    """What the app installed under its previous name, so an upgrade can clear it.

    The visible cost of a rename is two menu entries and two icons. The invisible
    one is worse: both autostart entries point at the same checkout, so login starts
    a daemon and then a second one that refuses on the lock - which reads to the user
    like the new version is broken. Only these exact paths are ever touched, and only
    from :func:`install`.
    """
    base = Path(home) if home else Path.home()
    return {
        "launcher": base / ".local" / "bin" / LEGACY_APP_ID,
        "menu": base / ".local" / "share" / "applications" / f"{LEGACY_APP_ID}.desktop",
        "icon": (base / ".local" / "share" / "icons" / "hicolor" / "scalable"
                 / "apps" / f"{LEGACY_APP_ID}.svg"),
        "autostart": base / ".config" / "autostart" / f"{LEGACY_APP_ID}.desktop",
    }


def remove_legacy(home: "Path | str | None" = None, *,
                  keep_autostart: bool = False) -> list[Path]:
    """Delete leftovers from the old name; returns what actually went."""
    gone: list[Path] = []
    for name, path in legacy_paths(home).items():
        if name == "autostart" and keep_autostart:
            continue
        try:
            if path.exists():
                path.unlink()
                gone.append(path)
        except OSError:
            continue      # not ours to force; a stale entry is cosmetic, not fatal
    return gone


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
    if not (project / "fancypants").is_dir():
        raise SystemExit(f"{project} does not look like the fancy-pants project")
    python = python or sys.executable or "/usr/bin/python3"

    wrote: dict[str, Path] = {}
    dest = paths(home)
    wrote["launcher"] = _write(dest["launcher"],
                               LAUNCHER.format(project=project, python=python),
                               executable=True)
    launcher = str(dest["launcher"])
    wrote["menu"] = _write(dest["menu"],
                           MENU_ENTRY.format(launcher=launcher, app_id=APP_ID,
                                             app_name=APP_NAME))
    # The icon set: copied, never generated (no Pillow on a stock install). The
    # largest is reported as "icon" so `install status` has one thing to name.
    for src, into in zip(icon_sources(project), icon_dests(home, project)):
        size = _icon_size(src)
        wrote["icon" if size == ICON_PRIMARY else f"icon-{size}"] = _copy(src, into)
    stale = (dest["icon"].parent.parent.parent
             / "scalable" / "apps" / f"{APP_ID}.svg")
    if stale.exists():
        try:
            stale.unlink()          # the old vector icon would still win when large
        except OSError:
            pass
    if autostart:
        wrote["autostart"] = _write(dest["autostart"], autostart_entry(launcher))
    _refresh_caches(home)
    # Retire whatever the old name installed, or login runs this app twice.
    remove_legacy(home)
    return wrote


def remove(home: "Path | str | None" = None, *,
           keep_autostart: bool = False) -> list[Path]:
    """Delete what install() wrote. Missing files are not an error.

    Old-name leftovers go too: an uninstall that left `fancy-zones.desktop` in
    autostart would point login at a checkout the user just removed.
    """
    gone: list[Path] = []
    for name, path in paths(home).items():
        if name == "autostart" and keep_autostart:
            continue
        if name == "icon":
            continue        # the whole tree goes below, not just one size
        if path.exists():
            path.unlink()
            gone.append(path)
    for path in installed_icons(home):
        path.unlink()
        gone.append(path)
    gone += remove_legacy(home, keep_autostart=keep_autostart)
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
