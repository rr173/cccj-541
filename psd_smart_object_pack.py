"""Convenience shim so ``import psd_smart_object_pack`` works from /workspace."""

from __future__ import annotations

import sys
from pathlib import Path

_TOOL_ROOT = Path("/workspace/psd_smartpack_tool")
if _TOOL_ROOT.is_dir() and str(_TOOL_ROOT) not in sys.path:
    sys.path.insert(0, str(_TOOL_ROOT))

from psd_smartpack import (  # noqa: E402
    PackageResult,
    SmartPackError,
    build_work_package,
    package_workflow,
    verify_package,
)

__all__ = [
    "PackageResult",
    "SmartPackError",
    "package_workflow",
    "build_work_package",
    "verify_package",
]
