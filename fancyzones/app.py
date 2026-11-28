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

from ._gi import GLib, Gtk
from .config import Config, config_path, lock_path, write_status
from .defaults import seed
from .display import list_monitors
from .engine import Engine
from .hotkeys import Hotkeys
from .overlay import OverlaySet
from .xwin import XWin

log = logging.getLogger("fancyzones")


class App:
    POLL_MS = 8
    MAINTENANCE_S = 2.0

    def __init__(self, cfg_path=None, verbose: bool = False):
        logging.basicConfig(
            level=logging.DEBUG if verbose else logging.INFO,
            format="%(asctime)s %(levelname)-7s %(message)s",
            datefmt="%H:%M:%S",
        )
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
            return config_path().stat().st_mtime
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
            return (f"another fancy-zones daemon is already running "
                    f"(pid {held or 'unknown'}); stop it with `fancy-zones stop`")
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
            "fancy-zones running on %s; hold %s while dragging to show zones",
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
            fresh = Config.load()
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
        self.publish_status()
        log.info("reloaded %s", config_path())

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
        try:
            subprocess.Popen(
                [sys.executable, "-m", "fancyzones", "editor"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "PYTHONPATH": _repo_root()},
            )
        except OSError as exc:
            log.error("could not start editor: %s", exc)


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
