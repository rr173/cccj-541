"""Malformed-input, error-location, atomicity and process-reuse tests.

Standalone runner::

    python -I tests/test_malformed.py

Every rejection must raise :class:`psd_smartpack.SmartPackError` naming the
offending draft and reference/structure location, and the requested delivery
directory must stay nonexistent.  After a rejection the same process must still
package the next valid master.
"""

from __future__ import annotations

import os
import shutil
import struct
import sys
import tempfile
import traceback
from pathlib import Path

TOOL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import smartgen as sg  # noqa: E402
from psd_tools.constants import Tag  # noqa: E402

from psd_smartpack import SmartPackError, package_workflow  # noqa: E402
from psd_smartpack.scanner import scan_draft  # noqa: E402


def expect_error(fn, *reason_fragments: str) -> SmartPackError:
    try:
        fn()
    except SmartPackError as exc:
        for frag in reason_fragments:
            assert frag in (exc.reason or "") or frag in str(exc) or (
                exc.location and frag in exc.location
            ), f"expected {frag!r} in error {exc.to_dict()}"
        return exc
    raise AssertionError("expected SmartPackError but call succeeded")


def make_simple_master(
    work: Path,
    *,
    master_rel: str = "master.psd",
    link_rel: str = "good.png",
    link_filename: str = "good.png",
    link_uuid: str = "11111111-1111-4111-8111-111111111111",
    layer_uuid: str | None = None,
    link_media: str = "png",
    link_payload: bytes | None = None,
    link_version: int = 5,
    descriptor_rel: str | None = None,
    descriptor_full: str | None = None,
    version: int = 1,
    width: int = 32,
    height: int = 32,
) -> tuple[Path, Path]:
    """Create a one-layer master and return (master_path, source_dir)."""
    src = work / "src"
    src.mkdir(parents=True, exist_ok=True)
    png = sg.write_png(src / "good.png", 8, 8, (1, 2, 3))
    if link_payload is None:
        record = sg.external_link(
            link_uuid,
            link_filename,
            descriptor_rel if descriptor_rel is not None else link_rel,
            full_path=descriptor_full or f"file://{src / link_filename}",
            media=link_media,
            size=len(png) if link_media == "png" else 0,
            version=link_version,
        )
        if descriptor_rel is not None or descriptor_full is not None:
            # Rebuild the descriptor with explicit raw values.
            record.linked_file = sg._path_descriptor(
                link_filename,
                descriptor_full or f"file://{src / link_filename}",
                descriptor_rel if descriptor_rel is not None else link_rel,
            )
    else:
        record = sg.data_link(link_uuid, link_filename, link_payload, media=link_media)
    master = sg.build_document(sg.DocumentSpec(
        path=src / master_rel,
        version=version,
        width=width,
        height=height,
        layers=[sg.SmartLayerSpec(
            name="smart", uuid=layer_uuid or link_uuid,
            top=0, left=0, bottom=16, right=16,
        )],
        link_blocks=[(Tag.LINKED_LAYER_EXTERNAL if record.kind.name == "EXTERNAL"
                      else Tag.LINKED_LAYER2, [record])],
    ))
    return master, src


