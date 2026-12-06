"""Global keyboard shortcuts.

Shortcuts are grabbed on the root window with ``XGrabKey`` on our own connection,
so they fire regardless of which window has focus. Each binding is grabbed twice
more with Caps Lock / Num Lock added and those bits are masked off when matching,
so a lit lock key never silently disables snapping.

Default bindings (all configurable in ``config.json``)::

    Super+Alt+1..9   snap the focused window into zone 1..9
    Super+Alt+Right  send it to the next display
    Super+Alt+Left   send it to the previous display
    Super+Alt+C      cycle it through the zones of its display
    Super+Alt+]      raise the next window stacked in the same zone
    Super+Alt+[      ... or the previous one back
    Super+Alt+U      undo the last snap
    Super+Alt+Z      open the layout editor
"""

from __future__ import annotations

import os
from typing import Callable

from Xlib import X, XK, error

from .config import Config, config_path
from .xwin import XWin

#: How many ``<prefix><digit>`` zone bindings to install.
MAX_ZONE_KEYS = 9
#: Lock bits ignored when matching a grabbed key.
_IGNORED = X.LockMask | X.Mod2Mask


def mods_of(prefix: str) -> int:
    """Modifier mask for a prefix such as ``'<Super><Alt>'``."""
    table = {
        "<shift>": X.ShiftMask,
        "<ctrl>": X.ControlMask,
        "<control>": X.ControlMask,
        "<alt>": X.Mod1Mask,
        "<super>": X.Mod4Mask,
        "<meta>": X.Mod4Mask,
    }
    mods = 0
    rest = prefix.strip()
    while rest.startswith("<"):
        end = rest.find(">")
        if end < 0:
            break
        mods |= table.get(rest[: end + 1].lower(), 0)
        rest = rest[end + 1 :]
    return mods


#: Named shortcuts: action -> what it does, for messages. ``zone1``..``zone9``
#: are generated separately from ``zone_prefix``.
BINDINGS = {
    "next_monitor": "send to next display",
    "prev_monitor": "send to previous display",
    "cycle_zone": "cycle zones",
    "cycle_stack": "raise next window in the zone",
    "cycle_stack_back": "raise previous window in the zone",
    "editor": "open editor",
    "restore": "undo snap",
}
#: Kept for older imports; the name lost its underscore when the editor needed it.
_BINDINGS = BINDINGS


