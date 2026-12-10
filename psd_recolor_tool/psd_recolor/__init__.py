"""In-process local recoloring for 8-bit RGB PSD/PSB documents.

Public surface:

* :func:`recolor` -- rewrite one rectangular colour patch of one pixel layer
  and the matching merged-composite preview, streaming the document so that
  only pixels overlapping the patch are ever held in memory.
* :class:`PSDRecolorError` -- raised on invalid input or malformed documents.
"""

from .engine import PSDRecolorError, recolor

__all__ = ["PSDRecolorError", "recolor"]
__version__ = "1.0.0"
