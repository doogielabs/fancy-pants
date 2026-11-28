#!/usr/bin/env python3
"""Generate the installed icon set from the source artwork.

    ./tools/make_icons.py --source ~/artwork/icon.png
    ./tools/make_icons.py --source ~/artwork/icon.png --square
    ./tools/make_icons.py --source ~/artwork/icon.png --radius 0.10

The source is one large square (the current one is 1254x1254) and is deliberately **not**
in the repository: at 1.8 MB it outweighs everything else here combined, while what the
app needs is the set of pre-scaled PNGs under
``icons/hicolor/<N>x<N>/apps/fancy-pants.png``, which is committed. Pre-scaled rather
than scaled on install because a stock Mint has no Pillow - :mod:`fancypants.installer`
can only copy files - so whoever changes the artwork runs this and commits the result.

Sizes follow the icon-theme spec's standard buckets. Panels ask for 22-24 px, the
menu 48, alt-tab and task lists 32-64, and something large is worth having for the
"show in folder"/about-dialog case; a 1254 px original downscaled by GTK to 24 px is
a blurry mush, which is why the small sizes are generated with a high-quality
resample rather than left to the desktop.

Corner treatment is decided by the artwork. If the four corners are already
see-through, the source has a shape of its own and is left alone - rounding it again
just clips the drawing. An opaque square gets a squircle, because a hard black tile in
a light panel looks wrong next to everything else, at a radius that is a fraction of
each size, drawn at four times the target and reduced so the curve is antialiased
instead of stair-stepped. ``--square`` skips all of it; ``--radius`` forces it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw
except ImportError:
    sys.exit("needs Pillow (the tools extra):  python3 -m pip install pillow")

ROOT = Path(__file__).resolve().parent.parent
#: The artwork lives beside the checkout but outside git - see the module docstring.
DEFAULT_SOURCE = ROOT / "icon.png"
OUT_DIR = ROOT / "icons"
SIZES = (16, 24, 32, 48, 64, 96, 128, 256, 512)
SSAA = 4                      # supersample factor for the corner mask


def rounded(im: Image.Image, fraction: float) -> Image.Image:
    """Return ``im`` with its corners cut to transparent, radius = fraction * size."""
    w, h = im.size
    radius = max(2, int(round(min(w, h) * fraction)))
    big = Image.new("L", (w * SSAA, h * SSAA), 0)
    draw = ImageDraw.Draw(big)
    draw.rounded_rectangle((0, 0, w * SSAA - 1, h * SSAA - 1),
                           radius=radius * SSAA, fill=255)
    mask = big.resize((w, h), Image.LANCZOS)
    out = im.convert("RGBA")
    # Darker, not replace: artwork that arrives with its own transparency (a cut-out
    # character, a soft-edged logo) keeps it. putalpha() would paint opaque wherever
    # this mask is 255 and resurrect the background we were trying to cut away.
    alpha = ImageChops.darker(out.getchannel("A"), mask)
    out.putalpha(alpha)
    return out


def corners_transparent(im: Image.Image, threshold: int = 32) -> bool:
    """True when all four corners are already see-through.

    Such artwork has a shape of its own - usually a rounder one than any radius we'd
    pick - so rounding it again only clips the drawing.
    """
    w, h = im.size
    a = im.getchannel("A")
    return all(a.getpixel(p) < threshold
               for p in ((1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2)))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    ap.add_argument("--out", type=Path, default=OUT_DIR)
    ap.add_argument("--square", action="store_true",
                    help="no rounded corners, no transparency")
    ap.add_argument("--radius", type=float, default=0.18,
                    help="corner radius as a fraction of the icon size (default 0.18)")
    args = ap.parse_args()

    if not args.source.is_file():
        sys.exit(f"no source artwork at {args.source}\n"
                 "The large PNG is kept out of the repository - it is most of the "
                 "project's weight.\nPoint --source at your copy, e.g.:\n"
                 f"  ./tools/make_icons.py --source ~/{args.source.name}")
    src = Image.open(args.source).convert("RGBA")
    if src.width != src.height:
        # The theme buckets are square; a non-square original would be squashed.
        side = min(src.width, src.height)
        left = (src.width - side) // 2
        top = (src.height - side) // 2
        src = src.crop((left, top, left + side, top + side))
    # One downscale from the original to each size: repeated halving loses detail,
    # and the small sizes are the ones people actually look at.
    if args.square:
        print("square: no corner treatment")
    elif corners_transparent(src):
        print("source already has transparent corners - keeping its own shape "
              "(pass --radius to round it anyway)")
    else:
        src = rounded(src, args.radius)

    written = 0
    for size in SIZES:
        im = src.resize((size, size), Image.LANCZOS)
        dest = args.out / "hicolor" / f"{size}x{size}" / "apps" / "fancy-pants.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        im.save(dest, "PNG", optimize=True)
        written += 1
        print(f"{dest.relative_to(ROOT)}  {size}x{size}  {dest.stat().st_size // 1024} KiB")

    total = sum(p.stat().st_size for p in args.out.rglob("*.png"))
    print(f"\n{written} icons, {total / 1024:.0f} KiB total "
          f"(source was {args.source.stat().st_size / 1024:.0f} KiB)")
    print("commit these: the installer copies them verbatim and cannot rescale.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
