# Platform notes: X11 + Cinnamon/Muffin 6.6

Hard-won behaviour of this stack, recorded so nobody re-derives it (or crashes
the compositor again). Verified on Linux Mint 22.3, Cinnamon 6.6.9, Muffin 6.6.3.

## Never do this

* **Do not map or destroy the Composite overlay window**
  (`XCompositeGetOverlayWindow`). It belongs to the compositor. A probe that
  mapped it and then destroyed it took Cinnamon down with it:

  ```
  muffin-WARNING: STACK_OP_REMOVE: window 0x228 not in stack
  Gdk-WARNING: cinnamon received an X Window System error ... BadWindow
               (request_code 138 (XFIXES) minor_code 21)
  ```

  There is no safe way for a client to use it. Verify on-screen rendering with
  `gnome-screenshot` instead (`tools/check_overlay.py` does exactly that).
* Do not configure windows with negative or enormous sizes while probing; clamp
  first. A bad fallback once flung a window to `(1080, 0)` and worse is possible.
* Do not move the user's real windows in tests. Tests create their own windows
  and destroy them.

## Moving windows

* `_NET_MOVERESIZE_WINDOW`: **the ClientMessage's `window` field must be the
  target client**, even though the SendEvent *destination* is the root window.
  Set both to root and the WM silently ignores you. This cost hours.
* Muffin treats the coordinates as the **frame** position but sizes the
  **client**. So placing a window so its visible bounds fill a zone means
  requesting `height = zone.h - top_extent`.
* The request is **asynchronous**: the WM applies it on its own main loop. Poll
  for the result (`XWin.await_rect`) instead of reading geometry once after the
  flush.
* Muffin **refuses** `_NET_MOVERESIZE_WINDOW` entirely for windows it decorates
  without reparenting (they are direct children of root yet report
  `_NET_FRAME_EXTENTS`). `wmctrl -e` fails on these too. Direct
  `XConfigureWindow` works, with the client placed at
  `(target.x + left, target.y + top)` and sized `target - decoration`.
* **A request the WM accepts can still be a few pixels wrong.** Muffin places the
  client 40 px inside its frame while `_NET_FRAME_EXTENTS` claims 32, so asking
  for a zone and believing the reply leaves the window ~8 px low. Never treat an
  accepted request as done: measure the resulting *visible* rect and re-request
  shifted by the observed error (`XWin._settle`). That is what removed the
  "occasionally slightly off" behaviour, and it converges in one correction.
* **Verify position strictly and size permissively.** Applications that lay out
  on a grid - a terminal on its character cell, advertising `PResizeInc` 8x17 -
  resize *themselves* to a cell multiple after the WM places them, so the exact
  size asked for is unreachable. If the check demands it, every snap "fails", the
  retry sends its alternative interpretation of the coordinates, and the window
  ends up wherever the last of those landed: a titlebar too high. Compare size
  with `XWin.size_tolerance()` (one increment) and only compensate size when the
  window has no increments at all.
* **Don't just tolerate that rounding - pre-empt it.** Handing gnome-terminal a
  client height of 1020 makes it floor to 57 rows (1005) and leaves a visible
  strip of desktop above the panel. Handing it `base + ceil(...)` = 1022 gives 58
  rows with nothing left to round, and the window fills the zone, overfilling its
  4 px inset by 2 px and still stopping short of the work-area edge. That is
  `Engine.fit_size`: it picks the achievable size nearest the zone, capped so it
  never covers the panel or the neighbouring zone (`settings.fill_cell_sized`).
  Measured on this desktop: gap 15px -> overfill 2px.
* After a drag release, Muffin applies its own trailing configure. Snapping
  immediately gets clobbered, so the engine waits ~70 ms, snaps, then re-asserts
  once at ~180 ms (`Engine._apply_drop` / `_reassert`).
