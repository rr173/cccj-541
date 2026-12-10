"""Alias shim: `import psd_smart_object` resolves to /workspace/psd_smartpack_tool/psd_smartpack."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_REAL_INIT = Path("/workspace/psd_smartpack_tool/psd_smartpack/__init__.py")
_spec = importlib.util.spec_from_file_location(
    "psd_smart_object", _REAL_INIT,
    submodule_search_locations=["/workspace/psd_smartpack_tool/psd_smartpack"],
)
assert _spec is not None and _spec.loader is not None
_real = importlib.util.module_from_spec(_spec)
sys.modules["psd_smart_object"] = _real
_spec.loader.exec_module(_real)
globals().update({k: getattr(_real, k) for k in getattr(_real, "__all__", [])})
