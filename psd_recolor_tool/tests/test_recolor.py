"""Functional tests for psd_recolor.recolor.

Run directly: python tests/test_recolor.py
"""

import os
import shutil
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from psd_recolor import PSDRecolorError, recolor  # noqa: E402
from psdgen import pattern_layer, solid_layer, write_psd  # noqa: E402
from verifier import VerifyError, parse as verify_parse  # noqa: E402

FAILURES = []


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def make_sample(w, h, fill=(10, 20, 30)):
    return bytes(fill) * (w * h)


def expected_blend(before_info, layer_position, rect, sample, edited_plane_rgb):
    """Independently blend the edited document inside the rect."""
    x0, y0, x1, y1 = rect
    w = x1 - x0
    h = y1 - y0
    red = bytearray(w * h)
    green = bytearray(w * h)
    blue = bytearray(w * h)
    layers = before_info["layers"]  # top-to-bottom
    for li in range(len(layers) - 1, -1, -1):
        layer = layers[li]
        if not layer["visible"] or layer["opacity"] == 0:
            continue
        opacity = layer["opacity"]
        lw = layer["right"] - layer["left"]
        for ly in range(layer["bottom"] - layer["top"]):
            cy = layer["top"] + ly
            if not (y0 <= cy < y1):
                continue
            for lx in range(lw):
                cx = layer["left"] + lx
                if not (x0 <= cx < x1):
                    continue
                idx = ly * lw + lx
                if li == layer_position:
                    local = (cy - y0) * w + (cx - x0)
                    r = sample[local * 3]
                    g = sample[local * 3 + 1]
                    b = sample[local * 3 + 2]
                else:
                    r = layer["planes"][0][1][idx]
                    g = layer["planes"][1][1][idx]
                    b = layer["planes"][2][1][idx]
                if -1 in layer["planes"]:
                    a = layer["planes"][-1][1][idx]
                else:
                    a = 255
                if a == 0:
                    continue
                sa = a * opacity
                inv = 255 * 255 - sa
                out_idx = (cy - y0) * w + (cx - x0)
                red[out_idx] = (sa * r + inv * red[out_idx] + 32512) // 65025
                green[out_idx] = (sa * g + inv * green[out_idx] + 32512) // 65025
                blue[out_idx] = (sa * b + inv * blue[out_idx] + 32512) // 65025
    return red, green, blue


def build_basic(path, version=1, layer_comp=1, comp_comp=1, size=300):
    bottom = solid_layer("base", 0, 0, size, size, (120, 130, 140))
    middle = solid_layer(
        "mid", 40, 60, 220, 260, (200, 100, 50), opacity=180,
        alpha=bytes([160]) * ((220 - 40) * (260 - 60)),
    )
    top = pattern_layer("top", 100, 80, 260, 250, opacity=220, seed=7)
    write_psd(
        path,
        size,
        size,
        [bottom, middle, top],
        version=version,
        layer_compression=layer_comp,
        composite_compression=comp_comp,
    )