* **Muffin tiles edge drops itself** (`org.cinnamon.muffin edge-tiling`, on by
  default): drop a window on a screen edge or corner and the WM resizes it to a
  half or quarter of the work area, in the same gesture. Two writers, one window
  - the result depends on who wrote last, which looks like "corner drops come out
  half-placed". Turn it off (`fancy-pants wm-tile off`); the tell-tale is a window
  sitting at the raw work-area edge (x=2160) rather than the zone inset (x=2164).
* **Several windows may legitimately occupy one zone** - stacked, whichever is
  focused on top. A swap therefore needs an *unambiguous* occupant: with two or
  more claiming the zone, `window_in_zones()` returns nothing rather than picking
  the first match in placement-dict order. Doing that was a real bug - it decided
  which window got yanked out by hash order, so the user watched an untouched
  window fly to the drop's origin "occasionally", with nothing on screen to say why.
* **A setting that changes type keeps behaving like the old one.** `swap_on_drop`
  went from `bool` to `"overlap" | "alt" | "always"`, and every drop still swapped,
  because `if not cfg.settings.swap_on_drop` is false for the *string* `"overlap"`.
  Two rules follow: migrate old JSON in `Settings.from_json` (a stored `true` means
  `"always"`), and translate mode -> do-or-don't in exactly one place per caller -
  `Engine.swap_wanted(drag)` for drops, `snap_zones(swap=None)` resolving to
  `"always"` only for keyboard paths, which have no modifier state to consult.
* **Read modifiers on every motion tick, not at release.** During a drag Muffin
  holds an active pointer grab, so the ButtonRelease never reaches us; the state
  that decides stack-vs-swap is the mask from the last `QueryPointer` before the
  button went up (`Watcher.tick` -> `Drag.mods`, judged by `Engine.swap_wanted`).
* Which key means "swap" is `settings.swap_modifier`, not a constant. Alt was the
  obvious choice and a poor default *on this desktop*: Cinnamon's
  `mouse-button-modifier` is `<Alt>`, so Alt+button already drives the WM's own
  move gesture. It also must not equal `settings.trigger`, or holding the trigger
  to show zones would swap on every drop (`status` warns when they collide).
* Because a swap moves a window the user is *not* holding, the decision is shown
  before release: the overlay draws an amber dashed outline and a `⇄` badge over
  the target whenever releasing right now would exchange windows.

* **`_NET_ACTIVE_WINDOW` follows the same rule as `_NET_MOVERESIZE_WINDOW`**: the
  ClientMessage's `window` field must be the **target client**, even though the
  SendEvent destination is root. Sent with `window = root`, Muffin ignores it - no
  error, no focus change, no restack. That hid for a long time because a freshly
  mapped window is already the active one, so the only caller appeared to work; it
  started to matter as soon as something had to raise a window that was *not*
  already on top. The source indication (1 user / 2 page select) makes no
  difference to whether the request is honoured.
* `_NET_CLIENT_LIST_STACKING` (what `XWin.client_list()` reads) is bottom-to-top,
  and it does update when a window is activated correctly - zone cycling walks
  that order, so it relies on both halves of the note above.
* **Window ids are recycled, and so are WM frames - they can come back as a pair.**
  A placement remembered for a closed window can be picked up by an unrelated client
  within milliseconds, long before the maintenance sweep notices, and then that window's
  first snap would "undo" to a dead window's geometry or it would be mistaken for a zone
  occupant. `Placement.frame` records the frame we placed it in, and `_placement_of()`
  drops the memory when the frame no longer matches - which was believed to be proof,
  because a frame dies with its client. It is not proof: Muffin frees frame windows into
  the same X id pool, and the drag suite measured a new test window inheriting **both**
  the client id and the frame id of a window destroyed earlier in the same run, so undo
  restored a geometry that window had never had (`(2240,1405,700,500)` for one created
  at `(2280,1445,900,600)`). Two matching ids are a coincidence; a window sitting
  somewhere else is evidence. So a carried-forward "before the snap" geometry, and a
  swap destination taken from a record, additionally require that the window still covers
  most of where that record says we left it - `Placement.where_we_left_it()`, with the
  overlap fraction rather than equality because a WM rounding a terminal to its cell
  leaves it a few pixels off and that is not "the user moved it".

