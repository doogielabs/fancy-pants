#!/usr/bin/env python3
"""Generate the README screenshots from the captures, with personal detail removed.

    ./tools/make_readme_images.py            # needs the two captures beside the checkout

A screenshot of a working desktop is the honest way to show what this does, and it is
also the easiest way to publish things nobody meant to publish. The first capture this ran
on had `doogie@MELTDOWN` in three title bars, the username in the USER column of every
htop row, a Bluetooth hardware address in the network list, QEMU guest names, and a home
directory path in the editor's status bar - which is why this exists as a script rather
than a one-off edit. The capture it runs on now shows no terminal at all, so the wall is
used as shot. Inputs stay out of git either way; only the output below is committed.

What happens to each one, and why that rather than something prettier:

  TilePreview.png    scaled and quantised only. Given --mosaic, the terminal window
                     (both title bars, all of htop) is additionally mosaiced at a block
                     size that leaves no glyph recognisable, which is what the earlier
                     capture needed. Spot-blurring was not an option there: a USER column
                     repeats the username on every row, so one missed row is a leak, and
                     "I checked them all" is exactly the claim a redaction should not have
                     to rely on. The region stayed visibly blocky on purpose - a redaction
                     that quietly looks untouched is worse than one you can see, because
                     the next reader assumes it is still complete. Zone badge
                     6 sits on that window and goes with it; the gap reads as part of the
                     redaction rather than as a missing zone.

  LayoutEditor-SC    the bottom status bar is cropped off rather than mosaiced. It carries
                     "Enter saves to /home/<user>/.config/fancy-pants/config.json", and a
                     box drawn around just the path was tried first: it clipped mid-word
                     on both sides, which looks like an artefact and reads as careless.
                     The line above it - connector, resolution, position, zone coverage -
                     survives, which is the part worth showing.

Both are then scaled for the README: the wall to 1920 px wide and quantised to 256
colours (1.9 MB of wallpaper noise becomes ~255 KiB, and PNG stays lossless once the
palette exists, so UI text is still crisp). The editor shot ships at its captured size.

The originals are deliberately absent: `TilePreview.png` and `LayoutEditor-SC.png` live
beside the checkout, ignored by git, like icon.png.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    sys.exit("needs Pillow (pip install pillow) - only to prepare README images")

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

#: Terminal window in the earlier capture, native coordinates: both title bars and the
#: whole htop body, extending to the bottom-right corner it fills. Kept so that
#: `--mosaic` still means something specific, and so the geometry that was hidden stays
#: on the record rather than in someone's memory of an afternoon.
TERMINAL_WINDOW = (2604, 1034, None, None)      # None = image edge
TERMINAL_BLOCK = 30

#: Where the editor's light status bar begins; everything below it is dropped.
EDITOR_STATUSBAR_Y = 785

README_WIDTH = 1920


def mosaic(im: Image.Image, box: tuple[int, int, int | None, int | None],
           block: int) -> Image.Image:
    x0, y0, x1, y1 = box
    x1 = im.width if x1 is None else x1
    y1 = im.height if y1 is None else y1
    crop = im.crop((x0, y0, x1, y1))
    w, h = crop.size
    small = crop.resize((max(2, w // block), max(2, h // block)), Image.BOX)
    im.paste(small.resize((w, h), Image.NEAREST), (x0, y0))
    return im


def quantize(im: Image.Image) -> Image.Image:
    """256 colours, ordered dithering off, Floyd-Steinberg on.

    Median-cut over the default octree because the wallpaper is a smooth gradient and the
    difference in banding was visible; the UI is flat fills either way.
    """
    return im.quantize(colors=256, method=Image.MEDIANCUT,
                       dither=Image.FLOYDSTEINBERG)


def build_wall(src: Path, dst: Path, censor: bool = False) -> str:
    im = Image.open(src).convert("RGB")
    if censor:
        mosaic(im, TERMINAL_WINDOW, TERMINAL_BLOCK)
    w, h = im.size
    out = im.resize((README_WIDTH, round(h * README_WIDTH / w)), Image.LANCZOS)
    quantize(out).save(dst, optimize=True)
    return (f"{im.size[0]}x{im.size[1]} -> {out.size[0]}x{out.size[1]}, "
            f"{'terminal mosaiced' if censor else 'used as shot'}")


def build_editor(src: Path, dst: Path) -> str:
    im = Image.open(src).convert("RGB")
    y = EDITOR_STATUSBAR_Y
    out = im.crop((0, 0, im.width, y))
    out.save(dst, optimize=True)
    return f"{im.size[0]}x{im.size[1]} -> {out.size[0]}x{out.size[1]}, status bar cropped"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wall", type=Path, default=ROOT / "TilePreview.png")
    ap.add_argument("--editor", type=Path, default=ROOT / "LayoutEditor-SC.png")
    ap.add_argument("--out", type=Path, default=DOCS)
    ap.add_argument("--mosaic", action="store_true",
                    help="pixelate the terminal region of the wall capture")
    args = ap.parse_args()

    missing = [str(p) for p in (args.wall, args.editor) if not p.is_file()]
    if missing:
        sys.exit("captures not found (they are kept out of the repository):\n  "
                 + "\n  ".join(missing))

    args.out.mkdir(parents=True, exist_ok=True)
    jobs = [(args.wall, args.out / "screenshot-tile-preview.png",
             lambda a, b: build_wall(a, b, censor=args.mosaic)),
            (args.editor, args.out / "screenshot-layout-editor.png", build_editor)]
    for src, dst, fn in jobs:
        note = fn(src, dst)
        print(f"{dst.relative_to(ROOT)}  {note}  {dst.stat().st_size / 1024:.0f} KiB")
    print("committed output is censored; the captures above are not in git")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
