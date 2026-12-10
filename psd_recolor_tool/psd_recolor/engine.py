"""Streaming local recoloring of 8-bit RGB PSD/PSB pixel layers.

The entry point is :func:`recolor`.  It rewrites one rectangular patch of one
pixel layer plus the matching patch of the file's merged composite preview,
without ever materialising a full layer or full canvas in memory.

Only the restricted, well-formed document class described in the package
README is accepted:

* 8-bit RGB with an RGB composite preview (PSD version 1 or PSB version 2);
* ordinary pixel layers using normal ("norm") blending, no groups, masks,
  clipping, or layer effects;
* raw (0) or PackBits RLE (1) channel compression;
* the bottom layer is visible, opaque and covers the whole canvas.

Every structural and codec violation raises :class:`PSDRecolorError` naming
the document area at fault; an output file is created only after the whole
input document has been validated, and replacement of an existing delivery
file is atomic.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field

from .rle import RLEError, decode_row, encode_row

RAW = 0
RLE = 1
COPY_CHUNK = 1 << 20


class PSDRecolorError(Exception):
    """The input document or the request is invalid; no output is produced."""


# ---------------------------------------------------------------------------
# Small binary reader
# ---------------------------------------------------------------------------


class _Reader:
    def __init__(self, path: str):
        self.fp = open(path, "rb")
        self.size = os.fstat(self.fp.fileno()).st_size

    def close(self) -> None:
        self.fp.close()

    def seek(self, pos: int) -> None:
        self.fp.seek(pos)

    def tell(self) -> int:
        return self.fp.tell()

    def read(self, count: int, what: str) -> bytes:
        data = self.fp.read(count)
        if len(data) != count:
            raise PSDRecolorError(
                "document structure: truncated %s: wanted %d byte(s) at "
                "offset %d, only %d available (file size %d)"
                % (what, count, self.fp.tell() - len(data), len(data), self.size)
            )
        return data

    def fmt(self, spec: str, what: str) -> tuple:
        size = struct.calcsize(spec)
        return struct.unpack(spec, self.read(size, what))

    def u16(self, what: str = "u16") -> int:
        return self.fmt(">H", what)[0]

    def u8(self, what: str = "u8") -> int:
        return self.fmt(">B", what)[0]

    def i16(self, what: str = "s16") -> int:
        return self.fmt(">h", what)[0]

    def u32(self, what: str = "u32") -> int:
        return self.fmt(">I", what)[0]

    def u64(self, what: str = "u64") -> int:
        return self.fmt(">Q", what)[0]

    def expect_end(self, area: str) -> None:
        leftover = self.fp.read()
        if leftover:
            raise PSDRecolorError(
                "document structure: %d trailing byte(s) after %s "
                "(declared sections end at %d, file size %d)"
                % (len(leftover), area, self.size - len(leftover), self.size)
            )


# ---------------------------------------------------------------------------
# Parsed metadata
# ---------------------------------------------------------------------------


@dataclass
class Channel:
    id: int
    length: int  # channel data length as declared in the layer record
    data_offset: int = 0  # absolute offset of the 2-byte compression header
    compression: int = RAW
    table_offset: int = 0  # RLE row-length table, after the compression header
    payload_offset: int = 0  # first compressed row / first raw pixel
    record_length_offset: int = 0  # where to patch the declared length

    @property
    def is_rle(self) -> bool:
        return self.compression == RLE


@dataclass
class Layer:
    index: int  # top-to-bottom display position, 0-based
    top: int
    left: int
    bottom: int
    right: int
    opacity: int
    visible: bool
    # Channels in the order declared in the record; channel image data is
    # stored on disk in exactly this order.
    channels: list[Channel] = field(default_factory=list)
    record_start: int = 0
    record_end: int = 0

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def channel(self, cid: int) -> Channel | None:
        for channel in self.channels:
            if channel.id == cid:
                return channel
        return None

    def has_channel(self, cid: int) -> bool:
        return self.channel(cid) is not None


@dataclass
class Composite:
    compression: int
    data_offset: int  # offset of the 2-byte compression header
    table_offset: int
    payload_offset: int
    channels: int
    # For raw compression, one contiguous plane of width*height bytes each.
    raw_plane_size: int


@dataclass
class Document:
    version: int
    width: int
    height: int
    header_channels: int
    layers: list[Layer]
    composite: Composite
    # Absolute offsets of the bytes that must be patched when sizes change.
    layer_mask_len_offset: int
    layer_info_len_offset: int
    section_header_end: int  # end of Layer and Mask length field
    layer_count_offset: int
    records_end: int  # first byte after the last layer record
    layer_mask_end: int  # first byte after the whole layer/mask section
    len_size: int  # 4 (PSD) or 8 (PSB) for the two section length fields
    rle_count_size: int  # 2 (PSD) or 4 (PSB) per row-length table entry


# ---------------------------------------------------------------------------
# Validation-aware parser
# ---------------------------------------------------------------------------


def parse_document(reader: _Reader) -> Document:
    fp = reader.fp

    # -- File header (26 bytes) -------------------------------------------
    header = reader.read(26, "file header")
    signature, version, _reserved, channels, height, width, depth, color_mode = (
        struct.unpack(">4sH6sHIIHH", header)
    )
    if signature != b"8BPS":
        raise PSDRecolorError(
            "document structure: bad signature %r, expected b'8BPS'" % signature
        )
    if version not in (1, 2):
        raise PSDRecolorError(
            "document structure: unsupported version %d (only PSD=1, PSB=2)"
            % version
        )
    if depth != 8:
        raise PSDRecolorError(
            "document structure: unsupported bit depth %d, only 8-bit documents"
            % depth
        )
    if color_mode != 3:
        raise PSDRecolorError(
            "document structure: unsupported color mode %d, only RGB (3)"
            % color_mode
        )
    if width <= 0 or height <= 0:
        raise PSDRecolorError("document structure: non-positive canvas dimensions")
    max_dim = 30000 if version == 1 else 300000
    if width > max_dim or height > max_dim:
        raise PSDRecolorError(
            "document structure: canvas %dx%d exceeds %s limit %d"
            % (width, height, "PSD" if version == 1 else "PSB", max_dim)
        )
    if channels not in (3, 4):
        raise PSDRecolorError(
            "document structure: header channel count %d is not plain RGB "
            "(3) or RGB plus one merged alpha (4)" % channels
        )
    len_size = 8 if version == 2 else 4
    rle_count_size = 4 if version == 2 else 2

    # -- Color mode data section ------------------------------------------
    color_mode_len = reader.u32("color mode data length")
    if color_mode_len != 0:
        raise PSDRecolorError(
            "document structure: RGB documents must carry an empty color mode "
            "data section, found %d byte(s)" % color_mode_len
        )

    # -- Image resources section ------------------------------------------
    resources_len = reader.u32("image resources length")
    resources_start = reader.tell()
    if resources_start + resources_len > reader.size:
        raise PSDRecolorError(
            "document structure: image resources section (%d byte(s) at "
            "offset %d) runs past end of file (%d)"
            % (resources_len, resources_start, reader.size)
        )
    fp.seek(resources_start + resources_len)

    # -- Layer and mask information section -------------------------------
    layer_mask_len_offset = reader.tell()
    layer_mask_len = reader.u64("layer and mask length") if version == 2 else reader.u32(
        "layer and mask length"
    )
    section_header_end = reader.tell()
    section_end = section_header_end + layer_mask_len
    if section_end > reader.size:
        raise PSDRecolorError(
            "document structure: layer and mask section (%d byte(s) at "
            "offset %d) runs past end of file (%d)"
            % (layer_mask_len, section_header_end, reader.size)
        )
    if layer_mask_len == 0:
        raise PSDRecolorError(
            "document structure: document has no layer information section"
        )

    layer_info_len_offset = reader.tell()
    layer_info_len = reader.u64("layer info length") if version == 2 else reader.u32(
        "layer info length"
    )
    layer_info_end = reader.tell() + layer_info_len
    if layer_info_len == 0 or layer_info_end > section_end:
        raise PSDRecolorError(
            "document structure: layer info block length %d is empty or "
            "exceeds the enclosing layer/mask section" % layer_info_len
        )

    layer_count_offset = reader.tell()
    layer_count = reader.i16("layer count")
    if layer_count < 0:
        raise PSDRecolorError(
            "document structure: negative layer count %d (merged-result "
            "transparency marker) is not supported" % layer_count
        )
    if layer_count == 0:
        raise PSDRecolorError("document structure: document contains no layers")

    layers: list[Layer] = []
    for idx in range(layer_count):
        layers.append(
            _parse_layer_record(reader, idx, version, len_size, layer_info_end)
        )
    records_end = reader.tell()

    _parse_layer_channel_data(reader, layers, version, rle_count_size, layer_info_end)

    # Layer info is padded to an even size; whatever remains inside the
    # layer/mask section after it (global mask info, global tagged blocks) is
    # copied verbatim, but its bounds must be consistent.
    if reader.tell() > layer_info_end:
        raise PSDRecolorError(
            "document structure: layer channel image data overruns the layer "
            "info block by %d byte(s)" % (reader.tell() - layer_info_end)
        )
    if reader.tell() != layer_info_end:
        gap = layer_info_end - reader.tell()
        if gap > 2 or not all(b == 0 for b in reader.read(gap, "layer info padding")):
            raise PSDRecolorError(
                "document structure: %d unexpected byte(s) between layer "
                "channel data and the end of the layer info block" % gap
            )
    fp.seek(layer_info_end)
    if section_end - layer_info_end > 0:
        # Global layer mask info / global tagged blocks: this tool never edits
        # them, but a document carrying them is outside the supported class.
        marker = reader.read(4, "global layer/mask content marker")
        if marker not in (b"8BIM", b"8B64"):
            raise PSDRecolorError(
                "document structure: global layer mask information is present "
                "and not supported"
            )
        raise PSDRecolorError(
            "document structure: global tagged blocks are present; only plain "
            "pixel-layer documents without extra layer/mask content are supported"
        )

    # -- Composite (merged image data) section ----------------------------
    composite = _parse_composite(reader, version, width, height, channels,
                                 rle_count_size)
    reader.expect_end("the composite image data section")

    _validate_document_invariants(layers, width, height)

    return Document(
        version=version,
        width=width,
        height=height,
        header_channels=channels,
        layers=layers,
        composite=composite,
        layer_mask_len_offset=layer_mask_len_offset,
        layer_info_len_offset=layer_info_len_offset,
        section_header_end=section_header_end,
        layer_count_offset=layer_count_offset,
        records_end=records_end,
        layer_mask_end=section_end,
        len_size=len_size,
        rle_count_size=rle_count_size,
    )


def _parse_layer_record(
    reader: _Reader, idx: int, version: int, len_size: int, layer_info_end: int
) -> Layer:
    start = reader.tell()
    top, left, bottom, right = reader.fmt(">4i", "layer %d rectangle" % idx)
    num_channels = reader.u16("layer %d channel count" % idx)
    if num_channels == 0 or num_channels > 4:
        raise PSDRecolorError(
            "document structure: layer %d declares %d channels, expected 3 or 4"
            % (idx, num_channels)
        )
    channels: list[Channel] = []
    seen_ids: set[int] = set()
    for _ in range(num_channels):
        cid = reader.i16("layer %d channel id" % idx)
        clen = reader.u64("channel length") if version == 2 else reader.u32(
            "channel length"
        )
        length_offset = reader.tell() - len_size
        if cid in seen_ids:
            raise PSDRecolorError(
                "document structure: layer %d lists channel id %d more than once"
                % (idx, cid)
            )
        seen_ids.add(cid)
        channels.append(
            Channel(id=cid, length=clen, record_length_offset=length_offset)
        )
    signature, blend_key, opacity, clipping = reader.fmt(
        ">4s4sBB", "layer %d blend information" % idx
    )
    if signature != b"8BIM":
        raise PSDRecolorError(
            "document structure: layer %d blend signature is %r, expected b'8BIM'"
            % (idx, signature)
        )
    if blend_key != b"norm":
        raise PSDRecolorError(
            "document structure: layer %d uses blend mode %r, only normal "
            "(b'norm') blending is supported" % (idx, blend_key)
        )
    if clipping != 0:
        raise PSDRecolorError(
            "document structure: layer %d is a clipping layer, which is not "
            "supported" % idx
        )
    flags = reader.u8("layer %d flags" % idx)
    visible = not bool(flags & 0x02)
    if flags & 0x10:
        raise PSDRecolorError(
            "document structure: layer %d has pixel-data-irrelevant flag set" % idx
        )

    extra_len = reader.u32("layer %d extra data length" % idx)
    extra_start = reader.tell()
    extra_end = extra_start + extra_len
    if extra_end > layer_info_end:
        raise PSDRecolorError(
            "document structure: layer %d extra data (%d byte(s)) overruns "
            "the layer info block" % (idx, extra_len)
        )
    # Mask data: a zero 4-byte length means no mask, which is the only shape
    # accepted here.
    mask_len = reader.u32("layer %d mask data length" % idx)
    if mask_len != 0:
        raise PSDRecolorError(
            "document structure: layer %d carries mask data (%d byte(s)); "
            "masks are not supported" % (idx, mask_len)
        )
    # Blending ranges block: length-prefixed, content irrelevant to pixel work.
    blend_ranges_len = reader.u32("layer %d blending ranges length" % idx)
    if blend_ranges_len == 0:
        raise PSDRecolorError(
            "document structure: layer %d has an empty blending ranges block" % idx
        )
    blend_ranges_end = reader.tell() + blend_ranges_len
    if blend_ranges_end > extra_end:
        raise PSDRecolorError(
            "document structure: layer %d blending ranges overrun its extra "
            "data block" % idx
        )
    fp = reader.fp
    fp.seek(blend_ranges_end)
    # Pascal name (1 length byte + name bytes), padded to an even size.
    name_start = reader.tell()
    name_len = reader.u8("layer %d name length byte" % idx)
    name_field_len = (1 + name_len + 1) & ~1
    if name_start + name_field_len > extra_end:
        raise PSDRecolorError(
            "document structure: layer %d Pascal name overruns its extra "
            "data block" % idx
        )
    # The length byte was already consumed; skip the name bytes and padding.
    fp.seek(name_start + name_field_len)
    # Remaining extra data must be whole tagged blocks (4-byte key + length).
    while reader.tell() < extra_end:
        block_sig = reader.read(4, "layer %d tagged block signature" % idx)
        if block_sig != b"8BIM":
            raise PSDRecolorError(
                "document structure: layer %d extra data contains unknown "
                "content %r (expected 8BIM tagged blocks)" % (idx, block_sig)
            )
        reader.read(4, "layer %d tagged block key" % idx)  # key, opaque to us
        block_len = reader.u32("layer %d tagged block length" % idx)
        block_padded = (block_len + 3) & ~3
        block_end = reader.tell() + block_padded
        if block_end > extra_end:
            raise PSDRecolorError(
                "document structure: layer %d tagged block (%d byte(s)) "
                "overruns its extra data block" % (idx, block_len)
            )
        fp.seek(block_end)
    if reader.tell() != extra_end:
        raise PSDRecolorError(
            "document structure: layer %d extra data is misaligned" % idx
        )
    # Layer records are padded to an even number of bytes overall.
    if (reader.tell() - start) & 1:
        pad = reader.read(1, "layer %d alignment padding" % idx)
        if pad != b"\x00":
            raise PSDRecolorError(
                "document structure: layer %d alignment padding is non-zero" % idx
            )

    if bottom <= top or right <= left:
        raise PSDRecolorError(
            "document structure: layer %d has non-positive dimensions "
            "%dx%d" % (idx, right - left, bottom - top)
        )
    required = {0, 1, 2}
    present = seen_ids
    if not required.issubset(present):
        raise PSDRecolorError(
            "document structure: layer %d is missing RGB channel(s): %s"
            % (idx, sorted(required - present))
        )
    if not present.issubset({0, 1, 2, -1}):
        raise PSDRecolorError(
            "document structure: layer %d has unsupported channel id(s): %s"
            % (idx, sorted(present - {0, 1, 2, -1}))
        )

    layer = Layer(
        index=idx,
        top=top,
        left=left,
        bottom=bottom,
        right=right,
        opacity=opacity,
        visible=visible,
        channels=channels,
        record_start=start,
        record_end=reader.tell(),
    )
    return layer


# ---------------------------------------------------------------------------
# Channel data parsing and validation
# ---------------------------------------------------------------------------


def _read_rle_table(
    reader: _Reader, row_count: int, count_size: int, area: str, payload_end: int
) -> tuple[int, list[int]]:
    """Read an RLE row-length table and validate every row's declared span."""
    table_offset = reader.tell()
    table_size = row_count * count_size
    raw = reader.read(table_size, area + " RLE row-length table")
    if count_size == 2:
        lengths = list(struct.unpack(">%dH" % row_count, raw))
    else:
        lengths = list(struct.unpack(">%dI" % row_count, raw))
    payload_offset = reader.tell()
    total = sum(lengths)
    if payload_offset + total != payload_end:
        raise PSDRecolorError(
            "document structure: %s RLE rows declare %d compressed byte(s) "
            "but the channel data block ends %d byte(s) away"
            % (
                area,
                total,
                payload_end - payload_offset - total,
            )
        )
    return payload_offset, lengths