class Hotkeys:
    """Owns the key grabs and turns KeyPress events into action names."""

    def __init__(self, xw: XWin, cfg: Config,
                 on_action: Callable[[str], None] | None = None):
        self.xw = xw
        self.cfg = cfg
        self.on_action = on_action or (lambda name: None)
        #: keycode -> (mods, action name)
        self.by_keycode: dict[int, tuple[int, str]] = {}
        self.grabbed: list[tuple[int, int]] = []
        self.failed: list[str] = []
        #: action -> why it did not install, for the editor's warning column.
        self.refused: dict[str, str] = {}
        #: Presses received since the daemon started, counted three ways. "My
        #: shortcut does nothing" is otherwise unverifiable: whether the chord
        #: never arrived, arrived on the right key with the wrong modifiers, or
        #: matched and did its job are three different bugs, and only the last
        #: one leaves anything in the log.
        self.pressed = 0
        self.mismatched = 0
        self.triggered = 0

    # ------------------------------------------------------------------ setup
    def planned(self) -> list[tuple[str, str]]:
        """``(action, spec)`` for every shortcut that should be grabbed now.

        Split out of ``install`` so a setting's effect can be asserted without
        touching the server - grabbing a key the running daemon already holds
        reports refusal, which says nothing about what was intended.
        """
        hk = self.cfg.settings.hotkeys
        out: list[tuple[str, str]] = []
        for action in BINDINGS:
            if (action.startswith("cycle_stack")
                    and not self.cfg.settings.zone_cycle):
                continue      # feature off: leave the keys for other programs
            spec = hk.get(action)
            if spec:
                out.append((action, spec))
        return out

    def report(self) -> list[dict]:
        """One row per named shortcut: what it is bound to and whether it stuck.

        A binding that another program already owns would otherwise look like a
        key that does nothing; this turns it into a visible warning.
        """
        live = {action for _mods, action in self.by_keycode.values()}
        return [
            {"action": action, "label": BINDINGS[action], "spec": spec,
             "ok": action in live, "note": self.refused.get(action, "")}
            for action, spec in self.planned()
        ]

    def install(self) -> None:
        """Grab every configured shortcut, recording any that were unavailable."""
        self.uninstall()
        hk = self.cfg.settings.hotkeys
        prefix = hk.get("zone_prefix", "<Super><Alt>")
        base = mods_of(prefix)

        for i in range(1, MAX_ZONE_KEYS + 1):
            ks = XK.string_to_keysym(str(i))
            if ks:
                self._grab(ks, base, f"zone{i}", label=f"{prefix}{i}")

        for action, spec in self.planned():
            parsed = XWin.parse_binding(spec)
            if not parsed:
                self.failed.append(f"{spec} ({BINDINGS[action]}): unparseable")
                self.refused[action] = "not a readable binding"
                continue
            ks, mods = parsed
            self._grab(ks, mods, action, label=spec)

    def _grab(self, keysym: int, mods: int, action: str, label: str = "") -> bool:
        if not mods:
            # A root-window grab with no modifiers hides that key from every
            # application: a mis-set prefix such as "none" would silently eat
            # the number row. Refuse rather than break the keyboard.
            self.failed.append(f"{label or action}: needs at least one modifier")
            self.refused[action] = "needs at least one modifier"
            return False
        keycode = self.xw.d.keysym_to_keycode(keysym)
        if not keycode:
            # Keycode 0 means "any key" to XGrabKey, which would make every
            # keystroke with these modifiers fire the action. Never grab that.
            self.failed.append(f"{label or action}: no key on this keyboard")
            self.refused[action] = "no such key on this keyboard"
            return False
        combos = (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask)
        self.xw.drain_x_errors()          # clear anything already in flight
        for extra in combos:
            self.xw.root.grab_key(
                keycode, mods | extra, True, X.GrabModeAsync, X.GrabModeAsync
            )
        # XGrabKey reports refusal asynchronously, so a plain try/except can
        # never see it: check what the server actually said.
        refused = [e for e in self.xw.drain_x_errors()
                   if isinstance(e, error.BadAccess)]
        if len(refused) >= len(combos):
            self.failed.append(f"{label or action}: grab refused (bound elsewhere?)")
            self.refused[action] = "already bound by another program"
            return False
        if refused:
            # Only some lock-key variants are taken; the plain binding works.
            self.failed.append(
                f"{label or action}: partly bound ({len(refused)}/{len(combos)} refused)"
            )
            self.refused[action] = (
                f"partly bound: {len(refused)} of {len(combos)} lock-key variants "
                "are taken elsewhere"
            )
        self.by_keycode[keycode] = (mods, action)
        self.grabbed.append((keycode, mods))
        return True

    def zone_key_failures(self) -> list[str]:
        """Why any of ``<prefix>1..9`` did not install, for the settings page.

        Grouped by reason: an unusable prefix takes out all nine digits with the
        same note, and nine identical lines say no more than one line does.
        """
        grouped: dict[str, list[str]] = {}
        for action, note in sorted(self.refused.items()):
            if action.startswith("zone"):
                grouped.setdefault(note, []).append(action[4:])
        out: list[str] = []
        for note, digits in grouped.items():
            keys = " ".join(digits)
            out.append(f"zone key{'' if len(digits) == 1 else 's'} {keys}: {note}")
        return out

    def status_payload(self, running: bool = True) -> dict:
        """The whole report the editor reads, in one place.

        The daemon writes it and the Settings tab renders it, and nothing checks
        the key names in between - a typo there is a silently missing warning. So
        both sides go through this function instead of building the dict by hand.
        """
        hk = self.cfg.settings.hotkeys
        return {
            "running": running,
            "pid": os.getpid(),
            "hotkeys_on": bool(self.cfg.settings.enable_hotkeys),
            "zone_prefix": str(hk.get("zone_prefix", "")),
            "bindings": self.report(),
            "zone_key_failures": self.zone_key_failures(),
            # Counted, not sampled: press the shortcut, run `fancy-pants status`
            # again, and the line says which of the three stories is true.
            "pressed": self.pressed,
            "mismatched": self.mismatched,
            "triggered": self.triggered,
            "config": str(config_path()),
        }

    def uninstall(self) -> None:
        for keycode, mods in self.grabbed:
            for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
                try:
                    self.xw.root.ungrab_key(keycode, mods | extra)
                except Exception:
                    pass
        self.by_keycode.clear()
        self.grabbed.clear()
        self.failed.clear()
        self.refused.clear()

    # ---------------------------------------------------------------- dispatch
    def handle(self, ev) -> bool:
        """Feed an X event; returns True when it triggered a binding."""
        if ev.type != X.KeyPress:
            return False
        if not self.cfg.settings.enable_hotkeys:
            # Defence in depth: reload_config() uninstalls the grabs when the
            # setting goes false, but a root key selection still *sees* presses
            # while no one holds a grab. Acting on them - or counting them into
            # the "did my press arrive" diagnostics - would make "off" a lie in
            # both directions at once.
            return False
        self.pressed += 1
        entry = self.by_keycode.get(int(ev.detail))
        if entry is None:
            return False
        mods, action = entry
        state = int(ev.state) & ~_IGNORED
        if state != mods:
            self.mismatched += 1
            return False
        self.triggered += 1
        self.on_action(action)
        return True

    def describe(self) -> list[str]:
        """Human-readable list of live bindings."""
        out = []
        for keycode, (mods, action) in sorted(
            self.by_keycode.items(), key=lambda kv: kv[1][1]
        ):
            names = []
            for bit, nm in (
                (X.ControlMask, "Ctrl"),
                (X.Mod1Mask, "Alt"),
                (X.Mod4Mask, "Super"),
                (X.ShiftMask, "Shift"),
            ):
                if mods & bit:
                    names.append(nm)
            key = self.xw.d.keycode_to_keysym(keycode, 0)
            label = XK.keysym_to_string(key) or (f"0x{key:x}" if key else str(keycode))
            out.append(f"{'+'.join(names + [label]):24s} {action}")
        return out
