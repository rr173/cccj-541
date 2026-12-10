"""Strict Apple PackBits RLE codec used by PSD/PSB channel data.

Unlike tolerant decoders, every routine here raises on truncated input,
runs that cross the declared row boundary, or leftover bytes inside a
declared row -- the recolor entry point must reject malformed documents
instead of silently synthesising pixels.
"""


class RLEError(ValueError):
    """Raised when a PackBits stream cannot be decoded exactly as declared."""


def decode_row(data: bytes, start: int, end: int, width: int) -> tuple[bytes, int]:
    """Decode one PackBits-compressed scanline.

    :param data: buffer containing the compressed stream.
    :param start: offset of the first byte of this row.
    :param end: offset one past the last byte of this row.
    :param width: exact number of pixels (bytes) the row must decode to.
    :return: ``(row_bytes, next_start)`` where *next_start* equals *end*.
    """
    out = bytearray(width)
    pos = start
    dst = 0
    while pos < end:
        header = data[pos]
        pos += 1
        if header < 128:
            count = header + 1
            if pos + count > end:
                raise RLEError(
                    "literal run of %d byte(s) at offset %d is truncated "
                    "(row spans %d..%d)" % (count, pos - 1, start, end)
                )
            if dst + count > width:
                raise RLEError(
                    "literal run of %d byte(s) at offset %d overruns the "
                    "declared row width %d" % (count, pos - 1, width)
                )
            out[dst : dst + count] = data[pos : pos + count]
            pos += count
            dst += count
        elif header > 128:
            count = 257 - header
            if pos >= end:
                raise RLEError(
                    "repeat run at offset %d is missing its value byte "
                    "(row spans %d..%d)" % (pos - 1, start, end)
                )
            if dst + count > width:
                raise RLEError(
                    "repeat run of %d byte(s) at offset %d overruns the "
                    "declared row width %d" % (count, pos - 1, width)
                )
            value = data[pos]
            pos += 1
            out[dst : dst + count] = bytes([value]) * count
            dst += count
        # header == 128 is a PackBits no-op; Photoshop never writes one, but
        # accepting it keeps exact decoders interoperable without loosening
        # the width accounting below.
    if dst != width:
        raise RLEError(
            "row decoded to %d byte(s) but its declared width is %d"
            % (dst, width)
        )
    return bytes(out), end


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
        # Literal segment; stop before a run of >=3 identical bytes, which
        # compresses better as a repeat, and split at the 128-byte limit.
        start = i
        i += 1
        while i < length and i - start < max_run:
            if (
                i + 2 < length
                and row[i] == row[i + 1] == row[i + 2]
            ):
                break
            i += 1
        segment = row[start:i]
        result.append(len(segment) - 1)
        result.extend(segment)
    return bytes(result)
