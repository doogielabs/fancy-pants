#!/usr/bin/env python3
"""Install into a throwaway HOME and prove the result really runs.

The interesting property is not that files exist. It is that the launcher finds
the package from wherever the checkout lives, in an environment that knows
nothing about it - which is exactly what the old autostart entry got wrong. It
said ``Exec=/usr/bin/env python3 -m fancypants run`` with nothing on the Python
path, so login produced a daemon-shaped no-op and the only symptom was that
snapping did nothing.

So the launcher is executed with ``env -i``: no PATH inheritance from this test
process, no PYTHONPATH, much like a session started by logind.

Nothing outside the temporary HOME is touched. The last group of checks covers
the daemon's single-instance lock, since autostart is what makes starting a second
one a realistic mistake.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancypants import installer  # noqa: E402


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


def main() -> int:
    r = Report()
    home = Path(tempfile.mkdtemp(prefix="fz-install-test-"))
    project = installer.repo_root()
    print(f"home    {home}\nproject {project}\n")

    wrote = installer.install(home=home)
    for name in ("launcher", "menu", "icon", "autostart"):
        r.check(f"{name} was written", name in wrote and wrote[name].exists(),
                str(wrote.get(name)))

    menu_text = wrote["menu"].read_text()
    r.check("the menu entry claims the WM_CLASS the app tells X",
            f"StartupWMClass={installer.APP_ID}" in menu_text,
            "without it the taskbar shows a second, generic entry beside the editor")

    # Rules `desktop-file-validate` enforces on a real install, checked here so they fail
    # in seconds rather than in a container. Two of the spec's *main* categories means the
    # menu lists the application twice, which looks like two programs were installed; and
    # a repeated key is what a careless edit produces when an explanation is written into
    # the file itself - `#` is not a comment syntax in a .desktop file.
    lines = menu_text.splitlines()
    keys = [ln.split("=", 1)[0] for ln in lines if "=" in ln and not ln.startswith("[")]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    r.check("no key is repeated in the menu entry", not dupes, f"repeated: {dupes}")
    r.check("and nothing is written as a comment, which it does not have",
            not any(ln.startswith("#") for ln in lines))
    main_cats = {"AudioVideo", "Audio", "Video", "Development", "Education", "Game",
                 "Graphics", "Network", "Office", "Settings", "System", "Utility"}
    cats = [ln.split("=", 1)[1] for ln in lines if ln.startswith("Categories=")]
    named = [c for c in (cats[0].rstrip(";").split(";") if cats else [])
             if c in main_cats]
    r.check("and it names exactly one main category, so the menu lists it once",
            len(named) == 1, f"Categories={cats[0] if cats else '(absent)'}")

    # A rename leaves the old name's files behind, and two autostart entries pointing
    # at one checkout means login starts a daemon and then a second that refuses on
    # the lock - which looks exactly like the new version being broken.
    legacy = installer.legacy_paths(home)
    for path in legacy.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# installed under the old name\n")
    installer.install(home=home)
    r.check("install retires what the previous name installed",
            not any(p.exists() for p in legacy.values()),
            f"{sum(1 for p in legacy.values() if p.exists())} of {len(legacy)} survive")
    r.check("and doing it again is not an error",
            installer.remove_legacy(home) == [])

    for path in legacy.values():
        path.write_text("# installed under the old name\n")
    installer.remove_legacy(home, keep_autostart=True)
    r.check("keep_autostart spares the old autostart entry too",
            legacy["autostart"].exists() and not legacy["launcher"].exists(),
            str({k: v.exists() for k, v in legacy.items()}))

    launcher = wrote["launcher"]
    mode = launcher.stat().st_mode
    r.check("the launcher is executable", bool(mode & 0o100), oct(mode))

    # The whole point: run it the way a login session would, with no inherited
    # environment at all.
    proc = subprocess.run(["/usr/bin/env", "-i", str(launcher), "--help"],
                          capture_output=True, text=True, timeout=60)
    r.check("the launcher runs the package in an empty environment",
            proc.returncode == 0 and "fancy-pants" in (proc.stdout + proc.stderr),
            f"exit={proc.returncode} {proc.stderr.strip()[:120]}")

    proc = subprocess.run(["/usr/bin/env", "-i", str(launcher), "config"],
                          capture_output=True, text=True, timeout=60)
    r.check("a subcommand works through it too",
            proc.returncode == 0 and "config.json" in proc.stdout,
            proc.stdout.strip()[:80] or proc.stderr.strip()[:120])

    menu = wrote["menu"].read_text()
    autostart = wrote["autostart"].read_text()
    r.check("the menu entry opens the editor through the launcher",
            f"Exec={launcher} editor" in menu, _grep(menu, "Exec"))
    r.check("autostart runs the daemon through the launcher",
            f"Exec={launcher} run" in autostart, _grep(autostart, "Exec"))
    r.check("neither asks python to find the package by itself",
            "-m fancypants" not in menu and "-m fancypants" not in autostart)
    r.check("both name an icon that exists",
            "Icon=fancy-pants" in menu and "Icon=fancy-pants" in autostart)

    # The icon: copied, not generated, and the header is the only check that can be
    # done without Pillow (which is a tools extra, not something to require here).
    png = wrote["icon"].read_bytes()
    r.check("the installed icon is a PNG", png[:8] == b"\x89PNG\r\n\x1a\n",
            f"{len(png)} bytes, starts {png[:4]!r}")
    sizes = sorted(int(p.parent.parent.name.split("x")[0])
                   for p in (home / ".local/share/icons/hicolor").glob(
                       "*/apps/fancy-pants.png"))
    r.check("every size bucket from the checkout is installed",
            len(sizes) >= 5 and 48 in sizes, f"sizes={sizes}")
    r.check("and the one status names is the largest of them",
            installer.ICON_PRIMARY in sizes, f"primary={installer.ICON_PRIMARY}")

    st = installer.status(home=home)
    r.check("status reports all four installed",
            all(st.get(k) for k in ("launcher", "menu", "icon", "autostart")))
    r.check("and says the temp bin dir is not on PATH", st["on_path"] is False)

    # Moving the checkout: re-running install is supposed to fix everything.
    moved = wrote["launcher"].read_text()
    r.check("the launcher records where the project is",
            f'PROJECT="{project}"' in moved, _grep(moved, "PROJECT="))
    installer.install(home=home, project=project)
    r.check("installing again is idempotent",
            wrote["launcher"].read_text() == moved)

    gone = installer.remove(home=home)
    r.check("remove deletes the launcher, menu, autostart and every icon size",
            len(gone) == 3 + len(sizes), f"{len(gone)} removed, {len(sizes)} icons")
    r.check("nothing is left behind",
            not any(p.exists() for p in installer.paths(home).values())
            and not installer.installed_icons(home),
            ", ".join(str(p) for p in installer.installed_icons(home)[:3]))
    st = installer.status(home=home)
    r.check("status then reports nothing installed",
            not any(st.get(k) for k in ("launcher", "menu", "icon", "autostart")))

    # A launcher left pointing at a deleted checkout must complain, not lie.
    home2 = Path(tempfile.mkdtemp(prefix="fz-install-test2-"))
    installer.install(home=home2, autostart=False)
    r.check("install --no-autostart skips only autostart",
            installer.status(home=home2)["autostart"] is None)
    try:
        installer.install(home=home2, project=home2 / "nowhere")
        r.check("a directory without the package is refused", False,
                "no error raised")
    except SystemExit as exc:
        r.check("a directory without the package is refused", True, str(exc))

    lock_checks(r)

    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
        return 1
    return 0


def lock_checks(r: Report) -> None:
    """An autostarted daemon makes a second one likely, so refuse it.

    Two daemons paint two overlays and run two drag detectors, and the second can
    bind nothing because the first holds every grab - which reads as "snapping
    stopped working", not as two processes. Only ``acquire_lock`` is exercised, on
    a stub, with the state directory pointed somewhere temporary.
    """
    from fancypants.app import App

    class Stub:                       # acquire_lock only touches _lock_fd
        _lock_fd = -1

    saved = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_STATE_HOME"] = str(Path(tempfile.mkdtemp(prefix="fz-lock-")))
    try:
        first, second = Stub(), Stub()
        r.check("the first daemon takes the lock", App.acquire_lock(first) is None)
        why = App.acquire_lock(second)
        r.check("a second one is refused, naming the holder",
                bool(why) and str(os.getpid()) in why, why or "no refusal")
        r.check("the lock file is where the state dir says",
                (Path(os.environ["XDG_STATE_HOME"]) / "fancy-pants"
                 / "daemon.lock").exists())
        os.close(first._lock_fd)      # what process exit does for real
        r.check("and it is free again once the holder is gone",
                App.acquire_lock(second) is None)
        if second._lock_fd >= 0:
            os.close(second._lock_fd)
    finally:
        if saved is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = saved


def _grep(text: str, needle: str) -> str:
    for line in text.splitlines():
        if needle in line:
            return line.strip()
    return f"(no line containing {needle!r})"


if __name__ == "__main__":
    raise SystemExit(main())
