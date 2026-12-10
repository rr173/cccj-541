"""Minimal, self-contained PSD/PSB writer for test fixtures.

Produces exactly the document class the workspace accepts as a base draft:
8-bit RGB, ordinary normal-blend pixel layers, raw or PackBits RLE channel
data, with a correctly computed merged composite preview.  Layers are given
top-to-bottom, matching the workspace's layer indexing.  Test-support code
only.
"""

from __future__ import annotations

import struct


def encode_row(row: bytes) -> bytes:
    """PackBits-encode one scanline, independently of every other row."""
    length = len(row)
    if length == 0:
        return b""
    result = bytearray()
    i = 0
    max_run = 128
    while i < length:
        run = 1
        while i + run < length and row[i + run] == row[i] and run < max_run:
            run += 1
        if run >= 2:
            result.append(257 - run)
            result.append(row[i])
            i += run
            continue
        start = i
        i += 1
        while i < length and i - start < max_run:
            if i + 2 < length and row[i] == row[i + 1] == row[i + 2]:
                break
            i += 1
        segment = row[start:i]
        result.append(len(segment) - 1)
        result.extend(segment)
    return bytes(result)


def _packbits_table(rows, rle_count_size):
    encoded = [encode_row(row) for row in rows]
    if rle_count_size == 2:
        table = struct.pack(">%dH" % len(encoded), *[len(r) for r in encoded])
    else:
        table = struct.pack(">%dI" % len(encoded), *[len(r) for r in encoded])
    return table, b"".join(encoded)


