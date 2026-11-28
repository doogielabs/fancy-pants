# fancy-zones

FancyZones-style custom window zones for Linux (X11). Hold a modifier, drag a
window, and drop it into a zone you designed - on every monitor independently.

Built for the arrangement it started on: two 2160x3840 portrait panels flanking
a 3840x2160 landscape one, on Linux Mint 22.3 Cinnamon. It talks standard EWMH
and XRandR rather than Muffin internals, so it survives desktop updates and works
on other X11 window managers that implement `_NET_MOVERESIZE_WINDOW`.

## Status

Working and tested against the live display:

| Feature | State |
| --- | --- |
| Drag a window into a zone (Shift held) | tested, pixel-exact |
| Drop on a border to span two zones | tested, pixel-exact |
| Per-monitor custom layouts | works |
| Overlay with zone numbers and highlight | tested: geometry exact; empty input shape, measured by the click probe below |
| Identify a display and preview its zones on the glass | tested: pixels, and real clicks |
| Stack several windows in one zone | works |
| Swap them by dropping with Ctrl held (opt-in per drop) | tested, pixel-exact |
| Keyboard snapping `Super+Alt+1..9` | works - press Alt before Super, see below |
| Send window to next/previous display | works |
| Cycle a window through its zones | works |
| Cycle the windows stacked *inside* one zone (`Super+Alt+]`) | tested |
| Undo a snap (`Super+Alt+U`) | tested |
| Graphical layout editor | works (in use on three displays) |
| Apps that draw their own title bar (Orca Slicer, Discord) | fill the zone exactly |
| Hot-plug / resolution change handling | works (layouts keyed by mode) |

## Install

No build step and no extra packages - it uses what Mint already ships
(`python3-xlib`, `python3-gi` + GTK 3, `pycairo`).

```bash
cd ~/programs/fancy-zones
python3 -m fancyzones doctor        # checks the environment
python3 -m fancyzones seed          # starter layouts for your displays
python3 -m fancyzones run           # start it
```

If `doctor` complains:

```bash
sudo apt install python3-xlib python3-gi gir1.2-gtk-3.0 python3-cairo
```

**X11 only.** On a Wayland session a client cannot move other windows at all.
Check with `echo $XDG_SESSION_TYPE` - yours is `x11`.

Then turn off your WM's own edge tiling, or it will fight you for every drop near
a screen edge or corner:

```bash
python3 -m fancyzones wm-tile off     # status / on also available
```

On Cinnamon that is `org.cinnamon.muffin edge-tiling`, which tiles a window
dropped on an edge into a half or quarter of the work area as part of the same
drop. Both write, so the window ends up wherever the last one landed - corner
drops looking half-placed is the symptom. `doctor` warns while it is still on.
FancyZones replaces this behaviour, which is why it should be off; `wm-tile on`
puts it back.

Make it a normal part of the desktop:

```bash
python3 -m fancyzones install      # launcher, menu entry, icon, autostart
python3 -m fancyzones install status
python3 -m fancyzones install remove
```

This writes four files and nothing else — no pip, no root, no build:

| File | What it does |
| --- | --- |
| `~/.local/bin/fancy-zones` | shell shim that puts this checkout on `PYTHONPATH`, so plain `fancy-zones status` works from any terminal |
| `~/.local/share/applications/fancy-zones.desktop` | menu entry, opens the editor |
| `~/.local/share/icons/hicolor/scalable/apps/fancy-zones.svg` | the icon for it |
| `~/.config/autostart/fancy-zones.desktop` | starts the daemon at login |

The project stays a checkout you can edit and run in place; the shim just points
at it. **Move the directory and re-run `install`** - that is the whole repair.
Both desktop entries call the shim rather than `python3 -m fancyzones`, which
matters: a login session has nothing on its Python path, and an entry written
that way starts fine and does nothing at all.

`autostart install` / `autostart remove` manage just the login entry.

With autostart on, `fancy-zones stop` gets the daemon out of the way without
logging out. Starting a second one is refused outright - two daemons would mean
two overlays, two drag detectors, and a second process that can bind no keys at
all because the first holds them. The lock is an `flock` on
`~/.local/state/fancy-zones/daemon.lock`, released by the kernel even if the
daemon is killed, so a crash can never leave the app unstartable. That directory
also holds `status.json`, the daemon's report on its own shortcuts.

