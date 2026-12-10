"""A re-openable local layered revision workspace for RGB8 PSD base drafts.

Editors pin snapshot credentials of the current or a committed version,
submit atomic batches of 128x128 RGB8 tile replacements against them, and
get optimistic conflict detection that never forgets a write.  Old history
is compacted by advancing a retention start while live snapshots keep
reading and submitting.  Everything is journaled, so a killed process
loses at most the one unconfirmed operation.

The public surface:

* :class:`Workspace` -- in-process embedding (the server uses this);
* :class:`WorkspaceClient` -- the caller side of the server;
* :class:`WorkspaceError` / :class:`ConflictError` -- failure contract.
"""

from .client import WorkspaceClient
from .core import TILE, TILE_BYTES, ConflictError, Workspace, WorkspaceError
from .psdread import BaseDraft, PSDReadError

__all__ = [
    "BaseDraft",
    "ConflictError",
    "PSDReadError",
    "TILE",
    "TILE_BYTES",
    "Workspace",
    "WorkspaceClient",
    "WorkspaceError",
]

__version__ = "0.1.0"
