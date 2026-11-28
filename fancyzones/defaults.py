"""Stock layouts and first-run seeding.

The stock set is biased toward the two-portrait-plus-one-landscape arrangement
this project started from, but they are plain JSON in the config file - add your
own with the editor (``fancy-zones editor``) or by hand.
"""

from __future__ import annotations

from .config import Config, Layout
from .display import Monitor
from .geometry import ZoneFrac, grid


def Z(x: float, y: float, w: float, h: float, name: str = "") -> ZoneFrac:
    return ZoneFrac(x, y, w, h, name)


# -- portrait (tall) --------------------------------------------------------
PORTRAIT_TEMPLATES: dict[str, list[ZoneFrac]] = {
    "Portrait · 2 x 3 grid": grid(2, 3),
    "Portrait · Top half + 2 below": [
        Z(0, 0, 1, 0.5, "Top"),
        Z(0, 0.5, 0.5, 0.5, "Bottom left"),
        Z(0.5, 0.5, 0.5, 0.5, "Bottom right"),
    ],
    "Portrait · Sidebar + 3 rows": [
        Z(0, 0, 0.28, 1, "Sidebar"),
        Z(0.28, 0, 0.72, 0.34, "Main top"),
        Z(0.28, 0.34, 0.72, 0.33, "Main middle"),
        Z(0.28, 0.67, 0.72, 0.33, "Main bottom"),
    ],
    "Portrait · 4 rows": grid(1, 4),
    "Portrait · Halves": [Z(0, 0, 1, 0.5, "Top"), Z(0, 0.5, 1, 0.5, "Bottom")],
}

# -- landscape (wide) -------------------------------------------------------
LANDSCAPE_TEMPLATES: dict[str, list[ZoneFrac]] = {
    "Landscape · 3 x 2 grid": grid(3, 2),
    "Landscape · Center focus + sides": [
        Z(0, 0, 0.25, 1, "Left"),
        Z(0.25, 0, 0.5, 1, "Center"),
        Z(0.75, 0, 0.25, 1, "Right"),
    ],
    "Landscape · Left large + right stack": [
        Z(0, 0, 0.66, 1, "Main"),
        Z(0.66, 0, 0.34, 0.34, "Stack top"),
        Z(0.66, 0.34, 0.34, 0.33, "Stack middle"),
        Z(0.66, 0.67, 0.34, 0.33, "Stack bottom"),
    ],
    "Landscape · Halves": [Z(0, 0, 0.5, 1, "Left"), Z(0.5, 0, 0.5, 1, "Right")],
    "Landscape · 2 x 2 grid": grid(2, 2),
}


def templates() -> dict[str, list[ZoneFrac]]:
    out = dict(PORTRAIT_TEMPLATES)
    out.update(LANDSCAPE_TEMPLATES)
    return out


def default_template_for(monitor: Monitor) -> str:
    return (
        "Portrait · 2 x 3 grid" if monitor.portrait else "Landscape · 3 x 2 grid"
    )


def seed(cfg: Config, monitors: list[Monitor]) -> bool:
    """Add stock layouts and fill in any monitor with no assignment yet.

    Returns True if anything changed (caller should save).
    """
    changed = False
    for name, zones in templates().items():
        if name not in cfg.layouts:
            cfg.layouts[name] = Layout(
                name=name,
                zones=list(zones),
                gap=cfg.settings.gap,
                margin=cfg.settings.margin,
                note="stock layout",
            )
            changed = True
    for mon in monitors:
        if mon.key not in cfg.monitors:
            base = default_template_for(mon)
            target = f"{base} ({mon.name})"
            # Give each display its own copy so tuning one does not move the
            # others; fall back to the shared stock layout if it already exists.
            if target in cfg.layouts:
                cfg.monitors[mon.key] = target
            else:
                lay = Layout(
                    name=target,
                    zones=list(cfg.layouts[base].zones),
                    gap=cfg.settings.gap,
                    margin=cfg.settings.margin,
                    note=f"created for {mon.label}",
                )
                cfg.layouts[target] = lay
                cfg.monitors[mon.key] = target
                changed = True
    return changed
