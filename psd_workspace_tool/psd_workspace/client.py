"""Client library for the workspace server.

One client holds one connection and is meant to be used from one thread
at a time; callers that need concurrency open one client each.  Server
errors come back as :class:`~psd_workspace.core.WorkspaceError` (or
:class:`~psd_workspace.core.ConflictError` for rejected batches) with the
same ``code`` the core raised.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import time

from .core import (
    SOCKET_NAME,
    ConflictError,
    OrderRef,
    ReleaseConflictError,
    SheetRef,
    WorkspaceError,
)

__all__ = [
    "OrderRef",
    "SheetRef",
    "WorkspaceClient",
    "WorkspaceError",
    "ConflictError",
    "ReleaseConflictError",
]


class WorkspaceClient:
    """Blocking client for one workspace server connection."""

    def __init__(
        self,
        workspace: str | None = None,
        socket_path: str | None = None,
        timeout: float | None = None,
    ):
        path = socket_path or os.path.join(workspace, SOCKET_NAME)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if timeout is not None:
            self._sock.settimeout(timeout)
        # A full listen backlog makes Unix connect() fail with EAGAIN;
        # that is a transient condition, not a refused connection.
        for attempt in range(6):
            try:
                self._sock.connect(path)
                break
            except BlockingIOError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
        self._rfile = self._sock.makefile("rb")

    def _call(self, method: str, **params) -> dict:
        line = json.dumps({"m": method, **params}).encode("utf-8") + b"\n"
        self._sock.sendall(line)
        resp_line = self._rfile.readline()
        if not resp_line:
            raise WorkspaceError(
                "connection_closed", "server closed the connection"
            )
        resp = json.loads(resp_line.decode("utf-8"))
        if not resp.get("ok"):
            code = resp.get("code", "error")
            if code == "conflict":
                raise ConflictError(resp.get("conflicts", []))
            if code == "release_conflict":
                raise ReleaseConflictError(resp.get("changes", []))
            raise WorkspaceError(code, resp.get("message", ""))
        return resp

    # ------------------------------------------------------------------

    def info(self) -> dict:
        resp = self._call("info")
        del resp["ok"]
        return resp

    def status(self) -> dict:
        resp = self._call("status")
        del resp["ok"]
        return resp

    def create_credential(self, version: int | None = None) -> tuple:
        """Pin a snapshot; returns ``(credential_id, base_version)``."""
        params = {} if version is None else {"version": version}
        resp = self._call("create_credential", **params)
        return resp["cred_id"], resp["version"]

    def release_credential(self, cred_id: int) -> None:
        self._call("release_credential", cred_id=cred_id)

    def read(self, cred_id, layer: int, tx: int, ty: int) -> bytes:
        """Read one 128x128 RGB8 tile; ``cred_id=None`` reads the current version."""
        resp = self._call("read", cred_id=cred_id, layer=layer, tx=tx, ty=ty)
        return base64.b64decode(resp["data"])

    def commit(self, cred_id: int, tiles) -> int:
        """Commit ``[(layer, tx, ty, data)]`` atomically; returns the version."""
        payload = [
            {
                "layer": layer,
                "tx": tx,
                "ty": ty,
                "data": base64.b64encode(bytes(data)).decode("ascii"),
            }
            for layer, tx, ty, data in tiles
        ]
        resp = self._call("commit", cred_id=cred_id, tiles=payload)
        return resp["version"]

    def gc(self, retention_start: int) -> dict:
        resp = self._call("gc", retention_start=retention_start)
        del resp["ok"]
        return resp

    # ------------------------------------------------------------------
    # trial sheets and release orders
    # ------------------------------------------------------------------

    def create_trial_sheet(
        self,
        name: str | None = None,
        version: int | None = None,
        *,
        base_version: int | None = None,
        base: int | None = None,
        credential_id: int | None = None,
        cred_id: int | None = None,
    ) -> SheetRef:
        """Create a named trial sheet; returns ``(sheet_id, base_version)``."""
        params: dict = {}
        if name is not None:
            params["name"] = name
        if version is not None:
            params["version"] = version
        if base_version is not None:
            params["base_version"] = base_version
        if base is not None:
            params["base"] = base
        if credential_id is not None:
            params["credential_id"] = credential_id
        if cred_id is not None:
            params["cred_id"] = cred_id
        resp = self._call("create_trial_sheet", **params)
        return SheetRef(
            resp["sheet_id"], resp.get("base_version", 0), resp.get("name", "")
        ).bind(self)

    def list_trial_sheets(self) -> list[dict]:
        resp = self._call("list_trial_sheets")
        return resp["sheets"]

    def get_trial_sheet(self, sheet) -> dict:
        resp = self._call("get_trial_sheet", sheet=sheet)
        return resp["sheet"]

    def submit_trial(self, sheet, tiles) -> int:
        """Submit ``[(layer, tx, ty, data)]`` to a sheet; returns revision."""
        payload = [
            {
                "layer": layer,
                "tx": tx,
                "ty": ty,
                "data": base64.b64encode(bytes(data)).decode("ascii"),
            }
            for layer, tx, ty, data in tiles
        ]
        resp = self._call("submit_trial", sheet=sheet, tiles=payload)
        return resp["revision"]

    def read_trial(
        self, sheet, layer: int, tx: int, ty: int, revision: int | None = None
    ) -> bytes:
        """Read a sheet tile, defaulting to its newest trial revision."""
        params = {"sheet": sheet, "layer": layer, "tx": tx, "ty": ty}
        if revision is not None:
            params["revision"] = revision
        resp = self._call("read_trial", **params)
        return base64.b64decode(resp["data"])

    def create_release_order(
        self,
        selections=None,
        name: str | None = None,
        tiles=None,
        *,
        items=None,
        groups=None,
    ) -> OrderRef:
        """Circle trialed tiles from one or more sheets into a release order."""
        if isinstance(name, (list, tuple)) and tiles is None:
            tiles = name
            name = None
        params: dict = {"selections": selections, "name": name}
        if tiles is not None:
            params["tiles"] = tiles
        if items is not None:
            params["items"] = items
        if groups is not None:
            params["groups"] = groups
        resp = self._call("create_release_order", **params)
        return OrderRef(
            resp["order_id"],
            resp.get("name", ""),
            resp.get("status", "approved"),
            resp.get("version"),
        ).bind(self)

    def get_release_order(self, order) -> dict:
        resp = self._call("get_release_order", order=order)
        return resp["order"]

    def list_release_orders(self) -> list[dict]:
        resp = self._call("list_release_orders")
        return resp["orders"]

    def check_release_order(self, order) -> dict:
        resp = self._call("check_release_order", order=order)
        del resp["ok"]
        return resp

    def read_release_order_tile(self, order, layer: int, tx: int, ty: int) -> bytes:
        resp = self._call(
            "read_release_order_tile", order=order, layer=layer, tx=tx, ty=ty
        )
        return base64.b64decode(resp["data"])

    def deliver_release_order(self, order) -> dict:
        """Deliver an approved order; retries return the original receipt."""
        resp = self._call("deliver_release_order", order=order)
        return {key: value for key, value in resp.items() if key != "ok"}

    # Vocabulary aliases matching the core API.
    open_trial_sheet = create_trial_sheet
    create_trial = create_trial_sheet
    create_sheet = create_trial_sheet
    open_sheet = create_trial_sheet
    create_color_sheet = create_trial_sheet
    create_proof_sheet = create_trial_sheet
    create_swatch_sheet = create_trial_sheet
    commit_trial = submit_trial
    submit_sheet = submit_trial
    commit_sheet = submit_trial
    submit_color = submit_trial
    commit_color = submit_trial
    read_trial_tile = read_trial
    read_sheet_tile = read_trial
    read_color_sheet = read_trial
    get_sheet = get_trial_sheet
    get_color_sheet = get_trial_sheet
    list_trials = list_trial_sheets
    list_sheets = list_trial_sheets
    list_color_sheets = list_trial_sheets
    create_approval = create_release_order
    create_approval_order = create_release_order
    approve_release_order = create_release_order
    approve_tiles = create_release_order
    circle_tiles = create_release_order
    create_review_order = create_release_order
    create_print_order = create_release_order
    create_delivery_order = create_release_order
    get_approval = get_release_order
    get_approval_order = get_release_order
    get_order = get_release_order
    list_approvals = list_release_orders
    list_orders = list_release_orders
    check_approval = check_release_order
    check_order = check_release_order
    read_approval_tile = read_release_order_tile
    read_order_tile = read_release_order_tile
    deliver_approval = deliver_release_order
    deliver_order = deliver_release_order
    submit_release_order = deliver_release_order
    submit_order = deliver_release_order
    release_order = deliver_release_order
    publish_release_order = deliver_release_order
    publish_order = deliver_release_order
    print_release_order = deliver_release_order
    print_order = deliver_release_order

    def shutdown(self) -> None:
        self._call("shutdown")

    def close(self) -> None:
        try:
            self._rfile.close()
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass

    def __enter__(self) -> "WorkspaceClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