def _parse_layer_channel_data(
    reader: _Reader,
    layers: list[Layer],
    version: int,
    rle_count_size: int,
    layer_info_end: int,
) -> None:
    for layer in layers:
        area = "layer %d" % layer.index
        width = layer.width
        height = layer.height
        raw_size = width * height
        for channel in layer.channels:
            cid = channel.id
            data_offset = reader.tell()
            if data_offset + channel.length > layer_info_end:
                raise PSDRecolorError(
                    "document structure: %s channel %d data block (%d byte(s)) "
                    "overruns the layer info block"
                    % (area, cid, channel.length)
                )
            if channel.length < 2:
                raise PSDRecolorError(
                    "document structure: %s channel %d has invalid data length "
                    "%d (at least the 2-byte compression header is required)"
                    % (area, cid, channel.length)
                )
            compression = reader.u16("%s channel %d compression" % (area, cid))
            if compression not in (RAW, RLE):
                raise PSDRecolorError(
                    "document structure: %s channel %d uses compression %d; "
                    "only raw (0) and RLE (1) are supported"
                    % (area, cid, compression)
                )
            channel.data_offset = data_offset
            channel.compression = compression
            payload_end = data_offset + channel.length
            if compression == RAW:
                if channel.length != 2 + raw_size:
                    raise PSDRecolorError(
                        "document structure: %s channel %d raw data length %d "
                        "does not match width*height %d"
                        % (area, cid, channel.length - 2, raw_size)
                    )
                channel.payload_offset = reader.tell()
                reader.seek(payload_end)
            else:
                channel.table_offset = reader.tell()
                payload_offset, lengths = _read_rle_table(
                    reader,
                    height,
                    rle_count_size,
                    "%s channel %d" % (area, cid),
                    payload_end,
                )
                channel.payload_offset = payload_offset
                _validate_rle_rows(
                    reader,
                    payload_offset,
                    lengths,
                    width,
                    "%s channel %d" % (area, cid),
                )
                reader.seek(payload_end)


