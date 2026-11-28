"""Version pinning for GObject introspection imports.

Import ``Gtk``/``Gdk`` from here rather than directly so the required version is
always declared before anything touches them.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")

from gi.repository import Gdk, Gio, GLib, Gtk, Pango, PangoCairo  # noqa: E402,F401

__all__ = ["Gdk", "Gio", "GLib", "Gtk", "Pango", "PangoCairo"]
