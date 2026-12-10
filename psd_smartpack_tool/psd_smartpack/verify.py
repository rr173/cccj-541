"""Independent psd-tools read-back verification of a delivered package.

This is the same read path the offline reviewer uses: open the packaged master
with :class:`psd_tools.PSDImage`, walk every smart-object layer, read the
material through :meth:`psd_tools.api.smart_object.SmartObject.open` with the
package root as the confinement directory, and recursively open PSD/PSB
materials reached inside.

It is deliberately opt-in for the packaging call: opening an 8192x8192 PSB
with psd-tools materialises its composite, so verification belongs outside the
RSS-measured packaging region.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .scanner import classify_payload

_MAX_VERIFY_DEPTH = 16


@dataclass
class MaterialFinding:
    draft: str
    layer: str
    uuid: str | None
    kind: str
    filename: str
    media: str
    size: int
    sha256: str
    source: str = "bytes"  # bytes | external-file
    error: str | None = None


@dataclass
class VerifyReport:
    package_dir: Path
    entry: Path
    drafts_opened: int = 0
    materials: list[MaterialFinding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and all(m.error is None for m in self.materials)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "package_dir": str(self.package_dir),
            "entry": str(self.entry),
            "drafts_opened": self.drafts_opened,
            "errors": self.errors,
            "materials": [m.__dict__ for m in self.materials],
        }


def _sha256(data: bytes) -> tuple[int, str]:
    return len(data), hashlib.sha256(data).hexdigest()


def verify_package(
    package: Any,
    *,
    max_depth: int = _MAX_VERIFY_DEPTH,
) -> VerifyReport:
    """Read back every reachable smart-object material in *package*.

    *package* may be a :class:`~psd_smartpack.engine.PackageResult`, a package
    directory path, or a path to the packaged master (the package root is then
    its parent).
    """
    from psd_tools import PSDImage

    # Resolve package root + entry.
    entry: Path | None = None
    root: Path | None = None
    manifest: dict[str, Any] | None = None

    if hasattr(package, "entry") and hasattr(package, "package_dir"):
        root = Path(package.package_dir)
        entry = Path(package.entry)
        manifest = getattr(package, "manifest", None)
    else:
        p = Path(os.fspath(package))
        if p.is_dir():
            root = p
            manifest_path = root / ".smartpack" / "manifest.json"
            if manifest_path.is_file():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                entry = root / manifest["master_entry"]
            else:
                candidates = [
                    q for q in root.iterdir() if q.suffix.lower() in (".psd", ".psb")
                ]
                if len(candidates) == 1:
                    entry = candidates[0]
        elif p.is_file():
            entry = p
            root = p.parent
    if entry is None or root is None:
        raise ValueError(f"无法从 {package!r} 确定包根与主稿入口")

    report = VerifyReport(package_dir=root, entry=entry)
    seen_draft_hashes: set[str] = set()

    def check_document(
        source: Any, label: str, depth: int
    ) -> None:
        try:
            if isinstance(source, (str, Path)):
                psd = PSDImage.open(os.fspath(source))
                report.drafts_opened += 1
            else:
                data = bytes(source)
                digest = hashlib.sha256(data).hexdigest()
                if digest in seen_draft_hashes:
                    return
                seen_draft_hashes.add(digest)
                psd = PSDImage.open(io.BytesIO(data))
                report.drafts_opened += 1
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"无法用 psd-tools 打开稿件 {label}: {type(exc).__name__}: {exc}")
            return

        try:
            layers = list(psd.descendants())
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"遍历稿件 {label} 图层失败: {exc}")
            return

        for layer in layers:
            if layer.kind != "smartobject":
                continue
            try:
                so = layer.smart_object
                uuid = so.unique_id
                filename = so.filename
                kind = so.kind
            except Exception as exc:  # noqa: BLE001
                report.errors.append(
                    f"{label} 图层 {getattr(layer, 'name', '?')!r} 的智能对象元数据读取失败: {exc}"
                )
                continue
            try:
                if kind == "data":
                    with so.open() as fp:
                        data = fp.read()
                    source_kind = "embedded"
                elif kind == "external":
                    # The package contract: relPath is package-root relative.
                    with so.open(external_dir=str(root)) as fp:
                        data = fp.read()
                    source_kind = "package-file"
                else:
                    report.errors.append(
                        f"{label} 图层 {layer.name!r} 智能对象类型 {kind!r} 不受复核支持"
                    )
                    continue
            except Exception as exc:  # noqa: BLE001
                report.materials.append(
                    MaterialFinding(
                        draft=label,
                        layer=getattr(layer, "name", "?"),
                        uuid=uuid,
                        kind=kind,
                        filename=filename,
                        media="unknown",
                        size=0,
                        sha256="",
                        source=source_kind if "source_kind" in locals() else "?",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
                report.errors.append(
                    f"{label} 图层 {layer.name!r} ({filename}, {uuid}) 取不到素材: {exc}"
                )
                continue

            size, sha = _sha256(data)
            media = classify_payload(data[:12])
            finding = MaterialFinding(
                draft=label,
                layer=getattr(layer, "name", "?"),
                uuid=uuid,
                kind=kind,
                filename=filename,
                media=media,
                size=size,
                sha256=sha,
                source=source_kind,
            )
            report.materials.append(finding)

            if media in ("psd", "psb") and depth < max_depth:
                check_document(data, f"{label} > {filename or uuid}", depth + 1)

    check_document(entry, str(entry), 0)

    # Cross-check every manifest asset byte-for-byte on disk.
    if manifest is not None:
        for asset in manifest.get("assets", []):
            path = root / asset["package_rel"]
            if not path.is_file():
                report.errors.append(
                    f"清单素材缺失：{asset['package_rel']} ({asset.get('id')})"
                )
                continue
            data = path.read_bytes()
            size, sha = _sha256(data)
            if size != asset.get("size") or sha != asset.get("sha256"):
                report.errors.append(
                    f"清单素材字节校验失败：{asset['package_rel']}"
                )

    return report
