"""Read-only access to the pixel layers of an RGB8 PSD/PSB base draft.

The workspace never modifies the base draft; this module is the only door
into it.  Accepted documents are exactly the class a prepress master is
expected to be in:

* PSD (version 1) or PSB (version 2), 8-bit RGB (color mode 3);
* ordinary pixel layers with normal ("norm") blending, no masks, no
  clipping, no groups;
* channel data in raw (0) or PackBits RLE (1) encoding.

The first layer record in the file is the topmost layer, so layer index 0
throughout the workspace is the top of the stack.  Every structural or
codec violation raises :class:`PSDReadError` naming the area at fault.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass

RAW = 0
RLE = 1


class PSDReadError(Exception):
    """The base draft is outside the supported class or is malformed."""


class RLEError(ValueError):
    """A PackBits stream cannot be decoded exactly as declared."""


def decode_row(data: bytes, start: int, end: int, width: int) -> bytes:
    """Decode one PackBits scanline that must occupy exactly ``width`` bytes."""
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
                    "literal run of %d byte(s) at offset %d is truncated"
                    % (count, pos - 1)
                )
            if dst + count > width:
                raise RLEError(
                    "literal run of %d byte(s) at offset %d overruns row width %d"
                    % (count, pos - 1, width)
                )
            out[dst : dst + count] = data[pos : pos + count]
            pos += count
            dst += count
        elif header > 128:
            count = 257 - header
            if pos >= end:
                raise RLEError(
                    "repeat run at offset %d is missing its value byte" % (pos - 1)
                )
            if dst + count > width:
                raise RLEError(
                    "repeat run of %d byte(s) at offset %d overruns row width %d"
                    % (count, pos - 1, width)
                )
            value = data[pos]
            pos += 1
            out[dst : dst + count] = bytes([value]) * count
            dst += count
        # header == 128 is a PackBits no-op.
    if dst != width:
        raise RLEError(
            "row decoded to %d byte(s) but its declared width is %d" % (dst, width)
        )
    return bytes(out)


class _Reader:
    def __init__(self, path: str):
        self.fp = open(path, "rb")
        self.size = os.fstat(self.fp.fileno()).st_size

    def seek(self, pos: int) -> None:
        self.fp.seek(pos)

    def tell(self) -> int:
        return self.fp.tell()

    def read(self, count: int, what: str) -> bytes:
        data = self.fp.read(count)
        if len(data) != count:
            raise PSDReadError(
                "document structure: truncated %s: wanted %d byte(s) at "
                "offset %d, only %d available (file size %d)"
                % (what, count, self.fp.tell() - len(data), len(data), self.size)
            )
        return data

    def fmt(self, spec: str, what: str) -> tuple:
        return struct.unpack(spec, self.read(struct.calcsize(spec), what))

    def u16(self, what: str = "u16") -> int:
        return self.fmt(">H", what)[0]

    def i16(self, what: str = "s16") -> int:
        return self.fmt(">h", what)[0]

    def u8(self, what: str = "u8") -> int:
        return self.fmt(">B", what)[0]

    def u32(self, what: str = "u32") -> int:
        return self.fmt(">I", what)[0]

    def u64(self, what: str = "u64") -> int:
        return self.fmt(">Q", what)[0]


@dataclass
class _Channel:
    id: int
    length: int  # declared length including the 2-byte compression word
    compression: int
    payload_offset: int  # raw: first pixel byte; rle: first compressed row
    lengths: list  # rle: compressed length of every row
    offsets: list  # rle: absolute file offset of every row


@dataclass
class Layer:
    """One pixel layer; ``index`` 0 is the top of the stack."""

    index: int
    name: str
    top: int
    left: int
    bottom: int
    right: int
    opacity: int
    visible: bool
    channels: dict  # channel id -> _Channel

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


class BaseDraft:
    """A parsed, read-only base draft.  Not thread-safe; callers serialize."""

    def __init__(self, path: str):
        self.path = path
        reader = _Reader(path)
        self._fp = reader.fp
        try:
            self._parse(reader)
        except Exception:
            reader.fp.close()
            raise

    # ------------------------------------------------------------------
    # parsing
    # ------------------------------------------------------------------

    def _parse(self, reader: _Reader) -> None:
        header = reader.read(26, "file header")
        (
            signature,
            version,
            _reserved,
            channels,
            height,
            width,
            depth,
            color_mode,
        ) = struct.unpack(">4sH6sHIIHH", header)
        if signature != b"8BPS":
            raise PSDReadError(
                "document structure: bad signature %r, expected b'8BPS'" % signature
            )
        if version not in (1, 2):
            raise PSDReadError(
                "document structure: unsupported version %d (only PSD=1, PSB=2)"
                % version
            )
        if depth != 8:
            raise PSDReadError(
                "document structure: unsupported bit depth %d, only 8-bit" % depth
            )
        if color_mode != 3:
            raise PSDReadError(
                "document structure: unsupported color mode %d, only RGB (3)"
                % color_mode
            )
        if width <= 0 or height <= 0:
            raise PSDReadError("document structure: non-positive canvas dimensions")
        max_dim = 30000 if version == 1 else 300000
        if width > max_dim or height > max_dim:
            raise PSDReadError(
                "document structure: canvas %dx%d exceeds the %s limit %d"
                % (width, height, "PSD" if version == 1 else "PSB", max_dim)
            )
        if channels not in (3, 4):
            raise PSDReadError(
                "document structure: header channel count %d is not plain RGB "
                "(3) or RGB plus merged alpha (4)" % channels
            )
        self.version = version
        self.width = width
        self.height = height
        len_size = 8 if version == 2 else 4
        rle_count_size = 4 if version == 2 else 2

        color_mode_len = reader.u32("color mode data length")
        if color_mode_len != 0:
            raise PSDReadError(
                "document structure: RGB documents carry an empty color mode "
                "data section, found %d byte(s)" % color_mode_len
            )
        resources_len = reader.u32("image resources length")
        resources_start = reader.tell()
        if resources_start + resources_len > reader.size:
            raise PSDReadError(
                "document structure: image resources section runs past end of file"
            )
        reader.seek(resources_start + resources_len)

        layer_mask_len = (
            reader.u64("layer and mask length")
            if version == 2
            else reader.u32("layer and mask length")
        )
        section_end = reader.tell() + layer_mask_len
        if section_end > reader.size:
            raise PSDReadError(
                "document structure: layer and mask section runs past end of file"
            )
        if layer_mask_len == 0:
            raise PSDReadError(
                "document structure: document has no layer information section"
            )
        layer_info_len = (
            reader.u64("layer info length")
            if version == 2
            else reader.u32("layer info length")
        )
        layer_info_end = reader.tell() + layer_info_len
        if layer_info_len == 0 or layer_info_end > section_end:
            raise PSDReadError(
                "document structure: layer info block is empty or overruns the "
                "layer/mask section"
            )
        layer_count = reader.i16("layer count")
        if layer_count <= 0:
            raise PSDReadError(
                "document structure: layer count %d is not a plain positive "
                "pixel-layer count" % layer_count
            )

        layers = []
        for idx in range(layer_count):
            layers.append(self._parse_layer_record(reader, idx, version, len_size))
        for layer in layers:
            self._parse_channel_data(reader, layer, rle_count_size, layer_info_end)
        self.layers = layers

    def _parse_layer_record(
        self, reader: _Reader, idx: int, version: int, len_size: int
    ) -> Layer:
        top, left, bottom, right = reader.fmt(">4i", "layer %d rectangle" % idx)
        num_channels = reader.u16("layer %d channel count" % idx)
        if num_channels == 0 or num_channels > 4:
            raise PSDReadError(
                "document structure: layer %d declares %d channels, expected 3 "
                "or 4 (group/section records are not pixel layers)" % (idx, num_channels)
            )
        channels = {}
        lengths = []
        for _ in range(num_channels):
            cid = reader.i16("layer %d channel id" % idx)
            clen = (
                reader.u64("channel length")
                if version == 2
                else reader.u32("channel length")
            )
            if cid in channels:
                raise PSDReadError(
                    "document structure: layer %d lists channel id %d twice"
                    % (idx, cid)
                )
            if cid not in (0, 1, 2, -1):
                raise PSDReadError(
                    "document structure: layer %d has unsupported channel id %d"
                    % (idx, cid)
                )
            channels[cid] = None  # placeholder, filled by _parse_channel_data
            lengths.append((cid, clen))
        signature, blend_key, opacity, clipping = reader.fmt(
            ">4s4sBB", "layer %d blend information" % idx
        )
        if signature != b"8BIM":
            raise PSDReadError(
                "document structure: layer %d blend signature is %r, expected "
                "b'8BIM'" % (idx, signature)
            )
        if blend_key != b"norm":
            raise PSDReadError(
                "document structure: layer %d uses blend mode %r, only normal "
                "(b'norm') pixel layers are supported" % (idx, blend_key)
            )
        if clipping != 0:
            raise PSDReadError(
                "document structure: layer %d is a clipping layer, not supported"
                % idx
            )
        flags = reader.u8("layer %d flags" % idx)
        visible = not bool(flags & 0x02)
        reader.u8("layer %d flags filler" % idx)

        extra_len = reader.u32("layer %d extra data length" % idx)
        extra_start = reader.tell()
        extra_end = extra_start + extra_len
        if extra_end > reader.size:
            raise PSDReadError(
                "document structure: layer %d extra data overruns the file" % idx
            )
        mask_len = reader.u32("layer %d mask data length" % idx)
        if mask_len != 0:
            raise PSDReadError(
                "document structure: layer %d carries mask data (%d byte(s)); "
                "masks are not supported" % (idx, mask_len)
            )
        blend_ranges_len = reader.u32("layer %d blending ranges length" % idx)
        if extra_start + 8 + blend_ranges_len > extra_end:
            raise PSDReadError(
                "document structure: layer %d blending ranges overrun its extra "
                "data block" % idx
            )
        reader.seek(extra_start + 8 + blend_ranges_len)
        name = ""
        if reader.tell() < extra_end:
            name_len = reader.u8("layer %d name length" % idx)
            # Pascal name padded to a multiple of 4; informational only.
            field = (1 + name_len + 3) & ~3
            if reader.tell() - 1 + field <= extra_end:
                raw = reader.read(name_len, "layer %d name" % idx)
                name = raw.decode("macroman", errors="replace")
        reader.seek(extra_end)

        if bottom <= top or right <= left:
            raise PSDReadError(
                "document structure: layer %d has non-positive dimensions %dx%d"
                % (idx, right - left, bottom - top)
            )
        if not {0, 1, 2}.issubset(channels):
            raise PSDReadError(
                "document structure: layer %d is missing RGB channel(s)" % idx
            )
        layer = Layer(
            index=idx,
            name=name,
            top=top,
            left=left,
            bottom=bottom,
            right=right,
            opacity=opacity,
            visible=visible,
            channels={},
        )
        layer._lengths = lengths
        return layer

    def _parse_channel_data(
        self, reader: _Reader, layer: Layer, rle_count_size: int, layer_info_end: int
    ) -> None:
        width = layer.width
        height = layer.height
        raw_size = width * height
        for cid, clen in layer._lengths:
            area = "layer %d channel %d" % (layer.index, cid)
            data_offset = reader.tell()
            if data_offset + clen > layer_info_end:
                raise PSDReadError(
                    "document structure: %s data block overruns the layer info "
                    "block" % area
                )
            if clen < 2:
                raise PSDReadError(
                    "document structure: %s has invalid data length %d" % (area, clen)
                )
            compression = reader.u16(area + " compression")
            if compression not in (RAW, RLE):
                raise PSDReadError(
                    "document structure: %s uses compression %d; only raw (0) "
                    "and RLE (1) are supported" % (area, compression)
                )
            if compression == RAW:
                if clen != 2 + raw_size:
                    raise PSDReadError(
                        "document structure: %s raw data length %d does not match "
                        "width*height %d" % (area, clen - 2, raw_size)
                    )
                channel = _Channel(
                    id=cid,
                    length=clen,
                    compression=compression,
                    payload_offset=reader.tell(),
                    lengths=[],
                    offsets=[],
                )
                reader.seek(data_offset + clen)
            else:
                table_raw = reader.read(height * rle_count_size, area + " RLE table")
                if rle_count_size == 2:
                    lengths = list(struct.unpack(">%dH" % height, table_raw))
                else:
                    lengths = list(struct.unpack(">%dI" % height, table_raw))
                payload_offset = reader.tell()
                if payload_offset + sum(lengths) != data_offset + clen:
                    raise PSDReadError(
                        "document structure: %s RLE rows declare %d compressed "
                        "byte(s) but the channel data block ends %d byte(s) away"
                        % (
                            area,
                            sum(lengths),
                            data_offset + clen - payload_offset - sum(lengths),
                        )
                    )
                blob = reader.read(sum(lengths), area + " RLE payload")
                offsets = []
                pos = payload_offset
                for row_index, row_len in enumerate(lengths):
                    offsets.append(pos)
                    try:
                        decode_row(blob, pos - payload_offset,
                                   pos - payload_offset + row_len, width)
                    except RLEError as exc:
                        raise PSDReadError(
                            "document structure: %s RLE row %d: %s"
                            % (area, row_index, exc)
                        ) from exc
                    pos += row_len
                channel = _Channel(
                    id=cid,
                    length=clen,
                    compression=compression,
                    payload_offset=payload_offset,
                    lengths=lengths,
                    offsets=offsets,
                )
            layer.channels[cid] = channel
        del layer._lengths

    # ------------------------------------------------------------------
    # pixel access
    # ------------------------------------------------------------------

    def read_rect(self, layer_index: int, x0: int, y0: int, w: int, h: int) -> bytes:
        """Return row-major RGB8 bytes of one rectangle of one layer.

        The rectangle must lie fully inside the layer's bounds; alpha, if
        the layer carries any, is ignored.
        """
        layer = self.layers[layer_index]
        if not (
            layer.left <= x0
            and layer.top <= y0
            and x0 + w <= layer.right
            and y0 + h <= layer.bottom
        ):
            raise PSDReadError(
                "rectangle (%d,%d)-(%d,%d) is not fully inside layer %d "
                "(rect %d,%d,%d,%d)"
                % (x0, y0, x0 + w, y0 + h, layer_index,
                   layer.top, layer.left, layer.bottom, layer.right)
            )
        row0 = y0 - layer.top
        planes = [
            self._channel_rows(layer, layer.channels[cid], row0, h) for cid in (0, 1, 2)
        ]
        sx0 = x0 - layer.left
        sx1 = sx0 + w
        out = bytearray(w * h * 3)
        for r in range(h):
            base = r * w * 3
            for cid in range(3):
                out[base + cid : base + w * 3 : 3] = planes[cid][r][sx0:sx1]
        return bytes(out)

    def _channel_rows(
        self, layer: Layer, channel: _Channel, row0: int, count: int
    ) -> list:
        """Decode ``count`` consecutive full-width rows of one channel."""
        width = layer.width
        if channel.compression == RAW:
            self._fp.seek(channel.payload_offset + row0 * width)
            blob = self._fp.read(count * width)
            if len(blob) != count * width:
                raise PSDReadError(
                    "document structure: layer %d channel %d raw rows truncated"
                    % (layer.index, channel.id)
                )
            return [blob[r * width : (r + 1) * width] for r in range(count)]
        rows = []
        for r in range(row0, row0 + count):
            self._fp.seek(channel.offsets[r])
            blob = self._fp.read(channel.lengths[r])
            if len(blob) != channel.lengths[r]:
                raise PSDReadError(
                    "document structure: layer %d channel %d RLE row %d truncated"
                    % (layer.index, channel.id, r)
                )
            rows.append(decode_row(blob, 0, len(blob), width))
        return rows

    def close(self) -> None:
        self._fp.close()

    def __enter__(self) -> "BaseDraft":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