## Geometry

* **Both decoration properties are claims, and they mislead in opposite directions.**
  * ``_NET_FRAME_EXTENTS`` can describe a decoration that **does not exist**. Orca
    Slicer publishes `(0, 0, 32, 0)` while sitting as a **direct child of the root**,
    reparented by nobody: it draws its own title bar inside its client area.
    Believing it placed the window 32 px below the top of every zone - and since the
    same number verifies the placement, the log said "off by 0px" while the user
    watched the gap.
  * ``_GTK_FRAME_EXTENTS`` is a margin GTK paints **inside** the window as its drop
    shadow. Discord sets `16,16,10,32` with no frame at all, so the client is bigger
    than what you see; placing the client on the tile left the visible window inset by
    those margins - it "sits smaller than the zone".

  So `XWin.extents()` checks the parent chain and returns a **signed** number: a WM
  decoration counts only when a frame window exists to paint it, and a client-side
  margin counts negative, so placement overshoots the tile by exactly that much.
  `visible_for()` / `client_for_visible()` are the one pair of inverses doing the
  arithmetic - placement, drop verification and drag hit-testing all derive from them,
  which is why the checks belong there and not at each call site. Verified live: Orca
  went from a 32 px gap to 0 px, Discord from inset 16/10/16/32 to 0 px on all sides.
* **A property read needs its atom interned first** - this app looks atoms up in one
  table built at startup, so reading `_GTK_FRAME_EXTENTS` raised `KeyError` until it
  was added. A stubbed unit test cannot catch that (it serves values by name); the
  live `tools/test_drag.py placement` scenario, which walks every zone of every real
  display, does.
* **Report the claim next to the belief.** Because both properties are unverifiable
  claims, `doctor` lists any window whose `_NET_FRAME_EXTENTS` / `_GTK_FRAME_EXTENTS`
  differ from what it places by (`XWin.decoration_claims()`). "This app sits smaller
  than the tile" is otherwise a bug report with no evidence in it - the snap log says
  `off by 0px` precisely because the same number caused and checked the placement.
* Cinnamon's frames are bigger than their client by the decoration **and**
  invisible resize borders: measured `+20 px` wide, `+50 px` tall, with the
  client at offset `(10, 40)` inside the frame while `_NET_FRAME_EXTENTS`
  reports only `(0, 0, 32, 0)`.
* Therefore two rectangles matter:
  * **client rect** - what `XGetGeometry` sums up the parent chain to;
  * **visible rect** - client expanded by `_NET_FRAME_EXTENTS`; this is what a
    zone should fill, and what hit-tests and comparisons use.
* `Display.translate_coords()` in python-xlib does not behave as named here.
  Root coordinates are computed by walking parents and summing configure
  offsets (`XWin.rect_in_root`).
* `_NET_FRAME_EXTENTS` can contain junk (negative values). Clamp it.
* **Gap bookkeeping at the outer edge is a choice, not a fact.** Insetting every
  zone by half a gap puts a whole gap between neighbours but only half a gap at
  the display edge, so the strip above the panel looks thinner than the seam
  between windows and reads like a missed snap. `settings.edge_gap` selects it:
  `"full"` shrinks the layout area by the other half too (frame == seam),
  `"half"` keeps FancyZones' behaviour. Measured here with gap 8: frame above the
  panel 8px, seam 8px.
* A cell-sized app cannot honour either exactly - see the `fill_cell_sized` note
  under "Moving windows": with a 1048px zone a terminal can stop 11px short or
  overshoot by 6px, so its frame is 19px or 2px. Pick whichever error you prefer;
  there is no third option.
