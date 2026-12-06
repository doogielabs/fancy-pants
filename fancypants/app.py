"""The daemon: GLib main loop driving the X connection, watcher and overlays.

One process, one thread. Two timers and one fd watch do all the work:

``fd watch``   X events from our root-window selection (configure traffic).
``tick``       ~8 ms pointer poll that runs drag detection.
``maintenance`` every 2 s: forget dead windows, notice display changes, reload
               config if it was edited.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import signal
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from ._gi import GLib, Gtk
from .config import Config, config_path, lock_path, log_path, write_status
from .defaults import seed
from .display import list_monitors
from .engine import Engine
from .hotkeys import Hotkeys
from .overlay import OverlaySet
from .xwin import XWin

log = logging.getLogger(__name__)

#: One megabyte of log, three generations kept. The daemon writes a line or two
#: per snap and per display change; an idle one writes nothing at all, so this
#: only ever turns over on a machine where something is happening constantly -
#: which is also the machine most likely to want the older generations.
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 3


def _file_handler(path: "Path | str | None" = None) -> logging.Handler | None:
    """A rotating file handler for daemons that have no terminal to write to.

    ``logging.basicConfig`` wires stderr and nothing else. Under autostart or a
    service manager stderr goes wherever the session decides - Cinnamon catches
    it in ``.xsession-errors`` (private mode, truncated at every login), another
    might discard it - and the one time a log matters most, "why did snapping do
    nothing at login?", is exactly when no terminal exists. So: no tty attached,
    write to ``state_dir()/daemon.log`` instead. With a terminal the human is
    right there; adding a file would only duplicate what they can already see.

    Returns None when a tty is attached, when the state directory is not
    writable, or when this process already has a handler on that exact file -
    a daemon that cannot log still beats no daemon, and two handlers on one path
    would double every line.
    """
    if sys.stderr.isatty():
        return None
    path = Path(path) if path else log_path()
    resolved = os.path.abspath(str(path))
    root = logging.getLogger()
    if any(isinstance(h, RotatingFileHandler)
           and h.baseFilename == resolved for h in root.handlers):
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES,
                                      backupCount=LOG_BACKUPS, encoding="utf-8")
    except OSError:
        return None
    # If stderr was already redirected onto this exact file - the manual
    # `fancy-pants run >> daemon.log` habit - attaching a second handler would
    # double every line. Same device and inode means same file; when we cannot
    # tell (stderr closed, or not a file at all) the handler stays.
    try:
        err = os.fstat(sys.stderr.fileno())
        out = os.fstat(handler.stream.fileno())
        if (err.st_dev, err.st_ino) == (out.st_dev, out.st_ino):
            handler.close()
            return None
    except (OSError, ValueError, AttributeError):
        pass
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"))
    return handler


class App:
    POLL_MS = 8
    MAINTENANCE_S = 2.0

    def __init__(self, cfg_path=None, verbose: bool = False):
        logging.basicConfig(
            level=logging.DEBUG if verbose else logging.INFO,
            format="%(asctime)s %(levelname)-7s %(message)s",
            datefmt="%H:%M:%S",
        )
        handler = _file_handler()
        if handler is not None:
            logging.getLogger().addHandler(handler)
        # Kept so the maintenance tick watches - and reload reads - the file
        # this App was actually built from. Both used to fall back to the
        # default path, which for anything but a real run is the wrong file.
        self._cfg_path = Path(cfg_path) if cfg_path else None
        self.cfg = Config.load(cfg_path)
        self.xw = XWin()
        self.monitors = list_monitors()
        if seed(self.cfg, self.monitors):
            self.cfg.save()
            log.info("created starter layouts for %d displays", len(self.monitors))

        self.overlay = OverlaySet(
            self.cfg.settings.colors,
            self.cfg.settings.show_zone_numbers,
            self.cfg.settings.dim_others,
            xwin=self.xw,
        )
        self.engine = Engine(self.cfg, self.xw, self.overlay)
        self.hotkeys = Hotkeys(self.xw, self.cfg, on_action=self.on_action)

        self._running = False
        self._last_maintenance = 0.0
        self._cfg_mtime: float = self._config_mtime()
        self._source_ids: list[int] = []
        self._lock_fd = -1

    # ------------------------------------------------------------------ helpers
    def _config_mtime(self) -> float:
        try:
            return (self._cfg_path or config_path()).stat().st_mtime
        except OSError:
            return 0.0

    def acquire_lock(self) -> str | None:
        """Take the single-instance lock; return why we may not run, or None.

        Autostart plus one started by hand is the ordinary way to end up with two
        daemons, and two is not half as good as one: the second can grab no keys
        (the first holds them all), paints a second overlay and runs a second drag
        detector over the same windows, so snapping goes strange instead of failing
        loudly. An flock is released by the kernel even on SIGKILL, so a crash can
        never leave the app unstartable.
        """
        try:
            path = lock_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return None                 # cannot tell; better to start than not
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            held = os.read(fd, 32).decode("ascii", "replace").strip()
            os.close(fd)
            return (f"another fancy-pants daemon is already running "
                    f"(pid {held or 'unknown'}); stop it with `fancy-pants stop`")
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._lock_fd = fd              # closed by the kernel when we exit
        return None

    def publish_status(self, running: bool = True) -> None:
        """Report which shortcuts actually took, for the editor's Settings tab.

        The editor cannot test a binding itself: X has no query for who holds a
        root-window grab, and this process holds them all. It reads our word for
        it instead - including that the feature is off, which is not the same as
        a binding having failed. Hotkeys builds the payload so the writer and the
        reader cannot drift apart on key names.
        """
        write_status(self.hotkeys.status_payload(running))

    # -------------------------------------------------------------------- run
    def run(self) -> int:
        blocked = self.acquire_lock()
        if blocked:
            log.error("%s", blocked)
            return 1
        self.xw.select_events(key_events=True)
        if self.cfg.settings.enable_hotkeys:
            self.hotkeys.install()
            for line in self.hotkeys.describe():
                log.debug("keybind %s", line)
            for bad in self.hotkeys.failed:
                log.warning("could not bind %s", bad)
        self.publish_status()

        # X socket -> event drain. Also drained on the tick, because python-xlib
        # can hold buffered events without the fd being readable.
        self._source_ids.append(
            GLib.io_add_watch(
                self.xw.fd(),
                GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                lambda *_a: (self._drain_x(), True)[1],
            )
        )
        self._source_ids.append(
            GLib.timeout_add(self.POLL_MS, lambda: (self._tick(), True)[1])
        )
        self._source_ids.append(
            GLib.timeout_add_seconds(
                max(1, int(self.MAINTENANCE_S)),
                lambda: (self._maintenance(), True)[1],
            )
        )

        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(Exception):
                GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self.stop)

        # React to hot-plugging immediately rather than on the next sweep.
        # (GTK3 carries this signal on GdkScreen; GTK4 moved it to GdkDisplay.)
        try:
            from ._gi import Gdk

            screen = Gdk.Screen.get_default()
            if screen is not None:
                screen.connect("monitors-changed", lambda *_a: self._maintenance())
        except Exception:
            log.debug("monitors-changed hook unavailable", exc_info=True)

        self._running = True
        log.info(
            "fancy-pants running on %s; hold %s while dragging to show zones",
            ", ".join(m.name for m in self.monitors),
            self.cfg.settings.trigger.upper() if self.cfg.settings.trigger != "none"
            else "(no modifier)",
        )
        try:
            Gtk.main()
        finally:
            self.shutdown()
        return 0

    def stop(self, *_a) -> bool:
        log.info("stopping")
        Gtk.main_quit()
        return False

    def shutdown(self) -> None:
        if not self._running:
            return
        self._running = False
        for sid in self._source_ids:
            try:
                GLib.source_remove(sid)
            except Exception:
                pass
        self._source_ids.clear()
        self.hotkeys.uninstall()
        self.overlay.destroy()
        # Say so, or the editor keeps showing "every binding is live" from the
        # last report long after the daemon went away.
        self.publish_status(running=False)

    # ------------------------------------------------------------------ callbacks
    def _drain_x(self) -> None:
        try:
            while self.xw.pending():
                ev = self.xw.next_event()
                self.engine.watcher.handle_x_event(ev)
                self.hotkeys.handle(ev)
        except Exception:  # never let one bad event kill the daemon
            log.exception("event handling failed")

    def _tick(self) -> None:
        self._drain_x()
        try:
            self.engine.watcher.tick()
        except Exception:
            log.exception("drag tick failed")

    def _maintenance(self) -> None:
        try:
            self.engine.forget_dead_windows()
            if self.engine.refresh_monitors():
                log.info(
                    "display change detected: %s",
                    ", ".join(m.label for m in self.engine.monitors),
                )
                if seed(self.cfg, self.engine.monitors):
                    self.cfg.save()
            mtime = self._config_mtime()
            if mtime and mtime != self._cfg_mtime:
                self._cfg_mtime = mtime
                self.reload_config()
            self._republish_counters()
        except Exception:
            log.exception("maintenance failed")

    def _republish_counters(self) -> None:
        """Keep the shortcut counts in status.json current.

        They are otherwise written once, at startup, and "did my key press ever
        arrive?" - the one question they exist to answer - gets answered with
        whatever was true before the keyboard was touched. Rewrite only when a
        count has moved, so an idle daemon writes no files.
        """
        seen = (self.hotkeys.pressed, self.hotkeys.mismatched,
                self.hotkeys.triggered)
        if seen != getattr(self, "_published_counts", None):
            self.publish_status(True)
            self._published_counts = seen

    def reload_config(self) -> None:
        """Pick up edits to config.json without a restart."""
        try:
            fresh = Config.load(self._cfg_path)
        except SystemExit as exc:
            log.error("config reload failed: %s", exc)
            return
        self.cfg.settings = fresh.settings
        self.cfg.layouts = fresh.layouts
        self.cfg.monitors = fresh.monitors
        self.engine.cfg = self.cfg
        self.engine.apply_settings()
        self.overlay.refresh_style(
            self.cfg.settings.colors,
            self.cfg.settings.show_zone_numbers,
            self.cfg.settings.dim_others,
        )
        if self.cfg.settings.enable_hotkeys:
            self.hotkeys.install()
        else:
            # The grabs are root-window grabs: leaving them installed while the
            # setting says off means the keys keep snapping windows *and* keep
            # being unavailable to every other app, until the next restart -
            # while status.json reports the feature as disabled. install() is
            # safe to call repeatedly; uninstall() on nothing is a no-op.
            self.hotkeys.uninstall()
        self.publish_status()
        log.info("reloaded %s", self._cfg_path or config_path())

    # -------------------------------------------------------------------- actions
    def on_action(self, action: str) -> None:
        eng = self.engine
        if action.startswith("zone") and action[4:].isdigit():
            idx = int(action[4:]) - 1
            ok = eng.snap_active_to_zone(idx)
            log.info("snap focused window to zone %d -> %s", idx + 1, ok)
        elif action == "next_monitor":
            eng.move_active_monitor(1)
        elif action == "prev_monitor":
            eng.move_active_monitor(-1)
        elif action == "cycle_zone":
            eng.cycle_active_zone(1)
        elif action == "cycle_stack":
            eng.cycle_stack(1)
        elif action == "cycle_stack_back":
            eng.cycle_stack(-1)
        elif action == "restore":
            eng.restore()
        elif action == "editor":
            self.launch_editor()

    def launch_editor(self) -> None:
        env = dict(os.environ)
        root = _repo_root()
        existing = env.get("PYTHONPATH") or ""
        # Prepend, never replace: the daemon may have been started with a
        # PYTHONPATH of its own, and clobbering it would send the editor off
        # to some other copy of the package than the one that is running.
        env["PYTHONPATH"] = f"{root}{os.pathsep}{existing}" if existing else root
        try:
            subprocess.Popen(
                [sys.executable, "-m", "fancypants", "editor"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
        except OSError as exc:
            log.error("could not start editor: %s", exc)


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