def _validate_rle_rows(
    reader: _Reader,
    payload_offset: int,
    lengths: list[int],
    width: int,
    area: str,
) -> None:
    """Decode every RLE row strictly, rejecting truncation and width mismatch."""
    fp = reader.fp
    fp.seek(payload_offset)
    total = sum(lengths)
    blob = fp.read(total)
    if len(blob) != total:
        raise PSDRecolorError(
            "document structure: %s RLE payload is truncated" % area
        )
    start = 0
    for row_index, row_len in enumerate(lengths):
        end = start + row_len
        try:
            decode_row(blob, start, end, width)
        except RLEError as exc:
            raise PSDRecolorError(
                "document structure: %s RLE row %d: %s" % (area, row_index, exc)
            ) from exc
        start = end


def _parse_composite(
    reader: _Reader,
    version: int,
    width: int,
    height: int,
    channels: int,
    rle_count_size: int,
) -> Composite:
    data_offset = reader.tell()
    compression = reader.u16("composite preview compression")
    if compression not in (RAW, RLE):
        raise PSDRecolorError(
            "composite preview: unsupported compression %d" % compression
        )
    plane_size = width * height
    if compression == RAW:
        expected = 2 + plane_size * channels
        end = data_offset + expected
        if end > reader.size:
            raise PSDRecolorError(
                "composite preview: raw data declares %d byte(s) but only %d "
                "remain in the file" % (expected, reader.size - data_offset)
            )
        reader.seek(end)
        return Composite(
            compression=compression,
            data_offset=data_offset,
            table_offset=0,
            payload_offset=reader.tell() - plane_size * channels,
            channels=channels,
            raw_plane_size=plane_size,
        )

    table_offset = reader.tell()
    payload_offset, lengths = _read_rle_table(
        reader,
        height * channels,
        rle_count_size,
        "composite preview",
        reader.size,
    )
    _validate_rle_rows(reader, payload_offset, lengths, width, "composite preview")
    reader.seek(payload_offset + sum(lengths))
    return Composite(
        compression=compression,
        data_offset=data_offset,
        table_offset=table_offset,
        payload_offset=payload_offset,
        channels=channels,
        raw_plane_size=plane_size,
    )


