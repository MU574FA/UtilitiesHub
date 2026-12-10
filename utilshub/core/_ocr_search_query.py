"""Query parsing, TF-IDF + character n-gram corpus indexing, and multi-mode similarity search."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ._ocr_search_store import (
    FILE_TYPE_GROUPS,
    CachedDoc,
    band_of,
    normalize_for_search,
    ocr_confusion_fold,
)
from .fuzzy import lev_ratio

try:  # optional fast fuzzy scorer
    from rapidfuzz import fuzz as _rf_fuzz
except ImportError:
    _rf_fuzz = None

SEARCH_MODES: list[tuple[str, str]] = [
    ("smart", "Smart (Auto)"),
    ("fuzzy", "Fuzzy phrase & typos"),
    ("semantic", "Document similarity"),
    ("exact", "Exact / Regex"),
]


def _token_set_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if _rf_fuzz is not None:
        return float(_rf_fuzz.token_set_ratio(a, b)) / 100.0
    sa, sb = set(a.split()), set(b.split())
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    return (2.0 * inter) / (len(sa) + len(sb))


@dataclass
class SearchOptions:
    mode: str = "smart"             # smart | fuzzy | semantic | exact
    threshold: float = 0.60
    ocr_tolerant: bool = True
    ignore_case: bool = True
    match_all_lines: bool = False
    top_k: int = 200
    file_type: str = "all"
    exclude_terms: list[str] = field(default_factory=list)
    context_chars: int = 140


@dataclass
class SearchHit:
    path: str
    name: str
    folder: str
    score: float
    band: str
    query: str
    page: int
    line: int
    matched_text: str
    snippet: str
    hit_count: int
    matching_pages: list[int]
    source_kind: str
    why: str
    highlight_terms: list[str] = field(default_factory=list)
    is_virtual: bool = False


def parse_query_and_excludes(
    raw_query: str,
    extra_excludes: Iterable[str] | None = None,
    strip_minus_tokens: bool = True,
) -> tuple[list[str], list[str]]:
    """Return `(query_lines, exclude_terms)` from raw input + explicit exclude list."""
    excludes: list[str] = []
    for item in extra_excludes or ():
        for tok in re.split(r"[,;\s]+", str(item).strip()):
            tok = tok.lstrip("-").strip()
            if tok:
                excludes.append(tok)

    lines: list[str] = []
    for raw_line in (raw_query or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if strip_minus_tokens:
            kept: list[str] = []
            for tok in line.split():
                if len(tok) > 1 and tok.startswith("-") and not tok.startswith("--"):
                    term = tok[1:].strip()
                    if term:
                        excludes.append(term)
                else:
                    kept.append(tok)
            cleaned = " ".join(kept).strip()
            if cleaned:
                lines.append(cleaned)
        else:
            lines.append(line)

    # deduplicate preserving order
    seen_ex: set[str] = set()
    uniq_ex: list[str] = []
    for ex in excludes:
        k = ex.casefold()
        if k not in seen_ex:
            seen_ex.add(k)
            uniq_ex.append(ex)
    return lines, uniq_ex


def _word_ngrams(words: list[str]) -> Counter[str]:
    counts: Counter[str] = Counter(words)
    for i in range(len(words) - 1):
        counts[f"{words[i]} {words[i + 1]}"] += 1
    return counts


def _char_4grams(norm_text: str) -> Counter[str]:
    compact = f" {norm_text} "
    if len(compact) <= 4:
        return Counter({compact: 1}) if compact.strip() else Counter()
    return Counter(compact[i : i + 4] for i in range(len(compact) - 3))


@dataclass
class _DocVec:
    doc: CachedDoc
    norm: str
    words: list[str]
    word_set: set[str]
    tfidf: dict[str, float]
    tfidf_norm: float
    char_grams: dict[str, float]
    char_norm: float


class CorpusIndex:
    """Precomputed TF-IDF + character n-gram vectors for fast similarity scoring."""

    def __init__(self, docs: Iterable[CachedDoc], ocr_tolerant: bool = True) -> None:
        self.ocr_tolerant = ocr_tolerant
        doc_list = list(docs)
        raw_terms: list[tuple[CachedDoc, str, list[str], Counter[str], Counter[str]]] = []
        df: Counter[str] = Counter()

        for d in doc_list:
            nt = d.norm_text if (ocr_tolerant and d.norm_text) else normalize_for_search(d.text, ocr_tolerant)
            words = nt.split()
            w_counts = _word_ngrams(words)
            c_counts = _char_4grams(nt)
            for term in w_counts:
                df[term] += 1
            raw_terms.append((d, nt, words, w_counts, c_counts))

        n_docs = max(1, len(raw_terms))
        self.idf: dict[str, float] = {t: math.log((n_docs + 1.0) / (c + 1.0)) + 1.0 for t, c in df.items()}
        self.vectors: dict[str, _DocVec] = {}

        for d, nt, words, w_counts, c_counts in raw_terms:
            tfidf = {t: (1.0 + math.log(cnt)) * self.idf.get(t, 1.0) for t, cnt in w_counts.items()}
            t_norm = math.sqrt(sum(v * v for v in tfidf.values()))
            cf = {k: float(v) for k, v in c_counts.items()}
            c_norm = math.sqrt(sum(v * v for v in cf.values()))
            self.vectors[d.norm_path] = _DocVec(d, nt, words, set(words), tfidf, t_norm, cf, c_norm)

    def query_vector(self, text: str) -> tuple[str, list[str], dict[str, float], float, dict[str, float], float]:
        nt = normalize_for_search(text, self.ocr_tolerant)
        words = nt.split()
        w_counts = _word_ngrams(words)
        default_idf = math.log((max(1, len(self.vectors)) + 1.0) / 1.0) + 1.0
        tfidf = {t: (1.0 + math.log(cnt)) * self.idf.get(t, default_idf) for t, cnt in w_counts.items()}
        t_norm = math.sqrt(sum(v * v for v in tfidf.values()))
        c_counts = {k: float(v) for k, v in _char_4grams(nt).items()}
        c_norm = math.sqrt(sum(v * v for v in c_counts.values()))
        return nt, words, tfidf, t_norm, c_counts, c_norm


def _cosine(a: dict[str, float], na: float, b: dict[str, float], nb: float) -> float:
    if na <= 0.0 or nb <= 0.0 or not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(v * b[k] for k, v in a.items() if k in b)
    return max(0.0, min(1.0, dot / (na * nb)))


def _make_snippet(line: str, match_text: str = "", max_chars: int = 140) -> str:
    clean = " ".join(line.split())
    if len(clean) <= max_chars:
        return clean
    if match_text:
        idx = clean.casefold().find(match_text.casefold())
        if idx >= 0:
            half = max(20, (max_chars - len(match_text)) // 2)
            start = max(0, idx - half)
            end = min(len(clean), start + max_chars)
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(clean) else ""
            return prefix + clean[start:end].strip() + suffix
    return clean[: max_chars - 1].rstrip() + "…"


def format_doc_pages(doc: CachedDoc) -> tuple[str, list[tuple[int, int]]]:
    """Format pages with headers and return `(display_text, [(page_num, start_line_1based)])`."""
    pages = doc.page_texts or ([doc.text] if doc.text else [])
    if not pages:
        return "(no text could be read)", [(1, 1)]
    out_lines: list[str] = []
    starts: list[tuple[int, int]] = []
    multi = len(pages) > 1
    for idx, page_txt in enumerate(pages, 1):
        starts.append((idx, len(out_lines) + 1))
        if multi:
            out_lines.append(f"──── page {idx} ────")
        body = page_txt.strip()
        if body:
            out_lines.extend(body.splitlines())
        out_lines.append("")
    return "\n".join(out_lines).rstrip() + "\n", starts


def find_highlight_spans(display_text: str, highlight_terms: Iterable[str], ignore_case: bool = True) -> list[tuple[int, int, int]]:
    """Return sorted non-overlapping `(line_1based, col_start, col_end)` spans for Tk text tagging."""
    terms = [t.strip() for t in highlight_terms if t and len(t.strip()) >= 2]
    if not display_text or not terms:
        return []
    flags = re.IGNORECASE if ignore_case else 0
    ordered = sorted(dict.fromkeys(terms), key=len, reverse=True)
    rx = re.compile("|".join(re.escape(t) for t in ordered), flags)
    spans: list[tuple[int, int, int]] = []
    for lno, line in enumerate(display_text.splitlines(), 1):
        for m in rx.finditer(line):
            if m.start() < m.end():
                spans.append((lno, m.start(), m.end()))
    if spans:
        return spans

    # Fallback: folded-word matching when OCR / Arabic / accent spelling differs from raw text
    folded_terms = {normalize_for_search(t, ocr_tolerant=True) for t in ordered}
    folded_terms.discard("")
    for lno, line in enumerate(display_text.splitlines(), 1):
        for m in re.finditer(r"\S+", line):
            tok_norm = normalize_for_search(m.group(0), ocr_tolerant=True)
            if tok_norm and any(tok_norm == ft or tok_norm in ft.split() for ft in folded_terms):
                spans.append((lno, m.start(), m.end()))
    return spans


def _doc_matches_exclude(doc: CachedDoc, excludes: list[str], ocr_tolerant: bool) -> bool:
    if not excludes:
        return False
    hay_raw = doc.text.casefold()
    hay_norm = f" {doc.norm_text or normalize_for_search(doc.text, ocr_tolerant)} "
    for ex in excludes:
        if ex.casefold() in hay_raw:
            return True
        ex_norm = normalize_for_search(ex, ocr_tolerant)
        if ex_norm and f" {ex_norm} " in hay_norm:
            return True
    return False


def _search_exact(
    docs: list[CachedDoc],
    patterns: list[str],
    opts: SearchOptions,
    query_label: str,
) -> list[SearchHit]:
    flags = (re.I | re.M) if opts.ignore_case else re.M
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for pat in patterns:
        try:
            compiled.append((pat, re.compile(pat, flags)))
        except re.error as exc:
            raise ValueError(f"{pat}: {exc}") from exc

    hits: list[SearchHit] = []
    for doc in docs:
        pages = doc.page_texts or ([doc.text] if doc.text else [])
        per_pat_best: list[tuple[int, int, str, str, int, set[int]]] = []
        matched_terms: list[str] = []
        total_count = 0
        all_pages: set[int] = set()

        for _pat, rx in compiled:
            pat_count = 0
            pat_pages: set[int] = set()
            first_match: tuple[int, int, str, str] | None = None
            for pno, ptext in enumerate(pages, 1):
                lines = ptext.splitlines()
                starts = [0]
                for ln in lines:
                    starts.append(starts[-1] + len(ln) + 1)
                for m in rx.finditer(ptext):
                    if not m.group(0):
                        continue
                    pat_count += 1
                    pat_pages.add(pno)
                    matched_terms.append(m.group(0))
                    if first_match is None:
                        lno = max(0, sum(1 for s in starts[1:] if s <= m.start()))
                        line_txt = lines[lno] if lno < len(lines) else m.group(0)
                        first_match = (pno, lno + 1, m.group(0), line_txt)
            if pat_count > 0 and first_match is not None:
                total_count += pat_count
                all_pages |= pat_pages
                per_pat_best.append((*first_match, pat_count, pat_pages))

        if not per_pat_best:
            continue
        if opts.match_all_lines and len(per_pat_best) < len(compiled):
            continue

        pno, lno, mtext, line_txt, _pc, _pp = per_pat_best[0]
        score = 1.0
        why = f"Exact/regex match ({total_count} hit{'s' if total_count != 1 else ''})"
        hits.append(
            SearchHit(
                path=doc.path,
                name=doc.name,
                folder=doc.folder,
                score=score,
                band=band_of(score),
                query=query_label or ", ".join(patterns),
                page=pno,
                line=lno,
                matched_text=mtext,
                snippet=_make_snippet(line_txt, mtext, opts.context_chars),
                hit_count=total_count,
                matching_pages=sorted(all_pages),
                source_kind=doc.source_label,
                why=why,
                highlight_terms=list(dict.fromkeys(matched_terms))[:20],
                is_virtual=doc.is_virtual,
            )
        )
    return hits


def _query_to_window_score(
    q_words: list[str],
    q_fold_words: list[str],
    norm_q: str,
    fold_q: str,
    norm_win: str,
    ocr_tolerant: bool,
) -> float:
    """Asymmetric similarity from `q_words` to `norm_win` (penalises missing query words)."""
    w_words = norm_win.split()
    if not q_words or not w_words:
        return 0.0
    if norm_win == norm_q:
        return 1.0
    w_fold_words = [ocr_confusion_fold(w) for w in w_words] if ocr_tolerant else w_words

    num = den = 0.0
    for qw, qfw in zip(q_words, q_fold_words):
        best = 0.0
        for ww, wfw in zip(w_words, w_fold_words):
            if ww == qw:
                best = 1.0
                break
            r = lev_ratio(qw, ww)
            if ocr_tolerant:
                r = max(r, 0.95 * lev_ratio(qfw, wfw))
            if r > best:
                best = r
        wlen = max(1, len(qw))
        num += best * wlen
        den += wlen
    cov_score = num / den if den else 0.0
    if len(w_words) > len(q_words):
        cov_score *= (len(q_words) / len(w_words)) ** 0.25
    str_score = lev_ratio(norm_q, norm_win)
    if ocr_tolerant and fold_q:
        fold_win = ocr_confusion_fold(norm_win)
        str_score = max(str_score, 0.95 if fold_win == fold_q else 0.95 * lev_ratio(fold_q, fold_win))
    return max(cov_score, str_score)


def _fuzzy_line_match(
    line: str,
    norm_q: str,
    fold_q: str,
    q_words: list[str],
    threshold: float,
    ocr_tolerant: bool,
) -> tuple[float, str] | None:
    norm_line = normalize_for_search(line, ocr_tolerant=False)
    if not norm_line:
        return None
    if f" {norm_q} " in f" {norm_line} ":
        return 1.0, line.strip()

    q_fold_words = [ocr_confusion_fold(w) for w in q_words] if ocr_tolerant else q_words
    words = line.split()
    k = max(1, len(q_words))
    best_score = 0.0
    best_text = ""

    for size in sorted({max(1, k - 1), k, k + 1}):
        if size > len(words):
            continue
        for i in range(0, len(words) - size + 1):
            raw_win = " ".join(words[i : i + size])
            norm_win = normalize_for_search(raw_win, ocr_tolerant=False)
            if not norm_win:
                continue
            s = _query_to_window_score(q_words, q_fold_words, norm_q, fold_q, norm_win, ocr_tolerant)
            if s >= threshold and s > best_score:
                best_score = s
                best_text = raw_win

    return (best_score, best_text) if best_score >= threshold else None


def _fuzzy_page_scattered(
    page_text: str,
    q_words: list[str],
    threshold: float,
    ocr_tolerant: bool,
) -> tuple[float, int, str, str] | None:
    if len(q_words) < 2:
        return None
    lines = page_text.splitlines()
    page_tokens: list[tuple[str, str, int, str]] = []
    for lno, line in enumerate(lines, 1):
        for w in line.split():
            nw = normalize_for_search(w, ocr_tolerant=False)
            if nw:
                page_tokens.append((nw, ocr_confusion_fold(nw) if ocr_tolerant else nw, lno, line))
    if not page_tokens:
        return None

    matched_scores: list[float] = []
    matched_lines: list[tuple[int, str, str]] = []
    for qw in q_words:
        fq = ocr_confusion_fold(qw) if ocr_tolerant else qw
        best_w = 0.0
        best_info: tuple[int, str, str] | None = None
        for nw, fnw, lno, line in page_tokens:
            if nw == qw:
                best_w = 1.0
                best_info = (lno, line, qw)
                break
            r = lev_ratio(qw, nw)
            if ocr_tolerant:
                r = max(r, 0.95 * lev_ratio(fq, fnw))
            if r > best_w:
                best_w = r
                best_info = (lno, line, nw)
        if best_w >= max(0.75, threshold):
            matched_scores.append(best_w)
            if best_info is not None:
                matched_lines.append(best_info)

    if len(matched_scores) < len(q_words):
        return None
    score = min(1.0, 0.90 * (sum(matched_scores) / len(q_words)))
    if score < threshold:
        return None
    lno, line, _ = matched_lines[0]
    return score, lno, " ".join(q_words), line


def _search_fuzzy(
    docs: list[CachedDoc],
    terms: list[str],
    opts: SearchOptions,
    query_label: str,
) -> list[SearchHit]:
    prepped: list[tuple[str, str, str, list[str]]] = []
    for t in terms:
        nt = normalize_for_search(t, opts.ocr_tolerant)
        if nt:
            prepped.append((t, nt, ocr_confusion_fold(nt) if opts.ocr_tolerant else nt, nt.split()))
    if not prepped:
        return []

    hits: list[SearchHit] = []
    for doc in docs:
        pages = doc.page_texts or ([doc.text] if doc.text else [])
        per_term_best: list[tuple[float, int, int, str, str]] = []
        matched_words: list[str] = []
        all_pages: set[int] = set()
        total_hits = 0

        for _raw_t, norm_q, fold_q, q_words in prepped:
            best_for_term: tuple[float, int, int, str, str] | None = None
            term_hits = 0
            for pno, page_txt in enumerate(pages, 1):
                page_matched = False
                for lno, line in enumerate(page_txt.splitlines(), 1):
                    res = _fuzzy_line_match(line, norm_q, fold_q, q_words, opts.threshold, opts.ocr_tolerant)
                    if res is not None:
                        s, mtxt = res
                        term_hits += 1
                        page_matched = True
                        all_pages.add(pno)
                        matched_words.append(mtxt)
                        if best_for_term is None or s > best_for_term[0]:
                            best_for_term = (s, pno, lno, mtxt, line)
                if not page_matched:
                    scat = _fuzzy_page_scattered(page_txt, q_words, opts.threshold, opts.ocr_tolerant)
                    if scat is not None:
                        s, lno, mtxt, line = scat
                        term_hits += 1
                        all_pages.add(pno)
                        matched_words.extend(q_words)
                        if best_for_term is None or s > best_for_term[0]:
                            best_for_term = (s, pno, lno, mtxt, line)
            if best_for_term is not None:
                total_hits += term_hits
                per_term_best.append(best_for_term)

        if not per_term_best:
            continue
        if opts.match_all_lines and len(per_term_best) < len(prepped):
            continue

        per_term_best.sort(key=lambda x: -x[0])
        best_s, pno, lno, mtxt, line_txt = per_term_best[0]
        score = (sum(x[0] for x in per_term_best) / len(per_term_best)) if opts.match_all_lines else best_s
        why = f"Fuzzy match ({best_s:.0%}, {total_hits} hit{'s' if total_hits != 1 else ''})"
        hits.append(
            SearchHit(
                path=doc.path,
                name=doc.name,
                folder=doc.folder,
                score=score,
                band=band_of(score),
                query=query_label or ", ".join(terms),
                page=pno,
                line=lno,
                matched_text=mtxt,
                snippet=_make_snippet(line_txt, mtxt, opts.context_chars),
                hit_count=total_hits,
                matching_pages=sorted(all_pages),
                source_kind=doc.source_label,
                why=why,
                highlight_terms=list(dict.fromkeys(matched_words + terms))[:25],
                is_virtual=doc.is_virtual,
            )
        )
    return hits


def _passage_score(
    q_words: list[str],
    q_norm: str,
    q_set: set[str],
    q_weights: dict[str, float],
    page_text: str,
    ocr_tolerant: bool,
) -> tuple[float, int, str, list[str]]:
    """Best similarity between query and ~100-word sliding passages on one page."""
    p_norm = normalize_for_search(page_text, ocr_tolerant)
    p_words = p_norm.split()
    if not p_words or not q_words:
        return 0.0, 1, "", []

    q_total_w = sum(q_weights.get(w, 1.0) for w in q_set) or 1.0
    win_len = max(40, min(140, len(q_words) * 2))
    step = max(25, win_len // 2)

    if len(p_words) <= win_len:
        passages = [p_words]
    else:
        passages = [p_words[i : i + win_len] for i in range(0, len(p_words), step)]

    best_pass_score = 0.0
    best_overlap_terms: list[str] = []

    for chunk in passages:
        c_set = set(chunk)
        covered = 0.0
        hits_here: list[str] = []
        for qw in q_set:
            if qw in c_set:
                covered += q_weights.get(qw, 1.0)
                hits_here.append(qw)
            elif ocr_tolerant and len(qw) >= 5:
                best_tok = max((lev_ratio(qw, cw) for cw in c_set if abs(len(cw) - len(qw)) <= 2), default=0.0)
                if best_tok >= 0.82:
                    covered += q_weights.get(qw, 1.0) * best_tok
                    hits_here.append(qw)
        cov_ratio = covered / q_total_w
        tsr = _token_set_ratio(q_norm, " ".join(chunk)) if len(q_words) <= 60 else cov_ratio
        s = 0.65 * cov_ratio + 0.35 * tsr
        if s > best_pass_score:
            best_pass_score = s
            best_overlap_terms = hits_here

    # Pick the most relevant single line on this page for snippet & line number
    best_lno = 1
    best_line = ""
    best_line_score = -1.0
    for lno, line in enumerate(page_text.splitlines(), 1):
        ln_words = set(normalize_for_search(line, ocr_tolerant).split())
        if not ln_words:
            continue
        overlap = sum(q_weights.get(w, 1.0) for w in (q_set & ln_words))
        if ocr_tolerant and overlap == 0:
            for qw in q_set:
                if len(qw) >= 5 and any(lev_ratio(qw, lw) >= 0.82 for lw in ln_words):
                    overlap += 0.8 * q_weights.get(qw, 1.0)
        if overlap > best_line_score:
            best_line_score = overlap
            best_lno = lno
            best_line = line

    if not best_line:
        first_nonempty = next(((i, l) for i, l in enumerate(page_text.splitlines(), 1) if l.strip()), (1, ""))
        best_lno, best_line = first_nonempty

    return best_pass_score, best_lno, best_line, best_overlap_terms


def _search_semantic(
    docs: list[CachedDoc],
    query_text: str,
    opts: SearchOptions,
    query_label: str,
    index: CorpusIndex | None = None,
    boost_verbatim: bool = False,
) -> list[SearchHit]:
    idx = index or CorpusIndex(docs, opts.ocr_tolerant)
    q_norm, q_words, q_tfidf, q_tnorm, q_cgrams, q_cnorm = idx.query_vector(query_text)
    if not q_words:
        return []
    q_set = set(q_words)
    q_fold = ocr_confusion_fold(q_norm) if opts.ocr_tolerant else ""
    q_weights = {w: idx.idf.get(w, 1.5) for w in q_set}

    hits: list[SearchHit] = []
    for doc in docs:
        vec = idx.vectors.get(doc.norm_path)
        if vec is None:
            continue
        if q_norm == vec.norm:
            score = 1.0
            w_tfidf = w_char = w_pass = 1.0
            pages = doc.page_texts or ([doc.text] if doc.text else [])
            best_pno = 1
            best_lno = 1
            best_line = next((l for l in (pages[0].splitlines() if pages else []) if l.strip()), "")
            best_terms = sorted(q_set, key=lambda w: -q_weights.get(w, 1.0))[:12]
            matching_pages = list(range(1, len(pages) + 1)) or [1]
        else:
            w_tfidf = _cosine(q_tfidf, q_tnorm, vec.tfidf, vec.tfidf_norm)
            w_char = _cosine(q_cgrams, q_cnorm, vec.char_grams, vec.char_norm)
            pages = doc.page_texts or ([doc.text] if doc.text else [])
            best_pno = 1
            best_lno = 1
            best_line = ""
            best_terms = []
            w_pass = 0.0
            matching_pages = []
            for pno, ptext in enumerate(pages, 1):
                ps, lno, line, oterms = _passage_score(q_words, q_norm, q_set, q_weights, ptext, opts.ocr_tolerant)
                if ps >= max(0.35, opts.threshold * 0.7):
                    matching_pages.append(pno)
                if ps > w_pass:
                    w_pass, best_pno, best_lno, best_line, best_terms = ps, pno, lno, line, oterms

            blended = 0.45 * w_tfidf + 0.35 * w_char + 0.20 * w_pass
            passage_boost = (0.85 if len(q_words) <= 40 else 0.72) * w_pass
            score = min(1.0, max(blended, passage_boost))

            if boost_verbatim and q_norm:
                if f" {q_norm} " in f" {vec.norm} ":
                    score = max(score, 0.94)
                elif q_fold and f" {q_fold} " in f" {ocr_confusion_fold(vec.norm)} ":
                    score = max(score, 0.92)

        if score < opts.threshold:
            continue

        top_terms = sorted(set(best_terms) | (q_set & vec.word_set), key=lambda w: -q_weights.get(w, 1.0))[:15]
        why = f"Text {w_tfidf:.0%} • Char {w_char:.0%} • Passage {w_pass:.0%}"
        hits.append(
            SearchHit(
                path=doc.path,
                name=doc.name,
                folder=doc.folder,
                score=score,
                band=band_of(score),
                query=query_label or (query_text.strip().splitlines()[0][:60] if query_text.strip() else ""),
                page=best_pno,
                line=best_lno,
                matched_text=", ".join(top_terms[:5]),
                snippet=_make_snippet(best_line or doc.text[:200], top_terms[0] if top_terms else "", opts.context_chars),
                hit_count=max(1, len(matching_pages)),
                matching_pages=matching_pages or [best_pno],
                source_kind=doc.source_label,
                why=why,
                highlight_terms=top_terms,
                is_virtual=doc.is_virtual,
            )
        )
    return hits


def _filter_corpus(
    docs: Iterable[CachedDoc],
    file_type: str,
    exclude_terms: list[str],
    ocr_tolerant: bool,
    exclude_norm_path: str = "",
) -> list[CachedDoc]:
    allowed = FILE_TYPE_GROUPS.get(file_type)
    out: list[CachedDoc] = []
    for d in docs:
        if exclude_norm_path and d.norm_path == exclude_norm_path:
            continue
        if not d.text.strip():
            continue
        if allowed is not None:
            if d.is_virtual or Path(d.path).suffix.lower() not in allowed:
                continue
        if _doc_matches_exclude(d, exclude_terms, ocr_tolerant):
            continue
        out.append(d)
    return out


def search_documents(
    docs: Iterable[CachedDoc],
    query: str,
    opts: SearchOptions | None = None,
    query_label: str = "",
    index: CorpusIndex | None = None,
    exclude_norm_path: str = "",
) -> list[SearchHit]:
    """Search `docs` using `opts.mode` (`smart | fuzzy | semantic | exact`)."""
    opts = opts or SearchOptions()
    strip_minus = opts.mode != "exact"
    lines, excludes = parse_query_and_excludes(query, opts.exclude_terms, strip_minus_tokens=strip_minus)
    if not lines:
        return []

    filtered = _filter_corpus(docs, opts.file_type, excludes, opts.ocr_tolerant, exclude_norm_path)
    if not filtered:
        return []

    mode = opts.mode
    if mode == "smart":
        if all(len(normalize_for_search(ln, opts.ocr_tolerant).split()) <= 6 for ln in lines):
            hits = _search_fuzzy(filtered, lines, opts, query_label)
        else:
            hits = _search_semantic(filtered, "\n".join(lines), opts, query_label, index=index, boost_verbatim=True)
    elif mode == "exact":
        hits = _search_exact(filtered, lines, opts, query_label)
    elif mode == "fuzzy":
        hits = _search_fuzzy(filtered, lines, opts, query_label)
    else:
        hits = _search_semantic(filtered, "\n".join(lines), opts, query_label, index=index, boost_verbatim=False)

    hits.sort(key=lambda h: (-h.score, -h.hit_count, h.name.lower()))
    return hits[: opts.top_k] if opts.top_k > 0 else hits


def search_by_documents(
    corpus_docs: Iterable[CachedDoc],
    query_docs: Iterable[CachedDoc],
    opts: SearchOptions | None = None,
    exclude_self: bool = True,
) -> list[SearchHit]:
    """Compare each document in `query_docs` against `corpus_docs` with one shared CorpusIndex."""
    opts = opts or SearchOptions()
    corpus_list = list(corpus_docs)
    idx = CorpusIndex(corpus_list, opts.ocr_tolerant)
    all_hits: list[SearchHit] = []
    for qdoc in query_docs:
        if not qdoc.text.strip():
            continue
        q_opts = opts
        if opts.mode == "smart" and qdoc.word_count > 6:
            q_opts = SearchOptions(
                mode="semantic",
                threshold=opts.threshold,
                ocr_tolerant=opts.ocr_tolerant,
                ignore_case=opts.ignore_case,
                match_all_lines=opts.match_all_lines,
                top_k=opts.top_k,
                file_type=opts.file_type,
                exclude_terms=list(opts.exclude_terms),
                context_chars=opts.context_chars,
            )
        hits = search_documents(
            corpus_list,
            qdoc.text,
            q_opts,
            query_label=qdoc.name,
            index=idx,
            exclude_norm_path=qdoc.norm_path if exclude_self else "",
        )
        all_hits.extend(hits)
    all_hits.sort(key=lambda h: (-h.score, h.query.lower(), h.name.lower()))
    return all_hits[: opts.top_k] if opts.top_k > 0 else all_hits
