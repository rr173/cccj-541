"""Server-level tests: one process, many concurrent callers.

Run directly: python tests/test_server.py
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

from psd_workspace import ConflictError, Workspace, WorkspaceError  # noqa: E402


def fresh_server(gc_chunk_delay=0.0):
    tmp = tempfile.mkdtemp(prefix="ws_srv_")
    base = make_base(os.path.join(tmp, "base.psd"))
    wsdir = os.path.join(tmp, "ws")
    ws = Workspace.init(wsdir, base)
    ws.close()
    return tmp, ServerHandle(wsdir, gc_chunk_delay=gc_chunk_delay)


def data_for(tag, n):
    return bytes([(tag + n) & 255, tag & 255, n & 255]) * (128 * 128)


def test_protocol_smoke():
    tmp, server = fresh_server()
    try:
        client = server.client
        info = client.info()
        check(info["canvas"] == [512, 512], "info canvas")
        check(len(info["layers"]) == 3, "info layers")
        status = client.status()
        check(status["latest_version"] == 0, "fresh server at version 0")
        check(status["gc_in_progress"] is False, "no gc running")

        cred, base_v = client.create_credential()
        check(base_v == 0, "credential pins current version")
        tile = client.read(cred, 1, 0, 0)
        check(len(tile) == 128 * 128 * 3, "tile is 128x128 RGB8")
        check(client.read(None, 1, 0, 0) == tile, "current read matches")

        v = client.commit(cred, [(1, 0, 0, data_for(1, 1))])
        check(v == 1, "commit returns version")
        check(client.read(None, 1, 0, 0) == data_for(1, 1), "commit visible")
        client.release_credential(cred)
        try:
            client.read(cred, 1, 0, 0)
            check(False, "released credential must fail")
        except WorkspaceError as exc:
            check(exc.code == "released_credential", "release code")
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_concurrent_disjoint_writers():
    tmp, server = fresh_server()
    try:
        thread_count = 8
        commits_per_thread = 25
        versions = []
        versions_lock = threading.Lock()
        errors = []

        def worker(index):
            try:
                client = server.new_client()
                tile = (1, index % 4, index // 4)  # 8 disjoint tiles of layer 1
                for j in range(commits_per_thread):
                    cred, _ = client.create_credential()
                    v = client.commit(cred, [(tile[0], tile[1], tile[2],
                                              data_for(index, j))])
                    client.release_credential(cred)
                    with versions_lock:
                        versions.append(v)
                client.close()
            except Exception as exc:  # noqa: BLE001
                errors.append((index, exc))

        threads = [
            threading.Thread(target=worker, args=(i,)) for i in range(thread_count)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check(not errors, "worker errors: %r" % (errors,))
        check(sorted(versions) == list(range(1, 201)),
              "200 concurrent commits yield contiguous versions 1..200")

        client = server.client
        check(client.status()["latest_version"] == 200, "latest is 200")
        for i in range(thread_count):
            tile = (1, i % 4, i // 4)
            got = client.read(None, *tile)
            check(got == data_for(i, commits_per_thread - 1),
                  "tile %r kept its writer's last commit" % (tile,))
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_same_base_disjoint_and_racing_commits():
    tmp, server = fresh_server()
    try:
        client = server.client
        # Two editors pin the same version and change disjoint tiles: both kept.
        cred_p, base_p = client.create_credential()
        cred_q, base_q = client.create_credential()
        check(base_p == base_q == 0, "same base version")
        v1 = client.commit(cred_p, [(1, 0, 0, data_for(1, 0))])
        v2 = client.commit(cred_q, [(1, 1, 0, data_for(2, 0))])
        check((v1, v2) == (1, 2), "both commits land")
        check(client.read(None, 1, 0, 0) == data_for(1, 0), "first change kept")
        check(client.read(None, 1, 1, 0) == data_for(2, 0), "second change kept")

        # Eight callers race the same tile from the same base: exactly one wins.
        cred_r, base_r = client.create_credential()
        barrier = threading.Barrier(8)
        outcomes = []
        outcomes_lock = threading.Lock()

        def racer(index):
            cred, pinned = server.new_client().create_credential()
            c = server.new_client()
            check(pinned == base_r, "racer pins the racing base")
            barrier.wait()
            try:
                v = c.commit(cred, [(2, 3, 3, data_for(9, index))])
                with outcomes_lock:
                    outcomes.append(("ok", v, index))
            except ConflictError as exc:
                with outcomes_lock:
                    outcomes.append(("conflict", exc.conflicts, index))
            finally:
                c.close()

        racers = [threading.Thread(target=racer, args=(i,)) for i in range(8)]
        for t in racers:
            t.start()
        for t in racers:
            t.join()
        wins = [o for o in outcomes if o[0] == "ok"]
        losses = [o for o in outcomes if o[0] == "conflict"]
        check(len(wins) == 1, "exactly one racer wins, got %r" % (outcomes,))
        check(len(losses) == 7, "seven racers see the conflict")
        for _, conflicts, _ in losses:
            check(conflicts == [(2, 3, 3)], "conflict names the raced tile")
        winner = wins[0][2]
        check(client.read(None, 2, 3, 3) == data_for(9, winner),
              "the winner's data is what current readers see")
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_credential_of_specified_version():
    tmp, server = fresh_server()
    try:
        client = server.client
        written = []
        for i in range(5):
            cred, _ = client.create_credential()
            data = data_for(5, i)
            client.commit(cred, [(1, 0, 0, data)])
            written.append(data)
            client.release_credential(cred)
        cred, pinned = client.create_credential(version=2)
        check(pinned == 2, "specified version echoed")
        check(client.read(cred, 1, 0, 0) == written[1],
              "credential at version 2 sees the second commit")
        check(client.read(None, 1, 0, 0) == written[4], "current sees the last")
        client.release_credential(cred)
        try:
            client.create_credential(version=99)
            check(False, "future version must fail")
        except WorkspaceError as exc:
            check(exc.code == "version_out_of_range", "range code")
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_gc_exclusion_and_graceful_shutdown():
    tmp, server = fresh_server(gc_chunk_delay=0.05)
    try:
        client = server.client
        for i in range(1, 101):
            cred, _ = client.create_credential()
            client.commit(cred, [(1, (i - 1) % 4, ((i - 1) // 4) % 2,
                                  data_for(3, i))])
            client.release_credential(cred)

        outcome = {}

        def run_gc(start, key):
            gc_client = server.new_client()
            try:
                outcome[key] = ("ok", gc_client.gc(start))
            except WorkspaceError as exc:
                outcome[key] = ("error", exc.code)
            finally:
                gc_client.close()

        first = threading.Thread(target=run_gc, args=(50, "first"))
        first.start()
        deadline = time.time() + 15
        while not client.status()["gc_in_progress"]:
            check(time.time() < deadline, "first gc never started")
            time.sleep(0.002)
        # A second compaction is rejected while the first one runs.
        run_gc(60, "second")
        check(outcome["second"] == ("error", "gc_in_progress"),
              "concurrent gc rejected, got %r" % (outcome["second"],))
        first.join()
        check(outcome["first"][0] == "ok", "first gc succeeds")
        check(client.status()["retention_start"] == 50, "retention advanced")

        # Graceful shutdown during another compaction: the server lets the
        # gc finish, then stops, and the workspace reopens consistently.
        for i in range(101, 301):
            cred, _ = client.create_credential()
            client.commit(cred, [(1, (i - 1) % 4, ((i - 1) // 4) % 2,
                                  data_for(4, i))])
            client.release_credential(cred)
        third = threading.Thread(target=run_gc, args=(150, "third"))
        third.start()
        deadline = time.time() + 15
        while not client.status()["gc_in_progress"]:
            check(time.time() < deadline, "third gc never started")
            time.sleep(0.002)
        client.shutdown()
        third.join()
        server.proc.wait(timeout=30)
        check(server.proc.returncode == 0, "server exits cleanly")

        ws = Workspace.open(server.workspace)
        status = ws.status()
        check(status["retention_start"] == 150,
              "in-flight gc completed and persisted, got %d"
              % status["retention_start"])
        check(status["latest_version"] == 300, "commits persisted")
        ws.close()
    finally:
        if server.proc.poll() is None:
            server.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    run_tests(
        [
            test_protocol_smoke,
            test_concurrent_disjoint_writers,
            test_same_base_disjoint_and_racing_commits,
            test_credential_of_specified_version,
            test_gc_exclusion_and_graceful_shutdown,
        ]
    )