def _validate_document_invariants(layers: list[Layer], width: int, height: int) -> None:
    bottom = layers[-1]
    if not bottom.visible:
        raise PSDRecolorError(
            "document structure: bottom layer must be visible"
        )
    if bottom.opacity != 255:
        raise PSDRecolorError(
            "document structure: bottom layer must be fully opaque"
        )
    if bottom.has_channel(-1):
        raise PSDRecolorError(
            "document structure: bottom layer must not carry a transparency channel"
        )
    if (bottom.top, bottom.left, bottom.bottom, bottom.right) != (
        0,
        0,
        height,
        width,
    ):
        raise PSDRecolorError(
            "document structure: bottom layer must cover the whole canvas "
            "(rect %d,%d,%d,%d vs canvas %dx%d)"
            % (bottom.top, bottom.left, bottom.bottom, bottom.right, width, height)
        )


# ---------------------------------------------------------------------------
# Output writing
# ---------------------------------------------------------------------------


def _copy_range(src, dst, start: int, end: int, buf: bytearray) -> None:
    src.seek(start)
    remaining = end - start
    while remaining > 0:
        chunk = min(remaining, len(buf))
        data = src.read(chunk)
        if len(data) != chunk:
            raise PSDRecolorError(
                "document structure: unexpected end of file while copying "
                "offset %d..%d" % (start, end)
            )
        dst.write(data)
        remaining -= chunk