* **A crossing is not "the two nearest borders".** Taking every zone at a point where
  three or four meet looks like a two-line problem, but the border nearest the pointer
  on each axis shares only *one* zone at a cross: that rule hands back three of the
  four, and which three depends on which side of centre you came from. Worse, exactly
  at the crossing the pointer is inside *neither* border's overlap band - it sits in
  the gap where both lines end - so neither test fires there at all. Take crossings
  from the layout's own line work (`_shared_borders`) and gather the zones that reach
  each one.
* Neighbouring zones never touch: a gap separates them and the crossing sits in the
  middle of it, so "reaches this point" needs a reach of about half a gap rather than
  zero. Half the span tolerance covers any gap the pair rule accepts, and stays small
  enough that a zone two tiles away is not swept in.
* A drop fills the **bounding box** of the selected zones, so a tile inside that box
  is covered even when it touches nothing at the crossing - a pinwheel layout does
  exactly this. Grow the group to include such tiles, otherwise the overlay promises
  less than the window delivers.

## Detecting a drag the WM owns

While Muffin moves a window it holds an active pointer grab, so button and motion
events go to the WM, never to us. What still works:

* `ConfigureNotify` for frame **and** client windows, via
  `SubstructureNotifyMask` on root - a move arrives as one of each, so either id
  may be the one that says "this window moved";
* `MapNotify` / `CreateNotify`, also for both ids;
* `QueryPointer`, which keeps reporting the held button even during a grab.

A drag is inferred from three signals agreeing: button 1 logically down, a window's
**geometry** changed within the last ~200 ms, and the topmost window under the
pointer *is* that window. Events arrive with `ev.window` as a python-xlib `Window`
object, not an int.

Measured with `./tools/probe_events.py`, and the reason each rule exists:

* **"A ConfigureNotify arrived" is not "something moved".** Mapping one window on
  this desktop made five unrelated 1x1 windows at `-99,-99` reconfigure themselves
  in the same burst - browsers and Electron apps keep such helpers and twitch them
  constantly. Since the claimed window used to be simply "topmost under the
  pointer", any of that could snap an untouched window into a zone while the user
  was holding a mouse button for some other reason. The mover must now be the
  window being claimed, and a configure whose `x,y,w,h` match the last one seen is
  not a move at all (a restack either arrives unchanged or does not arrive).
* **A window created while the button is held was not grabbed by anyone.** Chromium
  tears a tab out this way: it maps the new window about 260 ms into the drag and
  then moves it itself. Claiming that as a user drag means moving a window the
  application is still dragging, and the two disagree about where it goes. The birth
  time of frame and client versus the moment the button went down settles it.
* **The two major browsers tear tabs out differently, and both have to work.**
  Traced with `./tools/trace_drag.py`:
  *Firefox* moves no managed window at all during the press - only an *unmanaged*
  window (100x100, then a 24x24 badge, then 170x108) follows the cursor, the tab's
  drag image - and maps the new window **after** the release, 537-575 ms later in
  measurement (the frame maps first, the client later, and the birth kept is the
  later of the two). *Chromium* maps it **during** the press, at 1230x1066 already,
  and configures it continuously until release. So "the window must appear after the
  release" works for one browser and fails the other; comparing against the start of
  the press works for both, and the catch window has to be comfortably longer than
  Firefox's half second.
* **A modifier pressed mid-drag cancels Chromium's tab drag.** Measured: holding
  Shift after the drag has started stops the window dead. So a tear-off feature that
  requires the trigger is one that cannot be used in Chromium at all, which is why
  `snap_torn_off_tabs` defaults to no modifier - safety comes from what must also be
  true (a window came into existence during this press and is under the point the
  press ended on), not from a key the user cannot hold.
