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

from .core import SOCKET_NAME, ConflictError, WorkspaceError

__all__ = ["WorkspaceClient", "WorkspaceError", "ConflictError"]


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