If you would rather have it as a real package, `pyproject.toml` is there:
`pip install --user .` provides the same `fancy-zones` command (GTK still comes
from the distribution - it must, or it would not be the same GTK your desktop is
running).

## Using it

Hold **Shift** and start dragging any window: the display lights up with your
zones, the one under the cursor highlights, and releasing drops the window into
it. Releasing outside every zone leaves the window where you put it.

**Only a window you are actually moving gets claimed.** A drag must be the window
whose own geometry changed - not merely the topmost thing under the cursor - and a
window that appears while the button is held is left alone. That is what stops
tearing a Firefox tab into its own window from dragging whatever happened to be
under the pointer, or fighting the browser for control of the new tab window.

**A torn-off tab still lands in your zone.** Tearing a tab out makes a new window
rather than moving one, and the two browsers do it differently: Chromium creates it
about a quarter of the way into the drag and moves it itself, Firefox waits until you
release. Chromium's window is really moving, so **the zones light up as you drag the
tab** and it drops where you release - we follow it, but never touch it while your
button is down, because the browser is still dragging it. Firefox has nothing to show
(nothing moves until you let go), so its window is placed a moment after release, in
the zone you were over. Either way, spanning works as usual. **No key needs to be
held**, and none should: Chromium cancels its own tab drag the moment the modifier
mask changes mid-flight, so pressing Shift halfway through stops the drag dead. A
torn-off tab never swaps with the zone's occupant - it has no space of its own to
give back.

`fancy-zones set snap_torn_off_tabs always|trigger|off` - `trigger` only places the
window if the drag trigger was held throughout (enough for Firefox), `off` leaves
torn-off tabs exactly where the browser puts them. Dragging the new window's titlebar
afterwards, or `Super+Alt+<n>`, works in every mode.

**Several windows can share one zone.** Dropping onto an occupied zone normally
just stacks the two: both fill the zone and whichever is focused is on top, which
is what you want in a small tile you use for two things at once. To *exchange*
them instead, hold **Ctrl (or whatever `swap_modifier` says) at the moment you
release** - the target gets an amber dashed outline and a ⇄ badge while you hover,
so a swap is never a surprise after the fact. `settings.swap_on_drop` picks the rule:

