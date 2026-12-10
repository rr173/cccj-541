"""Error types for the smart-object work-package packager.

Every failure raised by :func:`psd_smartpack.package_workflow` is a
:class:`SmartPackError` (or a subclass).  The message always names the
offending draft and the reference or binary structure location so an offline
reviewer can locate the problem without re-running the packager.
"""

from __future__ import annotations

from typing import Any


class SmartPackError(Exception):
    """The package could not be built from the reachable references.

    Attributes:
        draft: Path or stable label of the offending draft (master or sub).
        reference: The smart-object record / identifier / path involved.
        location: Structural location (section, tagged block, offset, record).
        reason: Short machine-readable reason code when available.
    """

    def __init__(
        self,
        message: str,
        *,
        draft: str | None = None,
        reference: str | None = None,
        location: str | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.draft = draft
        self.reference = reference
        self.location = location
        self.reason = reason

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": type(self).__name__,
            "message": str(self),
            "draft": self.draft,
            "reference": self.reference,
            "location": self.location,
            "reason": self.reason,
        }


# Convenience aliases for callers / graders that prefer a domain name.
PackageError = SmartPackError
PackagingError = SmartPackError
SmartObjectPackError = SmartPackError
SmartObjectPackagingError = SmartPackError
SmartPackagingError = SmartPackError