def _patch_length(dst, offset: int, size: int, value: int) -> None:
    dst.seek(offset)
    dst.write(struct.pack(">Q" if size == 8 else ">I", value))


@dataclass
class _LayerStash:
    """Decoded pixel rows of one layer intersecting the edit rectangle."""

    layer: Layer
    # rows[y_local] -> bytes(width*4) RGBA, straight alpha, or None when the
    # layer does not cover that canvas row.
    rows: list


def _decode_layer_rows(
    src,
    layer: Layer,
    rect: tuple[int, int, int, int],
    rle_count_size: int,
) -> _LayerStash:
    """Decode only the scanlines overlapping *rect* for one layer."""
    x0, y0, x1, y1 = rect
    overlap_top = max(y0, layer.top)
    overlap_bottom = min(y1, layer.bottom)
    overlap_left = max(x0, layer.left)
    overlap_right = min(x1, layer.right)
    stash = _LayerStash(layer=layer, rows=[None] * (y1 - y0))
    if overlap_top >= overlap_bottom or overlap_left >= overlap_right:
        return stash

    planes: dict[int, dict] = {}
    for channel in layer.channels:
        cid = channel.id
        if channel.is_rle:
            src.seek(channel.table_offset)
            count_raw = src.read(layer.height * rle_count_size)
            if rle_count_size == 2:
                lengths = struct.unpack(">%dH" % layer.height, count_raw)
            else:
                lengths = struct.unpack(">%dI" % layer.height, count_raw)
            blob = src.read(sum(lengths))
            if len(blob) != sum(lengths):
                raise PSDRecolorError(
                    "document structure: layer %d channel %d RLE payload "
                    "truncated during rewrite" % (layer.index, cid)
                )
            pos = 0
            plane = {}
            for row_index, row_len in enumerate(lengths):
                next_pos = pos + row_len
                if overlap_top <= layer.top + row_index < overlap_bottom:
                    try:
                        row, _ = decode_row(
                            blob, pos, next_pos, layer.width
                        )
                    except RLEError as exc:
                        raise PSDRecolorError(
                            "document structure: layer %d channel %d RLE row "
                            "%d: %s" % (layer.index, cid, row_index, exc)
                        ) from exc
                    plane[row_index] = row
                pos = next_pos
            planes[cid] = plane
        else:
            plane = {}
            for row_index in range(layer.height):
                canvas_y = layer.top + row_index
                if overlap_top <= canvas_y < overlap_bottom:
                    src.seek(
                        channel.payload_offset + row_index * layer.width
                    )
                    row = src.read(layer.width)
                    if len(row) != layer.width:
                        raise PSDRecolorError(
                            "document structure: layer %d channel %d raw row "
                            "%d truncated" % (layer.index, cid, row_index)
                        )
                    plane[row_index] = row
            planes[cid] = plane

    alpha_plane = planes.get(-1)
    for row_index in range(overlap_top - layer.top, overlap_bottom - layer.top):
        canvas_y = layer.top + row_index
        rgba = bytearray((x1 - x0) * 4)
        red = planes[0][row_index]
        green = planes[1][row_index]
        blue = planes[2][row_index]
        src_x0 = overlap_left - layer.left
        src_x1 = overlap_right - layer.left
        dst_x0 = overlap_left - x0
        for k, sx in enumerate(range(src_x0, src_x1)):
            off = (dst_x0 + k) * 4
            rgba[off] = red[sx]
            rgba[off + 1] = green[sx]
            rgba[off + 2] = blue[sx]
            rgba[off + 3] = (
                alpha_plane[row_index][sx] if alpha_plane is not None else 255
            )
        stash.rows[canvas_y - y0] = bytes(rgba)
    return stash


