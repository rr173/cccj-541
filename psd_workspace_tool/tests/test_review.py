"""Trial sheets, cross-sheet approval orders, and atomic print delivery.

Run directly: python tests/test_review.py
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
    TILE_BYTES,
    ServerHandle,
    check,
    make_base,
    run_tests,
)

from psd_workspace import (  # noqa: E402
    BaseDraft,
    ConflictError,
    ReleaseConflictError,
    Workspace,
    WorkspaceError,
)

TILE_A = (1, 0, 0)
TILE_B = (1, 1, 0)
TILE_C = (1, 2, 0)
TILE_D = (1, 3, 3)
GC_TILES = [(1, tx, ty) for ty in (0, 1) for tx in range(4)]


def color(seed: int) -> bytes:
    return bytes([(seed + i) & 255 for i in range(TILE_BYTES)])


def expect_error(code, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except WorkspaceError as exc:
        check(exc.code == code, "expected %r, got %r (%s)" % (code, exc.code, exc))
        return exc
    raise AssertionError("expected WorkspaceError %r" % code)


def fresh_workspace():
    tmp = tempfile.mkdtemp(prefix="ws_review_")
    base = make_base(os.path.join(tmp, "base.psd"))
    wsdir = os.path.join(tmp, "ws")
    ws = Workspace.init(wsdir, base)
    return tmp, base, wsdir, ws


def test_named_sheets_branch_from_base_and_isolate_colours():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        base_a = ws.read(None, *TILE_A)
        base_b = ws.read(None, *TILE_B)

        sheet_a = ws.create_trial_sheet("editor-a")
        sheet_b = ws.create_trial_sheet("editor-b", 0)
        check(tuple(sheet_a) == (1, 0), "SheetRef unpacks id and base")
        check(int(sheet_b) == 2 and sheet_b.base_version == 0, "second sheet id")

        rev_a = ws.submit_trial(sheet_a, [(TILE_A[0], TILE_A[1], TILE_A[2], color(11))])
        rev_b1 = ws.submit_trial(
            sheet_b,
            [
                (TILE_A[0], TILE_A[1], TILE_A[2], color(22)),
                (TILE_B[0], TILE_B[1], TILE_B[2], color(23)),
            ],
        )
        check((rev_a, rev_b1) == (1, 2), "trial revisions are globally ordered")

        check(ws.read_trial(sheet_a, *TILE_A) == color(11), "sheet A own colour")
        check(ws.read_trial(sheet_b, *TILE_A) == color(22), "sheet B own colour")
        check(ws.read_trial(sheet_b, *TILE_B) == color(23), "sheet B second tile")
        check(ws.read_trial(sheet_a, *TILE_B) == base_b, "untried cell inherits base")
        check(ws.read_trial("editor-a", *TILE_A) == color(11), "sheet name resolves")

        check(ws.read(None, *TILE_A) == base_a, "trials do not touch formal A")
        check(ws.read(None, *TILE_B) == base_b, "trials do not touch formal B")
        check(ws.status()["latest_version"] == 0, "trial edits consume no formal version")

        sheets = {sheet["name"]: sheet for sheet in ws.list_trial_sheets()}
        check(set(sheets) == {"editor-a", "editor-b"}, "named sheets listed")
        check(sheets["editor-a"]["tile_count"] == 1, "A has one tried tile")
        check(sheets["editor-b"]["tile_count"] == 2, "B has two tried tiles")
        check(ws.get_trial_sheet("editor-b")["base_version"] == 0, "base recorded")

        expect_error("trial_sheet_name_exists", ws.create_trial_sheet, "editor-a")
        expect_error("unknown_trial_sheet", ws.read_trial, "missing", *TILE_A)
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_approval_pins_revision_and_validates_selection():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        sheet_a = ws.create_trial_sheet("a")
        sheet_b = ws.create_trial_sheet("b")
        old_a = color(101)
        ws.submit_trial(sheet_a, [(TILE_A[0], TILE_A[1], TILE_A[2], old_a)])
        old_b = color(202)
        ws.submit_trial(sheet_b, [(TILE_B[0], TILE_B[1], TILE_B[2], old_b)])

        # The same formal target cannot occur twice on one release order,
        # even when it is circled from two different trial sheets.
        expect_error(
            "duplicate_tile",
            ws.create_release_order,
            [(sheet_a, [TILE_A]), (sheet_b, [TILE_A, TILE_B])],
        )
        expect_error(
            "tile_not_trialed",
            ws.create_release_order,
            [(sheet_a, [TILE_D])],
        )
        expect_error("empty_release_order", ws.create_release_order, [])
        expect_error("unknown_trial_sheet", ws.create_release_order, [("nope", [TILE_A])])

        order = ws.create_release_order(
            [
                {"sheet": "a", "tiles": [TILE_A]},
                (sheet_b, [TILE_B]),
            ],
            name="cross-sheet",
        )
        check(int(order) == 1 and order.status == "approved", "order id and state")
        approval = ws.get_release_order(order)
        approved_a_rev = approval["items"][0]["r"]
        check(approval["tiles"] == [list(TILE_A), list(TILE_B)], "order targets")

        # A later trial submission must not move the captured approval.
        new_a = color(102)
        ws.submit_trial(sheet_a, [(TILE_A[0], TILE_A[1], TILE_A[2], new_a)])
        check(ws.read_trial(sheet_a, *TILE_A) == new_a, "sheet sees newest trial")
        check(
            ws.read_release_order_tile(order, *TILE_A) == old_a,
            "approval still reads the circled revision",
        )
        check(
            ws.read_release_order_tile(order, tile=TILE_B) == old_b,
            "approval helper accepts a tile tuple",
        )
        check(ws.status()["latest_version"] == 0, "approval changes no formal history")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_flexible_selection_shapes_are_accepted():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        keys = [(2, tx, ty) for tx, ty in ((0, 0), (1, 0), (2, 0), (3, 0), (0, 1))]
        sheet = ws.create_trial_sheet("shapes")
        ws.submit_trial(
            sheet,
            [
                (key[0], key[1], key[2], color(1100 + index))
                for index, key in enumerate(keys)
            ],
        )
        shapes = [
            [{"sheet": "shapes", "layer": keys[0][0], "tx": keys[0][1], "ty": keys[0][2]}],
            [{"sheet": sheet, "key": list(keys[1])}],
            {"shapes": [keys[2]]},
            [(sheet, keys[3])],
            [(sheet, *keys[4])],
        ]
        for index, selections in enumerate(shapes, start=1):
            order = ws.create_release_order(selections)
            receipt = ws.deliver_release_order(order)
            check(receipt["version"] == index, "flexible order %d gets version %d" % (index, index))
            key = keys[index - 1]
            check(ws.read(None, *key) == color(1100 + index - 1),
                  "flexible selection delivered %r" % (key,))
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_delivery_is_atomic_idempotent_and_hides_other_trials():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        sheet = ws.create_trial_sheet("group")
        selected_a = color(301)
        selected_b = color(302)
        pending_c = color(303)
        ws.submit_trial(
            sheet,
            [
                (TILE_A[0], TILE_A[1], TILE_A[2], selected_a),
                (TILE_B[0], TILE_B[1], TILE_B[2], selected_b),
                (TILE_C[0], TILE_C[1], TILE_C[2], pending_c),
            ],
        )
        order = ws.create_release_order([(sheet, [TILE_A, TILE_B])])

        receipt = ws.deliver_release_order(order)
        check(receipt["version"] == 1, "first delivery gets formal version 1")
        check(receipt["idempotent"] is False, "first receipt is not a replay")
        check(ws.status()["latest_version"] == 1, "one formal version")
        check(ws.read(None, *TILE_A) == selected_a, "selected A delivered")
        check(ws.read(None, *TILE_B) == selected_b, "selected B delivered atomically")
        check(ws.read(None, *TILE_C) != pending_c, "unselected trial stays private")
        check(ws.read_trial(sheet, *TILE_C) == pending_c, "pending trial remains")

        repeat = ws.deliver_release_order(order)
        check(repeat["version"] == 1, "repeat returns original version")
        check(repeat["idempotent"] is True, "repeat is marked idempotent")
        check(ws.status()["latest_version"] == 1, "repeat consumes no version")
        check(ws.get_release_order(order)["status"] == "delivered", "order receipt state")

        # Other circled cells can still be delivered later as one new version.
        second = ws.create_release_order([(sheet, [TILE_C])])
        second_receipt = ws.deliver_release_order(second)
        check(second_receipt["version"] == 2, "later release gets version 2")
        check(ws.read(None, *TILE_C) == pending_c, "later selected colour delivered")
        check(ws.deliver_release_order(second)["version"] == 2, "second order idempotent")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_release_conflicts_name_side_and_block_whole_order():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        base_b = ws.read(None, *TILE_B)
        sheet = ws.create_trial_sheet("drift")
        trial_a = color(401)
        trial_b = color(402)
        ws.submit_trial(
            sheet,
            [
                (TILE_A[0], TILE_A[1], TILE_A[2], trial_a),
                (TILE_B[0], TILE_B[1], TILE_B[2], trial_b),
            ],
        )

        # Trial-side drift after approval.
        trial_order = ws.create_release_order([(sheet, [TILE_A, TILE_B])])
        ws.submit_trial(sheet, [(TILE_A[0], TILE_A[1], TILE_A[2], color(403))])
        inspection = ws.check_release_order(trial_order)
        check(inspection["valid"] is False, "check reports stale order")
        check(
            any(c["side"] == "trial" and tuple(c["tile"]) == TILE_A for c in inspection["changes"]),
            "trial drift reported",
        )
        exc = expect_error("release_conflict", ws.deliver_release_order, trial_order)
        check(isinstance(exc, ConflictError), "release conflict is a ConflictError")
        check(exc.conflicts == [TILE_A], "unique contested tile")
        trial_changes = exc.changes
        check(len(trial_changes) == 1 and trial_changes[0]["side"] == "trial", "one trial change")
        check(trial_changes[0]["approved_revision"] != trial_changes[0]["current_revision"],
              "revision identities differ")
        check(ws.status()["latest_version"] == 0, "failed trial-drift delivery versions nothing")
        check(ws.read(None, *TILE_A) != color(403), "new trial colour not formal")
        check(ws.read(None, *TILE_B) != trial_b, "whole order withheld, including B")

        # Formal-side drift, including a write that restores the opening colour.
        formal_order = ws.create_release_order([(sheet, [TILE_B])])
        cred, _ = ws.create_credential()
        formal_first = color(410)
        ws.commit(cred, [(TILE_B[0], TILE_B[1], TILE_B[2], formal_first)])
        cred_current, _ = ws.create_credential()
        ws.commit(
            cred_current,
            [(TILE_B[0], TILE_B[1], TILE_B[2], color(411))],
        )
        cred_restore, _ = ws.create_credential()
        ws.commit(
            cred_restore,
            [(TILE_B[0], TILE_B[1], TILE_B[2], base_b)],
        )
        exc = expect_error("release_conflict", ws.deliver_release_order, formal_order)
        formal_changes = [c for c in exc.changes if c["side"] == "formal"]
        check(len(formal_changes) == 1, "one formal-side change")
        check(tuple(formal_changes[0]["tile"]) == TILE_B, "formal tile named")
        check(formal_changes[0]["last_version"] == 3, "full formal write log survives")
        check(ws.read(None, *TILE_B) == base_b, "colour was restored to opening value")
        check(ws.status()["latest_version"] == 3, "formal commits remain")
        check(ws.get_release_order(formal_order)["status"] == "approved", "order stays pending")

        # Resubmitting the identical trial bytes is still a new revision.
        same_sheet = ws.create_trial_sheet("same-colour")
        same_data = color(420)
        ws.submit_trial(same_sheet, [(TILE_C[0], TILE_C[1], TILE_C[2], same_data)])
        same_order = ws.create_release_order([(same_sheet, [TILE_C])])
        ws.submit_trial(same_sheet, [(TILE_C[0], TILE_C[1], TILE_C[2], bytes(same_data))])
        exc = expect_error("release_conflict", ws.deliver_release_order, same_order)
        check(exc.changes[0]["side"] == "trial", "identical resubmission counts as drift")

        # An unrelated formal tile does not invalidate a disjoint order.
        unrelated_sheet = ws.create_trial_sheet("unrelated")
        ws.submit_trial(unrelated_sheet, [(TILE_D[0], TILE_D[1], TILE_D[2], color(430))])
        unrelated_order = ws.create_release_order([(unrelated_sheet, [TILE_D])])
        ws.commit(cred_restore, [(TILE_A[0], TILE_A[1], TILE_A[2], color(431))])
        receipt = ws.deliver_release_order(unrelated_order)
        check(receipt["version"] == 5, "unrelated formal change does not block delivery")
        check(ws.read(None, *TILE_D) == color(430), "disjoint order delivered")
        check(ws.status()["latest_version"] == 5, "delivery adds exactly one version")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_reopen_preserves_sheets_approvals_and_receipts():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        sheet = ws.create_trial_sheet("persistent", 0)
        old_color = color(501)
        revision = ws.submit_trial(sheet, [(TILE_A[0], TILE_A[1], TILE_A[2], old_color)])
        pending = ws.create_release_order([(sheet, [TILE_A])], name="pending")
        delivered_sheet = ws.create_trial_sheet("delivered", 0)
        delivered_color = color(502)
        ws.submit_trial(
            delivered_sheet, [(TILE_B[0], TILE_B[1], TILE_B[2], delivered_color)]
        )
        delivered = ws.create_release_order(
            [(delivered_sheet, [TILE_B])], name="done"
        )
        receipt = ws.deliver_release_order(delivered)
        check(receipt["version"] == 1, "delivery before close")
        ws.close()

        ws = Workspace.open(wsdir)
        check(ws.get_trial_sheet("persistent")["tiles"][0]["revision"] == revision,
              "trial revision survives")
        check(ws.read_trial("persistent", *TILE_A) == old_color, "trial colour survives")
        pending_state = ws.get_release_order(pending)
        check(pending_state["status"] == "approved", "pending approval survives")
        check(ws.read_release_order_tile(pending, *TILE_A) == old_color,
              "approval revision payload survives")
        done_state = ws.get_release_order(delivered)
        check(done_state["status"] == "delivered" and done_state["version"] == 1,
              "receipt state survives")
        repeat = ws.deliver_release_order(delivered)
        check(repeat["version"] == 1 and repeat["idempotent"] is True,
              "retried delivery after reopen returns original version")
        check(ws.read(None, *TILE_B) == delivered_color, "formal delivery survives")
        check(ws.status()["latest_version"] == 1, "no duplicate delivery version")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_torn_delivery_tail_is_discarded_then_redelivers_once():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        sheet = ws.create_trial_sheet("torn")
        data = color(601)
        ws.submit_trial(sheet, [(TILE_A[0], TILE_A[1], TILE_A[2], data)])
        order = ws.create_release_order([(sheet, [TILE_A])])
        ws.close()

        # Simulate a half-written final journal record for the delivery and
        # an unreferenced payload file from the same interrupted write.
        journal = os.path.join(wsdir, "journal.log")
        with open(journal, "ab") as fp:
            fp.write(
                b'{"t":"c","v":1,"kind":"delivery","order":1,'
                b'"tiles":[[1,0,0]],"f":"v00000001.bin","crc":12345'
            )
        with open(os.path.join(wsdir, "data", "v00000001.bin"), "wb") as fp:
            fp.write(os.urandom(TILE_BYTES))

        ws = Workspace.open(wsdir)
        check(ws.status()["latest_version"] == 0, "torn delivery is discarded")
        check(ws.get_release_order(order)["status"] == "approved", "order remains approvable")
        check(
            sorted(os.listdir(os.path.join(wsdir, "data"))) == [],
            "orphan delivery payload removed",
        )
        receipt = ws.deliver_release_order(order)
        check(receipt["version"] == 1, "redelivery takes version 1")
        check(ws.read(None, *TILE_A) == data, "complete order colour is present")
        check(ws.deliver_release_order(order)["version"] == 1, "retry is idempotent")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_server_review_protocol_and_wire_conflict():
    tmp = tempfile.mkdtemp(prefix="ws_review_server_")
    server = None
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        Workspace.init(wsdir, base).close()
        server = ServerHandle(wsdir)
        client = server.client

        sheet = client.create_trial_sheet("wire-a")
        check(tuple(sheet) == (1, 0), "client sheet ref unpacks")
        data = color(701)
        revision = client.submit_trial(sheet, [(TILE_A[0], TILE_A[1], TILE_A[2], data)])
        check(revision == 1, "client trial revision")
        check(client.read_trial(sheet, *TILE_A) == data, "client trial read")

        order = client.create_release_order(
            [{"sheet": "wire-a", "tiles": [TILE_A]}], name="wire-order"
        )
        check(int(order) == 1, "client order ref")
        receipt = client.deliver_release_order(order)
        check(receipt["version"] == 1 and receipt["idempotent"] is False, "client receipt")
        check(client.read(None, *TILE_A) == data, "server formal read")
        check(client.deliver_release_order(order)["idempotent"] is True, "client retry")

        # A second order exercises the structured conflict crossing the wire.
        sheet2 = client.create_trial_sheet("wire-b")
        client.submit_trial(sheet2, [(TILE_B[0], TILE_B[1], TILE_B[2], color(702))])
        stale = client.create_release_order([(sheet2, [TILE_B])])
        client.submit_trial(sheet2, [(TILE_B[0], TILE_B[1], TILE_B[2], color(703))])
        try:
            client.deliver_release_order(stale)
            check(False, "wire conflict must be raised")
        except ReleaseConflictError as exc:
            check(exc.code == "release_conflict", "wire conflict code")
            check(exc.changes[0]["side"] == "trial", "wire change details")
        server.stop()
        server = None
    finally:
        if server is not None and server.proc.poll() is None:
            server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_gc_runs_while_release_order_delivers_and_old_snapshots_read():
    tmp = tempfile.mkdtemp(prefix="ws_review_gc_")
    server = None
    draft = None
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        Workspace.init(wsdir, base).close()
        server = ServerHandle(wsdir, gc_chunk_delay=0.1)
        client = server.client

        cred_zero, pinned_zero = client.create_credential()
        check(pinned_zero == 0, "pre-gc snapshot at zero")
        cred_ten = None
        snap_ten = {}
        for i in range(1, 81):
            tile = GC_TILES[(i - 1) % len(GC_TILES)]
            cred, _ = client.create_credential()
            version = client.commit(cred, [(tile[0], tile[1], tile[2], color(800 + i))])
            check(version == i, "load commit version %d" % i)
            client.release_credential(cred)
            if i == 10:
                cred_ten, pinned_ten = client.create_credential()
                check(pinned_ten == 10, "second pre-gc snapshot pins 10")
                for old_tile in GC_TILES:
                    snap_ten[old_tile] = client.read(cred_ten, *old_tile)

        events = {}

        def run_gc():
            gc_client = server.new_client()
            try:
                events["gc_started"] = time.monotonic()
                result = gc_client.gc(60)
                events["gc_returned"] = time.monotonic()
                events["gc_result"] = result
            finally:
                gc_client.close()

        gc_thread = threading.Thread(target=run_gc)
        gc_thread.start()
        deadline = time.time() + 15
        while not client.status()["gc_in_progress"]:
            check(time.time() < deadline, "gc did not start")
            time.sleep(0.005)

        sheet = client.create_trial_sheet("during-gc", 80)
        delivery_color = color(901)
        client.submit_trial(sheet, [(TILE_A[0], TILE_A[1], TILE_A[2], delivery_color)])
        order = client.create_release_order([(sheet, [TILE_A])])
        receipt = client.deliver_release_order(order)
        events["delivery_returned"] = time.monotonic()
        events["delivery_version"] = receipt["version"]
        check(receipt["version"] == 81, "delivery after 80 load commits is version 81")

        gc_thread.join(timeout=30)
        check(not gc_thread.is_alive(), "gc thread finished")
        check(
            events["delivery_returned"] < events["gc_returned"],
            "release delivery confirmed before compaction returned",
        )
        check(events["gc_result"]["retention_start"] == 60, "gc advanced")

        draft = BaseDraft(base)
        for tile in GC_TILES:
            check(
                client.read(cred_zero, *tile)
                == draft.read_rect(tile[0], tile[1] * 128, tile[2] * 128, 128, 128),
                "snapshot at zero remains readable during/after gc",
            )
            check(client.read(cred_ten, *tile) == snap_ten[tile],
                  "snapshot at ten remains readable after gc")
        check(client.read(None, *TILE_A) == delivery_color, "mid-gc delivery visible")
        check(client.deliver_release_order(order)["version"] == 81, "mid-gc order idempotent")
        server.stop()
        server = None
        draft.close()
        draft = None
    finally:
        if draft is not None:
            draft.close()
        if server is not None and server.proc.poll() is None:
            server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_gc_preserves_trial_base_approval_and_pending_delivery():
    tmp, base, wsdir, ws = fresh_workspace()
    try:
        base_at_five = color(105)
        for i in range(1, 21):
            cred, _ = ws.create_credential()
            version = ws.commit(
                cred, [(TILE_B[0], TILE_B[1], TILE_B[2], color(100 + i))]
            )
            check(version == i, "load version %d" % i)
            ws.release_credential(cred)

        # Open the sheet from version 5 while the formal tip is version 20.
        sheet = ws.create_trial_sheet("old-base", 5)
        check(sheet.base_version == 5, "sheet pins an older claimable version")
        ws.submit_trial(sheet, [(TILE_A[0], TILE_A[1], TILE_A[2], color(200))])
        order = ws.create_release_order([(sheet, [TILE_A])])

        ws.gc(10)

        # The sheet's unmodified B cell still reads version 5, even though
        # compaction retains only the start baseline plus newer history.
        check(ws.read_trial(sheet, *TILE_B) == base_at_five,
              "trial sheet opening colour survives compaction")
        check(ws.read(None, *TILE_B) == color(120), "formal current is untouched")
        check(ws.read_release_order_tile(order, *TILE_A) == color(200),
              "approval revision survives compaction")
        check(ws.check_release_order(order)["valid"] is True,
              "pending order remains conflict-free after gc")

        receipt = ws.deliver_release_order(order)
        check(receipt["version"] == 21, "pending order delivers after gc")
        check(ws.deliver_release_order(order)["version"] == 21, "receipt stays idempotent")
        ws.close()

        ws = Workspace.open(wsdir)
        check(ws.read_trial("old-base", *TILE_B) == base_at_five,
              "sheet base survives restart after gc")
        check(ws.deliver_release_order(order)["version"] == 21,
              "successful receipt survives restart after gc")
        ws.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_kill_and_reopen_review_state():
    tmp = tempfile.mkdtemp(prefix="ws_review_kill_")
    server = None
    try:
        base = make_base(os.path.join(tmp, "base.psd"))
        wsdir = os.path.join(tmp, "ws")
        Workspace.init(wsdir, base).close()
        server = ServerHandle(wsdir)
        client = server.client

        sheet = client.create_trial_sheet("kill-sheet")
        data = color(1001)
        client.submit_trial(sheet, [(TILE_A[0], TILE_A[1], TILE_A[2], data)])
        order = client.create_release_order([(sheet, [TILE_A])])
        receipt = client.deliver_release_order(order)
        check(receipt["version"] == 1, "delivery confirmed before kill")
        server.kill()
        server = None

        server = ServerHandle(wsdir)
        client = server.client
        state = client.get_release_order(order)
        check(state["status"] == "delivered" and state["version"] == 1,
              "delivery receipt survives SIGKILL")
        retry = client.deliver_release_order(order)
        check(retry["version"] == 1 and retry["idempotent"] is True,
              "redelivery without receipt after restart returns original version")
        check(client.read(None, *TILE_A) == data, "delivered tile survives SIGKILL")

        # New review work continues from the recovered formal tip.
        sheet2 = client.create_trial_sheet("after-kill")
        data2 = color(1002)
        client.submit_trial(sheet2, [(TILE_B[0], TILE_B[1], TILE_B[2], data2)])
        order2 = client.create_release_order([(sheet2, [TILE_B])])
        receipt2 = client.deliver_release_order(order2)
        check(receipt2["version"] == 2, "next delivery continues version sequence")
        server.stop()
        server = None
    finally:
        if server is not None and server.proc.poll() is None:
            server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    run_tests(
        [
            test_named_sheets_branch_from_base_and_isolate_colours,
            test_flexible_selection_shapes_are_accepted,
            test_approval_pins_revision_and_validates_selection,
            test_delivery_is_atomic_idempotent_and_hides_other_trials,
            test_release_conflicts_name_side_and_block_whole_order,
            test_reopen_preserves_sheets_approvals_and_receipts,
            test_torn_delivery_tail_is_discarded_then_redelivers_once,
            test_server_review_protocol_and_wire_conflict,
            test_gc_runs_while_release_order_delivers_and_old_snapshots_read,
            test_gc_preserves_trial_base_approval_and_pending_delivery,
            test_kill_and_reopen_review_state,
        ]
    )
