"""Streaming structural scanner for PSD/PSB smart-object metadata.

The scanner walks the outer PSD/PSB sections using their length prefixes and
never reads the merged-image or layer-channel pixel payloads into memory.
Only the small ``lnkD/lnk2/lnk3/lnkE`` linked-file tagged blocks are parsed
with psd-tools, and their item framing is validated strictly so that a record
length crossing its owning block/section is reported with a location.

The layer records are parsed metadata-only (channel *data* lives after all
records and is skipped by length), solely to map each smart-object layer's
``Idnt`` to its linked-file record.
"""

from __future__ import annotations

import io
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from psd_tools.constants import Tag
from psd_tools.psd.layer_and_mask import LayerRecords
from psd_tools.psd.linked_layer import LinkedLayer
from psd_tools.psd.tagged_blocks import TaggedBlock

from .errors import SmartPackError

SIGNATURES = (b"8BIM", b"8B64")
LINK_TAGS = (
    Tag.LINKED_LAYER1,  # lnkD
    Tag.LINKED_LAYER2,  # lnk2
    Tag.LINKED_LAYER3,  # lnk3
    Tag.LINKED_LAYER_EXTERNAL,  # lnkE
)
# Resolution / matching order used by psd-tools' SmartObject constructor.
LINK_TAG_ORDER = (
    Tag.LINKED_LAYER1,
    Tag.LINKED_LAYER2,
    Tag.LINKED_LAYER3,
    Tag.LINKED_LAYER_EXTERNAL,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PSD_MAGIC = b"8BPS"


def u16(data: bytes, offset: int = 0) -> int:
    return struct.unpack_from(">H", data, offset)[0]


def u32(data: bytes, offset: int = 0) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def u64(data: bytes, offset: int = 0) -> int:
    return struct.unpack_from(">Q", data, offset)[0]


def classify_payload(head: bytes) -> str:
    """Classify a material by its magic bytes: ``png`` / ``psd`` / ``psb`` /
    ``other``."""
    if head.startswith(PNG_MAGIC):
        return "png"
    if head[:4] == PSD_MAGIC and len(head) >= 6:
        version = struct.unpack_from(">H", head, 4)[0]
        if version == 1:
            return "psd"
        if version == 2:
            return "psb"
    return "other"


def read_head(path: str | os.PathLike[str], n: int = 12) -> bytes:
    """Read the first *n* bytes of a file for magic classification."""
    with open(path, "rb") as fp:
        return fp.read(n)


@dataclass
class BlockFrame:
    """Byte range of one document-level tagged block on disk."""

    offset: int
    signature: bytes
    key_raw: bytes
    tag: Tag | None
    length_width: int  # 4 (PSD or non-big key) or 8 (PSB big key)
    payload_offset: int
    payload_length: int
    padding: int
    end: int

    @property
    def span(self) -> int:
        return self.end - self.offset

    @property
    def key_name(self) -> str:
        return self.tag.name if self.tag is not None else self.key_raw.decode(
            "ascii", "replace"
        )


@dataclass
class LinkBlock:
    frame: BlockFrame
    items: list[LinkedLayer] = field(default_factory=list)


@dataclass
class SmartLayerRef:
    index: int
    name: str
    identifier: str | None
    parse_ok: bool


@dataclass
class DraftInfo:
    path: str
    label: str
    version: int  # 1 = PSD, 2 = PSB
    width: int
    height: int
    depth: int
    channels: int
    color_mode: int
    file_size: int
    length_width: int
    lm_prefix_offset: int
    lm_length: int
    lm_body_offset: int
    lm_end: int
    li_length: int
    li_end: int
    trailing_offset: int
    frames: list[BlockFrame]
    link_blocks: list[LinkBlock]
    smart_layers: list[SmartLayerRef]

    @property
    def kind_label(self) -> str:
        return "PSB" if self.version == 2 else "PSD"

    def link_record_index(self) -> dict[tuple[int, int], LinkedLayer]:
        """Map ``(frame offset, item ordinal)`` to a parsed record."""
        out: dict[tuple[int, int], LinkedLayer] = {}
        for block in self.link_blocks:
            for i, item in enumerate(block.items):
                out[(block.frame.offset, i)] = item
        return out


def _fail(
    message: str,
    *,
    draft: str,
    location: str | None = None,
    reference: str | None = None,
    reason: str = "malformed_structure",
) -> None:
    raise SmartPackError(
        message, draft=draft, location=location, reference=reference, reason=reason
    )


def _read_exact(fp: BinaryIO, n: int, draft: str, what: str, offset: int) -> bytes:
    data = fp.read(n)
    if len(data) != n:
        _fail(
            f"稿件 {draft} 的{what}在偏移 {offset} 处截断：需要 {n} 字节，"
            f"实际读到 {len(data)} 字节",
            draft=draft,
            location=f"{what}@0x{offset:x}",
            reason="truncated_section",
        )
    return data


def _read_len(fp: BinaryIO, width: int, draft: str, what: str) -> int:
    raw = _read_exact(fp, width, draft, what, fp.tell())
    return u32(raw) if width == 4 else u64(raw)


def _skip_bytes(
    fp: BinaryIO,
    length: int,
    end_bound: int,
    draft: str,
    what: str,
    start: int,
) -> None:
    target = fp.tell() + length
    if length < 0 or target > end_bound:
        _fail(
            f"稿件 {draft} 的{what}声明长度 {length} 越过所属区段边界 "
            f"(区段结束于 {end_bound}，起始于 {start})",
            draft=draft,
            location=f"{what}@0x{start:x} length={length}",
            reason="section_length_overrun",
        )
    fp.seek(target)


def _parse_link_payload(
    payload: bytes, frame: BlockFrame, draft: str
) -> list[LinkedLayer]:
    """Strictly frame the ``LinkedLayers`` sequence inside one lnk block."""
    items: list[LinkedLayer] = []
    pos = 0
    ordinal = 0
    while pos + 8 <= len(payload):
        item_len = u64(payload, pos)
        body_start = pos + 8
        body_end = body_start + item_len
        loc = (
            f"document tagged block {frame.key_raw.decode('ascii', 'replace')}"
            f"({frame.key_name})@{frame.offset} "
            f"payload@0x{frame.payload_offset:x} record#{ordinal}"
        )
        if item_len > len(payload) - body_start:
            _fail(
                f"稿件 {draft} 的智能对象素材记录长度 {item_len} 越过所属区段 "
                f"{frame.key_name} 的负载（{len(payload)} 字节）",
                draft=draft,
                location=loc,
                reason="record_length_overrun",
            )
        body = payload[body_start:body_end]
        try:
            stream = io.BytesIO(body)
            item = LinkedLayer.read(stream)
            consumed = stream.tell()
        except SmartPackError:
            raise
        except Exception as exc:  # noqa: BLE001 - translate any parse failure
            _fail(
                f"稿件 {draft} 的智能对象素材记录无法解析：{type(exc).__name__}: {exc}",
                draft=draft,
                location=loc,
                reason="malformed_link_record",
            )
        if consumed != len(body):
            _fail(
                f"稿件 {draft} 的智能对象素材记录声明 {item_len} 字节，"
                f"解析器只消费 {consumed} 字节",
                draft=draft,
                location=loc,
                reason="record_framing_mismatch",
            )
        items.append(item)
        pos = body_end + (-item_len) % 4  # LinkedLayers pads each item to 4
        ordinal += 1
    if pos != len(payload):
        _fail(
            f"稿件 {draft} 的 {frame.key_name} 块尾部有 {len(payload) - pos} "
            f"个无法成帧的字节",
            draft=draft,
            location=f"{frame.key_name}@0x{frame.offset:x} tail@{pos}",
            reason="malformed_link_block",
        )
    return items


def _collect_smart_layers(
    fp: BinaryIO, li_body_off: int, li_length: int, version: int, draft: str
) -> list[SmartLayerRef]:
    """Parse layer records metadata-only and extract SoLd identifiers."""
    fp.seek(li_body_off)
    count_raw = _read_exact(fp, 2, draft, "layer count", li_body_off)
    count = struct.unpack(">h", count_raw)[0]
    if count == 0:
        return []
    try:
        records = LayerRecords.read(fp, count, version=version)
    except SmartPackError:
        raise
    except Exception as exc:  # noqa: BLE001
        _fail(
            f"稿件 {draft} 的图层记录区段无法解析：{type(exc).__name__}: {exc}",
            draft=draft,
            location=f"LayerInfo@0x{li_body_off:x} count={count}",
            reason="malformed_layer_records",
        )

    refs: list[SmartLayerRef] = []
    channel_bytes = 0
    for index, record in enumerate(records):
        for info in record.channel_info:
            channel_bytes += info.length
        identifier: str | None = None
        parse_ok = True
        blocks = record.tagged_blocks
        for key in (Tag.SMART_OBJECT_LAYER_DATA1, Tag.SMART_OBJECT_LAYER_DATA2):
            if key not in blocks:
                continue
            block_data = blocks[key].data
            cfg = getattr(block_data, "data", None)
            if cfg is not None and hasattr(cfg, "get"):
                raw_id = cfg.get(b"Idnt")
                identifier = getattr(raw_id, "value", raw_id)
                if isinstance(identifier, str):
                    identifier = identifier.strip("\x00") or None
                else:
                    identifier = None
            elif isinstance(block_data, bytes):
                parse_ok = False
            else:
                parse_ok = False
        if any(
            key in blocks
            for key in (Tag.SMART_OBJECT_LAYER_DATA1, Tag.SMART_OBJECT_LAYER_DATA2)
        ):
            refs.append(
                SmartLayerRef(
                    index=index,
                    name=record.name or f"layer#{index}",
                    identifier=identifier,
                    parse_ok=parse_ok and identifier is not None,
                )
            )

    # Channel pixel data follows the records; its declared lengths must fit
    # inside the LayerInfo length (which also contains alignment padding).
    data_start = fp.tell()
    if data_start + channel_bytes > li_body_off + li_length:
        _fail(
            f"稿件 {draft} 的图层通道数据长度越过 LayerInfo 区段边界",
            draft=draft,
            location=(
                f"LayerInfo@0x{li_body_off:x} channel_data@0x{data_start:x} "
                f"bytes={channel_bytes}"
            ),
            reason="channel_section_overrun",
        )
    return refs


def _validate_image_data(
    fp: BinaryIO,
    *,
    draft: str,
    version: int,
    channels: int,
    width: int,
    height: int,
    depth: int,
    lm_end: int,
    file_size: int,
) -> None:
    """Validate the final merged-image section enough to catch truncation.

    The image-data section has no outer length prefix (it runs to EOF), so a
    truncated raw preview is detected from the declared canvas geometry and a
    truncated RLE preview from its row-length table.  PackBits payloads are
    not decoded here; row lengths frame the exact payload.
    """
    fp.seek(lm_end)
    comp_raw = fp.read(2)
    if len(comp_raw) < 2:
        _fail(
            f"稿件 {draft} 的合成预览段截断（缺少 compression 字段）",
            draft=draft,
            location=f"ImageData@0x{lm_end:x}",
            reason="truncated_section",
        )
    compression = u16(comp_raw)
    payload_start = lm_end + 2
    if compression == 0:  # raw
        sample = max(1, depth // 8)
        expected = channels * width * height * sample
        available = file_size - payload_start
        if available < expected:
            _fail(
                f"稿件 {draft} 的原始像素合成预览截断：需要 {expected} 字节，"
                f"区段剩余 {available} 字节（{width}x{height} {depth}bit "
                f"{channels} 通道）",
                draft=draft,
                location=f"ImageData.raw@0x{payload_start:x}",
                reason="truncated_preview",
            )
    elif compression == 1:  # PackBits RLE with a plane-major row table
        row_count = height * channels
        table_width = 4 if version == 2 else 2
        table_bytes = row_count * table_width
        table = fp.read(table_bytes)
        if len(table) != table_bytes:
            _fail(
                f"稿件 {draft} 的 RLE 合成预览行长度表截断：需要 {table_bytes} "
                f"字节，读到 {len(table)}",
                draft=draft,
                location=f"ImageData.rle-table@0x{payload_start:x}",
                reason="truncated_preview",
            )
        total = 0
        for i in range(row_count):
            total += (
                u32(table, i * 4)
                if table_width == 4
                else u16(table, i * 2)
            )
        payload_end = payload_start + table_bytes + total
        if payload_end > file_size:
            _fail(
                f"稿件 {draft} 的 RLE 合成预览行负载越过文件结尾：声明 "
                f"{total} 字节，结束于 {payload_end}，文件 {file_size}",
                draft=draft,
                location=f"ImageData.rle@0x{payload_start + table_bytes:x}",
                reason="truncated_preview",
            )


def scan_draft(path: str | os.PathLike[str], *, label: str | None = None) -> DraftInfo:
    """Parse all metadata needed to package one PSD/PSB draft.

    Raises :class:`SmartPackError` with a named draft/location on any
    structural violation.  Pixel sections are never read.
    """
    path_s = os.fspath(path)
    draft_label = label or path_s
    try:
        file_size = os.path.getsize(path_s)
    except OSError as exc:
        _fail(
            f"稿件 {draft_label} 无法访问：{exc}",
            draft=draft_label,
            reason="draft_unreadable",
        )

    with open(path_s, "rb") as fp:
        header = _read_exact(fp, 26, draft_label, "PSD header", 0)
        signature, version, _reserved, channels, height, width, depth, mode = (
            struct.unpack(">4sH6sHIIHH", header)
        )
        if signature != PSD_MAGIC:
            _fail(
                f"稿件 {draft_label} 不是 PSD/PSB（签名 {signature!r}）",
                draft=draft_label,
                location="header@0x0",
                reason="bad_signature",
            )
        if version not in (1, 2):
            _fail(
                f"稿件 {draft_label} 的版本号 {version} 不受支持（仅 1=PSD, 2=PSB）",
                draft=draft_label,
                location="header.version",
                reason="unsupported_version",
            )
        length_width = 8 if version == 2 else 4

        # Color mode data section (length-prefixed, usually empty for RGB).
        cm_start = fp.tell()
        cm_len = _read_len(fp, 4, draft_label, "color mode data length")
        _skip_bytes(fp, cm_len, file_size, draft_label, "color mode data", cm_start)

        # Image resources section.
        ir_start = fp.tell()
        ir_len = _read_len(fp, 4, draft_label, "image resources length")
        _skip_bytes(fp, ir_len, file_size, draft_label, "image resources", ir_start)

        # Layer and mask information section.
        lm_prefix_off = fp.tell()
        lm_length = _read_len(
            fp, length_width, draft_label, "layer and mask length"
        )
        lm_body_off = fp.tell()
        lm_end = lm_body_off + lm_length
        if lm_end > file_size:
            _fail(
                f"稿件 {draft_label} 的 Layer and Mask 区段截断：声明结束于 "
                f"{lm_end}，文件只有 {file_size} 字节",
                draft=draft_label,
                location=f"LayerAndMask@0x{lm_prefix_off:x} length={lm_length}",
                reason="truncated_section",
            )

        # Layer info (its own length prefix uses the same width as the LM one).
        li_len = _read_len(fp, length_width, draft_label, "layer info length")
        li_body_off = fp.tell()
        li_end = li_body_off + li_len
        if li_end > lm_end:
            _fail(
                f"稿件 {draft_label} 的 LayerInfo 长度 {li_len} 越过 Layer and "
                f"Mask 区段边界（{li_end} > {lm_end}）",
                draft=draft_label,
                location=f"LayerInfo@0x{lm_body_off - length_width:x} length={li_len}",
                reason="section_length_overrun",
            )

        smart_layers = _collect_smart_layers(
            fp, li_body_off, li_len, version, draft_label
        )

        # After LayerInfo comes the global layer mask info (a length block)
        # unless the next bytes already start a tagged-block signature.  The
        # LM section boundary is authoritative: when LayerInfo fills the whole
        # LM section (common for simple files), nothing follows inside it and
        # the next bytes on disk belong to the image-data section.
        fp.seek(li_end)
        if lm_end - li_end < 4:
            trailing_off = li_end
        else:
            marker = fp.read(4)
            if len(marker) != 4:
                _fail(
                    f"稿件 {draft_label} 在 LayerInfo 结束处截断",
                    draft=draft_label,
                    location=f"after LayerInfo@0x{li_end:x}",
                    reason="truncated_section",
                )
            if marker in SIGNATURES:
                trailing_off = li_end
            else:
                gm_len = struct.unpack(">I", marker)[0]
                gm_body = li_end + 4
                gm_end = gm_body + gm_len
                if gm_end > lm_end:
                    _fail(
                        f"稿件 {draft_label} 的 global layer mask 长度 {gm_len} "
                        f"越过 Layer and Mask 区段边界（{gm_end} > {lm_end}）",
                        draft=draft_label,
                        location=f"GlobalMask@0x{li_end:x} length={gm_len}",
                        reason="section_length_overrun",
                    )
                trailing_off = gm_end

        frames: list[BlockFrame] = []
        link_blocks: list[LinkBlock] = []
        pos = trailing_off
        while pos < lm_end:
            if lm_end - pos < 8:
                _fail(
                    f"稿件 {draft_label} 的文档 tagged blocks 区域尾部不足 8 字节",
                    draft=draft_label,
                    location=f"TaggedBlocks@0x{pos:x}",
                    reason="truncated_section",
                )
            fp.seek(pos)
            signature = _read_exact(fp, 4, draft_label, "tagged block signature", pos)
            key_raw = _read_exact(
                fp, 4, draft_label, "tagged block key", pos + 4
            )
            if signature not in SIGNATURES:
                _fail(
                    f"稿件 {draft_label} 在偏移 {pos} 遇到非法 tagged block "
                    f"签名 {signature!r}",
                    draft=draft_label,
                    location=f"TaggedBlock@{pos:x} key={key_raw!r}",
                    reason="bad_block_signature",
                )
            try:
                tag = Tag(key_raw)
            except ValueError:
                tag = None
            length_width_block = TaggedBlock._length_format(
                tag if tag is not None else key_raw, version
            )
            lw_block = 8 if length_width_block == "Q" else 4
            fp.seek(pos + 8)
            payload_length = _read_len(
                fp, lw_block, draft_label, f"tagged block {key_raw!r} length"
            )
            payload_off = fp.tell()
            if payload_off + payload_length > lm_end:
                _fail(
                    f"稿件 {draft_label} 的 tagged block {key_raw!r} 长度 "
                    f"{payload_length} 越过 Layer and Mask 区段边界",
                    draft=draft_label,
                    location=(
                        f"TaggedBlock {key_raw.decode('ascii','replace')}@0x{pos:x} "
                        f"length={payload_length}"
                    ),
                    reason="block_length_overrun",
                )
            padding = (-payload_length) % 4
            end = payload_off + payload_length + padding
            if end > lm_end:
                _fail(
                    f"稿件 {draft_label} 的 tagged block {key_raw!r} 填充越过区段",
                    draft=draft_label,
                    location=f"TaggedBlock {key_raw!r}@0x{pos:x}",
                    reason="block_padding_overrun",
                )
            frame = BlockFrame(
                offset=pos,
                signature=signature,
                key_raw=key_raw,
                tag=tag,
                length_width=lw_block,
                payload_offset=payload_off,
                payload_length=payload_length,
                padding=padding,
                end=end,
            )
            frames.append(frame)
            if tag in LINK_TAGS:
                fp.seek(payload_off)
                payload = fp.read(payload_length)
                items = _parse_link_payload(payload, frame, draft_label)
                link_blocks.append(LinkBlock(frame=frame, items=items))
            pos = end

        _validate_image_data(
            fp,
            draft=draft_label,
            version=version,
            channels=channels,
            width=width,
            height=height,
            depth=depth,
            lm_end=lm_end,
            file_size=file_size,
        )

    return DraftInfo(
        path=path_s,
        label=draft_label,
        version=version,
        width=width,
        height=height,
        depth=depth,
        channels=channels,
        color_mode=mode,
        file_size=file_size,
        length_width=length_width,
        lm_prefix_offset=lm_prefix_off,
        lm_length=lm_length,
        lm_body_offset=lm_body_off,
        lm_end=lm_end,
        li_length=li_len,
        li_end=li_end,
        trailing_offset=trailing_off,
        frames=frames,
        link_blocks=link_blocks,
        smart_layers=smart_layers,
    )


def match_layer_records(
    info: DraftInfo,
) -> tuple[
    dict[str, tuple[LinkBlock, LinkedLayer, int]],
    list[tuple[SmartLayerRef, str]],
]:
    """Map every smart-object layer identifier to its authoritative record.

    Replication of psd-tools' tag/order matching: blocks are consulted in
    ``lnkD, lnk2, lnk3, lnkE`` order and the first uuid match wins.

    Returns ``(matches, dangling)`` where *matches* maps layer identifier to
    ``(LinkBlock, LinkedLayer, record_ordinal)`` and *dangling* lists layers
    whose identifier has no record or whose SoLd block did not parse.
    """
    by_tag: dict[Tag, LinkBlock] = {}
    for block in info.link_blocks:
        if block.frame.tag in LINK_TAG_ORDER and block.frame.tag not in by_tag:
            by_tag[block.frame.tag] = block

    matches: dict[str, tuple[LinkBlock, LinkedLayer, int]] = {}
    dangling: list[tuple[SmartLayerRef, str]] = []
    for layer in info.smart_layers:
        if not layer.parse_ok or not layer.identifier:
            dangling.append(
                (layer, "SoLd/SoLE 智能对象配置缺失或无法解析 Idnt")
            )
            continue
        identifier = layer.identifier
        chosen: tuple[LinkBlock, LinkedLayer, int] | None = None
        for tag in LINK_TAG_ORDER:
            block = by_tag.get(tag)
            if block is None:
                continue
            for ordinal, item in enumerate(block.items):
                if item.uuid == identifier:
                    chosen = (block, item, ordinal)
                    break
            if chosen is not None:
                break
        if chosen is None:
            dangling.append(
                (layer, f"Idnt={identifier} 在 lnkD/lnk2/lnk3/lnkE 记录中无匹配")
            )
        else:
            matches[identifier] = chosen
    return matches, dangling
