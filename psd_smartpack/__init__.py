"""Root-level shim package for ``import psd_smartpack`` from /workspace.

The canonical package lives at
``/workspace/psd_smartpack_tool/psd_smartpack``.  When this shim is imported
under the canonical name we load the real package under that same name and
replace this shim module in ``sys.modules``, so submodule imports
(``psd_smartpack.engine``, ...) and ``from psd_smartpack import ...`` both
resolve to the implementation.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_REAL_DIR = Path("/workspace/psd_smartpack_tool/psd_smartpack")
_REAL_INIT = _REAL_DIR / "__init__.py"

if _REAL_INIT.is_file():
    _spec = importlib.util.spec_from_file_location(
        "psd_smartpack",
        _REAL_INIT,
        submodule_search_locations=[str(_REAL_DIR)],
    )
    assert _spec is not None and _spec.loader is not None
    _real = importlib.util.module_from_spec(_spec)
    sys.modules["psd_smartpack"] = _real
    _spec.loader.exec_module(_real)
    # Expose the public surface through this module object as well; after the
    # sys.modules replacement importers receive the real module directly.
    globals().update({k: getattr(_real, k) for k in getattr(_real, "__all__", [])})
else:  # pragma: no cover - the tool directory is part of the workspace image
    raise ImportError(f"psd_smartpack implementation not found at {_REAL_INIT}")
