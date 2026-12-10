"""Independent re-parser used only by the test-suite verifier.

It deliberately re-implements parsing from the spec rather than importing
the production engine's parser, so the tests cross-check rather than
self-validate.
"""

from __future__ import annotations

import struct

from psd_recolor.rle import RLEError, decode_row


class VerifyError(AssertionError):
    pass


class VReader:
    def __init__(self, path):
        with open(path, "rb") as fp:
            self.data = fp.read()
        self.pos = 0

    def take(self, n, what):
        if self.pos + n > len(self.data):
            raise VerifyError("truncated while reading %s" % what)
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out

    def fmt(self, spec, what):
        return struct.unpack(spec, self.take(struct.calcsize(spec), what))


def _decode_channel(reader, width, height, rle_count_size, area):
    compression = reader.fmt(">H", area + " compression")[0]
    if compression == 0:
        plane = reader.take(width * height, area + " raw pixels")
        return compression, plane
    if compression != 1:
        raise VerifyError("%s: bad compression %d" % (area, compression))
    n = height
    if rle_count_size == 2:
        lengths = struct.unpack(">%dH" % n, reader.take(2 * n, area + " table"))
    else:
        lengths = struct.unpack(">%dI" % n, reader.take(4 * n, area + " table"))
    blob_start = reader.pos
    total = sum(lengths)
    blob = reader.take(total, area + " rle payload")
    out = bytearray()
    start = 0
    for i, row_len in enumerate(lengths):
        # decode_row returns the offset just past the row, so feed it back
        # directly instead of adding row_len a second time.
        try:
            row, start = decode_row(blob, start, start + row_len, width)
        except RLEError as exc:
            raise VerifyError("%s row %d: %s" % (area, i, exc)) from exc
        out += row
    assert start == total
    assert blob_start + total == reader.pos
    return compression, bytes(out)


def _decode_composite(reader, width, height, channel_count, rle_count_size):
    """Decode the merged preview; its RLE table covers every plane at once."""
    compression = reader.fmt(">H", "composite compression")[0]
    if compression == 0:
        planes = {}
        for cid in range(channel_count):
            planes[cid] = (0, reader.take(width * height, "composite raw"))
        return planes
    if compression != 1:
        raise VerifyError("composite: bad compression %d" % compression)
    row_count = height * channel_count
    if rle_count_size == 2:
        lengths = struct.unpack(
            ">%dH" % row_count,
            reader.take(2 * row_count, "composite table"),
        )
    else:
        lengths = struct.unpack(
            ">%dI" % row_count,
            reader.take(4 * row_count, "composite table"),
        )
    total = sum(lengths)
    blob = reader.take(total, "composite rle payload")
    planes: dict[int, tuple] = {}
    start = 0
    # Plane-major ordering: all rows of plane 0, then plane 1, ...
    for cid in range(channel_count):
        out = bytearray()
        for row in range(height):
            row_len = lengths[cid * height + row]
            decoded, start = decode_row(blob, start, start + row_len, width)
            out += decoded
        planes[cid] = (1, bytes(out))
    return planes


def parse(path):
    r = VReader(path)
    sig, version, _r, channels, height, width, depth, mode = r.fmt(
        ">4sH6sHIIHH", "header"
    )
    info = {
        "sig": sig,
        "version": version,
        "channels": channels,
        "width": width,
        "height": height,
        "depth": depth,
        "mode": mode,
    }
    cm_len = r.fmt(">I", "color mode len")[0]
    r.take(cm_len, "color mode data")
    ir_len = r.fmt(">I", "image resources len")[0]
    r.take(ir_len, "image resources")
    ls = 8 if version == 2 else 4
    rcs = 4 if version == 2 else 2
    lm_len = r.fmt(">Q" if version == 2 else ">I", "layer mask len")[0]
    lm_end = r.pos + lm_len
    li_len = r.fmt(">Q" if version == 2 else ">I", "layer info len")[0]
    li_end = r.pos + li_len
    layer_count = r.fmt(">h", "layer count")[0]
    layers = []
    for idx in range(abs(layer_count)):
        rec_start = r.pos
        top, left, bottom, right, nc = r.fmt(">4iH", "layer record %d" % idx)
        ch_info = []
        for _ in range(nc):
            cid = r.fmt(">h", "channel id")[0]
            clen = r.fmt(">Q" if version == 2 else ">I", "channel len")[0]
            ch_info.append((cid, clen, r.pos - ls))
        sig2, blend, opacity, clipping, flags = r.fmt(
            ">4s4sBBB", "blend info"
        )
        extra_len = r.fmt(">I", "extra len")[0]
        extra_blob = r.take(extra_len, "extra data")
        if r.pos - rec_start & 1:
            r.take(1, "record padding")
        layers.append(
            {
                "top": top,
                "left": left,
                "bottom": bottom,
                "right": right,
                "opacity": opacity,
                "visible": not bool(flags & 2),
                "ch_info": ch_info,
                "blend": blend,
                "clipping": clipping,
                "extra": extra_blob,
            }
        )
    for layer in layers:
        planes = {}
        for cid, clen, _off in layer["ch_info"]:
            area = "layer channel %d" % cid
            start = r.pos
            comp, data = _decode_channel(
                r,
                layer["right"] - layer["left"],
                layer["bottom"] - layer["top"],
                rcs,
                area,
            )
            if r.pos - start != clen:
                raise VerifyError(
                    "channel %d declared length %d but occupied %d"
                    % (cid, clen, r.pos - start)
                )
            planes[cid] = (comp, data)
        layer["planes"] = planes
    if r.pos != li_end:
        gap = li_end - r.pos
        pad = r.take(gap, "layer info padding")
        if pad != b"\x00" * gap:
            raise VerifyError("non-zero layer info padding")
    if r.pos != lm_end:
        raise VerifyError("unexpected content after layer info")
    comp_planes = _decode_composite(r, width, height, channels, rcs)
    if r.pos != len(r.data):
        raise VerifyError("%d trailing bytes" % (len(r.data) - r.pos))
    info["layers"] = layers
    info["composite"] = comp_planes
    return info
