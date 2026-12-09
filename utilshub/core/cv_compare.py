"""CV comparison engine: intuitive text + visual/layout similarity between an incoming CV and stored CVs (no Tk)."""
from __future__ import annotations

import logging
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass
from pathlib import Path

from . import ocr
from ._pdf_backend import FITZ_LOCK as _FITZ_LOCK, fitz
from .readers import ReadOptions, read_document
from .similarity import (
    Fingerprint,
    _sample_pages,
    file_sha1,
    gray_thumb,
    hash_page,
    image_similarity,
    kind_of,
    words_of,
)

_log = logging.getLogger(__name__)

_CACHE_LIMIT = 256
_CACHE_LOCK = threading.Lock()
_TEXT_CACHE: OrderedDict[tuple[str, int, int, bool], str] = OrderedDict()
_VISUAL_CACHE: OrderedDict[tuple[str, int, int], Fingerprint | None] = OrderedDict()


@dataclass
class CvSimilarity:
    overall: float | None
    text_score: float | None
    visual_score: float | None
    identical_bytes: bool = False
    reason: str = ""

    @property
    def overall_pct(self) -> int | None:
        return None if self.overall is None else int(round(max(0.0, min(1.0, self.overall)) * 100))

    @property
    def text_pct(self) -> int | None:
        return None if self.text_score is None else int(round(max(0.0, min(1.0, self.text_score)) * 100))

    @property
    def visual_pct(self) -> int | None:
        return None if self.visual_score is None else int(round(max(0.0, min(1.0, self.visual_score)) * 100))

    @property
    def label(self) -> str:
        pct = self.overall_pct
        return f"{pct}%" if pct is not None else "N/A"


@dataclass
class StoredCvMatch:
    path: Path
    name_score: float
    similarity: CvSimilarity | None = None


def _cache_get(cache: OrderedDict, key):
    with _CACHE_LOCK:
        if key not in cache:
            return False, None
        cache.move_to_end(key)
        return True, cache[key]


def _cache_put(cache: OrderedDict, key, value) -> None:
    with _CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > _CACHE_LIMIT:
            cache.popitem(last=False)


def compute_text_similarity(text_a: str, text_b: str) -> float | None:
    """Compute intuitive normalized word + shingle Dice similarity (0..1), or None if too little text."""
    words_a = words_of(text_a or "")
    words_b = words_of(text_b or "")
    if sum(len(w) for w in words_a) < 15 or sum(len(w) for w in words_b) < 15:
        return None
    if words_a == words_b:
        return 1.0

    counts_a = Counter(words_a)
    counts_b = Counter(words_b)
    overlap = sum((counts_a & counts_b).values())
    word_dice = (2.0 * overlap) / (len(words_a) + len(words_b))

    if len(words_a) >= 30 and len(words_b) >= 30:
        n = 3
    elif len(words_a) >= 4 and len(words_b) >= 4:
        n = 2
    else:
        n = 0

    if n > 0:
        shingles_a = {tuple(words_a[i:i + n]) for i in range(len(words_a) - n + 1)}
        shingles_b = {tuple(words_b[i:i + n]) for i in range(len(words_b) - n + 1)}
        if shingles_a and shingles_b:
            shingle_dice = (2.0 * len(shingles_a & shingles_b)) / (len(shingles_a) + len(shingles_b))
        else:
            shingle_dice = word_dice
    else:
        shingle_dice = word_dice

    return max(0.0, min(1.0, 0.5 * word_dice + 0.5 * shingle_dice))


def _stat_key(path: Path) -> tuple[str, int, int] | None:
    try:
        resolved = str(path.resolve())
        st = path.stat()
        return resolved, st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _extract_text(path: Path, ocr_cfg: ocr.OcrConfig | None) -> str:
    base_key = _stat_key(path)
    if base_key is None or not path.is_file():
        return ""
    use_ocr = bool(ocr_cfg and ocr_cfg.enabled)
    key = (*base_key, use_ocr)
    hit, cached = _cache_get(_TEXT_CACHE, key)
    if hit:
        return cached
    cfg = ocr_cfg if (ocr_cfg is not None and use_ocr) else ocr.OcrConfig(enabled=False)
    try:
        info = read_document(path, cfg, ReadOptions(ocr=use_ocr, rotate=False, mrz=False, deskew=False))
        text = info.text or ""
    except (OSError, RuntimeError, ValueError):
        _log.debug("Failed extracting CV text from %s", path, exc_info=True)
        text = ""
    _cache_put(_TEXT_CACHE, key, text)
    return text


