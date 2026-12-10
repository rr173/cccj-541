"""Command line entry point: ``python -m psd_smartpack``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .engine import package_workflow
from .errors import SmartPackError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m psd_smartpack",
        description=(
            "Package a PSD/PSB master with its linked/embedded smart-object "
            "materials into a relocatable work package."
        ),
    )
    parser.add_argument("master", help="path to the root PSD/PSB master")
    parser.add_argument(
        "-s",
        "--sources",
        action="append",
        required=True,
        metavar="DIR",
        help="allowed material directory (repeatable)",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        metavar="DIR",
        help="delivery directory that must not exist yet",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="run the psd-tools read-back verification after packaging",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = package_workflow(
            master=args.master,
            source_dirs=args.sources,
            output_dir=args.output,
            verify=args.verify,
        )
    except SmartPackError as exc:
        print(f"psd_smartpack: {exc}", file=sys.stderr)
        details = exc.to_dict()
        if details.get("draft") or details.get("location"):
            print(
                json.dumps(details, ensure_ascii=False, indent=2),
                file=sys.stderr,
            )
        return 2
    payload = result.to_dict()
    if getattr(result, "verification", None) is not None:
        payload["verification"] = result.verification.to_dict()
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