def write_psd(
    path,
    width,
    height,
    layers,
    version=1,
    layer_compression=1,
    composite_compression=1,
):
    """Write a PSD (version=1) or PSB (version=2).

    layers: top-to-bottom list of dicts with keys:
        name, top, left, bottom, right, opacity(0-255), visible(bool),
        rgb(3 plane -> flat bytes of w*h each), alpha(flat bytes or None).
    The merged composite is computed with normal source-over blending.
    """
    is_psb = version == 2
    rle_count_size = 4 if is_psb else 2

    # ---- composite (normal source-over), straight alpha ------------------
    red = bytearray(width * height)
    green = bytearray(width * height)
    blue = bytearray(width * height)
    alpha_out = bytearray(width * height)
    for spec in reversed(layers):  # bottom layer first
        if not spec["visible"] or spec["opacity"] == 0:
            continue
        top, left = spec["top"], spec["left"]
        w = spec["right"] - spec["left"]
        h = spec["bottom"] - spec["top"]
        opacity = spec["opacity"]
        planes = spec["rgb"]
        amask = spec["alpha"]
        for y in range(h):
            for x in range(w):
                idx = y * w + x
                cx, cy = left + x, top + y
                if not (0 <= cx < width and 0 <= cy < height):
                    continue
                cidx = cy * width + cx
                a = amask[idx] if amask is not None else 255
                if a == 0:
                    continue
                sa = a * opacity
                inv = 255 * 255 - sa
                r, g, b = planes[0][idx], planes[1][idx], planes[2][idx]
                red[cidx] = (sa * r + inv * red[cidx] + 32512) // 65025
                green[cidx] = (sa * g + inv * green[cidx] + 32512) // 65025
                blue[cidx] = (sa * b + inv * blue[cidx] + 32512) // 65025
                aa = alpha_out[cidx]
                alpha_out[cidx] = (sa * 255 + inv * aa + 32512) // 65025

    # ---- layer records ----------------------------------------------------
    record_blobs = []
    channel_blocks = []
    for spec in layers:  # file order is top-to-bottom
        w = spec["right"] - spec["left"]
        h = spec["bottom"] - spec["top"]
        cids = [0, 1, 2]
        if spec["alpha"] is not None:
            cids.append(-1)
        planes = [spec["rgb"][i] for i in range(3)]
        if spec["alpha"] is not None:
            planes.append(spec["alpha"])
        blocks = []
        channel_infos = []
        for cid, plane in zip(cids, planes):
            rows = [plane[y * w : (y + 1) * w] for y in range(h)]
            if layer_compression == 1:
                table, payload = _packbits_table(rows, rle_count_size)
                block = struct.pack(">H", 1) + table + payload
            else:
                block = struct.pack(">H", 0) + b"".join(rows)
            blocks.append(block)
            channel_infos.append((cid, len(block)))
        channel_blocks.append(blocks)

        rec = struct.pack(
            ">4iH",
            spec["top"],
            spec["left"],
            spec["bottom"],
            spec["right"],
            len(cids),
        )
        for cid, clen in channel_infos:
            rec += struct.pack(">h" + ("Q" if is_psb else "I"), cid, clen)
        flags = 0 if spec["visible"] else 2
        rec += struct.pack(
            ">4s4sBBBB", b"8BIM", b"norm", spec["opacity"], 0, flags, 0
        )
        name = spec["name"].encode("macroman")
        pascal = bytes([len(name)]) + name
        # Layer-record Pascal names are padded to a multiple of 4 bytes.
        pascal += b"\x00" * ((-len(pascal)) % 4)
        # Extra: mask len(0) + blending ranges block (length-prefixed) + name.
        blend_ranges = struct.pack(">8H", 0, 65535, 0, 65535, 0, 65535, 0, 65535)
        extra = struct.pack(">I", 0) + struct.pack(">I", len(blend_ranges))
        extra += blend_ranges + pascal
        rec += struct.pack(">I", len(extra)) + extra
        if len(rec) & 1:
            rec += b"\x00"
        record_blobs.append(rec)

    body = struct.pack(">h", len(layers)) + b"".join(record_blobs)
    for blocks in channel_blocks:
        for block in blocks:
            body += block
    if len(body) & 1:
        body += b"\x00"
    layer_info = struct.pack(">" + ("Q" if is_psb else "I"), len(body)) + body
    layer_mask = struct.pack(">" + ("Q" if is_psb else "I"), len(layer_info))
    layer_mask += layer_info

    # ---- composite section -----------------------------------------------
    comp_rows = []
    for plane in (bytes(red), bytes(green), bytes(blue)):
        comp_rows.extend(
            plane[y * width : (y + 1) * width] for y in range(height)
        )
    if composite_compression == 1:
        table, payload = _packbits_table(comp_rows, rle_count_size)
        image_data = struct.pack(">H", 1) + table + payload
    else:
        image_data = struct.pack(">H", 0) + b"".join(comp_rows)

    header = struct.pack(
        ">4sH6sHIIHH",
        b"8BPS",
        version,
        b"\x00" * 6,
        3,  # header channel count: plain RGB composite
        height,
        width,
        8,
        3,
    )
    with open(path, "wb") as fp:
        fp.write(header)
        fp.write(struct.pack(">I", 0))  # color mode data
        fp.write(struct.pack(">I", 0))  # image resources
        fp.write(layer_mask)
        fp.write(image_data)


def solid_layer(name, top, left, bottom, right, color, opacity=255,
                visible=True, alpha=None):
    """Layer filled with one RGB colour."""
    w = right - left
    h = bottom - top
    n = w * h
    rgb = [bytes([color[i]]) * n for i in range(3)]
    return {
        "name": name,
        "top": top,
        "left": left,
        "bottom": bottom,
        "right": right,
        "opacity": opacity,
        "visible": visible,
        "rgb": rgb,
        "alpha": alpha,
    }


def pattern_layer(name, top, left, bottom, right, seed=0, visible=True):
    """Layer whose pixels vary per position, so tiles are distinguishable."""
    w = right - left
    h = bottom - top
    red = bytearray(w * h)
    green = bytearray(w * h)
    blue = bytearray(w * h)
    for y in range(h):
        for x in range(w):
            idx = y * w + x
            red[idx] = (x * 7 + seed * 13) & 255
            green[idx] = (y * 5 + seed * 29) & 255
            blue[idx] = ((x * 3) ^ (y * 11) ^ (seed * 7)) & 255
    return {
        "name": name,
        "top": top,
        "left": left,
        "bottom": bottom,
        "right": right,
        "opacity": 255,
        "visible": visible,
        "rgb": [bytes(red), bytes(green), bytes(blue)],
        "alpha": None,
    }
