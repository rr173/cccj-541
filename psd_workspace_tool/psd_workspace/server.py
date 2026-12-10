"""Single-process, multi-caller workspace server.

One Python process owns one :class:`~psd_workspace.core.Workspace` and
serves any number of concurrent callers over a Unix-domain socket.  The
wire protocol is newline-delimited JSON; tile payloads travel base64
encoded.  Every request is one object with a ``"m"`` method field; every
response is one object with ``"ok"`` plus method-specific fields, or
``"ok": false`` with a stable ``"code"`` (see
:class:`~psd_workspace.core.WorkspaceError`) and a human ``"message"``.

Methods: ``info``, ``status``, ``create_credential`` (``version``?),
``release_credential`` (``cred_id``), ``read`` (``cred_id`` or null for
current, ``layer``, ``tx``, ``ty``), ``commit`` (``cred_id``, ``tiles``:
``[{layer, tx, ty, data}]`` with base64 data), ``gc``
(``retention_start``), trial sheets (``create_trial_sheet``,
``list_trial_sheets``, ``get_trial_sheet``, ``submit_trial``,
``read_trial``), release orders (``create_release_order``,
``get_release_order``, ``list_release_orders``, ``check_release_order``,
``read_release_order_tile``, ``deliver_release_order``), and
``shutdown``.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import signal
import socketserver
import threading
import traceback

from .core import SOCKET_NAME, Workspace, WorkspaceError


def _ok(**fields) -> dict:
    resp = {"ok": True}
    resp.update(fields)
    return resp


def _err(code: str, message: str, **fields) -> dict:
    resp = {"ok": False, "code": code, "message": message}
    resp.update(fields)
    return resp


def _decode_tiles(raw_tiles) -> list:
    if not isinstance(raw_tiles, list):
        raise WorkspaceError("bad_request", "tiles must be a list")
    tiles = []
    for item in raw_tiles:
        if not isinstance(item, dict):
            raise WorkspaceError("bad_request", "each tile must be an object")
        try:
            data = base64.b64decode(item.get("data", ""), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise WorkspaceError("bad_request", "tile data must be base64") from exc
        tiles.append(
            (item.get("layer"), item.get("tx"), item.get("ty"), data)
        )
    return tiles


class WorkspaceServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Thread-per-connection Unix socket server bound to one Workspace."""

    daemon_threads = True
    # Unix connect() fails with EAGAIN once the listen backlog fills, so
    # keep it comfortably above the expected simultaneous-caller count.
    request_queue_size = 128

    def __init__(self, core: Workspace, socket_path: str):
        self.core = core
        if os.path.exists(socket_path):
            os.unlink(socket_path)
        super().__init__(socket_path, _Handler)

    # -- request dispatch -------------------------------------------------

    def handle_request_dict(self, req: dict) -> dict:
        if not isinstance(req, dict):
            return _err("bad_request", "request must be a JSON object")
        method = req.get("m")
        try:
            if method == "info":
                return _ok(**self.core.info())
            if method == "status":
                return _ok(**self.core.status())
            if method == "create_credential":
                cred_id, base = self.core.create_credential(req.get("version"))
                return _ok(cred_id=cred_id, version=base)
            if method == "release_credential":
                self.core.release_credential(req.get("cred_id"))
                return _ok()
            if method == "read":
                data = self.core.read(
                    req.get("cred_id"), req.get("layer"), req.get("tx"), req.get("ty")
                )
                return _ok(data=base64.b64encode(data).decode("ascii"))
            if method == "commit":
                tiles = _decode_tiles(req.get("tiles"))
                version = self.core.commit(req.get("cred_id"), tiles)
                return _ok(version=version)
            if method in (
                "create_trial_sheet",
                "open_trial_sheet",
                "create_trial",
                "create_sheet",
                "open_sheet",
                "create_color_sheet",
                "create_proof_sheet",
                "create_swatch_sheet",
            ):
                sheet = self.core.create_trial_sheet(
                    req.get("name"),
                    req.get("version"),
                    base_version=req.get("base_version"),
                    base=req.get("base"),
                    credential_id=req.get("credential_id"),
                    cred_id=req.get("cred_id"),
                )
                return _ok(
                    sheet_id=int(sheet),
                    name=sheet.name,
                    base_version=sheet.base_version,
                )
            if method in ("list_trial_sheets", "list_sheets", "list_color_sheets"):
                return _ok(sheets=self.core.list_trial_sheets())
            if method in ("get_trial_sheet", "get_sheet", "get_color_sheet", "get_trial"):
                return _ok(
                    sheet=self.core.get_trial_sheet(
                        req.get("sheet", req.get("sheet_id"))
                    )
                )
            if method in (
                "submit_trial",
                "commit_trial",
                "trial_commit",
                "update_trial",
                "submit_sheet",
                "commit_sheet",
                "submit_color",
                "commit_color",
                "add_trial_tiles",
            ):
                tiles = _decode_tiles(req.get("tiles"))
                revision = self.core.submit_trial(
                    req.get("sheet", req.get("sheet_id")), tiles
                )
                return _ok(revision=revision)
            if method in ("read_trial", "read_trial_tile", "read_sheet_tile", "read_color_sheet"):
                data = self.core.read_trial(
                    req.get("sheet", req.get("sheet_id")),
                    req.get("layer"),
                    req.get("tx"),
                    req.get("ty"),
                    revision=req.get("revision"),
                )
                return _ok(data=base64.b64encode(data).decode("ascii"))
            if method in (
                "create_release_order",
                "create_approval",
                "create_approval_order",
                "approve_release_order",
                "approve_tiles",
                "circle_tiles",
                "make_release_order",
                "create_review_order",
                "create_print_order",
                "create_delivery_order",
            ):
                order = self.core.create_release_order(
                    req.get("selections", req.get("groups")),
                    req.get("name", req.get("order_name")),
                    req.get("tiles"),
                    items=req.get("items"),
                    groups=req.get("groups"),
                )
                return _ok(
                    order_id=int(order),
                    name=order.name,
                    status=order.status,
                    version=order.version,
                    order=self.core.get_release_order(order),
                )
            if method in (
                "get_release_order",
                "get_approval",
                "get_approval_order",
                "get_order",
            ):
                return _ok(
                    order=self.core.get_release_order(
                        req.get("order", req.get("order_id"))
                    )
                )
            if method in ("list_release_orders", "list_approvals", "list_orders"):
                return _ok(orders=self.core.list_release_orders())
            if method in ("check_release_order", "check_approval", "check_order"):
                return _ok(
                    **self.core.check_release_order(
                        req.get("order", req.get("order_id"))
                    )
                )
            if method in (
                "read_release_order_tile",
                "read_approval_tile",
                "read_order_tile",
            ):
                data = self.core.read_release_order_tile(
                    req.get("order", req.get("order_id")),
                    req.get("layer"),
                    req.get("tx"),
                    req.get("ty"),
                )
                return _ok(data=base64.b64encode(data).decode("ascii"))
            if method in (
                "deliver_release_order",
                "deliver_approval",
                "deliver_order",
                "submit_release_order",
                "submit_order",
                "release_order",
                "publish_release_order",
                "publish_order",
                "print_release_order",
                "print_order",
            ):
                receipt = self.core.deliver_release_order(
                    req.get("order", req.get("order_id"))
                )
                return _ok(**receipt)
            if method == "gc":
                return _ok(**self.core.gc(req.get("retention_start")))
            if method == "shutdown":
                threading.Thread(target=self.shutdown, daemon=True).start()
                return _ok()
            return _err("bad_request", "unknown method %r" % (method,))
        except WorkspaceError as exc:
            return _err(exc.code, exc.message, **exc.extra)
        except Exception:  # noqa: BLE001 - never drop the connection silently
            traceback.print_exc()
            return _err("internal", "internal server error")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        while True:
            line = self.rfile.readline()
            if not line:
                return
            try:
                req = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                resp = _err("bad_request", "request line is not valid JSON")
            else:
                resp = self.server.handle_request_dict(req)
            try:
                self.wfile.write(json.dumps(resp).encode("utf-8") + b"\n")
                self.wfile.flush()
            except OSError:
                return


def serve(
    workspace_path: str,
    socket_path: str | None = None,
    gc_chunk_delay: float = 0.0,
) -> None:
    """Open the workspace and serve callers until shutdown or a signal."""
    core = Workspace.open(workspace_path, gc_chunk_delay=gc_chunk_delay)
    sock = socket_path or os.path.join(core.path, SOCKET_NAME)
    server = WorkspaceServer(core, sock)

    def _stop(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        core.close()
        try:
            os.unlink(sock)
        except OSError:
            pass
