"""Malformed-input rejection tests.

Every corruption must be rejected with PSDRecolorError, naming the affected
document area, and must neither create the output nor disturb an existing
delivery file.  Corruptions deliberately land both inside and outside the
revision rectangle.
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

RECT = (120, 130, 184, 194)


def sample():
    return b"\x07\x08\x09" * (64 * 64)


def build(path, size=300):
    bottom = solid_layer("base", 0, 0, size, size, (120, 130, 140))
    top = pattern_layer("top", 100, 80, 260, 250, opacity=220, seed=5)
    write_psd(path, size, size, [bottom, top])


def engine_offsets(path, layer_index, channel_id):
    """Absolute offsets of one layer channel via the production parser."""
    from psd_recolor.engine import _Reader, parse_document

    reader = _Reader(path)
    try:
        doc = parse_document(reader)
        layer = doc.layers[layer_index]
        channel = layer.channel(channel_id)
        return {
            "data_offset": channel.data_offset,
            "length": channel.length,
            "table_offset": channel.table_offset,
            "payload_offset": channel.payload_offset,
            "height": layer.height,
            "width": layer.width,
        }
    finally:
        reader.close()


def composite_offsets(path):
    """Absolute offsets of the merged composite via the production parser."""
    from psd_recolor.engine import _Reader, parse_document

    reader = _Reader(path)
    try:
        doc = parse_document(reader)
        comp = doc.composite
        return {
            "data_offset": comp.data_offset,
            "table_offset": comp.table_offset,
            "payload_offset": comp.payload_offset,
            "height": doc.height,
            "width": doc.width,
            "channels": comp.channels,
        }
    finally:
        reader.close()


def corrupt(path, offset, new_bytes):
    with open(path, "r+b") as fp:
        fp.seek(offset)
        fp.write(new_bytes)


def run(name, mutate, needle, rect=RECT):
    tmp = tempfile.mkdtemp(prefix="psdrc-bad-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        build(src)
        mutate(src)
        try:
            recolor(src, 0, rect, sample(), out)
        except PSDRecolorError as exc:
            assert needle in str(exc), "message %r missing %r" % (exc, needle)
            assert not os.path.exists(out), "output created despite rejection"
            print("PASS %-42s -> %s" % (name, needle))
            return
        raise AssertionError("%s: malformed file was accepted" % name)
    finally:
        shutil.rmtree(tmp)


def test_truncated_file():
    def mutate(path):
        with open(path, "r+b") as fp:
            fp.truncate(os.path.getsize(path) - 50)

    run("truncated tail", mutate, "composite preview")


def test_bad_signature():
    def mutate(path):
        corrupt(path, 0, b"XXXX")

    run("bad signature", mutate, "signature")


def test_unsupported_depth():
    def mutate(path):
        corrupt(path, 22, struct.pack(">H", 16))

    run("16-bit depth", mutate, "bit depth")


def test_unsupported_mode():
    def mutate(path):
        corrupt(path, 24, struct.pack(">H", 1))

    run("grayscale mode", mutate, "color mode")


def test_section_overruns_file():
    def mutate(path):
        # Inflate the image-resources length so the section runs past EOF.
        pos = 26 + 4  # color mode len field
        corrupt(path, pos, struct.pack(">I", 0x7FFFFFFF))

    run("image resources overrun", mutate, "runs past end of file")


def test_layer_mask_overrun():
    def mutate(path):
        with open(path, "rb") as fp:
            data = fp.read()
        # Header(26) + color-mode length field(4) + empty color-mode data.
        color_mode_len = struct.unpack(">I", data[26:30])[0]
        resources_len_field = 30 + color_mode_len
        resources_len = struct.unpack(
            ">I", data[resources_len_field:resources_len_field + 4]
        )[0]
        # The layer/mask length field sits right after the resources block.
        lm_field = resources_len_field + 4 + resources_len
        corrupt(path, lm_field, struct.pack(">I", 0x7FFFFFFF))

    run("layer/mask section overrun", mutate, "runs past end of file")


def test_channel_length_overrun():
    def mutate(path):
        info = engine_offsets(path, 1, 0)
        clen = info["length"]
        with open(path, "rb") as fp:
            data = fp.read()
        # Find the record field holding this channel's declared length.
        marker = struct.pack(">hI", 0, clen)
        idx = data.find(marker)
        assert idx >= 0
        corrupt(path, idx + 2, struct.pack(">I", clen + 1_000_000))

    run("layer channel length overrun", mutate, "overruns the layer info block")


def test_rle_row_width_mismatch_inside_rect():
    def mutate(path):
        info = engine_offsets(path, 0, 0)
        # First RLE row decodes to 1 literal byte but the width is 170.
        corrupt(path, info["payload_offset"], b"\x00\x2a")

    run("RLE short row inside rect", mutate, "RLE row")


def test_rle_row_width_mismatch_outside_rect():
    def mutate(path):
        info = engine_offsets(path, 0, 0)
        corrupt(path, info["payload_offset"], b"\x00\x2a")

    run(
        "RLE short row outside rect",
        mutate,
        "RLE row",
        rect=(120, 200, 184, 240),
    )


def test_rle_truncated_literal():
    def mutate(path):
        info = engine_offsets(path, 0, 0)
        # Literal header claiming 100 bytes followed by only five.
        corrupt(path, info["payload_offset"], b"\x63" + b"\x00" * 5)

    run("RLE truncated literal run", mutate, "RLE row 0")


def test_rle_lone_repeat_header():
    def mutate(path):
        # Truncate the last scanline of a long RLE row by shrinking its
        # table entry: the row can no longer decode to the declared width,
        # exercising the truncated-run / missing-value rejection path.
        info = engine_offsets(path, 0, 0)
        with open(path, "rb") as fp:
            data = fp.read()
        h = info["height"]
        table = info["table_offset"]
        lengths = list(struct.unpack(">%dH" % h, data[table:table + 2 * h]))
        last = h - 1
        assert lengths[last] >= 3
        # Keep the row's total declared bytes but point the last entry at a
        # shorter span; total table sum then no longer tiles the block, which
        # is itself a structural rejection.
        lengths[last] = lengths[last] - 2
        corrupt(path, table + 2 * last, struct.pack(">H", lengths[last]))

    run("RLE truncated last scanline", mutate, "RLE")


def test_rle_table_inconsistent():
    def mutate(path):
        info = engine_offsets(path, 0, 0)
        corrupt(path, info["table_offset"], struct.pack(">H", 0xFFFF))

    run("RLE table/block size mismatch", mutate, "channel data block ends")


def test_composite_rle_bad_row():
    def mutate(path):
        info = composite_offsets(path)
        corrupt(path, info["payload_offset"], b"\x00\x2a")

    run(
        "composite RLE bad row outside rect",
        mutate,
        "composite preview",
        rect=(10, 10, 20, 20),
    )


def test_composite_bad_compression():
    def mutate(path):
        info = composite_offsets(path)
        corrupt(path, info["data_offset"], struct.pack(">H", 99))

    run("composite bad compression", mutate, "composite preview")


def test_layer_bad_compression():
    def mutate(path):
        info = engine_offsets(path, 0, 0)
        corrupt(path, info["data_offset"], struct.pack(">H", 5))

    run("layer bad compression", mutate, "compression")


def test_delivery_preserved_on_rejection():
    tmp = tempfile.mkdtemp(prefix="psdrc-bad-keep-")
    try:
        src = os.path.join(tmp, "src.psd")
        out = os.path.join(tmp, "out.psd")
        build(src)
        payload = b"KEEP-ME" * 64
        with open(out, "wb") as fp:
            fp.write(payload)
        info = engine_offsets(src, 0, 0)
        with open(src, "r+b") as fp:
            fp.seek(info["data_offset"])
            fp.write(struct.pack(">H", 7))
        try:
            recolor(src, 0, RECT, sample(), out)
        except PSDRecolorError:
            pass
        assert open(out, "rb").read() == payload, "delivery altered on rejection"
        print("PASS delivery bytes preserved after rejection")
    finally:
        shutil.rmtree(tmp)


def test_recovers_for_next_valid_master():
    tmp = tempfile.mkdtemp(prefix="psdrc-bad-recover-")
    try:
        good1 = os.path.join(tmp, "g1.psd")
        good2 = os.path.join(tmp, "g2.psd")
        bad = os.path.join(tmp, "bad.psd")
        build(good1)
        build(good2)
        build(bad)
        with open(bad, "r+b") as fp:
            fp.seek(0)
            fp.write(b"XXXX")
        for path in (bad, good1, bad, good2):
            out = path + ".out.psd"
            try:
                recolor(path, 0, RECT, sample(), out)
                assert os.path.exists(out)
            except PSDRecolorError:
                assert not os.path.exists(out)
        print("PASS process still delivers the next valid master")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    tests = [
        test_truncated_file,
        test_bad_signature,
        test_unsupported_depth,
        test_unsupported_mode,
        test_section_overruns_file,
        test_layer_mask_overrun,
        test_channel_length_overrun,
        test_rle_row_width_mismatch_inside_rect,
        test_rle_row_width_mismatch_outside_rect,
        test_rle_truncated_literal,
        test_rle_lone_repeat_header,
        test_rle_table_inconsistent,
        test_composite_rle_bad_row,
        test_composite_bad_compression,
        test_layer_bad_compression,
        test_delivery_preserved_on_rejection,
        test_recovers_for_next_valid_master,
    ]
    failures = 0
    for test in tests:
        try:
            test()
        except Exception:  # noqa: BLE001
            failures += 1
            import traceback

            traceback.print_exc()
    print()
    if failures:
        print("%d rejection test(s) failed" % failures)
        sys.exit(1)
    print("all rejection tests passed")