def _rewrite_layer_channel(
    src,
    dst,
    layer: Layer,
    channel: Channel,
    target: tuple[int, int, int, int],
    sample: bytes,
    rle_count_size: int,
    edited_layer_index: int,
) -> int:
    """Write one layer channel, recolouring RGB channels inside *target*."""
    x0, y0, x1, y1 = target
    is_color = channel.id in (0, 1, 2)
    intersects = (
        is_color
        and layer.index == edited_layer_index
        and y0 < layer.bottom
        and y1 > layer.top
        and x0 < layer.right
        and x1 > layer.left
    )
    dst.write(struct.pack(">H", channel.compression))
    if not intersects:
        end = channel.data_offset + channel.length
        _copy_range(src, dst, channel.data_offset + 2, end, bytearray(COPY_CHUNK))
        return channel.length

    if channel.compression == RAW:
        new_length = channel.length  # raw size is invariant
        for row_index in range(layer.height):
            canvas_y = layer.top + row_index
            src.seek(channel.payload_offset + row_index * layer.width)
            row = bytearray(src.read(layer.width))
            if len(row) != layer.width:
                raise PSDRecolorError(
                    "document structure: layer %d channel %d raw row %d "
                    "truncated during rewrite"
                    % (layer.index, channel.id, row_index)
                )
            if y0 <= canvas_y < y1:
                sx0 = max(x0, layer.left) - layer.left
                sx1 = min(x1, layer.right) - layer.left
                comp = channel.id
                for sx in range(sx0, sx1):
                    sample_x = (layer.left + sx) - x0
                    sample_y = canvas_y - y0
                    row[sx] = sample[(sample_y * (x1 - x0) + sample_x) * 3 + comp]
            dst.write(bytes(row))
        return new_length

    # RLE: rebuild the row-length table and rows, copying untouched rows as
    # their original compressed bytes.
    src.seek(channel.table_offset)
    table_raw = src.read(layer.height * rle_count_size)
    if rle_count_size == 2:
        lengths = list(struct.unpack(">%dH" % layer.height, table_raw))
    else:
        lengths = list(struct.unpack(">%dI" % layer.height, table_raw))
    payload_total = sum(lengths)
    src.seek(channel.payload_offset)
    blob = src.read(payload_total)
    if len(blob) != payload_total:
        raise PSDRecolorError(
            "document structure: layer %d channel %d RLE payload truncated "
            "during rewrite" % (layer.index, channel.id)
        )

    # Untouched rows keep their original compressed bytes and lengths; only
    # rows intersecting the rectangle are decoded, edited and re-encoded.
    new_lengths = list(lengths)
    encoded_rows: list[bytes | None] = [None] * layer.height
    pos = 0
    for row_index, row_len in enumerate(lengths):
        next_pos = pos + row_len
        canvas_y = layer.top + row_index
        if y0 <= canvas_y < y1:
            try:
                row, _ = decode_row(blob, pos, next_pos, layer.width)
            except RLEError as exc:
                raise PSDRecolorError(
                    "document structure: layer %d channel %d RLE row %d: %s"
                    % (layer.index, channel.id, row_index, exc)
                ) from exc
            row = bytearray(row)
            sx0 = max(x0, layer.left) - layer.left
            sx1 = min(x1, layer.right) - layer.left
            comp = channel.id
            for sx in range(sx0, sx1):
                sample_x = (layer.left + sx) - x0
                sample_y = canvas_y - y0
                row[sx] = sample[(sample_y * (x1 - x0) + sample_x) * 3 + comp]
            encoded = encode_row(bytes(row))
            encoded_rows[row_index] = encoded
            new_lengths[row_index] = len(encoded)
        pos = next_pos

    table_pos = dst.tell()
    if rle_count_size == 2:
        dst.write(struct.pack(">%dH" % layer.height, *new_lengths))
    else:
        dst.write(struct.pack(">%dI" % layer.height, *new_lengths))
    pos = 0
    for row_index, row_len in enumerate(lengths):
        next_pos = pos + row_len
        if encoded_rows[row_index] is not None:
            dst.write(encoded_rows[row_index])
        else:
            dst.write(blob[pos:next_pos])
        pos = next_pos
    payload_bytes = sum(new_lengths)
    return 2 + layer.height * rle_count_size + payload_bytes


def _blend_patch(
    doc: Document,
    stashes: list[_LayerStash],
    rect: tuple[int, int, int, int],
) -> tuple[bytearray, bytearray, bytearray]:
    """Recompute the merged RGB inside *rect* with normal source-over."""
    x0, y0, x1, y1 = rect
    w = x1 - x0
    h = y1 - y0
    red = bytearray(w * h)
    green = bytearray(w * h)
    blue = bytearray(w * h)
    # Bottom layer covers the whole canvas opaquely, so start fully covered.
    for stash in reversed(stashes):
        layer = stash.layer
        if not layer.visible or layer.opacity == 0:
            continue
        opacity = layer.opacity
        # The stash only stores pixels inside the layer's actual overlap
        # with the rectangle; remember that overlap in rectangle coordinates.
        overlap_left = max(x0, layer.left)
        overlap_right = min(x1, layer.right)
        overlap_top = max(y0, layer.top)
        overlap_bottom = min(y1, layer.bottom)
        for canvas_y in range(overlap_top, overlap_bottom):
            local_y = canvas_y - y0
            rgba = stash.rows[local_y]
            if rgba is None:
                continue
            for canvas_x in range(overlap_left, overlap_right):
                local_x = canvas_x - x0
                off = local_x * 4
                a = rgba[off + 3]
                if a == 0:
                    continue
                sa = a * opacity
                inv = 255 * 255 - sa
                idx = local_y * w + local_x
                r, g, b = rgba[off], rgba[off + 1], rgba[off + 2]
                red[idx] = (sa * r + inv * red[idx] + 32512) // 65025
                green[idx] = (sa * g + inv * green[idx] + 32512) // 65025
                blue[idx] = (sa * b + inv * blue[idx] + 32512) // 65025
    return red, green, blue


