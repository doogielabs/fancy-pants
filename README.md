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
| Overlay with zone numbers and highlight | tested: geometry exact, click-through |
| Stack several windows in one zone | works |
| Swap them by dropping with Ctrl held (opt-in per drop) | tested, pixel-exact |
| Keyboard snapping `Super+Alt+1..9` | tested end-to-end through the daemon |
| Send window to next/previous display | works |
| Cycle a window through its zones | works |
| Cycle the windows stacked *inside* one zone (`Super+Alt+]`) | tested |
| Undo a snap (`Super+Alt+U`) | tested |
| Graphical layout editor | works (in use on three displays) |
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

Start it at login once you are happy:

```bash
python3 -m fancyzones autostart install     # writes ~/.config/autostart
python3 -m fancyzones autostart remove
```

## Using it

Hold **Shift** and start dragging any window: the display lights up with your
zones, the one under the cursor highlights, and releasing drops the window into
it. Releasing outside every zone leaves the window where you put it.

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
python3 -m fancyzones set                      # list every setting
python3 -m fancyzones set swap_on_drop always
python3 -m fancyzones set span_tolerance_px 40
```

**Drop on the line between two zones and the window takes both.** While you hover
within 26 px of a shared edge, both zones light up with a thick outline around the
area you will get, so it is visible before you let go. It works for any pair that
actually shares that edge - two columns, two rows, or a small tile beside a big
one - which is how you get a wide window out of a fine grid without designing a
second layout. Tune `settings.span_tolerance_px` (0 turns it off).

Defaults, all changeable in `~/.config/fancy-zones/config.json`:

| Shortcut | Action |
| --- | --- |
| `Super+Alt+1` … `9` | snap the focused window into that zone |
| `Super+Alt+Right` / `Left` | send it to the next / previous display |
| `Super+Alt+C` | cycle it through the zones of its display |
| `Super+Alt+]` / `[` | raise the next / previous window stacked in this zone |
| `Super+Alt+U` | undo the last snap |
| `Super+Alt+Z` | open the layout editor |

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
| `Ctrl+Z` | undo |
| `Enter` | save and quit |

Nothing is written until you save, and the daemon reloads the file on change, so
a save takes effect immediately. By hand works too:

```bash
python3 -m fancyzones monitors          # display keys
python3 -m fancyzones layouts           # layout library
python3 -m fancyzones assign DP-4 "Portrait · Sidebar + 3 rows"
python3 -m fancyzones status
```

### The config file

`~/.config/fancy-zones/config.json`:

```json
{
  "version": 1,
  "settings": {
    "trigger": "shift", "gap": 8, "show_overlay_on_drag": true,
    "zone_spanning": true, "span_tolerance_px": 26,
    "fill_cell_sized": true, "edge_gap": "full",
    "swap_on_drop": "modifier", "swap_modifier": "ctrl", "zone_cycle": true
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
./tools/test_drag.py placement  # exact fit in every zone of every display
./tools/test_drag.py            # everything, including simulated drags
./tools/test_editor.py          # the editor's editing model and save round-trip
./tools/check_overlay.py        # does the overlay paint where it should
python3 -m fancyzones doctor    # environment
python3 -m fancyzones probe     # live detector output; press q to quit
```

`test_drag.py` scenarios: `math`, `placement`, `keyboard`, `drag`, `swap`,
`stack`, `cycle`, `span`. `math`, `placement`, `stack` and `cycle` never touch the
pointer and only move windows they create. `drag`, `swap` and `span` drive a real
drag with the XTEST extension, so they **take over your mouse** for a couple of
seconds; `keyboard` moves whatever window is focused. None of them ever move a
window they did not create.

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
  hotkeys.py     XGrabKey bindings
  editor.py      GTK layout editor
  app.py         daemon: GLib loop over the X connection
tools/
  test_drag.py       live end-to-end tests (simulated drags)
  check_overlay.py   pixel verification of the overlay
  probe_drag.py      live detector diagnostics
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
