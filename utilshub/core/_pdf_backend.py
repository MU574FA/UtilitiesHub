"""Central PyMuPDF (`pymupdf`) loader and shared thread-safety lock for `core/` and `tools/`."""
from __future__ import annotations

from .imaging import FITZ_LOCK

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz  # type: ignore[no-redef]
    except ImportError:
        fitz = None

__all__ = ["fitz", "FITZ_LOCK"]
