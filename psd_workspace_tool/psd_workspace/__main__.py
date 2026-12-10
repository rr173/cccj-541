"""Command line entry point.

::

    python -m psd_workspace init --workspace DIR --base MASTER.psd
    python -m psd_workspace serve --workspace DIR [--socket PATH]
"""

from __future__ import annotations

import argparse
import sys

from .core import Workspace, WorkspaceError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="psd_workspace",
        description="Layered revision workspace over a read-only PSD base draft.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create a fresh workspace directory")
    p_init.add_argument("--workspace", required=True, help="workspace directory")
    p_init.add_argument("--base", required=True, help="base draft PSD/PSB (read-only)")

    p_serve = sub.add_parser("serve", help="serve callers over a Unix socket")
    p_serve.add_argument("--workspace", required=True, help="workspace directory")
    p_serve.add_argument(
        "--socket",
        default=None,
        help="socket path (default: <workspace>/server.sock)",
    )
    p_serve.add_argument(
        "--gc-chunk-delay",
        type=float,
        default=0.0,
        help="seconds to wait between gc deletion chunks (testing aid)",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            with Workspace.init(args.workspace, args.base) as ws:
                info = ws.info()
                print(
                    "workspace %s ready: canvas %dx%d, %d layer(s)"
                    % (
                        args.workspace,
                        info["canvas"][0],
                        info["canvas"][1],
                        len(info["layers"]),
                    )
                )
            return 0
        if args.command == "serve":
            from .server import serve

            serve(
                args.workspace,
                socket_path=args.socket,
                gc_chunk_delay=args.gc_chunk_delay,
            )
            return 0
    except WorkspaceError as exc:
        print("psd_workspace: %s: %s" % (exc.code, exc.message), file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
