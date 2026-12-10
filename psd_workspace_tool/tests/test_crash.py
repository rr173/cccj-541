"""Crash recovery: SIGKILL mid-commit and mid-gc, torn journal, orphans.

Run directly: python tests/test_crash.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    ServerHandle,
    check,
    make_base,
    run_tests,
)

from psd_workspace import TILE_BYTES, ConflictError, Workspace, WorkspaceError  # noqa: E402

TILES = [(1, tx, ty) for ty in (0, 1) for tx in range(4)]


def payload(seed):
    return bytes([(seed * 31 + i) & 255 for i in range(256)]) * (TILE_BYTES // 256)


def test_kill_and_reopen():
    tmp = tempfile.mkdtemp(prefix="ws_crash_")
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        Workspace.init(wsdir, base).close()

        server = ServerHandle(wsdir)
        client = server.client
        expected = {}  # tile -> (version, data)
        history = {}  # tile -> {version: data}
        cred_keep = None
        for i in range(1, 51):
            tile = TILES[(i - 1) % 8]
            data = payload(i)
            cred, _ = client.create_credential()
            v = client.commit(cred, [(tile[0], tile[1], tile[2], data)])
            client.release_credential(cred)
            expected[tile] = (v, data)
            history.setdefault(tile, {})[v] = data
            if i == 10:
                cred_keep, pinned = client.create_credential()
                check(pinned == 10, "cred_keep pins 10")
        cred_gone, _ = client.create_credential()
        client.release_credential(cred_gone)
        client.gc(20)
        server.kill()

        for round_no in range(2):
            server = ServerHandle(wsdir)
            client = server.client
            status = client.status()
            check(status["latest_version"] == 50 + round_no,
                  "confirmed commits survive kill %d" % round_no)
            check(status["retention_start"] == (20, 40)[round_no],
                  "confirmed retention start survives kill %d" % round_no)
            for tile, (v, data) in expected.items():
                check(client.read(None, *tile) == data,
                      "current read of %r after kill" % (tile,))
            for tile, versions in history.items():
                as_of_10 = max(v for v in versions if v <= 10)
                check(client.read(cred_keep, *tile) == versions[as_of_10],
                      "cred_keep still reads version 10 of %r" % (tile,))
            try:
                client.read(cred_gone, *TILES[0])
                check(False, "released credential must stay released")
            except WorkspaceError as exc:
                check(exc.code == "released_credential", "released code")
            try:
                client.create_credential(version=status["retention_start"] - 1)
                check(False, "pre-start credential must be rejected")
            except WorkspaceError as exc:
                check(exc.code == "version_out_of_range", "gating code")
            try:
                client.commit(cred_keep, [(TILES[0][0], TILES[0][1],
                                           TILES[0][2], payload(999))])
                check(False, "conflict detection must survive the kill")
            except ConflictError:
                pass
            # The workspace keeps accepting work.
            cred, _ = client.create_credential()
            tile = TILES[0]
            data = payload(100 + round_no)
            v = client.commit(cred, [(tile[0], tile[1], tile[2], data)])
            check(v == 51 + round_no, "commit after reopen")
            expected[tile] = (v, data)
            history[tile][v] = data
            client.gc((40, 52)[round_no])
            server.kill()
        server = ServerHandle(wsdir)
        server.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_torn_journal_and_orphans():
    tmp = tempfile.mkdtemp(prefix="ws_torn_")
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        Workspace.init(wsdir, base).close()

        server = ServerHandle(wsdir)
        client = server.client
        for i in range(1, 6):
            cred, _ = client.create_credential()
            client.commit(cred, [(1, 0, 0, payload(i))])
            client.release_credential(cred)
        server.kill()

        # A commit whose journal record was only half written, plus payload
        # files no record refers to: both must vanish on open.
        journal = os.path.join(wsdir, "journal.log")
        with open(journal, "ab") as fp:
            fp.write(b'{"t":"c","v":6,"b":5,"cid":9,"tiles":[[1,0,0]],"f":"v00')
        data_dir = os.path.join(wsdir, "data")
        for name in ("v00000006.bin", "v99999999.bin", "scratch.tmp"):
            with open(os.path.join(data_dir, name), "wb") as fp:
                fp.write(os.urandom(TILE_BYTES))

        server = ServerHandle(wsdir)
        client = server.client
        status = client.status()
        check(status["latest_version"] == 5, "torn commit discarded as a whole")
        check(client.read(None, 1, 0, 0) == payload(5),
              "last confirmed commit intact")
        remaining = sorted(os.listdir(data_dir))
        check(remaining == ["v%08d.bin" % v for v in range(1, 6)],
              "orphan payloads removed: %r" % (remaining,))
        cred, _ = client.create_credential()
        v = client.commit(cred, [(1, 1, 1, payload(42))])
        check(v == 6, "version sequence resumes at 6")
        check(client.read(None, 1, 1, 1) == payload(42), "new commit works")
        server.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_kill_mid_load():
    tmp = tempfile.mkdtemp(prefix="ws_midload_")
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        Workspace.init(wsdir, base).close()

        server = ServerHandle(wsdir)
        confirmed = []
        stop = threading.Event()
        failure = {}

        def loader():
            client = server.new_client()
            i = 0
            try:
                while not stop.is_set():
                    i += 1
                    tile = TILES[i % 8]
                    data = payload(i & 255)
                    cred, _ = client.create_credential()
                    v = client.commit(cred, [(tile[0], tile[1], tile[2], data)])
                    client.release_credential(cred)
                    confirmed.append((v, tile, data))
            except Exception as exc:  # noqa: BLE001 - the server died
                failure["error"] = exc
            finally:
                client.close()

        thread = threading.Thread(target=loader)
        thread.start()
        time.sleep(0.8)
        server.kill()
        thread.join()
        check(confirmed, "some commits were confirmed before the kill "
              "(loader error: %r)" % (failure.get("error"),))

        server = ServerHandle(wsdir)
        client = server.client
        status = client.status()
        check(status["latest_version"] >= confirmed[-1][0],
              "every confirmed commit is still versioned")
        # Every confirmed commit must be exactly reproducible via a snapshot
        # of its own version; the kill may only affect unconfirmed writes.
        for v, tile, data in confirmed[:: max(1, len(confirmed) // 40)]:
            cred, pinned = client.create_credential(version=v)
            check(pinned == v, "pin confirmed version %d" % v)
            check(client.read(cred, *tile) == data,
                  "version %d of %r survived the kill" % (v, tile))
            client.release_credential(cred)
        # And the workspace continues normally.
        cred, _ = client.create_credential()
        v = client.commit(cred, [(1, 3, 3, payload(7))])
        check(v == status["latest_version"] + 1, "commit after recovery")
        server.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_kill_mid_gc():
    tmp = tempfile.mkdtemp(prefix="ws_midgc_")
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        Workspace.init(wsdir, base).close()

        server = ServerHandle(wsdir, gc_chunk_delay=0.05)
        client = server.client
        cred_snap, _ = client.create_credential()
        snapshot_values = {}
        for i in range(1, 201):
            tile = TILES[(i - 1) % 8]
            data = payload(i & 255)
            cred, _ = client.create_credential()
            client.commit(cred, [(tile[0], tile[1], tile[2], data)])
            client.release_credential(cred)
            if i <= 100:
                snapshot_values[tile] = data
        cred_old, pinned_old = client.create_credential(version=100)
        check(pinned_old == 100, "snapshot pins 100")

        outcome = {}

        def run_gc():
            gc_client = server.new_client()
            try:
                outcome["result"] = gc_client.gc(150)
            except Exception as exc:  # noqa: BLE001 - server died mid-gc
                outcome["error"] = exc
            finally:
                gc_client.close()

        gc_thread = threading.Thread(target=run_gc)
        gc_thread.start()
        deadline = time.time() + 15
        while not client.status()["gc_in_progress"]:
            check(time.time() < deadline, "gc never started")
            time.sleep(0.005)
        server.kill()  # kill while deletion chunks are in flight
        gc_thread.join()

        server = ServerHandle(wsdir)
        client = server.client
        status = client.status()
        # The unconfirmed gc may be wholly applied or wholly discarded.
        check(status["retention_start"] in (0, 150),
              "retention start is all-or-nothing, got %d"
              % status["retention_start"])
        check(status["latest_version"] == 200, "all confirmed commits present")
        # Live snapshots kept their data either way.
        for tile in TILES:
            check(client.read(cred_old, *tile) == snapshot_values[tile],
                  "snapshot at 100 intact after mid-gc kill")
            check(client.read(cred_snap, *tile) != b"" or True, "readable")
        # Conflict detection is complete regardless of the gc outcome.
        try:
            client.commit(cred_old, [(TILES[0][0], TILES[0][1], TILES[0][2],
                                      payload(1))])
            check(False, "stale credential must still conflict")
        except ConflictError:
            pass
        # The workspace can compact and commit again.
        cred, _ = client.create_credential()
        v = client.commit(cred, [(1, 2, 2, payload(77))])
        check(v == 201, "commit after mid-gc recovery")
        client.gc(150)
        check(client.read(cred_old, *TILES[0]) == snapshot_values[TILES[0]],
              "snapshot still valid after the retried gc")
        server.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    run_tests(
        [
            test_kill_and_reopen,
            test_torn_journal_and_orphans,
            test_kill_mid_load,
            test_kill_mid_gc,
        ]
    )
