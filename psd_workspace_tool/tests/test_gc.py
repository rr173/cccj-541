"""Acceptance scenario: 2048 overwrites, two retained snapshots, 24 MiB cap.

Eight fixed swatch tiles are overwritten 2048 times with incompressible
random RGB8.  One snapshot is kept from before the first overwrite and one
from after the 32nd.  The retention start then moves to just before the
last 16 overwrites while a non-conflicting single-tile commit lands
mid-compaction.  When compaction returns, both old snapshots must still
read correctly, conflict detection must be intact, and the workspace must
fit 24 MiB of actually allocated disk (payloads, journal, temp files and
any deleted-but-open files; the base draft itself is excluded and lives
outside the workspace directory).

Run directly: python tests/test_gc.py
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    ServerHandle,
    allocated_bytes,
    check,
    deleted_open_files,
    make_base,
    run_tests,
)

from psd_workspace import (  # noqa: E402
    TILE,
    TILE_BYTES,
    BaseDraft,
    ConflictError,
    Workspace,
    WorkspaceError,
)

OVERWRITES = 2048
KEEP_LAST = 16
RETENTION_START = OVERWRITES - KEEP_LAST  # 2032
SECOND_SNAPSHOT_AT = 32
BUDGET = 24 * 1024 * 1024

# Eight fixed tiles of the full-canvas middle layer (layer index 1).
TILES = [(1, tx, ty) for ty in (0, 1) for tx in range(4)]
FRESH_TILE = (1, 0, 2)  # never overwritten


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def test_acceptance_24mib():
    tmp = tempfile.mkdtemp(prefix="ws_accept_")
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        base_sha_before = sha256_file(base)
        wsdir = os.path.join(tmp, "ws")
        ws = Workspace.init(wsdir, base)
        ws.close()

        server = ServerHandle(wsdir, gc_chunk_delay=0.01)
        try:
            client = server.client
            t0 = time.time()

            # Snapshot before the first overwrite.
            cred_a, pinned_a = client.create_credential()
            check(pinned_a == 0, "snapshot A pins the untouched base")

            as_of_32 = {}  # tile -> data as of version 32
            latest = {}  # tile -> data of the newest write
            cred_b = None
            for i in range(1, OVERWRITES + 1):
                tile = TILES[(i - 1) % 8]
                data = os.urandom(TILE_BYTES)
                cred, _ = client.create_credential()
                v = client.commit(cred, [(tile[0], tile[1], tile[2], data)])
                check(v == i, "overwrite %d gets version %d" % (i, i))
                client.release_credential(cred)
                latest[tile] = data
                if i <= SECOND_SNAPSHOT_AT:
                    as_of_32[tile] = data
                if i == SECOND_SNAPSHOT_AT:
                    cred_b, pinned_b = client.create_credential()
                    check(pinned_b == SECOND_SNAPSHOT_AT, "snapshot B pins 32")
                if i % 256 == 0:
                    print("    ... %d/%d overwrites (%.1fs)"
                          % (i, OVERWRITES, time.time() - t0))
            load_seconds = time.time() - t0

            # --- compaction with a concurrent commit ---------------------
            outcome = {}

            def run_gc():
                gc_client = server.new_client()
                try:
                    outcome["gc"] = gc_client.gc(RETENTION_START)
                finally:
                    gc_client.close()
                outcome["gc_returned_at"] = time.monotonic()

            gc_thread = threading.Thread(target=run_gc)
            outcome["gc_started_at"] = time.monotonic()
            gc_thread.start()

            # Wait until compaction is actually in flight.
            deadline = time.time() + 30
            while True:
                status = client.status()
                if status["gc_in_progress"]:
                    break
                check(time.time() < deadline, "gc never started")
                time.sleep(0.002)

            # Both old snapshots keep reading while compaction runs.
            draft = BaseDraft(base)
            for tile in TILES:
                check(
                    client.read(cred_a, *tile)
                    == draft.read_rect(tile[0], tile[1] * TILE, tile[2] * TILE,
                                       TILE, TILE),
                    "during gc, snapshot A still reads the base colour",
                )
                check(client.read(cred_b, *tile) == as_of_32[tile],
                      "during gc, snapshot B still reads version 32")

            # A non-conflicting single-tile commit issued after gc started
            # must be confirmed before gc returns.
            cred_c, pinned_c = client.create_credential()
            check(pinned_c == OVERWRITES, "mid-gc credential pins the tip")
            mid_gc_data = os.urandom(TILE_BYTES)
            v_mid = client.commit(
                cred_c, [(TILES[0][0], TILES[0][1], TILES[0][2], mid_gc_data)]
            )
            outcome["commit_confirmed_at"] = time.monotonic()
            check(v_mid == OVERWRITES + 1, "mid-gc commit is version 2049")
            latest[TILES[0]] = mid_gc_data

            gc_thread.join()
            gc_result = outcome["gc"]
            check(outcome["commit_confirmed_at"] < outcome["gc_returned_at"],
                  "the mid-gc commit was confirmed before gc returned")
            check(gc_result["retention_start"] == RETENTION_START,
                  "gc reports the new retention start")
            client.release_credential(cred_c)

            # --- post-compaction state ------------------------------------
            # Both old snapshots are still valid.
            for tile in TILES:
                check(
                    client.read(cred_a, *tile)
                    == draft.read_rect(tile[0], tile[1] * TILE, tile[2] * TILE,
                                       TILE, TILE),
                    "snapshot A valid after gc",
                )
                check(client.read(cred_b, *tile) == as_of_32[tile],
                      "snapshot B valid after gc")
            check(
                client.read(cred_b, *FRESH_TILE)
                == draft.read_rect(FRESH_TILE[0], FRESH_TILE[1] * TILE,
                                   FRESH_TILE[2] * TILE, TILE, TILE),
                "snapshot B reads base colour for a never-written tile",
            )
            # Current version reflects every write, including the mid-gc one.
            for tile in TILES:
                check(client.read(None, *tile) == latest[tile],
                      "current version has the newest write of %r" % (tile,))

            # Old credentials still report conflicts (no history was lost
            # that conflict detection needs) and can still commit.
            try:
                client.commit(cred_b, [(TILES[1][0], TILES[1][1], TILES[1][2],
                                        os.urandom(TILE_BYTES))])
                check(False, "stale credential must conflict")
            except ConflictError as exc:
                check(exc.conflicts == [TILES[1]], "conflict names the tile")
            cred_fresh, _ = client.create_credential()
            v_fresh = client.commit(
                cred_fresh,
                [(FRESH_TILE[0], FRESH_TILE[1], FRESH_TILE[2],
                  os.urandom(TILE_BYTES))],
            )
            check(v_fresh == OVERWRITES + 2, "post-gc commit lands")

            # The retention start gates new credentials only.
            try:
                client.create_credential(version=RETENTION_START - 1)
                check(False, "pre-start version must be rejected")
            except WorkspaceError as exc:
                check(exc.code == "version_out_of_range", "gating code")
            cred_at_start, pinned_start = client.create_credential(
                version=RETENTION_START
            )
            check(pinned_start == RETENTION_START, "start version allowed")
            client.release_credential(cred_at_start)

            # --- the 24 MiB budget ----------------------------------------
            status = client.status()
            expected_files = 8 + 8 + KEEP_LAST + 2  # pins, baseline, tail, +2
            check(status["data_files"] == expected_files,
                  "payload files after gc: got %d, expected %d"
                  % (status["data_files"], expected_files))
            allocated = allocated_bytes(wsdir)
            deleted_open = deleted_open_files(server.proc.pid)
            deleted_bytes = sum(size for _name, size in deleted_open)
            total = allocated + deleted_bytes
            print("    workspace allocated: %.2f MiB (deleted-but-open: %d B, "
                  "payloads: %d, journal: %d B, load: %.1fs)"
                  % (allocated / 2**20, deleted_bytes, status["data_files"],
                     status["journal_bytes"], load_seconds))
            check(not deleted_open,
                  "no deleted-but-open files may linger: %r" % (deleted_open,))
            check(total <= BUDGET,
                  "workspace uses %d byte(s), budget is %d" % (total, BUDGET))
            check(sha256_file(base) == base_sha_before,
                  "the base draft is byte-identical after everything")

            # --- kill -9 and reopen: confirmed state must survive ---------
            server.kill()
            server = ServerHandle(wsdir)
            client = server.client
            status = client.status()
            check(status["latest_version"] == OVERWRITES + 2,
                  "confirmed commits survive the kill")
            check(status["retention_start"] == RETENTION_START,
                  "confirmed retention start survives the kill")
            for tile in TILES:
                check(client.read(cred_a, *tile) == draft.read_rect(
                    tile[0], tile[1] * TILE, tile[2] * TILE, TILE, TILE),
                    "snapshot A survives the kill")
                check(client.read(cred_b, *tile) == as_of_32[tile],
                      "snapshot B survives the kill")
            try:
                client.read(cred_c, *TILES[0])
                check(False, "released credential must stay released")
            except WorkspaceError as exc:
                check(exc.code == "released_credential", "released code")
            try:
                client.commit(cred_b, [(TILES[2][0], TILES[2][1], TILES[2][2],
                                        os.urandom(TILE_BYTES))])
                check(False, "conflict detection must survive the kill")
            except ConflictError:
                pass

            # The workspace keeps working: commit and compact again.
            cred_d, _ = client.create_credential()
            v_next = client.commit(
                cred_d, [(TILES[3][0], TILES[3][1], TILES[3][2],
                          os.urandom(TILE_BYTES))]
            )
            check(v_next == OVERWRITES + 3, "commits continue after reopen")
            second = client.gc(OVERWRITES + 1)
            check(second["retention_start"] == OVERWRITES + 1, "second gc")
            check(client.read(cred_b, *TILES[3]) == as_of_32[TILES[3]],
                  "snapshot B still valid after the second gc")
            allocated = allocated_bytes(wsdir)
            check(allocated <= BUDGET,
                  "still within budget after the second gc: %d" % allocated)
            draft.close()
            server.stop()
        finally:
            if server.proc.poll() is None:
                server.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    run_tests([test_acceptance_24mib])
