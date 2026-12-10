"""Command line wrapper around :func:`psd_recolor.recolor`.

Example::

    python -m psd_recolor input.psd --layer 2 --rect 100 200 164 264 \\
        --sample patch.rgb --output delivered.psd

The sample file contains raw row-major RGB8 bytes of width*height*3.
"""

from __future__ import annotations

import argparse
import sys

from . import PSDRecolorError, recolor


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Recolor a rectangular patch of one PSD/PSB pixel layer."
    )
    parser.add_argument("source", help="input PSD or PSB file")
    parser.add_argument(
        "--layer",
        type=int,
        required=True,
        help="layer position, 0-based from the top in display order",
    )
    parser.add_argument(
        "--rect",
        type=int,
        nargs=4,
        required=True,
        metavar=("X0", "Y0", "X1", "Y1"),
        help="revision rectangle in canvas coordinates (exclusive end)",
    )
    parser.add_argument(
        "--sample",
        required=True,
        help="raw RGB8 file of (rect width * rect height * 3) bytes",
    )
    parser.add_argument("--output", required=True, help="output PSD or PSB path")
    args = parser.parse_args(argv)

    with open(args.sample, "rb") as fp:
        sample = fp.read()
    try:
        recolor(args.source, args.layer, tuple(args.rect), sample, args.output)
    except PSDRecolorError as exc:
        print("psd_recolor: rejected: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
