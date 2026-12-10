"""8192x8192 RGB8 raw-preview PSB chain + 80 MiB process-tree RSS budget.

Fixture (built outside the measured region):

* ``root/big-sub.psb`` — an 8192x8192 PSB whose merged preview is raw RGB8
  (~192 MiB) and whose single smart object links ``tiny.png``;
* ``root/tiny.png`` — the small leaf PNG;
* ``root/master.psd`` — a small PSD linking the PSB sub-draft.

Measurement mirrors the task contract: total RSS of the whole process tree
(``/proc/<pid>/statm`` plus descendants) is sampled from after the library is
loaded and the inputs are prepared until ``package_workflow`` returns; the
peak-minus-baseline may not exceed 80 MiB.  Build and final psd-tools
verification happen outside the measured region.

Standalone::

    python -I tests/test_large_memory.py
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

TOOL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import smartgen as sg  # noqa: E402
from psd_tools import PSDImage  # noqa: E402
from psd_tools.constants import Tag  # noqa: E402

from psd_smartpack import package_workflow, verify_package  # noqa: E402
from psd_smartpack.rss import tree_rss_kb  # noqa: E402
from psd_smartpack.scanner import scan_draft  # noqa: E402

N = 8192
LIMIT_MIB = 80


def _tail_sha(path: Path, lm_end: int) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        fp.seek(lm_end)
        while True:
            chunk = fp.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def build_fixture(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    png_bytes = sg.write_png(root / "tiny.png", 16, 16, (7, 123, 200))
    sub_uuid = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
    sub_link = sg.external_link(
        sub_uuid, "tiny.png", "tiny.png",
        full_path=str(root / "tiny.png"), media="png", size=len(png_bytes),
    )
    big_psb = sg.write_raw_composite_psb_streaming(
        root / "big-sub.psb", N, N,
        smart_layer=sg.SmartLayerSpec(
            name="big-smart", uuid=sub_uuid, top=100, left=200, bottom=132, right=232,
        ),
        link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [sub_link])],
    )
    orig_info = scan_draft(big_psb)
    orig_tail = _tail_sha(big_psb, orig_info.lm_end)

    master_uuid = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
    master_link = sg.external_link(
        master_uuid, "big-sub.psb", "big-sub.psb",
        full_path=str(root / "big-sub.psb"), media="psb",
        size=big_psb.stat().st_size,
    )
    master = sg.build_document(sg.DocumentSpec(
        path=root / "master.psd", version=1, width=256, height=256,
        layers=[sg.SmartLayerSpec(
            name="link-big-psb", uuid=master_uuid,
            top=0, left=0, bottom=256, right=256,
            transform=(0.0, 0.0, 256.0, 0.0, 256.0, 256.0, 0.0, 256.0),
        )],
        link_blocks=[(Tag.LINKED_LAYER_EXTERNAL, [master_link])],
        composite_rgb=bytes([30, 30, 30]) * (256 * 256),
    ))
    return {
        "png": png_bytes,
        "big_psb": big_psb,
        "master": master,
        "orig_tail": orig_tail,
    }


def test_large_chain_memory_budget() -> None:
    work = Path(tempfile.mkdtemp(prefix="sp-large-"))
    try:
        root = work / "root"
        t0 = time.time()
        fx = build_fixture(root)
        print(
            "fixture ready in %.1fs; big PSB %.1f MiB"
            % (time.time() - t0, fx["big_psb"].stat().st_size / 1048576),
            flush=True,
        )

        # ---- measured region: library loaded, packaging not started -------
        baseline_kb = tree_rss_kb()
        peak_kb = baseline_kb
        stop = threading.Event()

        def poll() -> None:
            nonlocal peak_kb
            while not stop.is_set():
                peak_kb = max(peak_kb, tree_rss_kb())
                time.sleep(0.005)

        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        t0 = time.time()
        out = work / "pkg"
        result = package_workflow(fx["master"], [root], out)
        peak_kb = max(peak_kb, tree_rss_kb())
        stop.set()
        thread.join(timeout=2.0)
        elapsed = time.time() - t0

        delta_mib = (peak_kb - baseline_kb) / 1024
        print(
            "packaging %.1fs; baseline %.1f MiB peak %.1f MiB delta %.2f MiB (limit %d)"
            % (elapsed, baseline_kb / 1024, peak_kb / 1024, delta_mib, LIMIT_MIB),
            flush=True,
        )
        assert delta_mib <= LIMIT_MIB, f"RSS delta {delta_mib:.1f} MiB exceeds {LIMIT_MIB}"

        # Move the originals away (input setup / verification are outside the
        # memory measurement).
        moved = work / "root-moved"
        shutil.move(str(root), str(moved))
        assert not root.exists()

        report = verify_package(result)
        assert report.ok, report.errors
        assert any(
            m.filename == "tiny.png"
            and m.sha256 == hashlib.sha256(fx["png"]).hexdigest()
            for m in report.materials
        )

        pkg_sub = out / "drafts" / "d1" / "big-sub.psb"
        pkg_info = scan_draft(pkg_sub)
        assert _tail_sha(pkg_sub, pkg_info.lm_end) == fx["orig_tail"], (
            "8192x8192 raw composite preview bytes changed"
        )
        psd_big = PSDImage.open(pkg_sub)
        assert (psd_big.width, psd_big.height) == (N, N)
        image_data = psd_big._record.image_data
        assert int(image_data.compression) == 0
        assert len(image_data.data) == N * N * 3

        print("LARGE MEMORY RESULT: PASS", flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    try:
        test_large_chain_memory_budget()
    except Exception:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        print("LARGE MEMORY RESULT: FAIL")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
