"""In-process workspace semantics: tiles, layers, snapshots, conflicts, gc.

Run directly: python tests/test_workspace.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    TILE,
    TILE_BYTES,
    check,
    make_base,
    pattern_layer,
    run_tests,
    solid_layer,
    write_psd,
)

from psd_workspace import BaseDraft, ConflictError, Workspace, WorkspaceError  # noqa: E402


def tile_bytes(seed):
    return bytes([(seed + i) & 255 for i in range(0, TILE_BYTES, 1)])


def expect_error(code, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except WorkspaceError as exc:
        check(exc.code == code, "expected error %r, got %r (%s)" % (code, exc.code, exc))
        return exc
    raise AssertionError("expected WorkspaceError %r from %s" % (code, fn))


def fresh_dir():
    return tempfile.mkdtemp(prefix="ws_test_")


def test_layer_geometry_and_base_reads():
    tmp = fresh_dir()
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        ws = Workspace.init(os.path.join(tmp, "ws"), base)
        info = ws.info()
        check(info["canvas"] == [512, 512], "canvas")
        check([l["name"] for l in info["layers"]] == ["top", "mid", "bottom"],
              "layer order must be top-to-bottom, index 0 = top")
        check(info["layers"][0]["bbox"] == [128, 128, 384, 384], "top bbox")

        # Cross-check base reads against an independent decode of the draft.
        draft = BaseDraft(base)
        for layer in (0, 1, 2):
            for tx, ty in ((0, 0), (1, 1), (3, 3), (2, 0)):
                if layer == 0 and not (1 <= tx <= 2 and 1 <= ty <= 2):
                    continue  # outside the partial top layer
                want = draft.read_rect(layer, tx * TILE, ty * TILE, TILE, TILE)
                got = ws.read(None, layer, tx, ty)
                check(got == want, "base tile layer %d (%d,%d)" % (layer, tx, ty))
        draft.close()

        # Tiles must fall fully inside both canvas and layer bounds.
        expect_error("invalid_tile", ws.read, None, 0, 0, 0)   # top layer starts at 128
        expect_error("invalid_tile", ws.read, None, 0, 3, 3)   # top layer ends at 384
        ws.read(None, 0, 1, 1)  # inside top layer: fine
        expect_error("invalid_tile", ws.read, None, 1, 4, 0)   # outside canvas
        expect_error("invalid_tile", ws.read, None, 1, 0, 4)
        expect_error("invalid_tile", ws.read, None, 1, -1, 0)
        expect_error("invalid_tile", ws.read, None, 9, 0, 0)   # no such layer
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_canvas_not_multiple_of_tile():
    tmp = fresh_dir()
    try:
        base = os.path.join(tmp, "base.psd")
        write_psd(base, 500, 400, [pattern_layer("only", 0, 0, 500, 400, seed=7)])
        ws = Workspace.init(os.path.join(tmp, "ws"), base)
        ws.read(None, 0, 2, 2)  # 256..384 inside 500x400
        expect_error("invalid_tile", ws.read, None, 0, 3, 0)  # 384..512 exceeds 500
        expect_error("invalid_tile", ws.read, None, 0, 0, 3)  # 384..512 exceeds 400
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_snapshot_commit_conflict():
    tmp = fresh_dir()
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        ws = Workspace.init(os.path.join(tmp, "ws"), base)
        cred0, v0 = ws.create_credential()
        check(v0 == 0, "first credential pins version 0")
        base_tile = ws.read(cred0, 1, 0, 0)

        data1 = tile_bytes(11)
        v1 = ws.commit(cred0, [(1, 0, 0, data1)])
        check(v1 == 1, "first commit is version 1")
        check(ws.read(None, 1, 0, 0) == data1, "current sees the commit")
        check(ws.read(cred0, 1, 0, 0) == base_tile, "snapshot still sees the base")

        cred1, v1b = ws.create_credential()
        check(v1b == 1, "second credential pins version 1")
        check(ws.read(cred1, 1, 0, 0) == data1, "credential at 1 sees the commit")

        # Same tile, older base: conflict, and the batch is rejected whole.
        exc = expect_error("conflict", ws.commit, cred0,
                           [(1, 0, 0, tile_bytes(22)), (1, 2, 2, tile_bytes(23))])
        check(isinstance(exc, ConflictError), "conflict type")
        check(exc.conflicts == [(1, 0, 0)], "conflicting tile reported")
        check(ws.read(None, 1, 2, 2) != tile_bytes(23),
              "rejected batch must not appear at all")
        check(ws.status()["latest_version"] == 1, "rejected batch consumes no version")

        # Disjoint tiles on the same base version both land and both survive.
        v2 = ws.commit(cred0, [(1, 1, 0, tile_bytes(33))])
        v3 = ws.commit(cred0, [(1, 2, 0, tile_bytes(44))])
        check((v2, v3) == (2, 3), "versions increase")
        check(ws.read(None, 1, 1, 0) == tile_bytes(33), "first disjoint batch kept")
        check(ws.read(None, 1, 2, 0) == tile_bytes(44), "second disjoint batch kept")

        # Writing the original colour back still counts as a write.
        cred3, _ = ws.create_credential()
        v4 = ws.commit(cred3, [(1, 0, 0, base_tile)])
        check(v4 == 4, "write-back commits")
        check(ws.read(None, 1, 0, 0) == base_tile, "value restored to base colour")
        expect_error("conflict", ws.commit, cred1, [(1, 0, 0, tile_bytes(55))])

        # A credential stays usable for several commits until released.
        ws.release_credential(cred0)
        expect_error("released_credential", ws.read, cred0, 1, 0, 0)
        expect_error("released_credential", ws.commit, cred0,
                     [(1, 3, 3, tile_bytes(66))])
        expect_error("released_credential", ws.release_credential, cred0)
        expect_error("unknown_credential", ws.read, 99999, 1, 0, 0)
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_commit_validation():
    tmp = fresh_dir()
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        ws = Workspace.init(os.path.join(tmp, "ws"), base)
        cred, _ = ws.create_credential()
        expect_error("empty_batch", ws.commit, cred, [])
        expect_error("bad_tile_data", ws.commit, cred, [(1, 0, 0, b"\x00" * 10)])
        expect_error("duplicate_tile", ws.commit, cred,
                     [(1, 0, 0, tile_bytes(1)), (1, 0, 0, tile_bytes(2))])
        expect_error("invalid_tile", ws.commit, cred, [(0, 0, 0, tile_bytes(1))])
        expect_error("unknown_credential", ws.commit, None, [(1, 0, 0, tile_bytes(1))])
        expect_error("version_out_of_range", ws.create_credential, 5)
        expect_error("version_out_of_range", ws.create_credential, -1)
        check(ws.status()["latest_version"] == 0, "no version consumed by failures")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_reopen_keeps_everything():
    tmp = fresh_dir()
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        ws = Workspace.init(wsdir, base)
        cred_keep, _ = ws.create_credential()
        cred_gone, _ = ws.create_credential()
        base_tile = ws.read(cred_keep, 1, 0, 0)
        v1 = ws.commit(cred_keep, [(1, 0, 0, tile_bytes(1))])
        cred_v1, _ = ws.create_credential()
        ws.release_credential(cred_gone)
        ws.gc(1)
        ws.close()

        ws = Workspace.open(wsdir)
        check(ws.status()["latest_version"] == v1, "version survives reopen")
        check(ws.status()["retention_start"] == 1, "retention start survives reopen")
        check(ws.read(cred_keep, 1, 0, 0) == base_tile,
              "kept credential still reads version 0 after gc and reopen")
        check(ws.read(cred_v1, 1, 0, 0) == tile_bytes(1),
              "credential at version 1 still reads the commit")
        check(ws.read(None, 1, 0, 0) == tile_bytes(1), "commit survives reopen")
        expect_error("released_credential", ws.read, cred_gone, 1, 0, 0)
        expect_error("version_out_of_range", ws.create_credential, 0)
        cred, _ = ws.create_credential()
        v2 = ws.commit(cred, [(1, 1, 1, tile_bytes(2))])
        check(v2 == v1 + 1, "versions continue after reopen")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_gc_in_process():
    tmp = fresh_dir()
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        ws = Workspace.init(os.path.join(tmp, "ws"), base)
        tiles = [(1, tx, ty) for ty in (0, 1) for tx in range(4)]  # 8 tiles
        values = {}  # tile -> (version, data) of every write, for reference

        cred_a, _ = ws.create_credential()  # pins version 0
        for i in range(40):
            cred, _ = ws.create_credential()
            key = tiles[i % 8]
            data = tile_bytes(100 + i)
            v = ws.commit(cred, [(key[0], key[1], key[2], data)])
            check(v == i + 1, "sequential versions")
            values[key] = (v, data)
            ws.release_credential(cred)
            if i == 19:
                cred_b, bbase = ws.create_credential()  # pins version 20
                check(bbase == 20, "cred_b pins 20")
        snapshot_b = {}
        for key in tiles:
            snapshot_b[key] = ws.read(cred_b, *key)

        result = ws.gc(30)
        check(result["retention_start"] == 30, "gc returns the new start")
        expect_error("version_out_of_range", ws.create_credential, 29)
        ws.create_credential(30)

        # Both old snapshots still read exactly what they pinned.
        draft = BaseDraft(base)
        for key in tiles:
            check(ws.read(cred_a, *key) == draft.read_rect(
                key[0], key[1] * TILE, key[2] * TILE, TILE, TILE),
                "cred_a sees the base draft")
            check(ws.read(cred_b, *key) == snapshot_b[key],
                "cred_b survives compaction")
        draft.close()

        # Old credentials still detect conflicts and can still commit.
        written_tile = tiles[0]
        expect_error("conflict", ws.commit, cred_b,
                     [(written_tile[0], written_tile[1], written_tile[2],
                       tile_bytes(200))])
        fresh_tile = (1, 0, 2)  # never written
        v41 = ws.commit(cred_b, [(fresh_tile[0], fresh_tile[1], fresh_tile[2],
                                  tile_bytes(201))])
        check(v41 == 41, "old credential can still commit after gc")
        check(ws.read(None, *fresh_tile) == tile_bytes(201), "commit visible")
        check(ws.read(cred_b, *fresh_tile) != tile_bytes(201),
              "snapshot semantics: cred_b still sees its own version")

        expect_error("retention_regress", ws.gc, 25)
        expect_error("unknown_version", ws.gc, 9999)
        ws.gc(41)  # compaction can move forward again
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_psb_and_raw_compression():
    tmp = fresh_dir()
    try:
        base = os.path.join(tmp, "base.psb")
        write_psd(
            base,
            384,
            384,
            [
                solid_layer("top", 0, 0, 128, 128, (9, 8, 7)),
                pattern_layer("bottom", 0, 0, 384, 384, seed=3),
            ],
            version=2,
            layer_compression=0,  # raw channels
        )
        ws = Workspace.init(os.path.join(tmp, "ws"), base)
        check(ws.read(None, 0, 0, 0) == bytes([9, 8, 7]) * (TILE * TILE),
              "raw PSB top layer tile")
        data = tile_bytes(77)
        cred, _ = ws.create_credential()
        ws.commit(cred, [(1, 1, 1, data)])
        check(ws.read(None, 1, 1, 1) == data, "commit over PSB works")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_workspace_lock_and_base_immutability():
    tmp = fresh_dir()
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        ws = Workspace.init(wsdir, base)
        expect_error("workspace_in_use", Workspace.open, wsdir)
        ws.close()

        with open(base, "r+b") as fp:  # simulate a modified base draft
            fp.seek(40)
            fp.write(b"\x99")
        expect_error("base_mismatch", Workspace.open, wsdir)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    run_tests(
        [
            test_layer_geometry_and_base_reads,
            test_canvas_not_multiple_of_tile,
            test_snapshot_commit_conflict,
            test_commit_validation,
            test_reopen_keeps_everything,
            test_gc_in_process,
            test_psb_and_raw_compression,
            test_workspace_lock_and_base_immutability,
        ]
    )