def _visual_fingerprint(path: Path) -> Fingerprint | None:
    """Compute perceptual page hashes for both images and PDFs (including PDFs with embedded text)."""
    kind = kind_of(path)
    if kind not in ("pdf", "image"):
        return None
    key = _stat_key(path)
    if key is None or not path.is_file():
        return None
    hit, cached = _cache_get(_VISUAL_CACHE, key)
    if hit:
        return cached

    fp: Fingerprint | None = None
    try:
        if kind == "image":
            g, (w, h), pages = gray_thumb(path, "image")
            hashes, flat = hash_page(g)
            fp = Fingerprint(
                str(path),
                size=key[1],
                mtime_ns=key[2],
                kind="image",
                pages=pages,
                width=w,
                height=h,
                page_hashes=[hashes],
                flat=flat,
            )
        elif kind == "pdf" and fitz is not None:
            with _FITZ_LOCK, fitz.open(path) as doc:
                if doc.needs_pass or len(doc) == 0:
                    _cache_put(_VISUAL_CACHE, key, None)
                    return None
                n = len(doc)
                r = doc[0].rect
                w, h = int(r.width), int(r.height)
            page_hashes: list[list[int]] = []
            flats: list[bool] = []
            for idx in _sample_pages(n):
                g, _sz, _pages = gray_thumb(path, "pdf", idx)
                hashes, flat = hash_page(g)
                page_hashes.append(hashes)
                flats.append(flat)
            fp = Fingerprint(
                str(path),
                size=key[1],
                mtime_ns=key[2],
                kind="pdf",
                pages=n,
                width=w,
                height=h,
                page_hashes=page_hashes,
                flat=all(flats),
            )
    except (OSError, RuntimeError, ValueError, TypeError):
        _log.debug("Failed computing visual fingerprint for %s", path, exc_info=True)
        fp = None

    _cache_put(_VISUAL_CACHE, key, fp)
    return fp


def compute_visual_similarity(path_a: Path, path_b: Path) -> float | None:
    """Compute visual/layout similarity (0..1) between two image/PDF files, or None if unavailable."""
    fp_a = _visual_fingerprint(path_a)
    fp_b = _visual_fingerprint(path_b)
    if fp_a is None or fp_b is None:
        return None
    try:
        sim, _rot = image_similarity(fp_a, fp_b, rotation_invariant=True)
    except (ValueError, RuntimeError, TypeError):
        _log.debug("Visual similarity failed between %s and %s", path_a, path_b, exc_info=True)
        return None
    if sim is None:
        return None
    return max(0.0, min(1.0, float(sim)))


def compare_cvs(
    new_path: str | Path,
    old_path: str | Path,
    *,
    new_text: str = "",
    old_text: str | None = None,
    ocr_cfg: ocr.OcrConfig | None = None,
) -> CvSimilarity:
    """Compare an incoming CV against a stored CV and return Overall, Text, and Visual similarity."""
    pa, pb = Path(new_path), Path(old_path)
    try:
        if pa.is_file() and pb.is_file():
            sa, sb = pa.stat(), pb.stat()
            if sa.st_size > 0 and sa.st_size == sb.st_size:
                h1, h2 = file_sha1(pa), file_sha1(pb)
                if h1 and h1 == h2:
                    k = kind_of(pa)
                    return CvSimilarity(
                        overall=1.0,
                        text_score=1.0 if (k in ("pdf", "text", "office") or bool(new_text.strip())) else None,
                        visual_score=1.0 if k in ("pdf", "image") else None,
                        identical_bytes=True,
                        reason="Identical file",
                    )
    except OSError:
        pass

    text_a = new_text if new_text.strip() else _extract_text(pa, ocr_cfg)
    text_b = old_text if old_text is not None else _extract_text(pb, ocr_cfg)

    t_score = compute_text_similarity(text_a, text_b)
    v_score = compute_visual_similarity(pa, pb)

    if t_score is not None and v_score is not None:
        overall = max(0.0, min(1.0, 0.70 * t_score + 0.30 * v_score))
        reason = "Same text" if t_score >= 0.995 else "Text + visual"
    elif t_score is not None:
        overall = t_score
        reason = "Same text" if t_score >= 0.995 else "Text only"
    elif v_score is not None:
        overall = v_score
        reason = "Visual only"
    else:
        overall = None
        reason = "Not comparable"

    return CvSimilarity(
        overall=overall,
        text_score=t_score,
        visual_score=v_score,
        identical_bytes=False,
        reason=reason,
    )


def sort_stored_matches(matches: list[StoredCvMatch]) -> list[StoredCvMatch]:
    """Order stored CV matches combining name match score and computed CV similarity."""
    def _key(m: StoredCvMatch) -> tuple:
        if m.similarity is not None and m.similarity.overall is not None:
            combined = 0.5 * m.name_score + 0.5 * m.similarity.overall
        else:
            combined = m.name_score
        return (-combined, -m.name_score, m.path.name.casefold())

    return sorted(matches, key=_key)