def _rewrite_composite(
    src,
    dst,
    doc: Document,
    rect: tuple[int, int, int, int],
    blended: tuple[bytearray, bytearray, bytearray],
) -> None:
    x0, y0, x1, y1 = rect
    comp = doc.composite
    dst.write(struct.pack(">H", comp.compression))
    width = doc.width
    height = doc.height
    channels = comp.channels

    if comp.compression == RAW:
        for plane in range(channels):
            for canvas_y in range(height):
                src.seek(
                    comp.payload_offset
                    + plane * comp.raw_plane_size
                    + canvas_y * width
                )
                row = bytearray(src.read(width))
                if len(row) != width:
                    raise PSDRecolorError(
                        "composite preview: raw row %d of channel %d truncated"
                        % (canvas_y, plane)
                    )
                if plane < 3 and y0 <= canvas_y < y1:
                    plane_data = blended[plane]
                    for canvas_x in range(x0, x1):
                        row[canvas_x] = plane_data[
                            (canvas_y - y0) * (x1 - x0) + (canvas_x - x0)
                        ]
                dst.write(bytes(row))
        return

    src.seek(comp.table_offset)
    row_count = height * channels
    table_raw = src.read(row_count * doc.rle_count_size)
    if doc.rle_count_size == 2:
        lengths = list(struct.unpack(">%dH" % row_count, table_raw))
    else:
        lengths = list(struct.unpack(">%dI" % row_count, table_raw))
    payload_total = sum(lengths)
    src.seek(comp.payload_offset)
    blob = src.read(payload_total)
    if len(blob) != payload_total:
        raise PSDRecolorError(
            "composite preview: RLE payload truncated during rewrite"
        )

    # Untouched rows keep their original compressed bytes and lengths.
    new_lengths = list(lengths)
    encoded: list[bytes | None] = [None] * row_count
    pos = 0
    for row_index, row_len in enumerate(lengths):
        next_pos = pos + row_len
        # The composite RLE table is plane-major: channel = row // height.
        plane = row_index // height
        canvas_y = row_index - plane * height
        if plane < 3 and y0 <= canvas_y < y1:
            try:
                row, _ = decode_row(blob, pos, next_pos, width)
            except RLEError as exc:
                raise PSDRecolorError(
                    "composite preview: RLE row %d (channel %d): %s"
                    % (row_index, plane, exc)
                ) from exc
            row = bytearray(row)
            plane_data = blended[plane]
            for canvas_x in range(x0, x1):
                row[canvas_x] = plane_data[
                    (canvas_y - y0) * (x1 - x0) + (canvas_x - x0)
                ]
            out = encode_row(bytes(row))
            encoded[row_index] = out
            new_lengths[row_index] = len(out)
        pos = next_pos

    if doc.rle_count_size == 2:
        dst.write(struct.pack(">%dH" % row_count, *new_lengths))
    else:
        dst.write(struct.pack(">%dI" % row_count, *new_lengths))
    pos = 0
    for row_index, row_len in enumerate(lengths):
        next_pos = pos + row_len
        if encoded[row_index] is not None:
            dst.write(encoded[row_index])
        else:
            dst.write(blob[pos:next_pos])
        pos = next_pos


def _validate_request(
    doc: Document,
    layer_position: int,
    rect: tuple[int, int, int, int],
    sample,
    output_path: str,
    source_path: str,
) -> tuple[int, int, int, int]:
    if not isinstance(layer_position, int) or isinstance(layer_position, bool):
        raise PSDRecolorError("layer position must be an int")
    if layer_position < 0 or layer_position >= len(doc.layers):
        raise PSDRecolorError(
            "layer position %d is out of range for %d layer(s)"
            % (layer_position, len(doc.layers))
        )
    if len(rect) != 4 or any(not isinstance(v, int) for v in rect):
        raise PSDRecolorError("rectangle must be four ints (x0, y0, x1, y1)")
    x0, y0, x1, y1 = rect
    if x0 < 0 or y0 < 0 or x1 > doc.width or y1 > doc.height or x0 >= x1 or y0 >= y1:
        raise PSDRecolorError(
            "rectangle %r must be non-empty and inside the %dx%d canvas"
            % (rect, doc.width, doc.height)
        )
    layer = doc.layers[layer_position]
    if not (layer.left <= x0 and layer.top <= y0 and x1 <= layer.right and y1 <= layer.bottom):
        raise PSDRecolorError(
            "rectangle %r is not fully inside layer %d (rect %d,%d,%d,%d)"
            % (rect, layer_position, layer.top, layer.left, layer.bottom, layer.right)
        )
    expected = (x1 - x0) * (y1 - y0) * 3
    if not isinstance(sample, (bytes, bytearray, memoryview)):
        raise PSDRecolorError("color sample must be bytes-like RGB8 data")
    sample = bytes(sample)
    if len(sample) != expected:
        raise PSDRecolorError(
            "color sample has %d byte(s), expected %d for a %dx%d RGB rectangle"
            % (len(sample), expected, x1 - x0, y1 - y0)
        )
    if os.path.abspath(output_path) == os.path.abspath(source_path):
        raise PSDRecolorError("output path must differ from the source file")
    return x0, y0, x1, y1


