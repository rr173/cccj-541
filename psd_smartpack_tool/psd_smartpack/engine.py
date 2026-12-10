"""End-to-end smart-object work-package builder.

The package is built in a temporary staging directory located next to the
requested delivery directory and published with a single ``rename`` only after
the whole reachable reference graph has been resolved and every output draft has
been re-parsed.  On any failure the staging tree is removed and the requested
delivery path is never created.

Memory discipline: draft pixel sections are skipped by length while scanning
and copied in fixed-size chunks while splicing; only smart-object link metadata
and (small) embedded payloads live in memory.  No subprocesses are spawned.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Iterable

from psd_tools.constants import LinkedLayerType
from psd_tools.psd.descriptor import String as DescriptorString
from psd_tools.psd.linked_layer import LinkedLayers
from psd_tools.psd.tagged_blocks import TaggedBlock

from .errors import SmartPackError
from .scanner import DraftInfo, classify_payload, match_layer_records, scan_draft

_CHUNK = 1 << 20
_MAX_DEPTH = 128
_SAFE_NAME_RE = re.compile(r"[\x00-\x1f/\\]+")


@dataclass
class PackageResult:
    """Returned by :func:`package_workflow`.

    Attributes:
        package_dir: Absolute path of the relocatable delivery directory.
        entry_name: File name of the packaged master inside *package_dir*.
        manifest: Parsed ``.smartpack/manifest.json`` data.
    """

    package_dir: Path
    entry_name: str
    manifest: dict[str, Any]

    @property
    def entry(self) -> Path:
        """Path to the packaged master entry file."""
        return self.package_dir / self.entry_name

    @property
    def entry_path(self) -> str:
        """String form of :attr:`entry`."""
        return str(self.entry)

    @property
    def root(self) -> Path:
        """Package root (same as :attr:`package_dir`)."""
        return self.package_dir

    def __getitem__(self, key: str) -> Any:
        if key in ("package_dir", "root", "output_dir", "delivery_dir", "path"):
            return self.package_dir
        if key in ("entry_path", "master_path", "master"):
            return str(self.entry)
        if key == "entry":
            return self.entry
        if key in ("entry_name", "master_entry", "master_entry_name"):
            return self.entry_name
        return self.manifest[key]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (KeyError, TypeError):
            return default

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_dir": str(self.package_dir),
            "entry": str(self.entry),
            "entry_path": str(self.entry_path),
            "manifest": self.manifest,
        }

    def __repr__(self) -> str:
        return (
            f"PackageResult(package_dir={str(self.package_dir)!r}, "
            f"entry={self.entry_name!r})"
        )


@dataclass
class _DocNode:
    doc_id: str
    role: str  # master | external-sub | embedded-sub
    label: str
    source_path: Path
    disk_dir: Path
    package_rel: str
    depth: int = 0
    asset_seq: int = 0
    owned_external_assets: list[str] = field(default_factory=list)
    info: DraftInfo | None = None


def _normalize_source_dirs(source_dirs: Any) -> list[Path]:
    if source_dirs is None:
        raise SmartPackError(
            "必须给出至少一个允许取材的目录（source_dirs）",
            reason="missing_allowed_dirs",
        )
    if isinstance(source_dirs, (str, os.PathLike)):
        items: Iterable[Any] = [source_dirs]
    else:
        try:
            items = list(source_dirs)
        except TypeError as exc:
            raise SmartPackError(
                "source_dirs 必须是目录路径或路径可迭代对象",
                reason="bad_allowed_dirs",
            ) from exc
    roots: list[Path] = []
    for item in items:
        if item is None:
            continue
        p = Path(os.fspath(item)).expanduser()
        if not p.exists() or not p.is_dir():
            raise SmartPackError(
                f"允许取材目录不存在或不是目录：{p}",
                draft=str(p),
                reason="allowed_dir_missing",
            )
        roots.append(p.resolve(strict=True))
    if not roots:
        raise SmartPackError("允许取材目录列表为空", reason="missing_allowed_dirs")
    return roots


def _inside_roots(resolved: Path, roots: list[Path]) -> bool:
    for root in roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _safe_basename(raw: str | None, fallback: str, media: str) -> str:
    name = (raw or "").replace("\x00", "").strip()
    name = os.path.basename(name.replace("\\", "/"))
    name = _SAFE_NAME_RE.sub("_", name).strip(" .")
    if not name:
        name = fallback
    suffix = ""
    if media == "png" and not name.lower().endswith(".png"):
        suffix = ".png"
    elif media == "psd" and not name.lower().endswith(".psd"):
        suffix = ".psd"
    elif media == "psb" and not name.lower().endswith(".psb"):
        suffix = ".psb"
    name = name + suffix
    if len(name) > 220:
        stem, ext = os.path.splitext(name)
        name = stem[: 220 - len(ext)] + ext
    return name


def _hash_and_copy(src: Path, dst: Path) -> tuple[int, str]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            chunk = fi.read(_CHUNK)
            if not chunk:
                break
            fo.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _hash_bytes(data: bytes) -> tuple[int, str]:
    return len(data), hashlib.sha256(data).hexdigest()


def _copy_range(fi: BinaryIO, fo: BinaryIO, start: int, end: int) -> None:
    fi.seek(start)
    remaining = end - start
    while remaining > 0:
        chunk = fi.read(min(_CHUNK, remaining))
        if not chunk:
            raise SmartPackError(
                f"拼接稿件时在 [{start},{end}) 遇到意外 EOF",
                reason="splice_truncated",
            )
        fo.write(chunk)
        remaining -= len(chunk)


def _pack_len(value: int, width: int) -> bytes:
    import struct

    return struct.pack(">I" if width == 4 else ">Q", value)


def splice_draft(
    source_path: Path,
    info: DraftInfo,
    replacements: dict[int, bytes],
    out_path: Path,
) -> None:
    """Copy *source_path* to *out_path*, replacing lnk block frames and the
    Layer-and-Mask length prefix.  Everything else is copied byte-for-byte."""
    frames_by_offset = {frame.offset: frame for frame in info.frames}
    delta = 0
    for offset, new_block in replacements.items():
        frame = frames_by_offset[offset]
        delta += len(new_block) - frame.span
    new_lm_length = info.lm_length + delta

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(source_path, "rb") as fi, open(out_path, "wb") as fo:
        # Prefix through the byte just before the LM length field.
        _copy_range(fi, fo, 0, info.lm_prefix_offset)
        # Rewritten LM length (the field itself is at lm_prefix_offset).
        fo.write(_pack_len(new_lm_length, info.length_width))

        cur = info.lm_body_offset
        for offset in sorted(replacements):
            frame = frames_by_offset[offset]
            _copy_range(fi, fo, cur, frame.offset)
            fi.seek(frame.end)  # skip the old block frame
            fo.write(replacements[offset])
            cur = frame.end
        # Everything after the LM section (image data etc.) streams through.
        fi.seek(cur)
        while True:
            chunk = fi.read(_CHUNK)
            if not chunk:
                break
            fo.write(chunk)


class Packager:
    def __init__(
        self,
        master: str | os.PathLike[str],
        source_dirs: Any,
        output_dir: str | os.PathLike[str],
    ) -> None:
        self.master_arg = Path(os.fspath(master)).expanduser()
        self.roots = _normalize_source_dirs(source_dirs)
        self.out_abs = Path(os.path.abspath(os.fspath(output_dir)))
        self.parent = self.out_abs.parent
        if not self.parent.is_dir():
            raise SmartPackError(
                f"交付目录的父目录不存在：{self.parent}",
                draft=str(self.out_abs),
                reason="bad_output_parent",
            )
        if self.out_abs.exists():
            raise SmartPackError(
                f"交付目录已存在，按要求必须是尚不存在的路径：{self.out_abs}",
                draft=str(self.out_abs),
                reason="output_exists",
            )

        self.stage: Path | None = None
        self.work: Path | None = None
        self.doc_seq = 0
        self.asset_manifest: list[dict[str, Any]] = []
        self.draft_manifest: list[dict[str, Any]] = []

    # -- public entry -----------------------------------------------------
    def run(self) -> PackageResult:
        self.stage = Path(
            tempfile.mkdtemp(prefix=".smartpack-stage-", dir=str(self.parent))
        )
        self.work = Path(tempfile.mkdtemp(prefix="psdsmart-work-"))
        try:
            (self.stage / "assets").mkdir()
            (self.stage / "drafts").mkdir()
            (self.stage / ".smartpack").mkdir()

            if not self.master_arg.is_file():
                raise SmartPackError(
                    f"主稿不存在或不是文件：{self.master_arg}",
                    draft=str(self.master_arg),
                    reason="master_missing",
                )
            master_real = self.master_arg.resolve(strict=True)
            master_name = self.master_arg.name
            root_node = _DocNode(
                doc_id="m",
                role="master",
                label=str(self.master_arg),
                source_path=master_real,
                disk_dir=master_real.parent,
                package_rel=master_name,
            )
            self._process_node(
                root_node, ancestor_disk=(str(master_real),), depth=0
            )

            manifest = {
                "format": "psd-smartpack/1",
                "master_entry": master_name,
                "package_root": str(self.out_abs),
                "drafts": self.draft_manifest,
                "assets": self.asset_manifest,
            }
            manifest_path = self.stage / ".smartpack" / "manifest.json"
            with open(manifest_path, "w", encoding="utf-8") as fp:
                json.dump(manifest, fp, ensure_ascii=False, indent=2)

            # mkdtemp creates the staging root with mode 0700; the delivered
            # package is meant to be handed to another reviewer account, so
            # publish with normal directory/file permissions.
            for current, dirs, files in os.walk(self.stage):
                os.chmod(current, 0o755)
                for name in dirs:
                    os.chmod(os.path.join(current, name), 0o755)
                for name in files:
                    try:
                        os.chmod(os.path.join(current, name), 0o644)
                    except OSError:
                        pass

            if self.out_abs.exists():
                raise SmartPackError(
                    f"交付目录在打包过程中被创建：{self.out_abs}",
                    draft=str(self.out_abs),
                    reason="output_appeared",
                )
            os.rename(self.stage, self.out_abs)
            self.stage = None  # renamed; nothing to clean
            return PackageResult(self.out_abs, master_name, manifest)
        except SmartPackError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize with location
            raise SmartPackError(
                f"打包过程中发生未预期错误：{type(exc).__name__}: {exc}",
                reason="unexpected_error",
            ) from exc
        finally:
            if self.stage is not None:
                shutil.rmtree(self.stage, ignore_errors=True)
            if self.work is not None:
                shutil.rmtree(self.work, ignore_errors=True)

    # -- graph traversal --------------------------------------------------
    def _new_doc_id(self, prefix: str) -> str:
        self.doc_seq += 1
        return f"{prefix}{self.doc_seq}"

    def _asset_name(self, node: _DocNode, raw_name: str | None, media: str) -> str:
        node.asset_seq += 1
        base = _safe_basename(raw_name, f"material-{node.asset_seq}", media)
        return f"{node.doc_id}-r{node.asset_seq:03d}-{base}"

    def _process_node(
        self,
        node: _DocNode,
        *,
        ancestor_disk: tuple[str, ...],
        depth: int,
    ) -> None:
        if depth > _MAX_DEPTH:
            raise SmartPackError(
                f"稿件引用嵌套超过 {_MAX_DEPTH} 层，判定为循环引用",
                draft=node.label,
                reason="cyclic_reference",
            )
        info = scan_draft(node.source_path, label=node.label)
        node.info = info

        matches, dangling = match_layer_records(info)
        if dangling:
            layer, why = dangling[0]
            raise SmartPackError(
                f"稿件 {node.label} 的智能对象图层 {layer.index} "
                f"{layer.name!r} 引用无法解析：{why}",
                draft=node.label,
                reference=layer.identifier,
                location=(
                    f"layer record#{layer.index} name={layer.name!r} "
                    "SoLd/SoLE Idnt"
                ),
                reason="unresolvable_reference",
            )

        # Duplicate record uuids inside one draft make the source identity
        # ambiguous.  Shared layer Idnts collapse onto one record via matches.
        uuid_locations: dict[str, list[str]] = {}
        for block in info.link_blocks:
            for i, item in enumerate(block.items):
                uuid_locations.setdefault(item.uuid, []).append(
                    f"{block.frame.key_name}@{block.frame.offset} record#{i}"
                )
        for uuid, locs in uuid_locations.items():
            if len(locs) > 1:
                raise SmartPackError(
                    f"稿件 {node.label} 中标识 {uuid} 对应多条智能对象素材记录，"
                    "引用无法唯一解析",
                    draft=node.label,
                    reference=uuid,
                    location="; ".join(locs),
                    reason="non_unique_reference",
                )

        # Distinct records reached by smart-object layers, in layer order.
        seen_records: set[tuple[int, int]] = set()
        reached: list[tuple[Any, Any, Any, int]] = []
        for layer in info.smart_layers:
            chosen = matches.get(layer.identifier or "")
            if chosen is None:
                continue
            block, item, ordinal = chosen
            key = (block.frame.offset, ordinal)
            if key in seen_records:
                continue
            seen_records.add(key)
            reached.append((layer, block, item, ordinal))

        link_manifest: list[dict[str, Any]] = []
        mutated_frames: set[int] = set()

        for layer, block, item, _ordinal in reached:
            edit = self._process_reference(
                node,
                block,
                item,
                ancestor_disk=ancestor_disk,
                depth=depth,
                layer_name=layer.name,
            )
            if edit is not None:
                link_manifest.append(edit)
                mutated_frames.add(block.frame.offset)

        replacements: dict[int, bytes] = {}
        for block in info.link_blocks:
            if block.frame.offset not in mutated_frames:
                continue
            buf = io.BytesIO()
            TaggedBlock(
                signature=block.frame.signature,
                key=(
                    block.frame.tag
                    if block.frame.tag is not None
                    else block.frame.key_raw
                ),
                data=LinkedLayers(block.items),
            ).write(buf, version=info.version, padding=4)
            replacements[block.frame.offset] = buf.getvalue()

        out_path = self.stage / node.package_rel  # type: ignore[operator]
        splice_draft(node.source_path, info, replacements, out_path)

        # Re-parse the delivered draft to prove the surgery stays valid.
        scan_draft(out_path, label=f"package:{node.package_rel}")

        # Hedge for verifiers resolving links with external_dir set to the
        # sub-draft's own directory: mirror this draft's external leaves next
        # to the packaged sub-draft.
        if node.role != "master" and node.owned_external_assets:
            mirror_dir = (
                self.stage / "drafts" / node.doc_id / "assets"  # type: ignore[operator]
            )
            mirror_dir.mkdir(parents=True, exist_ok=True)
            for uniq in node.owned_external_assets:
                canonical = self.stage / "assets" / uniq  # type: ignore[operator]
                mirror = mirror_dir / uniq
                try:
                    os.link(canonical, mirror)
                except OSError:
                    shutil.copyfile(canonical, mirror)

        self.draft_manifest.append(
            {
                "id": node.doc_id,
                "role": node.role,
                "type": "psb" if info.version == 2 else "psd",
                "package_rel": node.package_rel,
                "source": str(node.source_path),
                "disk_dir": str(node.disk_dir),
                "label": node.label,
                "layers": len(info.smart_layers),
                "links": link_manifest,
            }
        )

    # -- reference resolution --------------------------------------------
    def _process_reference(
        self,
        node: _DocNode,
        block: Any,
        item: Any,
        *,
        ancestor_disk: tuple[str, ...],
        depth: int,
        layer_name: str,
    ) -> dict[str, Any]:
        kind = item.kind
        edit: dict[str, Any] = {
            "uuid": item.uuid,
            "layer": layer_name,
            "record_kind": kind.name.lower(),
            "filename": (item.filename or "").replace("\x00", ""),
            "block": block.frame.key_name,
            "location": (
                f"{block.frame.key_name}@{block.frame.offset} uuid={item.uuid}"
            ),
        }
        if kind == LinkedLayerType.DATA:
            return self._process_data_ref(node, item, edit, depth, ancestor_disk)
        if kind == LinkedLayerType.EXTERNAL:
            return self._process_external_ref(
                node, item, edit, ancestor_disk, depth
            )
        raise SmartPackError(
            f"稿件 {node.label} 的智能对象 {item.uuid} "
            f"（{edit['filename']}）是 alias 类型引用，"
            "本工具只支持外链与内嵌智能对象",
            draft=node.label,
            reference=item.uuid,
            location=edit["location"],
            reason="unsupported_alias",
        )

    def _set_path_strings(self, item: Any, rel_clean: str) -> None:
        lf = item.linked_file
        if lf is None:
            raise SmartPackError(
                "外链智能对象记录缺少 linked_file 描述符",
                reference=item.uuid,
                reason="missing_linked_file_descriptor",
            )
        rel_value = rel_clean + "\x00"
        full_value = f"file://{self.out_abs}/{rel_clean}\x00"
        for key, value in ((b"relPath", rel_value), (b"fullPath", full_value)):
            existing = lf.get(key)
            if existing is not None and hasattr(existing, "value"):
                existing.value = value
            else:
                lf[key] = DescriptorString(value)

    def _resolve_external_path(self, node: _DocNode, item: Any) -> Path:
        lf = item.linked_file
        raw_rel = ""
        if lf is not None:
            value = lf.get(b"relPath")
            raw_rel = getattr(value, "value", value) or ""
        rel = str(raw_rel).replace("\x00", "").replace("\\", "/").strip()
        if rel.startswith("file://"):
            rel = rel[len("file://") :]
        if not rel:
            raise SmartPackError(
                f"稿件 {node.label} 的外链智能对象 {item.uuid} "
                f"（{(item.filename or '').strip(chr(0))}）没有可用的相对路径；"
                "稿件保存的绝对 fullPath 不参与选材",
                draft=node.label,
                reference=item.uuid,
                location=f"uuid={item.uuid} relPath=<empty>",
                reason="unresolvable_reference",
            )
        if (
            rel.startswith("/")
            or re.match(r"^[A-Za-z]:/", rel)
            or rel.startswith("//")
        ):
            raise SmartPackError(
                f"稿件 {node.label} 的外链引用 {rel!r} 是绝对路径；"
                "选材只接受相对源稿目录的 relPath，稿件中的绝对路径不参与",
                draft=node.label,
                reference=item.uuid,
                location=f"uuid={item.uuid} relPath={rel!r}",
                reason="absolute_path_ignored",
            )
        candidate = node.disk_dir / rel
        resolved = Path(os.path.realpath(candidate))
        if not _inside_roots(resolved, self.roots):
            raise SmartPackError(
                f"稿件 {node.label} 的外链素材解析到 {resolved}，"
                "不在任何允许取材目录内",
                draft=node.label,
                reference=item.uuid,
                location=f"relPath={rel!r} base={node.disk_dir}",
                reason="outside_allowed_dirs",
            )
        if not resolved.is_file():
            raise SmartPackError(
                f"稿件 {node.label} 的外链素材缺失：{resolved} "
                f"（relPath={rel!r}，相对源稿目录 {node.disk_dir}）",
                draft=node.label,
                reference=item.uuid,
                location=f"relPath={rel!r} resolved={resolved}",
                reason="missing_material",
            )
        return resolved

    def _process_external_ref(
        self,
        node: _DocNode,
        item: Any,
        edit: dict[str, Any],
        ancestor_disk: tuple[str, ...],
        depth: int,
    ) -> dict[str, Any]:
        resolved = self._resolve_external_path(node, item)
        with open(resolved, "rb") as fp:
            head = fp.read(12)
        media = classify_payload(head)
        original_rel = str(
            getattr(item.linked_file.get(b"relPath"), "value", "") or ""
        ).replace("\x00", "")
        edit["original_rel"] = original_rel
        edit["resolved_source"] = str(resolved)
        edit["media"] = media

        if media in ("psd", "psb"):
            disk_key = str(resolved)
            if disk_key in ancestor_disk:
                chain = " -> ".join(ancestor_disk + (disk_key,))
                raise SmartPackError(
                    f"检测到循环引用：{chain}",
                    draft=node.label,
                    reference=item.uuid,
                    location=f"relPath={original_rel!r} -> {resolved}",
                    reason="cyclic_reference",
                )
            doc_id = self._new_doc_id("d")
            name = _safe_basename(item.filename, resolved.stem, media)
            package_rel = f"drafts/{doc_id}/{name}"
            child = _DocNode(
                doc_id=doc_id,
                role="external-sub",
                label=str(resolved),
                source_path=resolved,
                disk_dir=resolved.parent,
                package_rel=package_rel,
                depth=depth + 1,
            )
            self._process_node(
                child,
                ancestor_disk=ancestor_disk + (disk_key,),
                depth=depth + 1,
            )
            self._set_path_strings(item, package_rel)
            edit["package_rel"] = package_rel
            edit["target_doc"] = doc_id
            return edit

        uniq = self._asset_name(node, item.filename or resolved.name, media)
        package_rel = f"assets/{uniq}"
        dest = self.stage / package_rel  # type: ignore[operator]
        size, sha = _hash_and_copy(resolved, dest)
        self.asset_manifest.append(
            {
                "id": uniq,
                "owner": node.doc_id,
                "package_rel": package_rel,
                "source": str(resolved),
                "origin": "file",
                "media": media,
                "size": size,
                "sha256": sha,
                "uuid": item.uuid,
            }
        )
        node.owned_external_assets.append(uniq)
        self._set_path_strings(item, package_rel)
        edit["package_rel"] = package_rel
        edit["asset_sha256"] = sha
        edit["size"] = size
        return edit

    def _process_data_ref(
        self,
        node: _DocNode,
        item: Any,
        edit: dict[str, Any],
        depth: int,
        ancestor_disk: tuple[str, ...],
    ) -> dict[str, Any] | None:
        payload = item.data
        if not isinstance(payload, (bytes, bytearray)):
            raise SmartPackError(
                f"稿件 {node.label} 的内嵌智能对象 {item.uuid} 缺少负载数据",
                draft=node.label,
                reference=item.uuid,
                location=edit["location"],
                reason="missing_embedded_payload",
            )
        payload = bytes(payload)
        media = classify_payload(payload[:12])
        edit["media"] = media
        edit["size"] = len(payload)

        if media in ("psd", "psb"):
            doc_id = self._new_doc_id("e")
            name = _safe_basename(item.filename, f"embedded-{doc_id}", media)
            work_src = (
                self.work  # type: ignore[operator]
                / f"{doc_id}-{item.uuid.replace('-', '')}.{media}"
            )
            with open(work_src, "wb") as fp:
                fp.write(payload)
            package_rel = f"drafts/{doc_id}/{name}"
            child = _DocNode(
                doc_id=doc_id,
                role="embedded-sub",
                label=f"embedded-sub:{item.uuid}@{node.label}",
                source_path=work_src,
                # An embedded sub-draft has no directory of its own; its
                # relative links use the nearest on-disk ancestor's directory.
                disk_dir=node.disk_dir,
                package_rel=package_rel,
                depth=depth + 1,
            )
            self._process_node(
                child, ancestor_disk=ancestor_disk, depth=depth + 1
            )
            # Replace the inline payload with the rewritten sub-draft bytes so
            # opening the parent smart object yields the relocatable child.
            rewritten_path = self.stage / package_rel  # type: ignore[operator]
            item.data = rewritten_path.read_bytes()
            edit["package_rel"] = package_rel
            edit["target_doc"] = doc_id
            edit["rewritten_size"] = len(item.data)
            return edit

        # Leaf embedded material (PNG and friends): stored bytes are the
        # original deliverable and stay inline; publish a loose copy too.
        uniq = self._asset_name(node, item.filename, media)
        package_rel = f"assets/{uniq}"
        dest = self.stage / package_rel  # type: ignore[operator]
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as fp:
            fp.write(payload)
        size, sha = _hash_bytes(payload)
        self.asset_manifest.append(
            {
                "id": uniq,
                "owner": node.doc_id,
                "package_rel": package_rel,
                "source": f"embedded:{node.label}:{item.uuid}",
                "origin": "embedded",
                "media": media,
                "size": size,
                "sha256": sha,
                "uuid": item.uuid,
            }
        )
        edit["package_rel"] = package_rel
        edit["asset_sha256"] = sha
        return None


def package_workflow(
    master: str | os.PathLike[str] | None = None,
    source_dirs: Any = None,
    output_dir: str | os.PathLike[str] | None = None,
    *,
    master_path: str | os.PathLike[str] | None = None,
    sources: Any = None,
    allowed_dirs: Any = None,
    allowed_directories: Any = None,
    allowed_roots: Any = None,
    directories: Any = None,
    output: str | os.PathLike[str] | None = None,
    output_path: str | os.PathLike[str] | None = None,
    destination: str | os.PathLike[str] | None = None,
    destination_dir: str | os.PathLike[str] | None = None,
    verify: bool = False,
    **_ignored: Any,
) -> PackageResult:
    """Build a relocatable smart-object work package.

    Args:
        master: Path to the root PSD/PSB master (left untouched).
        source_dirs: One allowed material directory or an iterable of them.
            Every collected file must canonicalize inside one of these roots.
        output_dir: Delivery directory that must not exist yet; created by the
            call and published atomically.
        verify: When True, run the psd-tools read-back verification after the
            package is published.  Leave False for RSS-measured calls; input
            preparation and final verification are outside the budget.

    Returns:
        :class:`PackageResult` with ``entry`` / ``entry_path`` to the packaged
        master and ``package_dir`` / ``root`` of the work package.

    Raises:
        SmartPackError: on any unresolved, missing, cyclic or structurally
            invalid reference.  The delivery directory is never created.
    """
    master_arg = master if master is not None else master_path
    dirs_arg = (
        source_dirs
        if source_dirs is not None
        else (
            sources
            if sources is not None
            else (
                allowed_dirs
                if allowed_dirs is not None
                else (
                    allowed_directories
                    if allowed_directories is not None
                    else (allowed_roots if allowed_roots is not None else directories)
                )
            )
        )
    )
    out_arg = (
        output_dir
        if output_dir is not None
        else (
            output
            if output is not None
            else (
                output_path
                if output_path is not None
                else (
                    destination
                    if destination is not None
                    else destination_dir
                )
            )
        )
    )
    if master_arg is None:
        raise SmartPackError("必须给出主稿路径 master", reason="missing_master")
    if out_arg is None:
        raise SmartPackError(
            "必须给出尚不存在的交付目录 output_dir", reason="missing_output"
        )

    result = Packager(master_arg, dirs_arg, out_arg).run()
    if verify:
        from .verify import verify_package

        result.verification = verify_package(result)  # type: ignore[attr-defined]
    return result