* **A press that moved nothing can still have been aimed at a zone.** So an idle
  release arms a tear-off - pointer travelled, long enough to be a gesture, released
  over a zone - and the window that then appears under the release point is placed in
  that zone, after `TEAROFF_SETTLE_S` for the application to finish placing it. The
  candidate must have appeared during or after the press; windows with no recorded
  birth time (mapped before the daemon started) can never qualify, so a Shift-dragged
  text selection that produces no window places nothing.
* **A tear-off in flight is followed, not held.** Chromium's window really does move,
  so it can be tracked: the zones light up while the tab travels and the drop happens
  on release, with nothing touching the window while the button is down. That needs
  the trigger test *inside* the candidate check rather than in front of it - gated
  early, a keyless Chromium tear-off never reaches the code that would recognise it,
  which is exactly how it failed first. The cheap guard that keeps ordinary clicks
  from enumerating every window on every tick is a scalar: "has any window appeared
  since this press began".
* **Record the release moment on every path that ends a press.** It is the reference
  for "this window appeared while the button was held", and it was only refreshed on
  idle ticks in the branch where no drag had started. After a real drag ended, the
  next press therefore still believed the previous window had been born during *it*,
  and an ordinary window kept looking like a tear-off - which silently turns off
  swapping for it. The drag-end branch stamps it too.
* **A tab strip is inside the frame rect either way.** Firefox reports
  `_NET_FRAME_EXTENTS` of `(0, 0, 32, 0)` - a real Muffin titlebar - and the tab
  strip sits just below it, inside the client area. Hit-testing a drag uses the
  frame rect, which covers the whole window, so pressing a tab is indistinguishable
  from pressing a titlebar. Nothing to fix there without inventing per-app
  knowledge - which is why the rules above have to be general instead.

## Overlays

* A normal managed toplevel gets gravity-shifted: asking for `y=1325` produced
  `y=1285` (the invisible border). Use `Gtk.WindowType.POPUP`, which is
  override-redirect and lands exactly where asked, then raise it each update.
* `set_no_show_all(True)` also defeats an explicit `show_all()`; call `show()`
  (and `realize()`) explicitly.
* Click-through comes from an empty input shape:
  `window.input_shape_combine_region(cairo.Region())`. Verify with the SHAPE
  extension, kind `ShapeInput` (= 2), expecting zero rectangles.
* **A region, not just empty or full.** The identify flash paints a whole display -
  dim, zones, chip - and must still leave that display usable, so its input shape is
  cut to the chip: `input_shape_combine_region(cairo.Region(cairo.RectangleInt(...)))`
  in window-local coordinates. Measured with `tools/check_click_through.py`, which
  puts a click probe under it and synthesises real clicks: a click on a zone reaches
  the window underneath, that click does not dismiss the flash, and a click on the chip
  dismisses it without reaching through. Removing the shape call fails three of those
  four, so the check is not decoration.
* The flash is shown from the editor or the CLI and never from the daemon mid-drag:
  it is the one overlay able to interact with a pointer grab, and the drag overlay has
  never been exercised against another client's grab.
* **One function draws the grid twice.** `overlay.paint_zones()` and
  `paint_backdrop()` are shared by the drag overlay and the identify preview, so "the
  preview looked nothing like the drop" cannot happen by construction; the zone maths
  is shared too (`geometry.resolve_zones`, which `Engine.zones_px` delegates to). What
  `tools/check_identify.py` then verifies is that each zone's *stroke* lands on the
  resolved rectangle, ±1 px for antialiasing - the failure it catches is a window
  shifted by the invisible border, which chip text cannot reveal because the text moves
  with the window. Shifting the paint by 40 px drops the worst zone to 46-70% of its
  edge samples on these three displays.
* `Gdk.Window.move_resize()` takes 4 arguments here, not 5.
* GTK3 exposes `monitors-changed` on `GdkScreen`, not `GdkDisplay`.
* **Pango pre-centres glyphs inside a fixed-width layout.** With `set_width(700)` and
  `ALIGN_CENTER`, a short line reports `logical.x` ~294 - the offset is already in the
  extents. So centring by moving to `(w - logical.width) / 2` shifts it again, and
  every line drifts right; place the *box* at `(w - inner_w) / 2` instead. The
  alternative failure is not setting a width at all: then `logical.width` is the
  natural text width, a long profile name runs past the chip, and the window clips it -
  on a portrait panel whose chip is narrowest, the third line simply vanished.

