#!/usr/bin/env python3
"""Live drag-detector diagnostics: prints what the detector sees as you drag.

Equivalent to ``python3 -m fancypants probe``. Hold the configured trigger
(Shift by default) and drag a window titlebar; press ``q`` to quit. Use this when
drag-to-zone stops working and you need to know whether the problem is detection,
the layout, or placement.

It reports what happens: START, each highlighted zone, END. When nothing happens it
has nothing to say - for a gesture that produced no zones at all, run
``fancy-pants diagnose-drag``, which names the gate that closed instead.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fancypants.cli import cmd_probe  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(cmd_probe(None))
