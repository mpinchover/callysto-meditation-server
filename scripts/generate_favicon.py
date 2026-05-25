#!/usr/bin/env python3
"""Generate a pixelated white-circle favicon for a Next.js App Router app.

Writes icon.png and favicon.ico (place both in your app/ directory).

Requires: pip install Pillow

Usage:
  python scripts/generate_favicon.py
  python scripts/generate_favicon.py --out-dir ../web/app
  python scripts/generate_favicon.py --grid 12 --icon-size 512 --apple-icon
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    print("Pillow is required: pip install Pillow", file=sys.stderr)
    sys.exit(1)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

WHITE = (255, 255, 255, 255)
TRANSPARENT = (0, 0, 0, 0)


def _pixel_circle(grid_size: int, inset: float = 0.5) -> Image.Image:
    """Raster circle on a small grid (one pixel = one block when upscaled)."""
    img = Image.new("RGBA", (grid_size, grid_size), TRANSPARENT)
    pixels = img.load()
    cx = (grid_size - 1) / 2.0
    cy = (grid_size - 1) / 2.0
    radius = grid_size / 2.0 - inset

    for y in range(grid_size):
        for x in range(grid_size):
            if (x - cx) ** 2 + (y - cy) ** 2 <= radius**2:
                pixels[x, y] = WHITE
    return img


def _upscale(img: Image.Image, size: int) -> Image.Image:
    return img.resize((size, size), Image.Resampling.NEAREST)


def _write_png(img: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG", optimize=True)
    logger.info("Wrote %s (%dx%d)", path, img.width, img.height)


def _write_ico(img: Image.Image, path: Path, sizes: tuple[int, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = [_upscale(img, s) for s in sizes]
    frames[0].save(
        path,
        format="ICO",
        sizes=[(s, s) for s in sizes],
        append_images=frames[1:],
    )
    logger.info("Wrote %s (%s)", path, ", ".join(f"{s}x{s}" for s in sizes))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate a pixelated white-circle favicon for Next.js."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("generated-favicon"),
        help="Output directory (default: ./generated-favicon)",
    )
    parser.add_argument(
        "--grid",
        type=int,
        default=16,
        metavar="N",
        help="Source pixel grid size before upscaling (default: 16)",
    )
    parser.add_argument(
        "--icon-size",
        type=int,
        default=32,
        metavar="PX",
        help="icon.png edge length in pixels (default: 32)",
    )
    parser.add_argument(
        "--apple-icon",
        action="store_true",
        help="Also write apple-icon.png at 180x180",
    )
    parser.add_argument(
        "--inset",
        type=float,
        default=0.5,
        help="Pixels trimmed from circle radius (default: 0.5)",
    )
    args = parser.parse_args()

    if args.grid < 4:
        parser.error("--grid must be at least 4")
    if args.icon_size < 16:
        parser.error("--icon-size must be at least 16")

    out_dir = args.out_dir.resolve()
    source = _pixel_circle(args.grid, inset=args.inset)

    _write_png(_upscale(source, args.icon_size), out_dir / "icon.png")
    _write_ico(source, out_dir / "favicon.ico", sizes=(16, 32, 48))

    if args.apple_icon:
        _write_png(_upscale(source, 180), out_dir / "apple-icon.png")

    logger.info(
        "Copy icon.png and favicon.ico into your Next.js app/ directory "
        "(e.g. app/icon.png, app/favicon.ico)."
    )


if __name__ == "__main__":
    main()
