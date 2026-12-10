"""Test-support generator for smart-object packaging tests.

Builds spec-valid PSD/PSB documents whose smart-object layers carry an ``SoLd``
``Idnt`` matching document ``lnkD/lnk2/lnk3/lnkE`` records, together with
byte-exact PNG leaves and nested PSD/PSB drafts.  The outer section framing is
hand-rolled (including the layer-record extra-data filler byte and alignment),
while all descriptor / linked-file / tagged-block bytes are produced by
psd-tools' own serializers so the fixtures are readable by the same library the
verifier uses.

This module is test support only; the production package never imports it.
"""

from __future__ import annotations

import io
import os
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from psd_tools.constants import LinkedLayerType, Tag
from psd_tools.psd.descriptor import (
    DescriptorBlock,
    DescriptorBlock2,
    Integer,
    String as DescriptorString,
)
from psd_tools.psd.linked_layer import LinkedLayer, LinkedLayers
from psd_tools.psd.tagged_blocks import (
    PlacedLayerData,
    SmartObjectLayerData,
    TaggedBlock,
    TaggedBlocks,
)


# ---------------------------------------------------------------------------
# PNG writer (stdlib only)
# ---------------------------------------------------------------------------

def png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def write_png(
    path: str | os.PathLike[str],
    width: int,
    height: int,
    pixel: Callable[[int, int], tuple[int, int, int]] | tuple[int, int, int] = (
        200,
        60,
        120,
    ),
) -> bytes:
    """Write an 8-bit RGB PNG and return its bytes."""
    if isinstance(pixel, tuple):
        fixed = pixel

        def px(x: int, y: int) -> tuple[int, int, int]:
            return fixed
    else:
        px = pixel

    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (none)
        for x in range(width):
            r, g, b = px(x, y)
            rows += bytes((r & 255, g & 255, b & 255))
    png = b"\x89PNG\r\n\x1a\n"
    png += png_chunk(
        b"IHDR",
        struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0),
    )
    png += png_chunk(b"IDAT", zlib.compress(bytes(rows), level=6))
    png += png_chunk(b"IEND", b"")
    Path(path).write_bytes(png)
    return png


# ---------------------------------------------------------------------------
# Linked-layer record builders
# ---------------------------------------------------------------------------

def _path_descriptor(
    filename: str, full_path: str, rel_path: str, *, version: int = 1
) -> DescriptorBlock:
    desc = DescriptorBlock(version=16)
    desc[b"descVersion"] = Integer(version)
    desc[b"Nm  "] = DescriptorString(filename + "\x00")
    desc[b"fullPath"] = DescriptorString(full_path + "\x00")
    desc[b"relPath"] = DescriptorString(rel_path + "\x00")
    return desc


def external_link(
    uuid: str,
    filename: str,
    rel_path: str,
    *,
    full_path: str | None = None,
    media: str = "png",
    size: int | None = None,
    version: int = 5,
) -> LinkedLayer:
    filetype = b"png " if media == "png" else (b"8BPB" if media == "psb" else b"8BPS")
    creator = b"8BIM" if media == "png" else b"\x00\x00\x00\x00"
    return LinkedLayer(
        kind=LinkedLayerType.EXTERNAL,
        version=version,
        uuid=uuid,
        filename=filename + "\x00",
        filetype=filetype,
        creator=creator,
        filesize=size if size is not None else 0,
        linked_file=_path_descriptor(
            filename, full_path or f"file:///fixtures/{filename}", rel_path
        ),
        timestamp=(0, 0, 0, 0, 0, 0.0) if version > 3 else None,
        data=b"" if version > 2 else None,
        # version >= 5 reads child_id unconditionally.
        child_id="" if version >= 5 else None,
    )


def data_link(
    uuid: str,
    filename: str,
    payload: bytes,
    *,
    media: str = "png",
    version: int = 4,
) -> LinkedLayer:
    filetype = b"png " if media == "png" else (b"8BPB" if media == "psb" else b"8BPS")
    return LinkedLayer(
        kind=LinkedLayerType.DATA,
        version=version,
        uuid=uuid,
        filename=filename + "\x00",
        filetype=filetype,
        creator=b"8BIM",
        data=payload,
    )


# ---------------------------------------------------------------------------
# Document builder
# ---------------------------------------------------------------------------

