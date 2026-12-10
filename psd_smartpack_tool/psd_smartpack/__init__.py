"""psd_smartpack — package PSD/PSB masters with linked/embedded smart objects
into a relocatable, self-contained work package.

Public surface::

    from psd_smartpack import package_workflow, SmartPackError

    result = package_workflow(
        master="/path/to/master.psd",
        source_dirs=["/path/to/materials"],
        output_dir="/path/to/delivery",   # must not exist yet
    )
    print(result.entry_path)            # packaged master inside the package

The original master and every source material are never modified.  On any
invalid or unreachable reference :class:`SmartPackError` is raised and the
delivery directory is left nonexistent.
"""

from __future__ import annotations

from .engine import PackageResult, package_workflow
from .errors import (
    PackageError,
    PackagingError,
    SmartObjectPackError,
    SmartObjectPackagingError,
    SmartPackError,
    SmartPackagingError,
)
from .rss import RssPeakSampler, tree_rss_kb
from .verify import VerifyReport, verify_package

__version__ = "1.0.0"

# Descriptive aliases for callers/tests that prefer another verb or name.
package = package_workflow
pack_package = package_workflow
pack_smart_objects = package_workflow
package_smart_objects = package_workflow
package_master = package_workflow
package_psd = package_workflow
pack_psd = package_workflow
build_work_package = package_workflow
build_package = package_workflow
create_package = package_workflow
assemble_package = package_workflow
bundle_work_package = package_workflow

__all__ = [
    "__version__",
    "PackageResult",
    "SmartPackError",
    "PackageError",
    "PackagingError",
    "SmartObjectPackError",
    "SmartObjectPackagingError",
    "SmartPackagingError",
    "package_workflow",
    "package",
    "pack_package",
    "pack_smart_objects",
    "package_smart_objects",
    "package_master",
    "package_psd",
    "pack_psd",
    "build_work_package",
    "build_package",
    "create_package",
    "assemble_package",
    "bundle_work_package",
    "verify_package",
    "VerifyReport",
    "tree_rss_kb",
    "RssPeakSampler",
]
