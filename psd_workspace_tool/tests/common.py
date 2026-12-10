"""Shared helpers for the workspace test suites."""

from __future__ import annotations

import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from psd_workspace import TILE, TILE_BYTES  # noqa: E402,F401
from psdgen import pattern_layer, solid_layer, write_psd  # noqa: E402,F401

TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def make_base(path, width=512, height=512, version=1, layer_compression=1):
    """Three-layer base draft: partial top layer, two full-canvas layers."""
    write_psd(
        path,
        width,
        height,
        [
            solid_layer("top", 128, 128, 384, 384, (200, 30, 40)),
            pattern_layer("mid", 0, 0, width, height, seed=1),
            pattern_layer("bottom", 0, 0, width, height, seed=2),
        ],
        version=version,
        layer_compression=layer_compression,
    )
    return path


def allocated_bytes(path):
    """Disk blocks actually allocated below *path* (st_blocks based)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            total += os.stat(os.path.join(root, name)).st_blocks * 512
    return total


def deleted_open_files(pid):
    """Files held open by *pid* whose path is already unlinked."""
    out = []
    fd_dir = "/proc/%d/fd" % pid
    for fd in os.listdir(fd_dir):
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        if target.endswith(" (deleted)"):
            try:
                blocks = os.stat(os.path.join(fd_dir, fd)).st_blocks
            except OSError:
                blocks = 0
            out.append((target, blocks * 512))
    return out


class ServerHandle:
    """A running workspace server subprocess plus a connected client."""

    _live = []

    def __init__(self, workspace, gc_chunk_delay=0.0):
        from psd_workspace.client import WorkspaceClient

        self.workspace = workspace
        env = dict(os.environ)
        env["PYTHONPATH"] = TOOL_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        cmd = [
            sys.executable,
            "-m",
            "psd_workspace",
            "serve",
            "--workspace",
            workspace,
        ]
        if gc_chunk_delay:
            cmd += ["--gc-chunk-delay", str(gc_chunk_delay)]
        self.proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        sock = os.path.join(workspace, "server.sock")
        deadline = time.time() + 15
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    "server exited immediately with code %d" % self.proc.returncode
                )
            try:
                self.client = WorkspaceClient(socket_path=sock, timeout=30)
                break
            except OSError:
                if time.time() > deadline:
                    raise RuntimeError("server socket never appeared")
                time.sleep(0.05)
        self.client.info()  # handshake
        ServerHandle._live.append(self)

    def new_client(self):
        from psd_workspace.client import WorkspaceClient

        return WorkspaceClient(
            socket_path=os.path.join(self.workspace, "server.sock"), timeout=30
        )

    def stop(self):
        """Graceful shutdown."""
        try:
            self.client.shutdown()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.client.close()

    def kill(self):
        """SIGKILL, simulating a crashed process."""
        self.proc.kill()
        self.proc.wait()
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.proc.poll() is None:
            self.stop()


def run_tests(module_tests):
    failures = 0
    try:
        for test in module_tests:
            try:
                test()
                print("ok   %s" % test.__name__)
            except Exception as exc:  # noqa: BLE001
                failures += 1
                import traceback

                traceback.print_exc()
                print("FAIL %s: %s" % (test.__name__, exc))
    finally:
        for handle in ServerHandle._live:
            if handle.proc.poll() is None:
                handle.kill()
    print()
    if failures:
        print("%d test(s) failed" % failures)
        sys.exit(1)
    print("all %d test(s) passed" % len(module_tests))