@dataclass
class SmartLayerSpec:
    name: str
    uuid: str
    top: int = 8
    left: int = 8
    bottom: int | None = None
    right: int | None = None
    color: tuple[int, int, int] = (120, 40, 200)
    alpha: int = 255
    visible: bool = True
    transform: tuple[float, ...] | None = None  # 8 doubles; default identity box


@dataclass
class DocumentSpec:
    path: str | os.PathLike[str]
    version: int = 1  # 1 PSD, 2 PSB
    width: int = 128
    height: int = 96
    layers: list[SmartLayerSpec] = field(default_factory=list)
    # (Tag, [LinkedLayer, ...]) document-level blocks, in file order
    link_blocks: list[tuple[Tag, list[LinkedLayer]]] = field(default_factory=list)
    composite_rgb: bytes | None = None  # W*H*3 raw; generated if None
    composite_compression: int = 0  # 0 raw, 1 RLE (raw recommended for big case)
    background: tuple[int, int, int] = (245, 245, 245)


def _channel_block_raw(plane: bytes) -> bytes:
    return struct.pack(">H", 0) + plane


def _layer_record_bytes(
    spec: SmartLayerSpec, version: int, seq: int
) -> tuple[bytes, list[bytes]]:
    lw = 8 if version == 2 else 4
    top, left = spec.top, spec.left
    right = spec.right if spec.right is not None else left + 32
    bottom = spec.bottom if spec.bottom is not None else top + 24
    w, h = right - left, bottom - top

    rgb = [
        bytes(((spec.color[c] + seq * 7) & 255 for _ in range(w * h)))
        for c in range(3)
    ]
    alpha = bytes([spec.alpha]) * (w * h)
    planes = [rgb[0], rgb[1], rgb[2], alpha]
    cids = [0, 1, 2, -1]
    blocks = [_channel_block_raw(p) for p in planes]

    rec = struct.pack(">4iH", top, left, bottom, right, len(cids))
    for cid, block in zip(cids, blocks):
        rec += struct.pack(">h", cid) + struct.pack(">I" if lw == 4 else ">Q", len(block))
    flags = 0 if spec.visible else 2
    rec += struct.pack(">4s4sBBB", b"8BIM", b"norm", 255, 0, flags)

    extra = struct.pack(">I", 0)  # mask data: length 0
    blend_ranges = struct.pack(">8H", 0, 65535, 0, 65535, 0, 65535, 0, 65535)
    extra += struct.pack(">I", len(blend_ranges)) + blend_ranges
    name_b = spec.name.encode("macroman", "replace")
    pascal = bytes([len(name_b)]) + name_b
    pascal += b"\x00" * ((4 - len(pascal) % 4) % 4)
    extra += pascal

    layer_blocks = TaggedBlocks()
    sold = SmartObjectLayerData(
        kind=b"soLD",
        version=5,
        data=DescriptorBlock(version=16),
    )
    sold.data[b"Idnt"] = DescriptorString(spec.uuid)
    layer_blocks[Tag.SMART_OBJECT_LAYER_DATA1] = TaggedBlock(
        key=Tag.SMART_OBJECT_LAYER_DATA1, data=sold
    )
    if spec.transform is not None:
        placed = PlacedLayerData(
            kind=b"plcL",
            version=3,
            uuid=spec.uuid.encode("macroman"),
            page=0,
            total_pages=1,
            anti_alias=1,
            layer_type=2,  # PlacedLayerType.NORMAL? value irrelevant to packaging
            transform=tuple(spec.transform),
            warp=DescriptorBlock2(),
        )
        layer_blocks[Tag.PLACED_LAYER1] = TaggedBlock(
            key=Tag.PLACED_LAYER1, data=placed
        )
    lb_buf = io.BytesIO()
    layer_blocks.write(lb_buf, version=version, padding=1)
    extra += lb_buf.getvalue()

    # Layer-record extra-data length is preceded by one filler byte ('xI').
    rec += b"\x00" + struct.pack(">I", len(extra)) + extra
    return rec, blocks