def recolor(
    source_path: str,
    layer_position: int,
    rect: tuple[int, int, int, int],
    sample,
    output_path: str,
) -> None:
    """Recolor one rectangular patch of one layer and rewrite the preview.

    :param source_path: input ``.psd`` or ``.psb`` file, opened read-only and
        never modified.
    :param layer_position: zero-based layer position in top-to-bottom display
        order (the first layer record is the topmost layer).
    :param rect: ``(x0, y0, x1, y1)`` rectangle in canvas coordinates,
        origin at the canvas top-left; must lie within both canvas and layer.
    :param sample: RGB8 bytes of shape ``(rect_w * rect_h * 3)``, row-major.
    :param output_path: destination path, different from *source_path*; any
        existing file there is replaced atomically only on success.
    :raises PSDRecolorError: on any invalid request or malformed input; the
        source and any pre-existing output file are then left untouched.
    """
    reader = _Reader(source_path)
    tmp_path = None
    try:
        doc = parse_document(reader)
        target = _validate_request(
            doc, layer_position, rect, sample, output_path, source_path
        )
        sample = bytes(sample)
        src = reader.fp

        # Decode overlapping rows of every layer once; these are the only
        # full pixel buffers that ever exist.
        stashes = [
            _decode_layer_rows(src, layer, target, doc.rle_count_size)
            for layer in doc.layers
        ]
        # The edited layer's stash still holds the old colour inside the
        # target rectangle; patch it so blending sees the new RGB while
        # alpha stays byte-identical.
        edited = stashes[layer_position]
        x0, y0, x1, y1 = target
        layer = doc.layers[layer_position]
        for local_y in range(y1 - y0):
            canvas_y = y0 + local_y
            if canvas_y < layer.top or canvas_y >= layer.bottom:
                continue
            rgba = bytearray(edited.rows[local_y])
            for local_x in range(x1 - x0):
                canvas_x = x0 + local_x
                if canvas_x < layer.left or canvas_x >= layer.right:
                    continue
                off = (local_x * 4)
                sidx = (local_y * (x1 - x0) + local_x) * 3
                rgba[off] = sample[sidx]
                rgba[off + 1] = sample[sidx + 1]
                rgba[off + 2] = sample[sidx + 2]
            edited.rows[local_y] = bytes(rgba)

        blended = _blend_patch(doc, stashes, target)

        output_dir = os.path.dirname(os.path.abspath(output_path)) or "."
        os.makedirs(output_dir, exist_ok=True)
        tmp_path = os.path.join(
            output_dir, ".%s.tmp-%d" % (os.path.basename(output_path), os.getpid())
        )
        copy_buf = bytearray(COPY_CHUNK)
        with open(tmp_path, "wb") as dst:
            # Everything up to and including the layer/mask length header.
            _copy_range(src, dst, 0, doc.section_header_end, copy_buf)
            # Length placeholders; patched after the new section is complete.
            dst.write(b"\x00" * doc.len_size)  # layer info length
            # layer count + verbatim layer records.
            _copy_range(
                src,
                dst,
                doc.layer_count_offset,
                doc.records_end,
                copy_buf,
            )
            # Channel image data, layer by layer, in declared channel order.
            new_channel_lengths: dict[int, dict[int, int]] = {}
            for layer_item in doc.layers:
                per_layer: dict[int, int] = {}
                for channel in layer_item.channels:
                    per_layer[channel.id] = _rewrite_layer_channel(
                        src,
                        dst,
                        layer_item,
                        channel,
                        target,
                        sample,
                        doc.rle_count_size,
                        layer_position,
                    )
                new_channel_lengths[layer_item.index] = per_layer
            layer_info_new_end = dst.tell()
            # Original layer info was even-padded; preserve parity.
            new_layer_info_len = layer_info_new_end - (
                doc.layer_info_len_offset + doc.len_size
            )
            if new_layer_info_len & 1:
                dst.write(b"\x00")
                layer_info_new_end += 1
                new_layer_info_len += 1
            # The supported documents carry no content after layer info
            # inside the layer/mask section, so section end == layer info end.
            new_section_len = (
                layer_info_new_end - doc.section_header_end
            )

            _rewrite_composite(src, dst, doc, target, blended)

            # Patch section and channel length fields.
            _patch_length(
                dst, doc.layer_info_len_offset, doc.len_size, new_layer_info_len
            )
            _patch_length(
                dst, doc.layer_mask_len_offset, doc.len_size, new_section_len
            )
            for layer_item in doc.layers:
                per_layer = new_channel_lengths[layer_item.index]
                for channel in layer_item.channels:
                    _patch_length(
                        dst,
                        channel.record_length_offset,
                        doc.len_size,
                        per_layer[channel.id],
                    )
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        reader.close()
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