## Grabbing keys

* **A chord whose first key is Super never reaches our grab.** Measured against the
  daemon's own bindings with counters in `status.json`: `<Super><Alt>4` pressed with
  Super down first leaves `pressed` at 0 - the event is not refused, it simply never
  arrives - while the same chord with **Alt down first** arrives and snaps. Anything
  taken before that (an active grab by the desktop as soon as Super goes down) leaves
  every other client's passive grab unable to activate for the rest of the hold, and
  X has no query for who holds the keyboard.
  * Consequence for users: the default `<Super><Alt>` prefix fires only if Alt (or
    Ctrl/Shift) goes down before Super. `fancy-pants status` counts presses, so
    "did my keystroke reach us?" is answerable without guessing.
  * It is not fixable from here without grabbing Super itself, which replaces the
    desktop's own binding for it - the last XGrabKey on a key/mod wins. Not worth
    stealing an overview key for; a prefix without Super is the honest alternative.
* **Counters written once are counters that lie.** status.json used to be published at
  startup only, so the press counts answered "did my keypress arrive?" with whatever
  was true before anyone touched the keyboard. They are republished from the
  maintenance tick, and only when a count has moved.

* `XGrabKey` refusal arrives as an **asynchronous BadAccess**, so a `try/except`
  around the call never fires. Install `Display.set_error_handler(fn)` - note it
  takes **two** arguments, `(error, request)` - and inspect what came back after
  a `sync()`. Without this, a binding already owned by Cinnamon fails silently.
* Grabbing the same key from the **same client** is legal and simply replaces the
  grab, so testing "is my binding held?" needs a second connection.
* `keysym_to_keycode()` returns **0** for a keysym your keyboard does not have,
  and keycode 0 means *any key* to `XGrabKey`. Always reject a zero keycode, or
  every keystroke with those modifiers triggers the action.
* Never grab with **no modifiers**: it hides that key from every application. A
  mis-set prefix such as `"none"` would otherwise eat the number row.
* `XK.string_to_keysym("]")` returns **0**: python-xlib only resolves keysym
  *names* (`bracketright`), not characters, unlike `XStringToKeysym`. For Latin-1
  characters the keysym equals the code point, which is what
  `XWin.parse_binding()` falls back to - without it, binding `[`, `,` or `-` in
  `config.json` silently fails to install.
* **Passive grabs are per exact modifier set.** Grabbing `Mod4|Lock` succeeds even
  while another client holds plain `Mod4`, so the four lock-key variants this app
  grabs can be split between clients: the binding installs, but only fires in the
  keyboard states that survived. That is why a refusal is counted rather than
  assumed to be all-or-nothing - `partly bound: 1 of 4` is reported and shown as a
  warning, because "works unless Caps Lock is on" must not be presented as working.
  (Verified in `tools/test_drag.py status`, which grabs the variants from a second
  connection in three different combinations.)
* An **unrecognised `<...>` token invalidates the whole binding** instead of being
  ignored. `<Super><F12>` - writing the key as if it were a modifier, an easy typo
  - would otherwise parse as bare `F12` with Super dropped, and a root grab with no
  modifiers takes that key from every application.

## GTK 3 (the editor)

* **`switch-page` is emitted *before* the notebook changes page.** `get_current_page()`
  inside the handler still returns the tab being left, so anything downstream that
  asks "which tab is showing?" gets the old answer - the Settings tab kept
  reporting the layout status bar for exactly this reason. Track the index from
  the signal's own argument instead (`EditorWindow._page`).