def build_document(spec: DocumentSpec) -> Path:
    version = spec.version
    lw = 8 if version == 2 else 4
    out = Path(spec.path)
    out.parent.mkdir(parents=True, exist_ok=True)

    records_blob = bytearray()
    channel_blob = bytearray()
    for seq, layer in enumerate(spec.layers):
        rec, blocks = _layer_record_bytes(layer, version, seq)
        records_blob += rec
        for block in blocks:
            channel_blob += block

    layer_body = struct.pack(">h", len(spec.layers)) + bytes(records_blob) + bytes(channel_blob)
    layer_body += b"\x00" * ((-len(layer_body)) % 4)
    layer_info = struct.pack(">I" if lw == 4 else ">Q", len(layer_body)) + layer_body

    lm_body = layer_info + struct.pack(">I", 0)  # global layer mask, length 0

    for tag, records in spec.link_blocks:
        buf = io.BytesIO()
        TaggedBlock(
            signature=b"8BIM",
            key=tag,
            data=LinkedLayers(records),
        ).write(buf, version=version, padding=4)
        lm_body += buf.getvalue()

    lm_section = struct.pack(">I" if lw == 4 else ">Q", len(lm_body)) + lm_body

    if spec.composite_rgb is None:
        composite = b"".join(
            bytes([spec.background[c]]) * (spec.width * spec.height) for c in range(3)
        )
    else:
        composite = spec.composite_rgb
        assert len(composite) == spec.width * spec.height * 3
    if spec.composite_compression != 0:
        raise NotImplementedError(
            "smartgen.build_document currently writes raw composite previews; "
            "RLE fixtures can be added with the streaming writer pattern"
        )
    image_data = struct.pack(">H", 0) + composite

    header = struct.pack(
        ">4sH6sHIIHH",
        b"8BPS",
        version,
        b"\x00" * 6,
        3,
        spec.height,
        spec.width,
        8,
        3,
    )
    with open(out, "wb") as fp:
        fp.write(header)
        fp.write(struct.pack(">I", 0))  # color mode data
        fp.write(struct.pack(">I", 0))  # image resources
        fp.write(lm_section)
        fp.write(image_data)
    return out


def write_raw_composite_psb_streaming(
    path: str | os.PathLike[str],
    width: int,
    height: int,
    *,
    smart_layer: SmartLayerSpec | None = None,
    link_blocks: Sequence[tuple[Tag, list[LinkedLayer]]] = (),
    block: int = 1 << 20,
) -> Path:
    """Write a PSB whose merged preview is raw RGB8 of *width* x *height*
    without materialising the ~3*W*H pixel buffer.  The layer section keeps a
    tiny smart-object layer so the document carries the supplied lnk blocks."""
    version = 2
    lw = 8
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)

    if smart_layer is None:
        smart_layer = SmartLayerSpec(
            name="linked-small", uuid="00000000-0000-4000-8000-000000000001",
            top=0, left=0, bottom=32, right=32, color=(10, 200, 90),
        )
    rec, channel_blocks = _layer_record_bytes(smart_layer, version, 0)
    layer_body = struct.pack(">h", 1) + rec + b"".join(channel_blocks)
    layer_body += b"\x00" * ((-len(layer_body)) % 4)
    layer_info = struct.pack(">Q", len(layer_body)) + layer_body
    lm_body = layer_info + struct.pack(">I", 0)
    for tag, records in link_blocks:
        buf = io.BytesIO()
        TaggedBlock(signature=b"8BIM", key=tag, data=LinkedLayers(records)).write(
            buf, version=version, padding=4
        )
        lm_body += buf.getvalue()
    lm_section = struct.pack(">Q", len(lm_body)) + lm_body

    header = struct.pack(
        ">4sH6sHIIHH", b"8BPS", version, b"\x00" * 6, 3,
        height, width, 8, 3,
    )
    # Deterministic raw planes written in chunks: each plane uses a periodic
    # row pattern (8192 is a multiple of 256) so the ~192 MiB preview is
    # written with O(height) syscalls and no per-pixel Python loop.
    row0 = bytes(range(256)) * (width // 256)
    row1 = b"".join(bytes([v]) * 8 for v in range(256))
    row1 = (row1 * ((width + len(row1) - 1) // len(row1)))[:width]
    row2 = bytes((x * 3) % 256 for x in range(256)) * (width // 256)
    rows = (row0, row1, row2)
    with open(out, "wb") as fp:
        fp.write(header)
        fp.write(struct.pack(">I", 0))
        fp.write(struct.pack(">I", 0))
        fp.write(lm_section)
        fp.write(struct.pack(">H", 0))  # raw composite compression
        for row in rows:
            for _y in range(height):
                fp.write(row)
    return out
