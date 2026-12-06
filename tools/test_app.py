#!/usr/bin/env python3
"""Daemon-level behaviour that only shows up when things change while running.

The layout maths has its own suite and drag detection has another; this one is
about the process that ties them together - App - and specifically about the
paths where "the daemon is already running" changes the answer:

  * config.json edited under a live daemon. Turning hotkeys *off* used to be a
    lie until the next restart: reload_config() reinstalled when enabled but
    never uninstalled when disabled, so the root grabs kept snapping windows -
    and kept those keys unavailable to every other app - while status.json
    reported the feature off. handle() now also refuses to act on events while
    disabled, because a root key selection still *sees* presses nobody grabbed.
  * The cfg_path an App was built from. The maintenance tick watched the
    default config path and reload read the default path, whatever file the App
    actually came from.
  * Logging with no terminal. Autostart gives a daemon no tty, and where plain
    stderr goes then is up to the session - Cinnamon catches it in
    .xsession-errors (private mode, truncated at every login), another might
    discard it. _file_handler() must write a rotating file instead, and must not
    attach twice to the same path.
  * launch_editor() prepends the repo root to PYTHONPATH instead of replacing
    whatever the daemon was started with.
  * `fancy-pants status` must not print an absolute home path - it is the
    output people screenshot and paste into bug reports.

These build real App objects against the live display but never call run(): no
Gtk loop, no grabs (install/uninstall are replaced by recorders, which would
otherwise fight the running daemon for the root), no writes to the real
status.json or daemon.log.
"""
from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Xlib import X  # noqa: E402

from fancypants import app as app_mod  # noqa: E402
from fancypants import cli  # noqa: E402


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


class FakeTTY(io.StringIO):
    """Stands in for a stderr that is a terminal."""

    def isatty(self) -> bool:
        return True


class FakePipe(io.StringIO):
    """Stands in for a stderr that is not - autostart, a service, a pipe."""

    def isatty(self) -> bool:
        return False


class FakeKey:
    """The bits of an X KeyPress that handle() reads."""

    def __init__(self, detail: int = 10, state: int = 0):
        self.type = X.KeyPress
        self.detail = detail
        self.state = state


def quiet_app(cfg_path: Path) -> tuple[app_mod.App, list[str]]:
    """An App on a throwaway config, with its noisy edges replaced.

    Returns the App and the list its install/uninstall/status recorders write
    into. stderr is made to look like a terminal first, so App.__init__ does
    not attach a handler to the *real* daemon.log while these tests run.
    """
    saved = sys.stderr
    sys.stderr = FakeTTY()
    try:
        a = app_mod.App(cfg_path=cfg_path)
    finally:
        sys.stderr = saved
    calls: list[str] = []
    a.hotkeys.install = lambda: calls.append("install")
    a.hotkeys.uninstall = lambda: calls.append("uninstall")
    a.publish_status = lambda *ar, **kw: calls.append("status")
    return a, calls


def rewrite_settings(cfg_path: Path, **kv) -> None:
    data = json.loads(cfg_path.read_text())
    data["settings"].update(kv)
    cfg_path.write_text(json.dumps(data))


# --------------------------------------------------------------------- tests
def test_reload_toggles_hotkeys(tmp: Path, rep: Report) -> None:
    print("reload: hotkeys off means the grabs go")
    cfg_path = tmp / "reload.json"
    a, calls = quiet_app(cfg_path)

    rewrite_settings(cfg_path, enable_hotkeys=False)
    a.reload_config()
    rep.check("disabling in config uninstalls the grabs",
              calls.count("uninstall") == 1 and "install" not in calls,
              str(calls))

    rewrite_settings(cfg_path, enable_hotkeys=True)
    a.reload_config()
    rep.check("re-enabling reinstalls them", calls.count("install") == 1,
              str(calls))


def test_handle_ignores_keys_when_disabled(rep: Report) -> None:
    print("reload: a disabled daemon does not act on presses it still sees")
    with tempfile.TemporaryDirectory() as td:
        a, _ = quiet_app(Path(td) / "handle.json")
        hk = a.hotkeys
        hk.cfg.settings.enable_hotkeys = False
        before = hk.pressed
        got = hk.handle(FakeKey())
        rep.check("while disabled: no action, and not even counted",
                  got is False and hk.pressed == before,
                  f"pressed {before} -> {hk.pressed}")
        hk.cfg.settings.enable_hotkeys = True
        hk.handle(FakeKey())
        rep.check("once enabled: the press counts again",
                  hk.pressed == before + 1, f"pressed={hk.pressed}")