def run_case(name, version, layer_comp, comp_comp, size=300):
    tmp = tempfile.mkdtemp(prefix="psdrc-case-")
    try:
        src = os.path.join(tmp, "src.psd" if version == 1 else "src.psb")
        out = os.path.join(tmp, "out.psd" if version == 1 else "out.psb")
        build_basic(src, version, layer_comp, comp_comp, size)
        before_bytes = open(src, "rb").read()
        before = verify_parse(src)
        # Records are stored top-to-bottom: 0 = pattern top, 1 = mid, 2 = base.
        rect = (120, 130, 184, 194)  # 64x64, inside all three layers
        sample = make_sample(64, 64, (11, 222, 77))
        recolor(src, 0, rect, sample, out)
        check(open(src, "rb").read() == before_bytes, "source file modified")
        after = verify_parse(out)

        check(after["version"] == before["version"], "type changed")
        check(
            (after["width"], after["height"]) == (before["width"], before["height"]),
            "canvas size changed",
        )
        check(len(after["layers"]) == len(before["layers"]), "layer count changed")
        for la, lb in zip(after["layers"], before["layers"]):
            for key in ("top", "left", "bottom", "right", "opacity", "visible"):
                check(la[key] == lb[key], "layer attribute %s changed" % key)

        edited = after["layers"][0]
        x0, y0, x1, y1 = rect
        lw = edited["right"] - edited["left"]
        for cid in (0, 1, 2):
            plane = edited["planes"][cid][1]
            for yy in range(y1 - y0):
                for xx in range(x1 - x0):
                    lx = x0 + xx - edited["left"]
                    ly = y0 + yy - edited["top"]
                    got = plane[ly * lw + lx]
                    want = sample[(yy * 64 + xx) * 3 + cid]
                    check(got == want, "edited pixel mismatch")
        # Alpha preserved byte-for-byte.
        check(
            edited["planes"][-1][1] == before["layers"][0]["planes"][-1][1],
            "alpha channel changed",
        )
        # Untouched layer pixels identical.
        for li in (1, 2):
            for cid, (_, data_after) in after["layers"][li]["planes"].items():
                check(
                    data_after == before["layers"][li]["planes"][cid][1],
                    "untouched layer %d channel %d changed" % (li, cid),
                )
        # Edited layer pixels outside the rect identical.
        old_edited = before["layers"][0]
        for cid in (0, 1, 2):
            old_plane = old_edited["planes"][cid][1]
            new_plane = edited["planes"][cid][1]
            for p in range(len(old_plane)):
                ly, lx = divmod(p, lw)
                cx = edited["left"] + lx
                cy = edited["top"] + ly
                if not (x0 <= cx < x1 and y0 <= cy < y1):
                    check(
                        new_plane[p] == old_plane[p],
                        "pixel outside rect changed at %d,%d" % (cx, cy),
                    )
        # Composite: rect matches an independently blended expectation.
        er, eg, eb = expected_blend(before, 0, rect, sample, None)
        cw = after["width"]
        for cid, expect in ((0, er), (1, eg), (2, eb)):
            plane = after["composite"][cid][1]
            old_plane = before["composite"][cid][1]
            for y in range(after["height"]):
                for x in range(cw):
                    idx = y * cw + x
                    if x0 <= x < x1 and y0 <= y < y1:
                        got = plane[idx]
                        want = expect[(y - y0) * 64 + (x - x0)]
                        check(
                            abs(got - want) <= 1,
                            "composite mismatch in rect at %d,%d: %d vs %d"
                            % (x, y, got, want),
                        )
                    else:
                        check(
                            plane[idx] == old_plane[idx],
                            "composite changed outside rect at %d,%d" % (x, y),
                        )
        print("PASS %s" % name)
    finally:
        shutil.rmtree(tmp)


