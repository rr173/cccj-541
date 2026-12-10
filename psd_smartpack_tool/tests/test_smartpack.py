"""Functional acceptance tests for psd_smartpack.

Runs both under pytest and as a standalone script::

    python -I tests/test_smartpack.py

The tests build their own PSD/PSB fixtures with ``smartgen`` and exercise the
full requirement set: PSD+PSB masters/sub-drafts, external and embedded smart
objects, byte-exact PNG delivery, shared sources for placement instances,
cross-draft identifier/name reuse, relative-path and containment rules,
relocation of the whole package, and preservation of type/order/names/geometry/
transform/composite preview.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

TOOL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import smartgen as sg  # noqa: E402
from psd_tools import PSDImage  # noqa: E402
from psd_tools.constants import Tag  # noqa: E402

from psd_smartpack import (  # noqa: E402
    SmartPackError,
    package_workflow,
    verify_package,
)

FIXTURES = Path(os.environ.get("PSD_TOOLS_FIXTURES", "/workspace/tests/psd_files"))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def layer_snapshot(path: Path) -> list[dict]:
    psd = PSDImage.open(path)
    snap = []
    for layer in psd.descendants():
        entry = {
            "name": layer.name,
            "kind": layer.kind,
            "visible": layer.visible,
            "bbox": (
                layer._record.top,
                layer._record.left,
                layer._record.bottom,
                layer._record.right,
            ),
        }
        if layer.kind == "smartobject":
            try:
                entry["uuid"] = layer.smart_object.unique_id
                entry["transform"] = layer.smart_object.transform_box
                entry["so_kind"] = layer.smart_object.kind
            except Exception as exc:  # noqa: BLE001
                entry["so_error"] = repr(exc)
        snap.append(entry)
    return snap, psd


def build_chain(root: Path) -> dict:
    """Master PSD -> external PSB sub -> external small PNG, plus extras."""
    root.mkdir(parents=True, exist_ok=True)
    png_a = sg.write_png(
        root / "tiny.png", 48, 32,
        lambda x, y: (x * 5 % 256, y * 7 % 256, (x + y) * 3 % 256),
    )
    sub_uuid = "11111111-1111-4111-8111-111111111111"
    sub_link = sg.external_link(
        sub_uuid, "tiny.png", "tiny.png",
        full_path=str(root / "tiny.png"), media="png", size=len(png_a),
    )
    sub_path = sg.build_document(sg.DocumentSpec(
        path=root / "sub.psb", version=2, width=64, height=48,
        layers=[sg.SmartLayerSpec(
            name="sub-png", uuid=sub_uuid, top=4, left=4, bottom=28, right=52,
            transform=(4.0, 0.0, 52.0, 4.0, 52.0, 28.0, 4.0, 28.0),
        )],
        link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [sub_link])],
    ))

    direct_png = sg.write_png(root / "direct.png", 16, 16, (10, 200, 40))
    embed_png = sg.write_png(root / "embedded.png", 8, 8, (250, 10, 10))
    master_sub_uuid = "22222222-2222-4222-8222-222222222222"
    master_png_uuid = "33333333-3333-4333-8333-333333333333"
    shared_uuid = "44444444-4444-4444-8444-444444444444"
    embed_uuid = "55555555-5555-4555-8555-555555555555"

    links_ext = [
        sg.external_link(
            master_sub_uuid, "sub.psb", "sub.psb",
            full_path=str(root / "sub.psb"), media="psb", size=sub_path.stat().st_size,
        ),
        sg.external_link(
            master_png_uuid, "direct.png", "direct.png",
            full_path=str(root / "direct.png"), media="png", size=len(direct_png),
        ),
        sg.external_link(
            shared_uuid, "tiny.png", "tiny.png",
            full_path=str(root / "tiny.png"), media="png", size=len(png_a),
        ),
    ]
    link_embed = sg.data_link(embed_uuid, "embedded.png", embed_png, media="png")

    master_path = sg.build_document(sg.DocumentSpec(
        path=root / "master.psd", version=1, width=128, height=96,
        layers=[
            sg.SmartLayerSpec(
                name="link-sub", uuid=master_sub_uuid, top=0, left=0,
                bottom=48, right=64,
                transform=(0.0, 0.0, 64.0, 0.0, 64.0, 48.0, 0.0, 48.0),
            ),
            sg.SmartLayerSpec(
                name="link-direct", uuid=master_png_uuid, top=50, left=10,
                bottom=66, right=26,
            ),
            sg.SmartLayerSpec(
                name="shared-a", uuid=shared_uuid, top=70, left=0, bottom=94, right=24,
            ),
            sg.SmartLayerSpec(
                name="shared-b", uuid=shared_uuid, top=70, left=30, bottom=94, right=54,
            ),
            sg.SmartLayerSpec(
                name="embedded-one", uuid=embed_uuid, top=70, left=70, bottom=78, right=78,
            ),
        ],
        link_blocks=[
            (Tag.LINKED_LAYER2, [link_embed]),
            (Tag.LINKED_LAYER_EXTERNAL, links_ext),
        ],
        composite_rgb=bytes((40, 40, 40)) * (128 * 96),
    ))
    return {
        "root": root,
        "master": master_path,
        "sub": sub_path,
        "pngs": {"tiny.png": png_a, "direct.png": direct_png, "embedded.png": embed_png},
    }


def test_full_chain_and_byte_delivery():
    work = Path(tempfile.mkdtemp(prefix="sp-func-"))
    try:
        fixture = build_chain(work / "sources")
        out = work / "delivery"
        result = package_workflow(fixture["master"], [fixture["root"]], out)
        assert result.entry == out / "master.psd"
        assert result.entry_path == str(out / "master.psd")
        assert result.package_dir == out
        assert result["entry"] == out / "master.psd"
        assert (out / ".smartpack" / "manifest.json").is_file()

        # Originals untouched (bytes + existence).
        assert fixture["master"].is_file()
        assert (fixture["root"] / "tiny.png").read_bytes() == fixture["pngs"]["tiny.png"]

        # Move the whole source tree away.
        moved = work / "sources-moved"
        shutil.move(str(fixture["root"]), str(moved))
        assert not fixture["root"].exists()

        report = verify_package(result)
        assert report.ok, report.errors
        by_filename: dict[str, list] = {}
        for m in report.materials:
            by_filename.setdefault(m.filename, []).append(m)

        # Nested PSB reached and its PNG delivered byte-exact.  tiny.png is
        # also the shared source of the master's two placement instances, so
        # three layer findings name it (one sub-draft layer + two shared layers).
        tiny = by_filename["tiny.png"]
        assert len(tiny) == 3
        assert all(m.sha256 == sha(fixture["pngs"]["tiny.png"]) for m in tiny)
        assert any(m.media == "psb" and m.size == (out / "drafts" / "d1" / "sub.psb").stat().st_size
                   for m in report.materials)
        assert by_filename["direct.png"][0].sha256 == sha(fixture["pngs"]["direct.png"])
        assert by_filename["embedded.png"][0].sha256 == sha(fixture["pngs"]["embedded.png"])
        # Shared placement instances resolve to one record/asset.
        shared = [m for m in report.materials if m.uuid == "44444444-4444-4444-8444-444444444444"]
        assert len(shared) == 2
        assert {m.sha256 for m in shared} == {sha(fixture["pngs"]["tiny.png"])}
        manifest = json.loads((out / ".smartpack" / "manifest.json").read_text())
        shared_assets = [a for a in manifest["assets"] if a["uuid"] == shared[0].uuid]
        assert len(shared_assets) == 1  # one source record -> one package asset
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_package_is_relocatable():
    work = Path(tempfile.mkdtemp(prefix="sp-move-"))
    try:
        fixture = build_chain(work / "sources")
        out = work / "pkg-a"
        result = package_workflow(fixture["master"], [fixture["root"]], out)
        shutil.move(str(fixture["root"]), str(work / "gone"))
        # Move the package itself to a completely different path.
        relocated = work / "deep" / "work-package"
        relocated.parent.mkdir(parents=True)
        shutil.move(str(out), str(relocated))
        report = verify_package(relocated)
        assert report.ok, report.errors
        # Direct psd-tools call with the relocated root, no result object.
        psd = PSDImage.open(relocated / "master.psd")
        for layer in psd.descendants():
            if layer.kind == "smartobject" and layer.smart_object.kind == "external":
                with layer.smart_object.open(external_dir=str(relocated)) as fp:
                    data = fp.read()
                assert data[:8] == b"\x89PNG\r\n\x1a\n" or data[:4] == b"8BPS"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_preserves_type_order_names_geometry_transform_and_preview():
    work = Path(tempfile.mkdtemp(prefix="sp-preserve-"))
    try:
        fixture = build_chain(work / "sources")
        out = work / "pkg"
        result = package_workflow(fixture["master"], [fixture["root"]], out)

        src_snap, src_psd = layer_snapshot(fixture["master"])
        pkg_snap, pkg_psd = layer_snapshot(result.entry)
        assert [e["name"] for e in pkg_snap] == [e["name"] for e in src_snap]
        assert [e["kind"] for e in pkg_snap] == [e["kind"] for e in src_snap]
        assert [e["bbox"] for e in pkg_snap] == [e["bbox"] for e in src_snap]
        for s, p in zip(src_snap, pkg_snap):
            if "transform" in s:
                assert p["transform"] == s["transform"]
                assert p.get("so_error") is None
        # File type/version preserved.
        assert src_psd._record.header.version == pkg_psd._record.header.version == 1
        sub_src = PSDImage.open(fixture["sub"])
        sub_pkg = PSDImage.open(out / "drafts" / "d1" / "sub.psb")
        assert sub_src._record.header.version == sub_pkg._record.header.version == 2
        # Stored composite payloads are copied byte-for-byte.
        assert src_psd._record.image_data.data == pkg_psd._record.image_data.data
        assert sub_src._record.image_data.data == sub_pkg._record.image_data.data
        # Layer order index agreement through the high-level tree.
        assert [l.name for l in pkg_psd] == [l.name for l in src_psd]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_cross_draft_same_uuid_and_same_named_png():
    work = Path(tempfile.mkdtemp(prefix="sp-cross-"))
    try:
        root = work / "allowed"
        dir_a = root / "dirA"
        dir_b = root / "dirB"
        dir_a.mkdir(parents=True)
        dir_b.mkdir(parents=True)
        png_a = sg.write_png(dir_a / "same.png", 12, 12, (10, 20, 30))
        png_b = sg.write_png(dir_b / "same.png", 12, 12, (200, 210, 220))
        assert png_a != png_b

        # Both sub-drafts reuse the SAME identifier string for their link.
        reused_uuid = "99999999-9999-4999-8999-999999999999"
        sub_a = sg.build_document(sg.DocumentSpec(
            path=dir_a / "subA.psd", version=1, width=32, height=32,
            layers=[sg.SmartLayerSpec(name="a-smart", uuid=reused_uuid)],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(reused_uuid, "same.png", "same.png",
                                 media="png", size=len(png_a))])],
        ))
        sub_b = sg.build_document(sg.DocumentSpec(
            path=dir_b / "subB.psd", version=1, width=32, height=32,
            layers=[sg.SmartLayerSpec(name="b-smart", uuid=reused_uuid)],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(reused_uuid, "same.png", "same.png",
                                 media="png", size=len(png_b))])],
        ))
        master_uuid_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        master_uuid_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        master = sg.build_document(sg.DocumentSpec(
            path=root / "master.psd", version=1, width=64, height=32,
            layers=[
                sg.SmartLayerSpec(name="to-A", uuid=master_uuid_a, top=0, left=0, bottom=32, right=32),
                sg.SmartLayerSpec(name="to-B", uuid=master_uuid_b, top=0, left=32, bottom=32, right=64),
            ],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(master_uuid_a, "subA.psd", "dirA/subA.psd",
                                 media="psd", size=sub_a.stat().st_size),
                sg.external_link(master_uuid_b, "subB.psd", "dirB/subB.psd",
                                 media="psd", size=sub_b.stat().st_size),
            ])],
        ))
        out = work / "pkg"
        result = package_workflow(master, [root], out)
        shutil.move(str(root), str(work / "moved"))
        report = verify_package(result)
        assert report.ok, report.errors
        hashes = {m.filename: m.sha256 for m in report.materials if m.filename == "same.png"}
        assert hashes["same.png"] in (sha(png_a), sha(png_b))
        same_findings = [m for m in report.materials if m.filename == "same.png"]
        assert {m.sha256 for m in same_findings} == {sha(png_a), sha(png_b)}
        # Manifest keeps the two namespaced assets distinct.
        manifest = json.loads((out / ".smartpack" / "manifest.json").read_text())
        same_assets = [a for a in manifest["assets"] if a["source"].endswith("same.png")]
        assert len(same_assets) == 2
        assert {a["sha256"] for a in same_assets} == {sha(png_a), sha(png_b)}
        assert len({a["package_rel"] for a in same_assets}) == 2
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_relative_dotdot_and_embedded_sub_inherits_disk_dir():
    work = Path(tempfile.mkdtemp(prefix="sp-path-"))
    try:
        allowed_assets = work / "allowed" / "assets"
        master_dir = work / "allowed" / "studio"
        sub_disk_dir = work / "allowed" / "projects" / "job"
        allowed_assets.mkdir(parents=True)
        master_dir.mkdir(parents=True)
        sub_disk_dir.mkdir(parents=True)

        # External relative link with '..' from the master's directory.
        leaf = sg.write_png(allowed_assets / "leaf.png", 20, 20, (1, 2, 3))
        master_uuid = "aaaaaaaa-0000-4000-8000-000000000001"
        master = sg.build_document(sg.DocumentSpec(
            path=master_dir / "master.psd", version=1, width=32, height=32,
            layers=[sg.SmartLayerSpec(name="leaf", uuid=master_uuid)],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(master_uuid, "leaf.png", "../assets/leaf.png",
                                 media="png", size=len(leaf))])],
        ))
        # Allowed root is only the assets dir; the master lives outside it and
        # is accepted as the explicit root input.
        out = work / "pkg1"
        result = package_workflow(master, [allowed_assets], out)
        report = verify_package(result)
        assert report.ok, report.errors
        assert any(m.sha256 == sha(leaf) for m in report.materials)
        shutil.rmtree(out)

        # Embedded sub-draft inside an on-disk external sub: its bare relPath
        # resolves against the nearest disk source directory (job/).
        inner = sg.write_png(sub_disk_dir / "inner.png", 10, 10, (9, 8, 7))
        embed_uuid = "eeeeeeee-0000-4000-8000-eeeeeeeeeeee"
        embedded_sub = sg.build_document(sg.DocumentSpec(
            path=work / "embedded-child.psb", version=2, width=16, height=16,
            layers=[sg.SmartLayerSpec(name="inner", uuid=embed_uuid)],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(embed_uuid, "inner.png", "inner.png",
                                 media="png", size=len(inner))])],
        ))
        parent_uuid = "dddddddd-0000-4000-8000-dddddddddddd"
        disk_sub = sg.build_document(sg.DocumentSpec(
            path=sub_disk_dir / "disk-sub.psd", version=1, width=16, height=16,
            layers=[sg.SmartLayerSpec(name="embed-child", uuid=parent_uuid)],
            link_blocks=[(Tag.LINKED_LAYER2, [
                sg.data_link(parent_uuid, "child.psb", embedded_sub.read_bytes(), media="psb")])],
        ))
        root_master_uuid = "mmmmmmmm-0000-4000-8000-mmmmmmmmmmmm"
        root_master = sg.build_document(sg.DocumentSpec(
            path=master_dir / "root-master.psd", version=1, width=16, height=16,
            layers=[sg.SmartLayerSpec(name="to-disk-sub", uuid=root_master_uuid)],
            link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [
                sg.external_link(root_master_uuid, "disk-sub.psd",
                                 "../projects/job/disk-sub.psd",
                                 media="psd", size=disk_sub.stat().st_size)])],
        ))
        out2 = work / "pkg2"
        result2 = package_workflow(root_master, [work / "allowed"], out2)
        shutil.move(str(work / "allowed"), str(work / "gone"))
        report2 = verify_package(result2)
        assert report2.ok, report2.errors
        assert any(m.filename == "inner.png" and m.sha256 == sha(inner)
                   for m in report2.materials), [m.__dict__ for m in report2.materials]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_real_repo_fixture_placed_layer():
    master = FIXTURES / "placedLayer.psd"
    if not master.is_file():
        print(f"SKIP real fixture {master} not present")
        return
    work = Path(tempfile.mkdtemp(prefix="sp-real-"))
    try:
        out = work / "pkg"
        result = package_workflow(master, [FIXTURES], out)
        report = verify_package(result)
        assert report.ok, report.errors
        png_original = (FIXTURES / "linked-layer.png").read_bytes()
        assert any(m.filename == "linked-layer.png" and m.sha256 == sha(png_original)
                   for m in report.materials)
        psd_materials = [m for m in report.materials if m.media in ("psd", "psb")]
        assert psd_materials, "expected the linked 1layer.psd sub-draft"
        # The external PSD sub-draft must open through psd-tools.
        sub_pkg = out / "drafts" / "d1" / "1layer.psd"
        assert sub_pkg.is_file()
        sub = PSDImage.open(sub_pkg)
        assert sub.size == (101, 55)
    finally:
        shutil.rmtree(work, ignore_errors=True)


TESTS = [
    test_full_chain_and_byte_delivery,
    test_package_is_relocatable,
    test_preserves_type_order_names_geometry_transform_and_preview,
    test_cross_draft_same_uuid_and_same_named_png,
    test_relative_dotdot_and_embedded_sub_inherits_disk_dir,
    test_real_repo_fixture_placed_layer,
]


def main() -> int:
    failures = 0
    for test in TESTS:
        print(f"== {test.__name__}")
        try:
            test()
            print("   PASS")
        except Exception:  # noqa: BLE001
            failures += 1
            import traceback

            traceback.print_exc()
    print()
    print(f"{len(TESTS) - failures}/{len(TESTS)} functional tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