def test_cfg_path_is_the_file_watched_and_reloaded(tmp: Path, rep: Report) -> None:
    print("reload: an App lives on the config it was built from")
    cfg_path = tmp / "custom.json"
    a, _ = quiet_app(cfg_path)

    rewrite_settings(cfg_path, trigger="ctrl")
    a.reload_config()
    rep.check("reload reads the custom path, not the default",
              a.cfg.settings.trigger == "ctrl",
              f"trigger={a.cfg.settings.trigger}")
    rep.check("the maintenance tick watches that file too",
              abs(a._config_mtime() - cfg_path.stat().st_mtime) < 0.01,
              f"mtime={a._config_mtime()} file={cfg_path.stat().st_mtime}")


def test_log_file_handler(tmp: Path, rep: Report) -> None:
    print("logging: no terminal, no evidence")
    saved = sys.stderr
    try:
        sys.stderr = FakeTTY()
        rep.check("with a terminal attached, stderr is enough",
                  app_mod._file_handler() is None)

        sys.stderr = FakePipe()
        log_file = tmp / "state" / "daemon.log"
        handler = app_mod._file_handler(log_file)
        rep.check("without one it writes a rotating file",
                  isinstance(handler, RotatingFileHandler)
                  and handler.baseFilename == os.path.abspath(str(log_file)),
                  str(log_file))
        if not isinstance(handler, RotatingFileHandler):
            return

        logging.getLogger().addHandler(handler)
        rep.check("and refuses to attach twice to the same path",
                  app_mod._file_handler(log_file) is None)

        log = logging.getLogger("test_app.rotation")
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        for _ in range(12):
            log.info("x" * 100_000)          # 1.2 MB through a 1 MB handler
        backup = log_file.with_name(log_file.name + ".1")
        rep.check("the file rotates instead of growing forever",
                  backup.exists() and backup.stat().st_size > 0,
                  f"backup={backup} exists={backup.exists()}")
        log.removeHandler(handler)
        handler.close()
        logging.getLogger().removeHandler(handler)

        # stderr already redirected onto the log file itself - the manual
        # `fancy-pants run >> daemon.log` habit: one handler writes it, not two.
        target = tmp / "state2" / "daemon.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a") as onto:
            saved_err2 = sys.stderr
            sys.stderr = onto
            try:
                rep.check("a stderr already on the log file does not double it",
                          app_mod._file_handler(target) is None)
            finally:
                sys.stderr = saved_err2
    finally:
        sys.stderr = saved


def test_launch_editor_appends_pythonpath(tmp: Path, rep: Report) -> None:
    print("editor: launched from the daemon, it keeps its way back")
    with tempfile.TemporaryDirectory() as td:
        a, _ = quiet_app(Path(td) / "editor.json")

        saved_env = os.environ.get("PYTHONPATH")
        saved_popen = subprocess.Popen
        captured: dict = {}

        class FakePopen:
            def __init__(self, cmd, **kw):
                captured["cmd"] = cmd
                captured["env"] = kw.get("env") or {}

        os.environ["PYTHONPATH"] = "/pre/existing"
        try:
            subprocess.Popen = FakePopen      # app.py shares this module object
            a.launch_editor()
        finally:
            subprocess.Popen = saved_popen
            if saved_env is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = saved_env

        pp = captured.get("env", {}).get("PYTHONPATH", "")
        root = app_mod._repo_root()
        rep.check("the repo root goes on first",
                  pp.startswith(root + os.pathsep), pp)
        rep.check("and whatever was already there survives",
                  "/pre/existing" in pp, pp)


def test_status_copy_report_is_shareable(rep: Report) -> None:
    print("status: the output people screenshot")
    lines = cli._copy_report()
    home = str(Path.home())
    leaked = [ln for ln in lines if home in ln]
    rep.check("no line carries an absolute home path", not leaked,
              "; ".join(leaked) or f"{len(lines)} line(s), all relative")


def main() -> int:
    rep = Report()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_reload_toggles_hotkeys(tmp, rep)
        test_handle_ignores_keys_when_disabled(rep)
        test_cfg_path_is_the_file_watched_and_reloaded(tmp, rep)
        test_log_file_handler(tmp, rep)
        test_launch_editor_appends_pythonpath(tmp, rep)
        test_status_copy_report_is_shareable(rep)
    total = rep.ok + len(rep.bad)
    print(f"\n{rep.ok}/{total} passed")
    if rep.bad:
        print("failed: " + ", ".join(rep.bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