* **`set_no_show_all(True)` makes `show_all()` skip that widget entirely.** So
  `chrome.show_all()` after setting the flag does nothing, and a toolbar hidden on
  one tab can never come back. Show the subtree once *before* setting the flag,
  then use `show()` / `hide()`.
* **Gdk's `SUPER_MASK` is `1<<26`, not X's Mod4 (`1<<13`) and not Gdk's own
  `MOD4_MASK` (`1<<21`).** GTK normalises the X state into its own bits, so
  comparing a recorded event against Mod4 silently loses Super and stores `<Alt>`.
  Shift, Control and Mod1 do match X bit-for-bit, which is what makes the
  difference easy to miss.
* **PyGObject has no `g_object_set_data()`** - `widget.set_data(...)` raises
  `RuntimeError: Data access methods are unsupported`. A plain Python attribute on
  the widget is the idiom.
* A key recorder needs the window's own shortcuts out of the way: a toplevel's
  `key-press-event` runs *before* propagation reaches the focused widget, so
  returning `True` there would swallow every keystroke the recorder is waiting
  for. Ask the recorder whether it is capturing and return `False`.

## Desktop integration

* **A `.desktop` `Exec=` line cannot find a Python package on its own.** A login
  session has no `PYTHONPATH` and no idea where a checkout lives, so
  `Exec=/usr/bin/env python3 -m fancypants run` launches something that exits
  immediately - silently, with no notification, and the only symptom is that
  nothing ever snaps. Point both the menu entry and the autostart entry at a
  generated shim that exports `PYTHONPATH` itself (`installer.py`).
* **Test that path the way logind will run it**: `env -i ~/.local/bin/fancy-pants
  --help`. Inheriting the test runner's environment proves nothing;
  `tools/test_install.py` runs the launcher with `env -i` for exactly that reason.

## Traps that bit the test harness

* `Gtk.main_iteration()` **blocks** when the queue is empty. Drain with
  `while Gtk.events_pending(): Gtk.main_iteration_do(False)`.
