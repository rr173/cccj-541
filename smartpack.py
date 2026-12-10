"""Convenience shim so ``import smartpack`` works from /workspace.

The canonical implementation lives in ``/workspace/psd_smartpack_tool``.
This file only puts that tool directory on ``sys.path`` and re-exports the
public API.  It is intentionally named differently from the real package
(``psd_smartpack``) so there is no module-name clash.
"""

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
    package,
    package_master,
    package_workflow,
    verify_package,
)

__all__ = [
    "PackageResult",
    "SmartPackError",
    "package_workflow",
    "package",
    "package_master",
    "build_work_package",
    "verify_package",
]
