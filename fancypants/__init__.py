"""fancy-pants: FancyZones-style custom window zones for X11 desktops.

Named for the way it behaves rather than what it does: it puts your windows in
the outfits you drew for them. (It was ``fancy-zones`` until 0.5.0 - two words
away from Microsoft's PowerToys feature, which is a bad thing to be next to in a
search result. The config directory moves itself; see
:func:`fancypants.config.migrate_legacy_dirs`.)
"""

__version__ = "0.5.0"

#: One source for the name everything user-visible is built from: the config and
#: state directories, the console script the desktop files call, the launcher shim,
#: the icon and ``WM_CLASS``. It has to be a valid Python identifier-free string
#: here and match :mod:`fancypants.cli`'s ``--version`` output, so it lives where
#: both can import it rather than being repeated in five modules.
APP_ID = "fancy-pants"

#: The name a human reads: window titles, the menu entry, `GLib`'s application name.
#: Separate from :data:`APP_ID` because one is typed and the other is printed, and
#: because "Fancy Pants" with a space is not something to put in a path.
APP_NAME = "Fancy Pants"

#: What the app was called before the rename, kept so old installs can be found
#: and moved instead of silently abandoned.
LEGACY_APP_ID = "fancy-zones"
