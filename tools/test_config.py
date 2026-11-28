#!/usr/bin/env python3
"""Where config lives, and what happens to a setup made under the old name.

The app was ``fancy-zones`` until 0.5.0. Renaming is only safe if a person who
upgrades keeps their layouts, so the move from ``$XDG_CONFIG_HOME/fancy-zones`` to
``.../fancy-pants`` happens on first load rather than behind a command nobody will
find. That makes this file worth having: the code under test reads and moves real
directories in the user's home, and the failure modes are all the interesting ones -
clobbering a setup made after the upgrade, half-moving config and leaving state
behind, or running twice and doing something destructive the second time.

Everything runs against temporary XDG directories, never the real ones.

    ./tools/test_config.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancypants import APP_ID, LEGACY_APP_ID  # noqa: E402
from fancypants.config import (Config, config_dir, config_path,  # noqa: E402
                               migrate_legacy_dirs, state_dir)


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
            print(f"  FAIL  {name}" + (f"  ({detail})" if detail else ""))
        return cond


def write_legacy_config(root: Path, layouts: int = 3) -> Path:
    """A plausible setup under the old name, so a move has something to preserve."""
    old = root / ".config" / LEGACY_APP_ID
    old.mkdir(parents=True)
    cfg = {
        "version": 1,
        "settings": {"trigger": "ctrl", "gap": 12},
        "layouts": {f"L{i}": {"zones": [{"x": 0, "y": 0, "w": 1, "h": 1}]}
                    for i in range(layouts)},
        "monitors": {"HDMI-0|3840x2160": "L0"},
    }
    (old / "config.json").write_text(json.dumps(cfg))
    return old


def main() -> int:
    r = Report()
    saved = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    root = Path(tempfile.mkdtemp(prefix="fz-config-"))
    os.environ["XDG_CONFIG_HOME"] = str(root / ".config")
    os.environ["XDG_STATE_HOME"] = str(root / ".local" / "state")

    try:
        print("\nwhere things live")
        r.check("config follows the app's own name",
                config_dir().name == APP_ID, config_dir().as_posix())
        r.check("so does state", state_dir().name == APP_ID, state_dir().as_posix())
        r.check("and the two names differ - otherwise there was nothing to migrate",
                APP_ID != LEGACY_APP_ID, f"{APP_ID} vs {LEGACY_APP_ID}")

        print("\nmoving a setup made under the old name")
        old = write_legacy_config(root)
        moved = migrate_legacy_dirs()
        r.check("the config directory is moved, not copied",
                not old.is_dir() and (config_dir() / "config.json").is_file(),
                f"{old} -> {config_dir()}")
        cfg = Config.load()
        r.check("everything in it survives the move",
                len(cfg.layouts) == 3 and cfg.settings.trigger == "ctrl"
                and cfg.settings.gap == 12,
                f"{len(cfg.layouts)} layouts, trigger {cfg.settings.trigger}")
        r.check("and the monitor assignment survives with it",
                cfg.layout_for("HDMI-0|3840x2160") is not None,
                str(list(cfg.monitors)))
        r.check("the move is reported to the caller",
                len(moved) == 1 and moved[0][1] == config_dir(), str(moved))
        r.check("a pointer is left where the old directory was",
                old.is_file() and APP_ID in old.read_text(),
                old.read_text().splitlines()[0] if old.is_file() else "missing")
        r.check("and it is a file, not a resurrected directory full of nothing",
                not old.is_dir(), "a later run must not read it as a second setup")

        print("\nrunning it again must do nothing")
        before = (config_dir() / "config.json").read_text()
        again = migrate_legacy_dirs()
        r.check("a second pass moves nothing", again == [], str(again))
        r.check("and the config is untouched",
                (config_dir() / "config.json").read_text() == before)

        print("\nnever overwrite a newer setup")
        root2 = Path(tempfile.mkdtemp(prefix="fz-config2-"))
        os.environ["XDG_CONFIG_HOME"] = str(root2 / ".config")
        legacy = write_legacy_config(root2, layouts=2)
        fresh = config_dir()
        fresh.mkdir(parents=True)
        (fresh / "config.json").write_text(json.dumps(
            {"version": 1, "settings": {}, "layouts": {
                "New": {"zones": [{"x": 0, "y": 0, "w": 1, "h": 1}]}},
             "monitors": {}}))
        moved2 = migrate_legacy_dirs()
        r.check("an existing config wins and the old one is left alone",
                moved2 == [] and legacy.is_dir()
                and len(Config.load().layouts) == 1, str(moved2))

        print("\nstate moves too, so the daemon's log follows it")
        st = state_dir().parent / LEGACY_APP_ID
        st.mkdir(parents=True)
        (st / "status.json").write_text('{"running": false}')
        (st / "daemon.log").write_text("old log\n")
        moved3 = migrate_legacy_dirs()
        r.check("the state directory is relocated",
                not st.is_dir() and (state_dir() / "daemon.log").is_file(),
                f"{len(moved3)} moved")

        print("\nan explicit path means the caller knows best")
        root3 = Path(tempfile.mkdtemp(prefix="fz-config3-"))
        os.environ["XDG_CONFIG_HOME"] = str(root3 / ".config")
        legacy3 = write_legacy_config(root3, layouts=4)
        elsewhere = root3 / "somewhere-else.json"
        elsewhere.write_text(json.dumps(
            {"version": 1, "settings": {}, "layouts": {
                "Test": {"zones": [{"x": 0, "y": 0, "w": 1, "h": 1}]}},
             "monitors": {}}))
        cfg3 = Config.load(elsewhere)
        r.check("loading an explicit path does not touch the user's home",
                legacy3.is_dir() and len(cfg3.layouts) == 1,
                "the test suite relies on this")

        print("\na broken config says so instead of silently starting empty")
        bad = config_path()
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("{ not json")
        try:
            Config.load()
            r.check("unreadable JSON is refused loudly", False, "no SystemExit")
        except SystemExit as exc:
            r.check("unreadable JSON is refused loudly",
                    "not readable JSON" in str(exc) and "config.json.bad" in str(exc),
                    str(exc)[:80])
            r.check("and the broken file is kept for inspection",
                    bad.with_suffix(".json.bad").is_file())
    finally:
        for key, val in saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val

    total = r.ok + len(r.bad)
    print(f"\n{r.ok}/{total} passed")
    if r.bad:
        print("failed: " + ", ".join(r.bad))
    return 0 if not r.bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