def test_missing_material():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-missing-"))
    try:
        master, src = make_simple_master(work, link_rel="nope.png", link_filename="nope.png")
        out = work / "delivery"
        exc = expect_error(
            lambda: package_workflow(master, [src], out),
            "missing_material", "nope.png",
        )
        assert exc.draft and "master.psd" in exc.draft
        assert not out.exists()
        leftovers = [p.name for p in work.iterdir() if p.name.startswith(".smartpack-stage")]
        assert leftovers == []
        print("PASS missing material reports draft+reference and no delivery")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_outside_allowed_dirs():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-outside-"))
    try:
        allowed = work / "allowed"
        (allowed / "proj").mkdir(parents=True)
        outside = work / "outside"
        outside.mkdir()
        sg.write_png(outside / "escape.png", 4, 4, (9, 9, 9))
        master = sg.build_document(sg.DocumentSpec(
            path=allowed / "proj" / "master.psd", width=16, height=16,
            layers=[sg.SmartLayerSpec(name="s", uuid="u1")],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link("u1", "escape.png", "../../outside/escape.png",
                                 media="png")])],
        ))
        out = work / "out"
        expect_error(lambda: package_workflow(master, [allowed], out),
                     "outside_allowed_dirs", "escape.png")
        assert not out.exists()
        print("PASS relative escape rejected by containment")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_symlink_escape_rejected():
    if os.geteuid() == 0:
        pass
    work = Path(tempfile.mkdtemp(prefix="sp-bad-symlink-"))
    try:
        allowed = work / "allowed"
        allowed.mkdir()
        secret = work / "secret.png"
        sg.write_png(secret, 4, 4, (1, 1, 1))
        link = allowed / "link.png"
        try:
            link.symlink_to(secret)
        except OSError:
            print("SKIP symlink creation not permitted")
            return
        master = sg.build_document(sg.DocumentSpec(
            path=allowed / "master.psd", width=16, height=16,
            layers=[sg.SmartLayerSpec(name="s", uuid="u1")],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link("u1", "link.png", "link.png", media="png")])],
        ))
        out = work / "out"
        expect_error(lambda: package_workflow(master, [allowed], out),
                     "outside_allowed_dirs")
        assert not out.exists()
        print("PASS symlink resolving outside allowed roots rejected")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_absolute_and_empty_rel_not_used():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-abs-"))
    try:
        master, src = make_simple_master(
            work,
            descriptor_rel="/etc/hostname",
            descriptor_full="file:///etc/hostname",
        )
        out = work / "out1"
        expect_error(lambda: package_workflow(master, [src], out),
                     "absolute_path_ignored")
        assert not out.exists()

        # Empty relPath with an absolute fullPath present: the saved absolute
        # path must not participate in selection either.
        w2 = work / "emptycase"
        w2.mkdir()
        src2 = w2 / "src"
        src2.mkdir(parents=True)
        png = sg.write_png(src2 / "good.png", 8, 8, (1, 2, 3))
        record = sg.external_link("u-empty", "good.png", "ignored-rel.png",
                                  media="png", size=len(png))
        record.linked_file = sg._path_descriptor(
            "good.png", f"file://{src2 / 'good.png'}", ""
        )
        master2 = sg.build_document(sg.DocumentSpec(
            path=src2 / "master.psd", width=16, height=16,
            layers=[sg.SmartLayerSpec(name="s", uuid="u-empty")],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [record])],
        ))
        out2 = w2 / "out"
        expect_error(lambda: package_workflow(master2, [src2], out2),
                     "unresolvable_reference")
        assert not out2.exists()
        print("PASS absolute rel and empty rel/fullPath do not select materials")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_truncated_sections_reported():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-trunc-"))
    try:
        master, src = make_simple_master(work)
        info = scan_draft(master)
        data = master.read_bytes()

        # Cut inside the Layer and Mask section (just after its length prefix):
        # the advertised LM length then runs past EOF -> section truncation.
        cut_at = info.lm_prefix_offset + info.length_width + 16
        cut = work / "truncated-lm.psd"
        cut.write_bytes(data[:cut_at])
        out = work / "out1"
        exc = expect_error(lambda: package_workflow(cut, [src], out),
                           "truncated_section")
        assert exc.location and "LayerAndMask" in exc.location
        assert not out.exists()

        # Tail truncation of an otherwise valid raw-composite document.
        master2, src2 = make_simple_master(work / "tail")
        raw = master2.read_bytes()
        tail_cut = work / "tail-trunc.psd"
        tail_cut.write_bytes(raw[:-200])
        out2 = work / "out2"
        expect_error(lambda: package_workflow(tail_cut, [src2], out2),
                     "truncated_preview")
        assert not out2.exists()
        print("PASS truncated LM section and raw preview are reported")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_record_length_overrun():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-reclen-"))
    try:
        master, src = make_simple_master(work)
        info = scan_draft(master)
        frame = next(b.frame for b in info.link_blocks
                     if b.frame.key_raw == b"lnkE")
        raw = bytearray(master.read_bytes())
        # The LinkedLayers payload starts with the first item's Q length.
        struct.pack_into(">Q", raw, frame.payload_offset, 0x7FFFFFFFFFFFFFFF)
        bad = work / "bad-record.psd"
        bad.write_bytes(raw)
        out = work / "out"
        exc = expect_error(lambda: package_workflow(bad, [src], out),
                           "record_length_overrun")
        assert exc.location and "lnkE" in exc.location
        assert not out.exists()
        print("PASS record length crossing its block is reported with location")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_cycle_reference():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-cycle-"))
    try:
        root = work / "root"
        root.mkdir(parents=True)
        png = sg.write_png(root / "leaf.png", 8, 8, (1, 2, 3))
        sub_uuid = "c1111111-1111-4111-8111-111111111111"
        master_uuid = "c2222222-2222-4222-8222-222222222222"
        sub = sg.build_document(sg.DocumentSpec(
            path=root / "cycle-sub.psd", width=32, height=32,
            layers=[sg.SmartLayerSpec(name="back", uuid=sub_uuid)],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(sub_uuid, "master.psd", "master.psd",
                                 media="psd")])],
        ))
        master = sg.build_document(sg.DocumentSpec(
            path=root / "master.psd", width=32, height=32,
            layers=[sg.SmartLayerSpec(name="to-sub", uuid=master_uuid)],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(master_uuid, "cycle-sub.psd", "cycle-sub.psd",
                                 media="psd", size=sub.stat().st_size)])],
        ))
        out = work / "out"
        exc = expect_error(lambda: package_workflow(master, [root], out),
                           "cyclic_reference")
        assert "cycle-sub.psd" in str(exc) or "循环" in str(exc)
        assert not out.exists()
        print("PASS mutual draft cycle reported")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_dangling_layer_identifier():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-dangling-"))
    try:
        master, src = make_simple_master(
            work,
            link_uuid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            layer_uuid="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        )
        out = work / "out"
        exc = expect_error(lambda: package_workflow(master, [src], out),
                           "unresolvable_reference")
        assert exc.reference == "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        assert not out.exists()
        print("PASS smart layer Idnt without record reported")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_existing_output_dir_untouched():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-exists-"))
    try:
        master, src = make_simple_master(work)
        out = work / "delivery"
        out.mkdir()
        sentinel = out / "keep.txt"
        sentinel.write_text("untouched", encoding="utf-8")
        expect_error(lambda: package_workflow(master, [src], out), "output_exists")
        assert sentinel.read_text(encoding="utf-8") == "untouched"
        assert list(out.iterdir()) == [sentinel]
        print("PASS pre-existing delivery directory is rejected and untouched")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_failure_after_good_asset_keeps_out_absent():
    work = Path(tempfile.mkdtemp(prefix="sp-bad-partial-"))
    try:
        src = work / "src"
        src.mkdir(parents=True)
        good_png = sg.write_png(src / "good.png", 8, 8, (1, 2, 3))
        good_uuid = "g1111111-1111-4111-8111-111111111111"
        bad_uuid = "b2222222-2222-4222-8222-222222222222"
        records = [
            sg.external_link(good_uuid, "good.png", "good.png", media="png",
                             size=len(good_png)),
            sg.external_link(bad_uuid, "missing.png", "missing.png", media="png"),
        ]
        master = sg.build_document(sg.DocumentSpec(
            path=src / "master.psd", width=32, height=32,
            layers=[
                sg.SmartLayerSpec(name="good-layer", uuid=good_uuid, top=0, left=0, bottom=16, right=16),
                sg.SmartLayerSpec(name="bad-layer", uuid=bad_uuid, top=0, left=16, bottom=16, right=32),
            ],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, records)],
        ))
        out = work / "delivery"
        expect_error(lambda: package_workflow(master, [src], out),
                     "missing_material", "missing.png")
        assert not out.exists()
        assert not list(work.glob(".smartpack-stage-*"))
        print("PASS later failure removes staging and never creates delivery")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_process_reuse_next_valid_master():
    work = Path(tempfile.mkdtemp(prefix="sp-reuse-"))
    try:
        bad_master, bad_src = make_simple_master(
            work / "bad", link_rel="gone.png", link_filename="gone.png"
        )
        good1, src1 = make_simple_master(work / "good1")
        good2, src2 = make_simple_master(work / "good2")

        # bad -> no out
        out_bad = work / "bad-out"
        expect_error(lambda: package_workflow(bad_master, [bad_src], out_bad),
                     "missing_material")
        assert not out_bad.exists()
        # good1 succeeds in the same process
        out1 = work / "good1-out"
        r1 = package_workflow(good1, [src1], out1)
        assert r1.entry.is_file()
        # bad again
        expect_error(lambda: package_workflow(bad_master, [bad_src], work / "bad-out2"),
                     "missing_material")
        assert not (work / "bad-out2").exists()
        # good2 succeeds and is independent of good1
        out2 = work / "good2-out"
        r2 = package_workflow(good2, [src2], out2)
        assert r2.entry.is_file()
        assert (out2 / "assets").is_dir()
        # Both packages still read back.
        from psd_smartpack import verify_package

        assert verify_package(r1).ok
        assert verify_package(r2).ok
        print("PASS same process packages good masters around failures")
    finally:
        shutil.rmtree(work, ignore_errors=True)


TESTS = [
    test_missing_material,
    test_outside_allowed_dirs,
    test_symlink_escape_rejected,
    test_absolute_and_empty_rel_not_used,
    test_truncated_sections_reported,
    test_record_length_overrun,
    test_cycle_reference,
    test_dangling_layer_identifier,
    test_existing_output_dir_untouched,
    test_failure_after_good_asset_keeps_out_absent,
    test_process_reuse_next_valid_master,
]


def main() -> int:
    failures = 0
    for test in TESTS:
        print(f"== {test.__name__}")
        try:
            test()
        except Exception:  # noqa: BLE001
            failures += 1
            traceback.print_exc()
    print()
    print(f"{len(TESTS) - failures}/{len(TESTS)} malformed/reuse tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
