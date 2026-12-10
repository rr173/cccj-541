"""12288x12288 large-format memory test.

Fixture (built separately from the measured call):
  * two full-canvas layers, both RLE-encoded;
  * the top layer carries a per-pixel alpha channel;
  * colours differ both along and across scanlines: the canvas is a grid of
    constant 2048x2048 blocks whose value depends on the vertical band and
    horizontal strip, so in-row and inter-row regions are distinguishable.

Building the input and verifying the output happen outside the measured
region.  Memory accounting uses total RSS (process plus children) from
/proc, with the baseline taken after the library is loaded and before the
file is opened, reporting the largest RSS-minus-baseline before return.
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from psd_recolor import recolor  # noqa: E402

N = 12288
PATCH = 128
LIMIT_MIB = 96
BLOCK = 2048  # N / BLOCK = 6 blocks per row; long constant RLE runs.


def _grid_value(channel, band, strip):
    if channel == 0:
        return (40 + strip * 34 + band * 7) & 255
    if channel == 1:
        return (210 - band * 30 + strip * 11) & 255
    return (25 + band * 40 + strip * 17) & 255


def _top_value(channel, band, strip):
    if channel == 0:
        return (70 + strip * 28 + band * 9) & 255
    if channel == 1:
        return (190 - strip * 12 + band * 6) & 255
    return (60 + band * 22 + strip * 19) & 255


def _alpha_value(band, strip):
    # Quadrant-style coverage plus band/strip modulation: adjacent blocks
    # differ, values stay within [32, 240].
    quadrant = 96 if (strip < 3) == (band < 3) else 208
    return max(32, min(240, quadrant + band * 4 + strip * 3))


def _encode_block_row(values):
    """PackBits-encode a row made of constant blocks, without per-pixel work.

    Each entry of *values* is ``(byte_value, run_length)``; long runs are
    split into 128-byte repeat packets, the largest PackBits repeat.
    """
    out = bytearray()
    for value, run_length in values:
        while run_length > 0:
            chunk = min(128, run_length)
            out.append(257 - chunk)
            out.append(value)
            run_length -= chunk
    return bytes(out)


def _build_block_channel(value_fn, channel):
    """Encode one plane whose rows are six constant 2048-byte blocks."""
    encoded = []
    for y in range(N):
        band = y // BLOCK
        values = [
            (value_fn(channel, band, strip), BLOCK)
            for strip in range(N // BLOCK)
        ]
        encoded.append(_encode_block_row(values))
    table = struct.pack(">%dH" % N, *[len(r) for r in encoded])
    return table, encoded


def _build_alpha_block_channel():
    encoded = []
    for y in range(N):
        band = y // BLOCK
        values = [
            (_alpha_value(band, strip), BLOCK) for strip in range(N // BLOCK)
        ]
        encoded.append(_encode_block_row(values))
    table = struct.pack(">%dH" % N, *[len(r) for r in encoded])
    return table, encoded


def _record(name, has_alpha, block_sizes):
    cids = [0, 1, 2] + ([-1] if has_alpha else [])
    rec = struct.pack(">4iH", 0, 0, N, N, len(cids))
    for cid, size in zip(cids, block_sizes):
        rec += struct.pack(">hI", cid, size)
    rec += struct.pack(">4s4sBBB", b"8BIM", b"norm", 255, 0, 0)
    pascal = bytes([len(name)]) + name.encode()
    pascal += b"\x00" * ((-len(pascal)) % 2)
    blend_ranges = struct.pack(">8H", 0, 65535, 0, 65535, 0, 65535, 0, 65535)
    extra = struct.pack(">I", 0) + struct.pack(">I", len(blend_ranges))
    extra += blend_ranges + pascal
    rec += struct.pack(">I", len(extra)) + extra
    if len(rec) & 1:
        rec += b"\x00"
    return rec


def _block_size(channel):
    table, encoded = channel
    return 2 + len(table) + sum(len(r) for r in encoded)


def _append_channel(fp, channel):
    table, encoded = channel
    fp.write(struct.pack(">H", 1))
    fp.write(table)
    for row in encoded:
        fp.write(row)


def write_large_master(path):
    height = width = N

    bottom_channels = [
        _build_block_channel(_grid_value, c) for c in range(3)
    ]
    top_channels = [
        _build_block_channel(_top_value, c) for c in range(3)
    ]
    alpha_top = _build_alpha_block_channel()

    top_sizes = [_block_size(c) for c in top_channels] + [_block_size(alpha_top)]
    bottom_sizes = [_block_size(c) for c in bottom_channels]
    records = _record("top", True, top_sizes) + _record("base", False, bottom_sizes)
    body = struct.pack(">h", 2) + records

    header = struct.pack(
        ">4sH6sHIIHH", b"8BPS", 1, b"\x00" * 6, 3, height, width, 8, 3,
    )

    with open(path, "wb") as fp:
        fp.write(header)
        fp.write(struct.pack(">I", 0))  # color mode data
        fp.write(struct.pack(">I", 0))  # image resources

        layer_section = tempfile.SpooledTemporaryFile(max_size=8 << 20)
        layer_section.write(body)
        for channel in top_channels:
            _append_channel(layer_section, channel)
        _append_channel(layer_section, alpha_top)
        for channel in bottom_channels:
            _append_channel(layer_section, channel)
        layer_section.seek(0, os.SEEK_END)
        section_size = layer_section.tell()
        padded = section_size + (section_size & 1)
        fp.write(struct.pack(">I", 4 + padded))  # layer/mask length
        fp.write(struct.pack(">I", padded))  # layer info length
        layer_section.seek(0)
        while True:
            chunk = layer_section.read(1 << 20)
            if not chunk:
                break
            fp.write(chunk)
        if section_size & 1:
            fp.write(b"\x00")

        # Composite: one RLE table per plane up front, then plane-major rows.
        # Because every block is constant, each merged block needs one
        # source-over evaluation rather than width*height pixel iterations.
        comp_tables = []
        comp_payloads = []
        for channel in range(3):
            lengths = []
            payloads = []
            for y in range(height):
                band = y // BLOCK
                values = []
                for strip in range(N // BLOCK):
                    base = _grid_value(channel, band, strip)
                    top = _top_value(channel, band, strip)
                    alpha = _alpha_value(band, strip)
                    sa = alpha * 255  # top layer opacity is 255
                    inv = 255 * 255 - sa
                    merged = (sa * top + inv * base + 32512) // 65025
                    values.append((merged, BLOCK))
                enc = _encode_block_row(values)
                lengths.append(len(enc))
                payloads.append(enc)
            comp_tables.append(struct.pack(">%dH" % height, *lengths))
            comp_payloads.append(payloads)
        fp.write(struct.pack(">H", 1))
        for table in comp_tables:
            fp.write(table)
        for payloads in comp_payloads:
            for row in payloads:
                fp.write(row)


def read_rss_kb():
    """Total RSS in KiB for this process and its children."""
    total_pages = 0
    seen = set()
    stack = [os.getpid()]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            with open("/proc/%d/statm" % pid) as handle:
                total_pages += int(handle.read().split()[1])
            with open("/proc/%d/task/%d/children" % (pid, pid)) as handle:
                stack.extend(int(x) for x in handle.read().split())
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return total_pages * os.sysconf("SC_PAGE_SIZE") // 1024


def main():
    workdir = tempfile.mkdtemp(prefix="psdrc-large-")
    src = os.path.join(workdir, "master.psd")
    out = os.path.join(workdir, "delivered.psd")

    print("building %dx%d master ..." % (N, N), flush=True)
    t0 = time.time()
    write_large_master(src)
    print(
        "master built in %.1fs, size %.1f MiB"
        % (time.time() - t0, os.path.getsize(src) / 1048576),
        flush=True,
    )

    # ---- measured region: library loaded, file not yet opened ------------
    baseline = read_rss_kb()
    peak = baseline
    rx0 = N // 2
    ry0 = int(N * 0.57)
    rect = (rx0, ry0, rx0 + PATCH, ry0 + PATCH)
    sample = bytes((12, 200, 64)) * (PATCH * PATCH)

    import threading

    stop = False

    def poller():
        nonlocal peak
        while not stop:
            peak = max(peak, read_rss_kb())
            time.sleep(0.005)

    thread = threading.Thread(target=poller, daemon=True)
    thread.start()
    try:
        t0 = time.time()
        recolor(src, 1, rect, sample, out)  # layer 1 = full-canvas base
        peak = max(peak, read_rss_kb())
    finally:
        stop = True
        thread.join()
    elapsed = time.time() - t0

    delta_mib = (peak - baseline) / 1024
    print("recolor completed in %.1fs" % elapsed, flush=True)
    print(
        "baseline RSS %.1f MiB, peak RSS %.1f MiB"
        % (baseline / 1024, peak / 1024),
        flush=True,
    )
    print(
        "max RSS delta %.2f MiB (limit %d MiB)" % (delta_mib, LIMIT_MIB),
        flush=True,
    )
    memory_ok = delta_mib <= LIMIT_MIB
    print("MEMORY RESULT:", "PASS" if memory_ok else "FAIL", flush=True)

    # ---- verification outside the measured region ------------------------
    from verifier import parse as verify_parse

    info = verify_parse(out)
    assert (info["width"], info["height"]) == (N, N)
    assert len(info["layers"]) == 2
    base = info["layers"][1]
    x0, y0, x1, y1 = rect
    lw = base["right"] - base["left"]
    for cid in (0, 1, 2):
        plane = base["planes"][cid][1]
        for yy in range(PATCH):
            for xx in range(PATCH):
                want = sample[(yy * PATCH + xx) * 3 + cid]
                assert plane[(y0 + yy) * lw + (x0 + xx)] == want
    print("VERIFY: patch pixels in the base layer are exact", flush=True)

    before = verify_parse(src)
    red = bytearray(PATCH * PATCH)
    green = bytearray(PATCH * PATCH)
    blue = bytearray(PATCH * PATCH)
    for li in range(1, -1, -1):
        layer = before["layers"][li]
        w = layer["right"] - layer["left"]
        for yy in range(PATCH):
            cy = y0 + yy
            for xx in range(PATCH):
                cx = x0 + xx
                idx = (cy - layer["top"]) * w + (cx - layer["left"])
                if li == 1:
                    r = sample[(yy * PATCH + xx) * 3]
                    g = sample[(yy * PATCH + xx) * 3 + 1]
                    b = sample[(yy * PATCH + xx) * 3 + 2]
                else:
                    r = layer["planes"][0][1][idx]
                    g = layer["planes"][1][1][idx]
                    b = layer["planes"][2][1][idx]
                a = layer["planes"][-1][1][idx] if -1 in layer["planes"] else 255
                if a == 0:
                    continue
                sa = a * layer["opacity"]
                inv = 255 * 255 - sa
                o = yy * PATCH + xx
                red[o] = (sa * r + inv * red[o] + 32512) // 65025
                green[o] = (sa * g + inv * green[o] + 32512) // 65025
                blue[o] = (sa * b + inv * blue[o] + 32512) // 65025
    for cid, expect in ((0, red), (1, green), (2, blue)):
        plane = info["composite"][cid][1]
        for yy in range(PATCH):
            for xx in range(PATCH):
                got = plane[(y0 + yy) * N + (x0 + xx)]
                assert abs(got - expect[yy * PATCH + xx]) <= 1
    print("VERIFY: composite inside the patch matches source-over (+/-1)", flush=True)

    for cid in (0, 1, 2):
        new_plane = info["composite"][cid][1]
        old_plane = before["composite"][cid][1]
        probes = [
            (0, 0), (N - 1, 0), (0, N - 1), (N - 1, N - 1),
            (x0 - 1, y0), (x1, y0), (x0, y1), (x0 - 1, y1),
        ]
        for px, py in probes:
            assert new_plane[py * N + px] == old_plane[py * N + px]
    print("VERIFY: composite outside the patch is unchanged", flush=True)

    print("OVERALL:", "PASS" if memory_ok else "FAIL", flush=True)
    sys.exit(0 if memory_ok else 1)


if __name__ == "__main__":
    main()