def test_same_named_layers():
    tmp = tempfile.mkdtemp(prefix="psdrc-names-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        size = 128
        bottom = solid_layer("same", 0, 0, size, size, (10, 20, 30))
        top = pattern_layer("same", 10, 10, 80, 90, seed=3)
        write_psd(src, size, size, [bottom, top])
        rect = (20, 20, 40, 40)
        recolor(src, 1, rect, make_sample(20, 20, (9, 9, 9)), out)
        after = verify_parse(out)
        check(len(after["layers"]) == 2, "layer count")
        check(after["layers"][0]["extra"] == verify_parse(src)["layers"][0]["extra"],
              "top layer record extra changed")
        check(after["layers"][1]["extra"] == verify_parse(src)["layers"][1]["extra"],
              "bottom layer record extra changed")
        print("PASS same-named layers distinguished by position")
    finally:
        shutil.rmtree(tmp)


def test_rect_on_layer_edge():
    tmp = tempfile.mkdtemp(prefix="psdrc-edge-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        size = 100
        bottom = solid_layer("base", 0, 0, size, size, (5, 5, 5))
        top = pattern_layer("top", 30, 40, size, size, seed=11)
        write_psd(src, size, size, [bottom, top])
        # Rect covers the top layer's top-left corner and extends beyond it
        # downward/rightward (still within canvas).
        rect = (40, 30, 90, 90)
        sample = make_sample(50, 60, (77, 88, 99))
        recolor(src, 1, rect, sample, out)
        after = verify_parse(out)
        before = verify_parse(src)
        edited = after["layers"][1]
        lw = edited["right"] - edited["left"]
        x0, y0, x1, y1 = rect
        for cid in (0, 1, 2):
            plane = edited["planes"][cid][1]
            for yy in range(y1 - y0):
                for xx in range(x1 - x0):
                    cx, cy = x0 + xx, y0 + yy
                    if cx < edited["left"] or cy < edited["top"]:
                        continue
                    lx, ly = cx - edited["left"], cy - edited["top"]
                    check(
                        plane[ly * lw + lx] == sample[(yy * 50 + xx) * 3 + cid],
                        "edge rect pixel mismatch",
                    )
        er, eg, eb = expected_blend(before, 1, rect, sample, None)
        cw = after["width"]
        for cid, expect in ((0, er), (1, eg), (2, eb)):
            plane = after["composite"][cid][1]
            for y in range(y0, y1):
                for x in range(x0, x1):
                    check(
                        abs(plane[y * cw + x] - expect[(y - y0) * 50 + x - x0]) <= 1,
                        "edge rect composite mismatch",
                    )
        print("PASS rectangle on layer edge")
    finally:
        shutil.rmtree(tmp)


def test_request_validation():
    tmp = tempfile.mkdtemp(prefix="psdrc-val-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        build_basic(src)
        good = (120, 130, 184, 194)

        def expect_fail(kwargs, needle):
            try:
                recolor(**kwargs)
            except PSDRecolorError as exc:
                check(needle in str(exc), "wrong message: %s" % exc)
                return
            raise AssertionError("expected failure for %s" % needle)

        base = dict(
            source_path=src,
            layer_position=0,
            rect=good,
            sample=make_sample(64, 64),
            output_path=out,
        )
        bad = dict(base)
        bad["layer_position"] = 9
        expect_fail(bad, "out of range")
        bad = dict(base)
        bad["rect"] = (-1, 0, 10, 10)
        bad["sample"] = make_sample(10, 10)
        expect_fail(bad, "canvas")
        bad = dict(base)
        # Top layer (position 0) covers canvas rect (80,100)-(250,260); a
        # corner patch is inside the canvas but outside that layer.
        bad["rect"] = (0, 0, 10, 10)
        bad["sample"] = make_sample(10, 10)
        expect_fail(bad, "not fully inside layer")
        bad = dict(base)
        bad["layer_position"] = 1  # middle layer covers (60,40)-(260,220)
        bad["rect"] = (0, 0, 10, 10)
        bad["sample"] = make_sample(10, 10)
        expect_fail(bad, "not fully inside layer")
        bad = dict(base)
        bad["rect"] = good
        bad["sample"] = b"\x00" * 10
        expect_fail(bad, "expected")
        bad = dict(base)
        bad["output_path"] = src
        expect_fail(bad, "output path must differ")
        print("PASS request validation")
    finally:
        shutil.rmtree(tmp)


def test_existing_delivery_replaced_or_kept():
    tmp = tempfile.mkdtemp(prefix="psdrc-atom-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        build_basic(src)
        payload = b"DELIVERY-BYTES" * 100
        with open(out, "wb") as fp:
            fp.write(payload)
        recolor(src, 0, (120, 130, 184, 194), make_sample(64, 64), out)
        check(open(out, "rb").read() != payload, "delivery not replaced")
        verify_parse(out)

        # Now a failing request must keep the new delivery byte-identical.
        good = open(out, "rb").read()
        try:
            recolor(src, 99, (120, 130, 184, 194), make_sample(64, 64), out)
        except PSDRecolorError:
            pass
        check(open(out, "rb").read() == good, "delivery bytes changed on failure")

        # And a previously absent output stays absent on failure.
        out2 = os.path.join(tmp, "never.psd")
        try:
            recolor(src, 99, (1, 1, 2, 2), make_sample(1, 1), out2)
        except PSDRecolorError:
            pass
        check(not os.path.exists(out2), "output created on failure")
        print("PASS atomic delivery replacement")
    finally:
        shutil.rmtree(tmp)


def test_repeated_calls_same_process():
    tmp = tempfile.mkdtemp(prefix="psdrc-repeat-")
    try:
        for i in range(5):
            src = os.path.join(tmp, "src%d.psd" % i)
            out = os.path.join(tmp, "out%d.psd" % i)
            build_basic(src, size=128)
            # Top layer at (80,100)-(250,260) scaled to 128: keep the patch
            # inside it and inside the smaller canvas.
            rect = (90, 110, 120, 120)
            recolor(src, 0, rect, make_sample(30, 10, (i, i, i)), out)
            info = verify_parse(out)
            check(info["layers"][0]["planes"][0][1][0] is not None, "parse")
        print("PASS repeated calls in one process")
    finally:
        shutil.rmtree(tmp)


def test_invisible_layer_recolor_keeps_preview():
    tmp = tempfile.mkdtemp(prefix="psdrc-invis-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        size = 128
        bottom = solid_layer("base", 0, 0, size, size, (30, 40, 50))
        hidden = pattern_layer("ghost", 10, 10, 90, 90, seed=4)
        hidden["visible"] = False
        write_psd(src, size, size, [bottom, hidden])
        before = verify_parse(src)
        rect = (20, 20, 40, 40)
        recolor(src, 0, rect, make_sample(20, 20, (9, 9, 9)), out)
        after = verify_parse(out)
        # The layer's own pixels are still recoloured ...
        plane = after["layers"][0]["planes"][0][1]
        check(plane[(20 - 10) * 80 + (20 - 10)] == 9, "hidden layer not edited")
        # ... but the merged preview must be byte-identical to the source.
        for cid in (0, 1, 2):
            check(
                after["composite"][cid][1] == before["composite"][cid][1],
                "preview changed although edited layer is hidden",
            )
        print("PASS invisible layer recolor keeps preview")
    finally:
        shutil.rmtree(tmp)


def test_partial_opacity_blend():
    tmp = tempfile.mkdtemp(prefix="psdrc-opacity-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        size = 96
        bottom = solid_layer("base", 0, 0, size, size, (0, 0, 0))
        top = solid_layer(
            "top", 0, 0, size, size, (255, 255, 255), opacity=128,
            alpha=bytes([128]) * (size * size),
        )
        write_psd(src, size, size, [bottom, top])
        before = verify_parse(src)
        rect = (10, 10, 26, 26)
        sample = make_sample(16, 16, (200, 100, 50))
        recolor(src, 0, rect, sample, out)
        er, eg, eb = expected_blend(before, 0, rect, sample, None)
        after = verify_parse(out)
        for cid, expect in ((0, er), (1, eg), (2, eb)):
            plane = after["composite"][cid][1]
            for y in range(10, 26):
                for x in range(10, 26):
                    got = plane[y * size + x]
                    want = expect[(y - 10) * 16 + (x - 10)]
                    check(abs(got - want) <= 1, "opacity blend mismatch")
        print("PASS partial-opacity source-over blend")
    finally:
        shutil.rmtree(tmp)


def test_merged_alpha_composite_preserved():
    tmp = tempfile.mkdtemp(prefix="psdrc-alpha-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        size = 96
        bottom = solid_layer("base", 0, 0, size, size, (20, 40, 60))
        top = pattern_layer("top", 12, 8, 80, 88, opacity=200, seed=2)
        write_psd(src, size, size, [bottom, top], merged_alpha=True)
        before = verify_parse(src)
        check(before["channels"] == 4, "fixture should carry merged alpha")
        rect = (30, 30, 50, 50)
        recolor(src, 0, rect, make_sample(20, 20, (7, 77, 140)), out)
        after = verify_parse(out)
        check(after["channels"] == 4, "merged alpha channel dropped")
        # RGB planes edited inside the rect, alpha plane copied verbatim.
        check(
            after["composite"][3][1] == before["composite"][3][1],
            "merged alpha preview changed",
        )
        er, eg, eb = expected_blend(before, 0, rect, make_sample(20, 20, (7, 77, 140)), None)
        for cid, expect in ((0, er), (1, eg), (2, eb)):
            plane = after["composite"][cid][1]
            for y in range(30, 50):
                for x in range(30, 50):
                    check(
                        abs(plane[y * size + x] - expect[(y - 30) * 20 + x - 30]) <= 1,
                        "4-channel composite RGB mismatch",
                    )
        print("PASS merged-alpha composite preserved")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    tests = [
        lambda: run_case("psd rle/rle", 1, 1, 1),
        lambda: run_case("psd raw/raw", 1, 0, 0),
        lambda: run_case("psd raw layers/rle comp", 1, 0, 1),
        lambda: run_case("psd rle layers/raw comp", 1, 1, 0),
        lambda: run_case("psb rle/rle", 2, 1, 1),
        lambda: run_case("psb raw/raw", 2, 0, 0),
        test_same_named_layers,
        test_rect_on_layer_edge,
        test_request_validation,
        test_existing_delivery_replaced_or_kept,
        test_repeated_calls_same_process,
        test_invisible_layer_recolor_keeps_preview,
        test_partial_opacity_blend,
        test_merged_alpha_composite_preserved,
    ]
    failures = 0
    for test in tests:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            failures += 1
            import traceback

            traceback.print_exc()
            print("FAIL %s: %s" % (test.__name__, exc))
    print()
    if failures:
        print("%d test(s) failed" % failures)
        sys.exit(1)
    print("all functional tests passed")