* `Xlib.Xatom` has no `UTF8_STRING` on this build; intern it.
* python-xlib has no `Display.keysym_to_string`; use `Xlib.XK.keysym_to_string`.
* `gnome-screenshot` on Cinnamon falls back to grabbing the root window
  (Cinnamon does not implement GNOME Shell's screenshot D-Bus API), so ordinary
  application windows are absent from captures. Pixel tests must account for
  that; take two baselines to also exclude live content such as video.
* **A baseline pair is not enough when the wallpaper animates.** This desktop runs a
  moving aurora, and "nothing changed outside the widget" failed on it: a band above
  the chip had drifted between the first baseline and the flash frame even though
  nothing of ours was painted there. Take a fourth frame *after* the widget is gone
  and set the bar by the observed drift (`B→D` spans roughly the flash) instead of by
  zero - `tools/check_identify.py`. Better still, test regions the animation cannot
  reach: inside an opaque fill, ask whether the pixel still has the colour that was
  painted rather than whether it changed.
* **`_rgb()` returns 0..1 floats; screenshots are 0..255.** Comparing the two made
  every fill pixel of a chip look like stray text - 186/186 "foreign" pixels in a band
  that was visibly empty. Scale before comparing, and let the measured blend set the
  tolerance: 0.94 alpha over a bright wallpaper moves a fill pixel ~20 summed channels,
  while near-white glyphs land some 600 away.
* **A mutation test is the only proof a pixel test works.** The first version of the
  overflow check passed against deliberately broken code, because it compared the chip's
  own opaque fill against a desktop baseline - which differs everywhere by definition,
  or matched nothing, depending on the bug. Break the code on purpose and watch the
  check fail, per display: unconstrained text registered 10-98% stray pixels on the
  landscape panel and none on the portrait ones, so a single-display test would have
  missed it.
* **`select()` on an X connection fd can report nothing while events sit queued.**
  python-xlib reads whole buffers into its own queue, so a tool that waits with
  `select([conn.fileno()])` and then `next_event()` silently drops whatever arrived
  during an earlier round-trip - this produced "0 press(es) reached the root window"
  against presses that were demonstrably delivered. Drain with `pending_events()`,
  which is also the only way to see events without blocking.
* **Cinnamon's desktop window covers every monitor.** An override-redirect probe used
  to catch clicks for a click-through test lands *underneath it*, so every click reads
  "eaten" and the thing under test looks broken when the harness is. Raise the probe
  (`configure(stack_mode=X.Above)`), and confirm with `query_pointer().child` that the
  pointer really is over it before believing a result - `tools/check_click_through.py`.
* XTEST's kwargs are `event_type, detail, time, root, x, y` - there is no `rootX`,
  and `query_pointer().child` / `event.window` are `Window` objects, not ints.
* `pkill -f fancypants` kills the shell running it, because the pattern matches
  the shell's own command line. Use a bracketed pattern or kill by PID.
* **A scripted titlebar drag sometimes never ends.** XTEST warps and a button press
  look like a gesture to Muffin, but the WM's grab means detection infers the drag from
  configure traffic, and a full drag can produce only two or four events in 900 ms.
  `test_swap_by_drag` intermittently reaches no drop at all - the window is left where
  the pointer stopped, which reads as "swapping is broken" when the gesture never
  finished. It is therefore run by name, not in the default set, and the swap contract
  is tested separately by asking `snap_zones(swap=True)` directly: no pointer, no
  timing, no excuse.
* **Two watchers on one desktop fight, and the other one wins.** A daemon started at
  login applies *its* settings to real windows while a test scenario drags the same
  windows under *its* settings. If a scenario's expectations involve drops, stop the
  daemon first (`fancy-pants stop`) - or accept that whichever process moved the window
  last is the one whose rules you just measured.
* **A bare move that only shifts a window a few pixels inside its own footprint
  can land transformed.** Measured against Muffin: nudging a window that already
  fills a zone by +25/+20 came back 17 px left and a titlebar off - identically
  through `_NET_MOVERESIZE_WINDOW` and through a raw client configure - while
  every zone-to-zone snap and every size-changing move (including the reflow's)
  landed to the pixel. Production never issues such a move: snaps go zone to
  zone, and the identity-swap guard skips the one case that would have been a
  no-op exchange. So this is a harness trap, not a product bug - but a test that
  needs an occupant *displaced* from its zone should observe the decision
  through the log (or displace with a real move to another zone), never by
  re-moving the window onto its own footprint.
* **A capture-based check must set the logger level.** Nothing calls
  `basicConfig` in a test process, so the root logger sits at WARNING and an
  INFO line never becomes a record - a handler attached to a module logger sees
  an empty list whether the code ran or not. The identity-swap check passed
  under mutation exactly this way until it asserted the guard's own skip line
  at DEBUG level: absence of a line proves nothing when every line is absent.
* **At login the panel does not exist yet - for anyone.** An autostarted daemon reads
  the work area seconds before Cinnamon's panel reserves its strut, so `Gdk` hands back
  `work == geom` and every bottom-row zone is a panel-height too tall. Muffin does not
  clamp such drops either, because its strut accounting is not settled yet either: the
  windows really do end up under the panel, and the panel then covers them. The key
  (`name|WxH`) does not change when the strut appears, so a cache compared by key
  alone keeps the stale read for the whole session - which is exactly what happened
  on the first boot after release. `refresh_monitors()` compares geometry and work
  area, and `reflow_workarea()` moves windows that sit where the *stale* zones put
  them (matched with the stacking tolerance, once per change); `test_drag.py
  workarea` reproduces it without rebooting. Note that Muffin clamps a drop onto a
  strut it already knows about, so the test's precondition is "at the stale rect or
  clamped from it", not literally below the panel - and the tolerance must be at
  least the strut height for the reflow to recognise its own handiwork.