| Value | Behaviour |
| --- | --- |
| `"modifier"` (default) | stack; swap while `swap_modifier` is held at release |
| `"overlap"` | always stack, never swap |
| `"always"` | always exchange the two windows (FancyZones' behaviour) |

`swap_modifier` is `"shift"`, `"ctrl"`, `"alt"` or `"super"`. Alt is Cinnamon's
window-move button modifier out of the box, so Ctrl is the default here; don't set
it to the same key as `trigger`, or showing the zones would swap on every drop.

A zone holding two or more stacked windows is never swapped: choosing one of them
to move would be arbitrary, which is exactly what made swapping feel random.

Change any of this without a text editor - the running daemon picks it up within
two seconds:

```bash
fancy-zones set                          # list every setting
fancy-zones set swap_on_drop always
fancy-zones set span_tolerance_px 40
fancy-zones set hotkeys.editor '<Super><Alt>z'    # dotted keys reach the dicts
```

(`python3 -m fancyzones ...` is the same thing before `fancy-zones install` puts
the launcher on your PATH. Values go through the same validation the daemon does
on load, so an out-of-range number is clamped and reported rather than stored.)

**Drop on the line between zones and the window takes everything you are touching.**
Within 26 px of a shared edge the zones on both sides light up, with a thick outline
around the area you will get, so it is visible before you let go. Hover where three
or four zones meet - a T or a cross - and all of them are taken, because the pointer
is on more than one line at once. It works for any tiles that actually share an
edge, so a wide window out of a fine grid needs no second layout; the block is
always rectangular, and if it would cover a tile you did not touch, that tile is
lit too - what glows is what you get. Tune `settings.span_tolerance_px` (0 turns it
off).

Defaults, all changeable in `~/.config/fancy-zones/config.json`:

| Shortcut | Action |
| --- | --- |
| `Super+Alt+1` … `9` | snap the focused window into that zone |
| `Super+Alt+Right` / `Left` | send it to the next / previous display |
| `Super+Alt+C` | cycle it through the zones of its display |
| `Super+Alt+]` / `[` | raise the next / previous window stacked in this zone |
| `Super+Alt+U` | undo the last snap |
| `Super+Alt+Z` | open the layout editor |

**Press Alt first.** On Cinnamon these chords only fire if the non-Super modifier
goes down *before* Super. Press Super first and the desktop takes the keyboard for
the rest of the hold, so the chord never reaches us - nothing is refused, nothing is
logged, the key simply does not arrive. Measured with the counters in
`fancy-zones status`, which say how many presses reached the daemon since it started:

```bash
python3 -m fancyzones status | grep -A 1 "key presses"
```

If a press you know you made is not counted, that is what happened. A prefix without
Super in it (`fancy-zones set hotkeys.zone_prefix '<Primary><Alt>'`) sidesteps it; so
does dragging with Shift, which needs no chord at all.

**A window that stops short of its zone.** Apps that draw their own title bar lie
about their size in one of two directions, and both are now handled: Orca Slicer
claims a 32 px titlebar the window manager never drew (the window used to sit a
titlebar *below* the top), Discord asks GTK for a drop shadow painted *inside* its
own window (the visible window used to sit inset by 16 px on the sides and 32 px on
top). A snap now places what you see, not what the client claims, so both fill the
tile exactly. If another app does the same, `fancy-zones doctor` prints what it
believes about the focused window's decoration - see `docs/platform-notes.md`.

**Reaching a window underneath another.** When two or three windows share one
zone, the topmost covers the rest completely and clicking can never get to them.
`Super+Alt+]` walks that group in the WM's own stacking order - each press brings
the next one forward - and `[` steps back. It works out the group from geometry
(which windows are actually filling that zone), so it still works after a daemon
restart, and it does nothing when the focused window is alone in its zone. Turn it
off with:

```bash
python3 -m fancyzones set zone_cycle false     # frees both keys
```

Set `settings.trigger` to `"ctrl"`, `"alt"`, `"super"` or `"none"` (zones appear
on every drag, no modifier) to taste.

## Designing layouts

```bash
python3 -m fancyzones editor
```

One tab per display. Drag on empty space to draw a zone, drag a body to move it,
drag an edge or corner to resize. Edges snap to halves, thirds and each other.

| Key | Action |
| --- | --- |
| `Delete` / `Ctrl+D` | delete / duplicate the selection |
| `Ctrl+A` | select all |
| `X` | split each selected zone in two |
| `R` / `C` | arrange the selection as equal rows / columns |
| arrows / `Shift`+arrows | nudge 1 % / 5 % |
| `=` / `-` | grow / shrink the selection |
| `G` | toggle the gap |
| `I` | name every display, on the display itself, with its zones |
| `Ctrl+Z` | undo |
| `Enter` | save and quit |

**Which screen is DP-4?** The tab says so; the panel in front of you does not, and
with three displays and a profile each, guessing wastes a minute. **Identify** (bottom
right) flashes on the display you are editing: its connector name, size and position,
the profile assigned to it - and the zones themselves, drawn in the same colours and
with the same numbers a drag shows. **Identify all** does every display at once. The
grid comes from the canvas rather than the config file, so unsaved edits are previewed
exactly as they would snap; press `I` for the same thing from the keyboard. Click the
chip to dismiss it, or wait three seconds.

The flash covers the whole display but takes input only where the chip is, so the
desktop underneath stays clickable while it shows - verified by
`./tools/check_click_through.py`, which clicks a zone and checks the window below got
it. The same thing from a terminal:

```bash
python3 -m fancyzones identify            # every display
python3 -m fancyzones identify DP-0       # just one
python3 -m fancyzones identify --seconds 6
```

Nothing is written until you save, and the daemon reloads the file on change, so
a save takes effect immediately. By hand works too:

```bash
python3 -m fancyzones monitors          # display keys
python3 -m fancyzones layouts           # layout library
python3 -m fancyzones assign DP-4 "Portrait · Sidebar + 3 rows"
python3 -m fancyzones status
```

### The Settings tab

The last tab in the editor holds everything that is not a zone shape, so
`config.json` never has to be opened by hand:

- **Dropping a window** — stack / swap-with-modifier / always-swap, the modifier
  itself, and the stack-cycling toggle.
- **Zones and overlay** — drag trigger, numbers, dimming, border spanning and its
  tolerance, terminal cell-filling, and how thick the frame of desktop around the
  grid is.
- **Keyboard shortcuts** — every binding, including the `1`–`9` prefix. Click one
  and press the new combination; `Esc` cancels, `↺` restores that one default.
- **Restore defaults** — behaviour only, shortcuts only, or everything (asked
  first). Zone layouts are never touched by these.

Two things worth knowing about recording:

- A combination that is *already grabbed* will not reach the recorder — the key
  is delivered to whoever owns it instead. That includes bindings this app itself
  holds, so you cannot re-record a shortcut to its own current value; pick a
  different combination. Anything else that owns it shows up as a refusal after
  you save.
- **Apply** writes and keeps the window open; **Save** writes and closes. Either
  way a running daemon reloads within two seconds, and the grey line under the
  shortcuts tells you what it made of them - `daemon: every binding is live`, or
  which ones it could not install and why. That report is
  `~/.local/state/fancy-zones/status.json`; X has no way to ask who holds a
  keyboard grab, so the daemon says so itself rather than the editor guessing.
  `fancy-zones doctor` prints the same thing.

One report deserves an explanation: **"partly bound: n of 4 lock-key variants are
taken elsewhere"**. Every shortcut is grabbed four times - plain, Caps Lock, Num
Lock, and both - so a lit lock key does not silently disable it. If another
program holds only the plain combination, the other three still install, and the
shortcut then works except in that one keyboard state. Better a warning you can
act on than a binding that quietly depends on Caps Lock.

### The config file

`~/.config/fancy-zones/config.json`:

```json
{
  "version": 1,
  "settings": {
    "trigger": "shift", "gap": 8, "show_overlay_on_drag": true,
    "zone_spanning": true, "span_tolerance_px": 26,
    "fill_cell_sized": true, "edge_gap": "full",
    "swap_on_drop": "modifier", "swap_modifier": "ctrl", "zone_cycle": true,
    "snap_torn_off_tabs": "always"
  },
  "layouts": {
    "Portrait · Sidebar + 3 rows": {
      "gap": 8, "margin": 0, "workarea_only": true,
      "zones": [
        { "x": 0.00, "y": 0.00, "w": 0.28, "h": 1.00, "name": "Sidebar" },
        { "x": 0.28, "y": 0.00, "w": 0.72, "h": 0.34 }
      ]
    }
  },
  "monitors": { "DP-4|2160x3840": "Portrait · Sidebar + 3 rows" }
}
```

Zones are **fractions of the work area**, not pixels, so rotating a monitor or
changing its resolution keeps the layout sensible instead of stretching it. The
monitor key embeds the current mode (`DP-4|2160x3840`), so a rotated display
gets its own layout and rotating back restores the old one. `gap` separates
neighbouring zones; `margin` insets everything from the display edge;
`workarea_only` keeps zones clear of panels.

`edge_gap` controls the frame of desktop around the whole grid. `"full"` (the
default) makes it as thick as the seam between two zones, so the strip above the
panel reads the same as the strip between windows; `"half"` insets the outer edge
by half a gap instead, which is what FancyZones does.

Terminals are sized in character cells, so a zone height of 1048 gets floored to
a whole number of rows and cannot land on the zone edge. With `fill_cell_sized`
(on) fancy-zones asks for the row count nearest the zone, which here overshoots
into the frame by 6 px rather than falling 11 px short of it - a terminal is
therefore ~2 px from the panel where other windows are 8 px. Set
`fill_cell_sized: false` to prefer never coming closer than the frame, at the cost
of a wider strip below those windows.

## Testing

```bash
./tools/test_geometry.py        # spanning rules - pure maths, no display needed
./tools/test_xwin.py            # what a window's decoration really is - no display
./tools/test_watcher.py         # which window a drag belongs to - no display
./tools/test_drag.py placement  # exact fit in every zone of every display
./tools/test_drag.py            # everything, including simulated drags
./tools/test_editor.py          # editing model, save round-trip, Settings tab
./tools/test_install.py         # installs into a throwaway HOME and runs it
./tools/check_overlay.py        # does the overlay paint where it should
./tools/check_identify.py       # do the chips paint, and every zone land on its rect
./tools/check_click_through.py  # does a flash leave the desktop clickable? moves your
                                # pointer for a few seconds; nothing else is clicked
python3 -m fancyzones doctor    # environment
python3 -m fancyzones probe     # live detector output; press q to quit
./tools/probe_events.py         # what X really sends on move / restack / map
./tools/trace_drag.py           # timeline of button, moves and new windows - reads
                                # the gestures, never acts on them
```

`test_drag.py` scenarios: `math`, `placement`, `keyboard`, `drag`, `swap`,
`stack`, `cycle`, `span`, `status`. `math`, `placement`, `stack`, `cycle` and
`status` never touch the pointer and only move windows they create. `drag`, `swap`
and `span` drive a real drag with the XTEST extension, so they **take over your
mouse** for a couple of seconds; `keyboard` moves whatever window is focused. None
of them ever move a window they did not create - and `status`, which needs a second
client to own a shortcut, grabs `<Super>F12` on its own connection and gives it
back.

## How it works

X11 gives a client no way to watch another client's drag - while the WM moves a
window it holds an active pointer grab. The detector therefore infers a drag from
three corroborating signals: button 1 logically down (`QueryPointer` reports it
even during a grab), a frame window that moved within the last 200 ms
(`ConfigureNotify` via `SubstructureNotifyMask` on root), and the pointer being
inside that window's decoration. See `fancyzones/watcher.py`.

Placement is the fiddly part: Muffin positions by **frame** but sizes by
**client**, adds invisible resize borders beyond `_NET_FRAME_EXTENTS`, applies
moves asynchronously, and refuses EWMH moves outright for windows it decorates
without reparenting. `XWin.move_resize` tries each interpretation, keeps the one
that reproduces the requested *visible* rectangle, falls back to configuring the
frame, and remembers which route worked per window. It then measures the result
and corrects the residual: a WM's idea of the frame rarely agrees pixel-for-pixel
with the decoration it reports - Muffin puts the client 40 px inside a frame
whose `_NET_FRAME_EXTENTS` claims 32 - so even an accepted request can land a
window a few pixels low. Full details in
[docs/platform-notes.md](docs/platform-notes.md).

Spanning is deliberately not stored as a zone: the window just fills the bounding
box of the pair, and both indices are remembered, so the occupant can be found
from either side and undo works as usual.

## Layout

```
fancyzones/
  geometry.py    Rect and zone fractions - all the coordinate maths
  config.py      settings, layout library, on-disk format
  defaults.py    stock layouts and first-run seeding
  display.py     monitor discovery (Gdk/RandR)
  xwin.py        EWMH/X11: enumerate, measure, move windows
  watcher.py     drag detection state machine
  overlay.py     per-display override-redirect overlay painting
  engine.py      zone resolution, snapping, swap, undo, hotkey actions
  hotkeys.py     XGrabKey bindings, and what actually installed
  editor.py      GTK layout editor (one tab per display)
  settingspage.py  the editor's Settings tab: behaviour, key recorder, defaults
  installer.py   launcher, menu entry, icon and autostart files
  app.py         daemon: GLib loop over the X connection
tools/
  test_drag.py       live end-to-end tests (simulated drags)
  test_watcher.py    which window a drag is attributed to - no display needed
  test_editor.py     editing model + Settings tab, headless
  test_install.py    installs into a temp HOME and runs the launcher
  check_overlay.py   pixel verification of the overlay
  probe_drag.py      live detector diagnostics
  probe_events.py    raw X structure events for move / restack / map
  trace_drag.py      what a gesture really moves - button, moves, new windows
docs/platform-notes.md   everything learned about Muffin's quirks
```

## Known limitations

* X11 only, as above.
* Zones are rectangles. FancyZones' diagonal/split layouts are not modelled.
* A window dragged onto a zone on another display follows the pointer across
  displays (like FancyZones), but per-monitor *stacking* rules ("zone 3 always
  sits above zone 1") are not implemented.
* The editor has not been driven by a human yet - report anything odd.
* Fullscreen games and windows that override their own placement can refuse to
  be snapped; the daemon reports that as `False` rather than forcing it.
