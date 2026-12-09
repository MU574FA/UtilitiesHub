"""Document types ("requirements") and checks - the brain of DocPacker.

A `DocType` describes one document you expect in a package (passport, bank letter ...):
  signals  - rules that recognise it (toggle each, set necessity + weight)
  checks   - things to verify once a file is assigned (each with a necessity level)

Statuses of a check:  ok | fail | warn | info | skip | manual | manual_ok
Recognition and some checks can use the local AI (core/aidocs.py): `DocType.use_ai` / `ai_hint` feed the AI's
recognition, the "AI question" check type asks the model a yes/no question, and the name checks honour `ai.names_mode`.
With AI off everything behaves exactly as before.

A check's *level* decides how a miss is reported:
  required -> fail,  recommended -> warn,  optional -> info  (info never blocks a package)
"""
from __future__ import annotations

import datetime as dt
import difflib
import logging
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable

from .dates import add_months, find_dates, fmt_date
from .fuzzy import FuzzyIndex
from .imaging import open_rgb
from .mrz import extract_surname, parse_mrz, passport_expiry_date
from .readers import DocInfo
from .rules import LEVEL_STATUS, Rule, evaluate_rule, parse_keywords
from .textutil import arabic_fold, fold_accents, norm_ascii

_log = logging.getLogger(__name__)

LEVEL_TO_STATUS = LEVEL_STATUS        # required->fail recommended->warn optional->info


# --------------------------------------------------------------------------- data
@dataclass
class Check:
    label: str = ""
    type: str = "regex"
    arg: str = ""
    level: str = "required"
    enabled: bool = True
    compact: bool = False
    ignore_case: bool = True
    use_image: bool = False          # AI question: let the model look at the first page's picture (signature, stamp ...)

    @classmethod
    def from_dict(cls, data: dict) -> "Check":
        known = {f.name for f in fields(cls)}
        d = {k: v for k, v in (data or {}).items() if k in known}
        # old config used level "fail"/"warn"
        d["level"] = {"fail": "required", "warn": "recommended", "info": "optional"}.get(d.get("level"), d.get("level", "required"))
        return cls(**d)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def status_if_failed(self) -> str:
        return LEVEL_TO_STATUS.get(self.level, "fail")


@dataclass
class DocType:
    id: str = ""
    name: str = ""
    enabled: bool = True
    required: bool = True
    kinds: list[str] = field(default_factory=lambda: ["pdf", "image"])
    min_score: float = 0.35          # how confident the match must be (strictness)
    min_signals: float = 1.0         # signal weight that counts as "fully recognised"
    low_text_bonus: bool = False     # image with almost no text (a photo) gets a bonus
    signals: list[Rule] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    note: str = ""
    use_ai: bool = True              # may the AI assign files / pages to this type (when AI recognition is on)?
    ai_hint: str = ""                # plain-words description for the AI, e.g. "letter from a bank confirming an IBAN"

    @classmethod
    def from_dict(cls, data: dict) -> "DocType":
        if "any" in data or "regex" in data or "hints" in data:             # DocPacker v1-3 format
            return from_legacy(data)
        d = {k: v for k, v in data.items() if k in {f.name for f in fields(cls)} - {"signals", "checks"}}
        dt_ = cls(**d)
        dt_.signals = [Rule.from_dict(x) for x in data.get("signals", [])]
        dt_.checks = [Check.from_dict(x) for x in data.get("checks", [])]
        if not dt_.id:
            dt_.id = re.sub(r"\W+", "_", dt_.name.lower()).strip("_") or "doc"
        return dt_

    def to_dict(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if k not in ("signals", "checks")}
        d["signals"] = [r.to_dict() for r in self.signals]
        d["checks"] = [c.to_dict() for c in self.checks]
        return d


def from_legacy(old: dict) -> DocType:
    """Convert a DocPacker 1.x requirement dict into the rule-based model."""
    signals: list[Rule] = []
    if old.get("any"):
        signals.append(Rule("Keywords", "keyword", ", ".join(old["any"]), level="recommended", match="contains",
                            compact=False))
    for i, rx in enumerate(old.get("regex") or []):
        signals.append(Rule(f"Pattern {i + 1}", "regex", rx, level="recommended", ignore_case=False))
    for w in old.get("all") or []:
        signals.append(Rule(w, "keyword", w, level="required", match="contains"))
    if old.get("hints"):
        signals.append(Rule("File name hints", "keyword", ", ".join(old["hints"]), level="recommended",
                            scope="filename", match="prefix", weight=0.4))
    checks = []
    for c in old.get("checks") or []:
        checks.append(Check.from_dict(c))
    return DocType(old.get("id") or re.sub(r"\W+", "_", old.get("name", "doc").lower()), old.get("name", ""),
                   old.get("enabled", True), old.get("required", True), list(old.get("kinds") or ["pdf", "image"]),
                   float(old.get("min_score", 0.35)), float(old.get("any_min", 1)),
                   bool(old.get("low_text_bonus", False)), signals, checks)


# --------------------------------------------------------------------------- scoring
_WORD_RE = re.compile(r"[A-Za-z\u0600-\u06FF]{3,}")
_SHORT_STEM_WORDS = frozenset({
    "bank", "date", "name", "page", "card", "cert", "visa", "form", "test", "copy", "scan", "sign", "work", "file",
})
_PASSPORT_REF_RE = re.compile(r"\bpassport\s*(?:no\.?|num(?:ber)?|#|id)\b", re.I)
_PASSPORT_WORD_RE = re.compile(r"\bpassport\b", re.I)
_PASSPORT_EXTRA_RE = re.compile(r"\b(?:date of expiry|date of issue|place of birth|issuing authority)\b|جواز\s*سفر", re.I)
_IBAN_COMPACT_RE = re.compile(r"(?<![A-Z0-9])[A-Z]{2}\d{2}[A-Z0-9]{11,30}(?![A-Z0-9])")
_BANK_ACCT_RE = re.compile(r"\b(?:a/c|acct\.?|account)\s*(?:no\.?|num(?:ber)?|#)\b", re.I)
_BANK_GROUPS: list[tuple[str, re.Pattern]] = [
    ("SWIFT/BIC", re.compile(r"\b(?:swift|bic)\b", re.I)),
    ("branch/routing", re.compile(r"\b(?:branch\s*(?:code|name)?|sort\s*code|routing\s*(?:no|number)|ifsc|aba)\b", re.I)),
    ("account details", re.compile(r"\b(?:account\s*(?:holder|title|name|details|summary|confirmation)|beneficiary)\b", re.I)),
    ("bank account", re.compile(r"\b(?:current\s+account|savings?\s+account|salary\s+account|checking\s+account|bank\s+(?:confirmation|statement|letter|certificate|account))\b", re.I)),
    ("Arabic bank term", re.compile(r"(?:ايبان|حساب\s*بنكي|كشف\s*حساب|مصرف|سويفت)")),
]
_MEDICAL_GROUPS: list[tuple[str, re.Pattern]] = [
    ("IGRA/TB", re.compile(r"\b(?:igra|quantiferon|qft|t[\- ]?spot|interferon[\- ]?gamma|tuberculosis|mantoux)\b", re.I)),
    ("HIV", re.compile(r"\b(?:anti[\- ]?hiv|hiv(?:[\- ]?[12])?)\b", re.I)),
    ("HCV", re.compile(r"\b(?:anti[\- ]?hcv|hcv|hepatitis\s*c)\b", re.I)),
    ("HBsAg", re.compile(r"\b(?:hbs\s*ag|hepatitis\s*b)\b", re.I)),
    ("lab/clinical", re.compile(
        r"\b(?:vdrl|rpr|syphilis|malaria|chest\s*x[\- ]?ray|serology|ha?ematology|biochemistry|pathology|"
        r"urinalysis|non[\- ]?reactive|reference\s*range|medically\s*fit|fit\s*for\s*(?:work|employment|duty)|"
        r"diagnostic\s*(?:cent(?:er|re)|lab)|clinical\s*lab|medical\s*(?:exam(?:ination)?|certificate|fitness|check[\- ]?up))\b",
        re.I,
    )),
    ("Arabic medical", re.compile(r"(?:تقرير\s*طبي|فحص\s*طبي|مختبر|لائق\s*طبيا|التهاب\s*الكبد)")),
]
_FACE_CACHE: dict[tuple[str, str], int | None] = {}
_FACE_CACHE_MAX = 200


def text_stats(text: str) -> tuple[int, int]:
    """Return (word_count, char_count) of real alphabetic/Arabic words (ignoring OCR symbol noise)."""
    words = _WORD_RE.findall(text or "")
    return len(words), sum(len(w) for w in words)


def _ocr_clean_letters(text: str) -> str:
    """Fix digits embedded inside alphabetic words (e.g. PASSP0RT -> PASSPORT, MED1CAL -> MEDICAL)."""
    if not text:
        return ""
    out = re.sub(r"(?<=[A-Za-z])0(?=[A-Za-z])", "o", text)
    out = re.sub(r"(?<=[A-Za-z])1(?=[A-Za-z])", "i", out)
    out = re.sub(r"(?<=[A-Za-z])5(?=[A-Za-z])", "s", out)
    return re.sub(r"(?<=[A-Za-z])8(?=[A-Za-z])", "b", out)


def _detect_photo_face(info: DocInfo) -> int | None:
    """Fast cached OpenCV frontal-face count for image files, or None when unavailable."""
    if info.kind != "image":
        return None
    if not info.img_bytes and not (info.path and Path(info.path).is_file()):
        return None
    cache_key = (info.path, info.hash) if info.hash else None
    if cache_key is not None and cache_key in _FACE_CACHE:
        return _FACE_CACHE[cache_key]
    count: int | None = None
    try:
        import cv2
        import numpy as np
    except ImportError:
        cv2 = None
        np = None
    if cv2 is not None and np is not None:
        cascade_cls = getattr(cv2, "CascadeClassifier", None)
        cv2_data = getattr(cv2, "data", None)
        haarcascades = getattr(cv2_data, "haarcascades", None)
        if cascade_cls is None or not haarcascades:
            return None
        try:
            src = info.img_bytes or info.path
            img = open_rgb(src)
            img.thumbnail((500, 500))
            gray = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2GRAY)
            cc = cascade_cls(haarcascades + "haarcascade_frontalface_default.xml")
            count = len(cc.detectMultiScale(gray, 1.1, 5, minSize=(30, 30)))
        except (OSError, ValueError, RuntimeError, AttributeError, cv2.error):
            _log.debug("Face detection failed for %s", info.path, exc_info=True)
            count = None
    if cache_key is not None:
        if len(_FACE_CACHE) >= _FACE_CACHE_MAX:
            _FACE_CACHE.pop(next(iter(_FACE_CACHE)))
        _FACE_CACHE[cache_key] = count
    return count


def _short_contains_hit(variants: list[str], text: str, ignore_case: bool) -> bool:
    """Guard short (<=4 char) alphabetic tokens inside 'contains' rules against interior substring false positives."""
    flags = re.I if ignore_case else 0
    for v in variants:
        vs = v.strip()
        if not vs:
            continue
        if len(vs) <= 4 and vs.isalpha():
            pat = rf"(?<![A-Za-z]){re.escape(vs)}" + ("" if vs.lower() in _SHORT_STEM_WORDS else r"(?![A-Za-z])")
            if re.search(pat, text, flags):
                return True
        else:
            if re.search(re.escape(vs), text, flags):
                return True
    return False


@dataclass
class ScoreDetail:
    score: float = 0.0
    raw: float = 0.0
    text_hits: float = 0.0
    strong_hits: float = 0.0
    reasons: list[str] = field(default_factory=list)


def _score_keyword_rule(
    dtype_id: str,
    rule: Rule,
    res,
    text: str,
    threshold: float,
    index: FuzzyIndex | None,
    cache: dict[str, Any],
) -> tuple[bool, float, list[str]]:
    """Score one keyword rule (exact + OCR-letter recovery). Returns `(passed_gate, points, reasons)`."""
    mult = 0.5 if rule.level == "optional" else 1.0
    parsed = parse_keywords(rule.pattern)
    by_canon = {canon: variants for canon, variants in parsed}
    matched_exact: list[str] = []
    for canon in res.values:
        variants = by_canon.get(canon, [canon])
        if rule.match == "contains" and not rule.compact:
            if not _short_contains_hit(variants, text, rule.ignore_case):
                fuzzy_cut = (rule.fuzzy_level / 100) if rule.fuzzy_level else threshold
                if not (rule.fuzzy and index is not None and any(len(v.strip()) >= 5 and index.find(v, fuzzy_cut) for v in variants)):
                    continue
        matched_exact.append(canon)

    matched_ocr: list[str] = []
    if rule.level != "required" and not rule.compact and text.strip():
        matched_lower = {c.lower() for c in matched_exact}
        for canon, variants in parsed:
            if canon.lower() in matched_lower:
                continue
            long_vars = [v for v in variants if len(v.strip()) >= 5]
            if not long_vars:
                continue
            if "ocr_cleaned" not in cache:
                cache["ocr_cleaned"] = _ocr_clean_letters(text)
            cleaned_rule = Rule(
                label=rule.label, kind="keyword", pattern=", ".join(long_vars),
                enabled=True, level=rule.level, weight=rule.weight,
                ignore_case=rule.ignore_case, match=rule.match, fuzzy=False,
                compact=False, scope="text", multiple=True,
            )
            if evaluate_rule(cleaned_rule, cache["ocr_cleaned"], "", threshold).hit:
                matched_ocr.append(canon)
                continue
            if index is not None and any(index.find(v, max(threshold, 0.85)) for v in long_vars):
                matched_ocr.append(canon)

    if rule.level == "required" and not matched_exact:
        return False, 0.0, []

    points = 0.0
    reasons: list[str] = []
    for canon in matched_exact:
        factor = 1.0
        if dtype_id == "passport" and canon.lower() == "passport":
            if "has_mrz" not in cache:
                cache["has_mrz"] = bool(parse_mrz(text))
            if not cache["has_mrz"] and _PASSPORT_REF_RE.search(text):
                stripped = _PASSPORT_REF_RE.sub(" ", text)
                if not _PASSPORT_WORD_RE.search(stripped):
                    factor = 0.35
        points += rule.weight * mult * factor
        reasons.append(canon)
    for canon in matched_ocr:
        points += 0.75 * rule.weight * mult
        reasons.append(f"{canon} (OCR)")
    return True, points, reasons


def _score_text_rules(
    dtype: DocType,
    text_rules: list[Rule],
    text: str,
    threshold: float,
    index: FuzzyIndex | None,
) -> tuple[bool, float, float, list[str]]:
    """Evaluate text-scoped regex and keyword rules. Returns `(passed, text_total, strong_hits, reasons)`."""
    text_total = 0.0
    strong_hits = 0.0
    reasons: list[str] = []
    cache: dict[str, Any] = {}

    for rule in text_rules:
        res = evaluate_rule(rule, text, "", threshold, index)
        if res.error:
            continue
        if rule.kind != "keyword":
            mult = 0.5 if rule.level == "optional" else 1.0
            if res.hit:
                text_total += rule.weight * mult
                strong_hits += rule.weight
                reasons.append(rule.display_name())
            elif rule.level == "required":
                return False, 0.0, 0.0, []
            continue

        passed, pts, kw_reasons = _score_keyword_rule(dtype.id, rule, res, text, threshold, index, cache)
        if not passed:
            return False, 0.0, 0.0, []
        text_total += pts
        reasons.extend(kw_reasons)

    return True, text_total, strong_hits, reasons


def _score_filename_rules(
    name_rules: list[Rule],
    filename: str,
    threshold: float,
) -> tuple[bool, float, bool, list[str]]:
    """Evaluate filename-scoped rules. Returns `(passed, delta, hit_any, reasons)`."""
    delta = 0.0
    hit_any = False
    reasons: list[str] = []
    for rule in name_rules:
        res = evaluate_rule(rule, "", filename, threshold)
        if res.hit:
            hit_any = True
            delta += rule.weight * (0.5 if rule.level == "optional" else 1.0)
            reasons.append(f"filename: {', '.join(res.values[:2])}")
        elif rule.level == "required":
            return False, 0.0, False, []
    return True, delta, hit_any, reasons


def _score_passport_heuristics(
    info: DocInfo,
    text: str,
    folded: str,
    name_hit_any: bool,
    detail: ScoreDetail,
) -> None:
    mz = parse_mrz(text)
    if mz and mz["has_line2"] and mz["ok"]:
        detail.strong_hits += 3.0
        detail.raw += 3.0
        detail.text_hits += 3.0
        detail.score += 0.95
        detail.reasons.append("valid MRZ")
    elif mz and mz["has_line2"]:
        detail.strong_hits += 2.0
        detail.raw += 2.0
        detail.text_hits += 2.0
        detail.score += 0.75
        detail.reasons.append("MRZ detected")
    elif mz:
        detail.strong_hits += 1.2
        detail.raw += 1.5
        detail.text_hits += 1.5
        detail.score += 0.55
        detail.reasons.append("MRZ line 1")
    extra_hits = len({m.group(0).lower() for m in _PASSPORT_EXTRA_RE.finditer(folded)})
    if extra_hits and (detail.text_hits > 0 or name_hit_any):
        detail.raw += 0.35 * extra_hits
        detail.text_hits += 0.35 * extra_hits
        detail.score += 0.15 * min(2, extra_hits)
        detail.reasons.append("passport fields")
    if not mz and info.pages >= 4 and not name_hit_any:
        detail.score *= 0.6
        detail.raw *= 0.6


def _score_bank_heuristics(text: str, folded: str, detail: ScoreDetail) -> None:
    line_compact = "\n".join(re.sub(r"[ \t]+", "", ln) for ln in text.upper().splitlines())
    iban_hit = any(sum(c.isdigit() for c in m.group(0)[4:]) >= 4 for m in _IBAN_COMPACT_RE.finditer(line_compact))
    if iban_hit:
        detail.strong_hits += 2.0
        detail.raw += 2.0
        detail.text_hits += 2.0
        detail.score += 0.55
        detail.reasons.append("IBAN pattern")
    if _BANK_ACCT_RE.search(text):
        detail.strong_hits += 1.0
        detail.raw += 1.0
        detail.text_hits += 1.0
        detail.score += 0.35
        detail.reasons.append("account no.")
    for label, rx in _BANK_GROUPS:
        if rx.search(folded):
            detail.strong_hits += 0.5
            detail.raw += 0.8
            detail.text_hits += 0.8
            detail.score += 0.25
            detail.reasons.append(label)


def _score_medical_heuristics(folded: str, detail: ScoreDetail) -> None:
    for label, rx in _MEDICAL_GROUPS:
        if rx.search(folded):
            detail.strong_hits += 1.0
            detail.raw += 1.2
            detail.text_hits += 1.2
            detail.score += 0.40
            detail.reasons.append(label)


def _score_low_text_photo(info: DocInfo, text: str, detail: ScoreDetail) -> None:
    real_words, real_chars = text_stats(text)
    if real_words <= 10 and real_chars < 60:
        detail.score += 0.50
        detail.raw += 0.50
        detail.reasons.append("photo (low text)")
        if info.w > 0 and info.h > 0:
            ratio = info.w / info.h
            if 0.5 <= ratio <= 1.15:
                detail.score += 0.10
                detail.raw += 0.20
            elif ratio > 2.2 or (info.h / info.w) > 2.5:
                detail.score -= 0.15
                detail.raw -= 0.15
        faces = _detect_photo_face(info)
        if faces == 1:
            detail.score += 0.25
            detail.raw += 1.0
            detail.strong_hits += 1.5
            detail.reasons.append("face detected")
    elif detail.text_hits == 0 and (real_words >= 20 or real_chars >= 120):
        detail.score *= 0.25
        detail.raw *= 0.25


def _dedupe_reasons(reasons: list[str]) -> list[str]:
    dedup: list[str] = []
    seen: set[str] = set()
    ordered = [r for r in reasons if not r.endswith(" (OCR)")] + [r for r in reasons if r.endswith(" (OCR)")]
    for r in ordered:
        rl = r.lower()
        if rl not in seen:
            seen.add(rl)
            dedup.append(r)
        if len(dedup) >= 5:
            break
    return dedup


def explain_doctype(dtype: DocType, info: DocInfo, filename: str = "", threshold: float = 0.8,
                    index: FuzzyIndex | None = None) -> ScoreDetail:
    """Score `info` against `dtype` and explain why (score, raw weight, strong hits, reasons)."""
    if dtype.kinds and info.kind not in dtype.kinds:
        return ScoreDetail()
    text = info.text or ""
    text_rules = [r for r in dtype.signals if r.enabled and r.scope == "text"]
    name_rules = [r for r in dtype.signals if r.enabled and r.scope == "filename"]
    if index is None and text.strip() and any(r.kind == "keyword" for r in text_rules):
        index = FuzzyIndex(text)

    ok_text, text_total, strong_hits, reasons = _score_text_rules(dtype, text_rules, text, threshold, index)
    if not ok_text:
        return ScoreDetail()

    sc = min(1.0, text_total / max(0.01, dtype.min_signals)) if text_rules else 0.0
    ok_name, name_delta, name_hit_any, name_reasons = _score_filename_rules(name_rules, filename, threshold)
    if not ok_name:
        return ScoreDetail()

    detail = ScoreDetail(
        score=sc + name_delta,
        raw=text_total + name_delta,
        text_hits=text_total,
        strong_hits=strong_hits,
        reasons=reasons + name_reasons,
    )

    if text.strip():
        folded = arabic_fold(fold_accents(text))
        if dtype.id == "passport":
            _score_passport_heuristics(info, text, folded, name_hit_any, detail)
        elif dtype.id == "bank":
            _score_bank_heuristics(text, folded, detail)
        elif dtype.id == "medical":
            _score_medical_heuristics(folded, detail)

    if dtype.low_text_bonus and info.kind == "image":
        _score_low_text_photo(info, text, detail)

    detail.score = max(0.0, min(1.0, detail.score))
    detail.reasons = _dedupe_reasons(detail.reasons)
    return detail


def score_doctype(dtype: DocType, info: DocInfo, filename: str = "", threshold: float = 0.8,
                  index: FuzzyIndex | None = None) -> float:
    """0..1 confidence that `info` is a `dtype` document."""
    return explain_doctype(dtype, info, filename, threshold, index).score


# --------------------------------------------------------------------------- checks
@dataclass
class CheckContext:
    """What checks need to know besides the document itself."""
    name: str = ""
    surname: str = ""
    joining: dt.date | None = None
    fuzzy_name: bool = True
    sample_terms: list[str] = field(default_factory=list)
    datecheck: bool = True
    mrz: bool = True
    ai: Any = None                   # core.aidocs.AiContext (None = Rules only)


def same_name(a: str, b: str, fuzzy: bool = True) -> bool:
    a, b = norm_ascii(a), norm_ascii(b)
    return bool(a and b) and (a == b or (fuzzy and difflib.SequenceMatcher(None, a, b).ratio() >= 0.85))


def name_in_text(name: str, text: str, fuzzy: bool) -> bool | None:
    toks = [t for t in norm_ascii(name).split() if len(t) > 1]
    if not toks:
        return None
    nt = norm_ascii(text)
    words = set(nt.split())
    for t in toks:
        if t in nt:
            continue
        if fuzzy and difflib.get_close_matches(t, words, n=1, cutoff=0.85):
            continue
        return False
    return True


Result = tuple[str, str]        # (status, detail)


@dataclass(frozen=True)
class CheckType:
    label: str
    help: str
    arg_label: str = ""
    arg_default: str = ""
    func: Callable[[Check, DocInfo, CheckContext], Result] | None = None
    manual: bool = False
    uses_rule_options: bool = False


CHECK_TYPES: dict[str, CheckType] = {}


def check_type(key: str, label: str, help: str = "", arg_label: str = "", arg_default: str = "",
               manual: bool = False, uses_rule_options: bool = False):
    def deco(fn):
        CHECK_TYPES[key] = CheckType(label, help, arg_label, arg_default, fn, manual, uses_rule_options)
        return fn
    return deco


def _miss(ch: Check, detail: str) -> Result:
    return ch.status_if_failed, detail


@check_type("regex", "Text matches a pattern (regex)", "The document text must match the regular expression.",
            "Regex", r"", uses_rule_options=True)
def _c_regex(ch, info, ctx):
    txt = re.sub(r"\s+", "", info.text).upper() if ch.compact else info.text
    try:
        ok = bool(re.search(ch.arg, txt, re.I if ch.ignore_case else 0))
    except re.error as e:
        return "warn", f"bad regex: {e}"
    return ("ok", "") if ok else _miss(ch, "not found in text")


@check_type("keywords", "Text contains words", "At least one of the listed words must appear.",
            "Words (comma separated)", "", uses_rule_options=True)
def _c_keywords(ch, info, ctx):
    words = [w.strip() for w in re.split(r"[,;\n]+", ch.arg) if w.strip()]
    nt = norm_ascii(info.text)
    compact = nt.replace(" ", "")
    hit = [w for w in words if norm_ascii(w) in nt or norm_ascii(w).replace(" ", "") in compact]
    return (("ok", ", ".join(hit)) if hit else _miss(ch, "none of the words found")) if words else ("skip", "no words set")


@check_type("manual", "Manual confirmation (double-click)", "You tick this yourself (signature, stamp, logo ...).",
            manual=True)
def _c_manual(ch, info, ctx):
    return "manual", ""


@check_type("ai_question", "AI question (yes / no) - local Ollama",
            "The local AI answers a yes/no question about the document (e.g. 'Is the letter signed and stamped?'). "
            "Settings > AI > 'AI questions in checklists' decides whether the AI answers, you confirm it yourself, "
            "or both. Tick 'Let the AI look at the picture' for signatures, stamps and logos (needs a vision model).",
            "Question", "Is the letter signed and stamped?")
def _c_ai_question(ch, info, ctx):
    from .aidocs import run_ai_check
    return run_ai_check(ch, info, ctx)


@check_type("has_text", "Readable text present", "The document must contain readable text (OCR or text layer).",
            "Minimum characters", "40")
def _c_has_text(ch, info, ctx):
    n = len(info.text.strip())
    return ("ok", f"{n} characters") if n >= int(ch.arg or 40) else _miss(ch, f"only {n} characters of text")


@check_type("surname_filled", "Surname is filled in on the form", "")
def _c_surname_filled(ch, info, ctx):
    return ("ok", ctx.surname) if ctx.surname.strip() else _miss(ch, "surname is empty (fill it in or check the passport MRZ)")


@check_type("mrz_valid", "Passport MRZ check digits are valid", "Validates all ICAO check digits of the MRZ.")
def _c_mrz(ch, info, ctx):
    if not ctx.mrz:
        return "skip", "switched off in Settings"
    mz = parse_mrz(info.text)
    if not mz:
        return _miss(ch, "MRZ not found")
    if not mz["has_line2"]:
        return _miss(ch, "MRZ second line not readable")
    bad = [n for n, ok in mz["checks"] if not ok]
    return ("ok", "all check digits valid") if not bad else \
        _miss(ch, "check digit wrong: " + ", ".join(bad) + " (OCR misread or altered passport)")


@check_type("passport_expiry", "Passport valid N months after joining", "Needs the joining date.",
            "Months", "6")
def _c_expiry(ch, info, ctx):
    if not ctx.datecheck:
        return "skip", "switched off in Settings"
    exp = passport_expiry_date(info.text)
    if not exp:
        return _miss(ch, "could not read the expiry date")
    if not ctx.joining:
        return "skip", "joining date is invalid"
    need = add_months(ctx.joining, int(ch.arg or 6))
    return ("ok", f"expires {fmt_date(exp)}") if exp >= need else \
        _miss(ch, f"expires {fmt_date(exp)}; must be valid until {fmt_date(need)}")


@check_type("doc_age", "Issued within N days", "Uses the newest date found in the document.", "Days", "90")
def _c_age(ch, info, ctx):
    if not ctx.datecheck:
        return "skip", "switched off in Settings"
    today = dt.date.today()
    ds = [d for d in find_dates(info.text) if d <= today + dt.timedelta(days=2)]
    if not ds:
        return _miss(ch, "no date found in the document")
    newest, limit = max(ds), int(ch.arg or 90)
    age = (today - newest).days
    return ("ok", f"dated {fmt_date(newest)} ({age} days ago)") if age <= limit else \
        _miss(ch, f"dated {fmt_date(newest)} - {age} days ago, limit {limit}")


@check_type("no_exif_camera", "Scanned, not a phone photo", "Images with camera EXIF data look like phone photos.")
def _c_exif(ch, info, ctx):
    if info.kind != "image":
        return "ok", "PDF"
    return _miss(ch, "camera EXIF found - looks like a phone photo") if info.exif_cam else ("ok", "no camera EXIF")


@check_type("min_res", "Minimum resolution (short side, px)", "", "Pixels", "1000")
def _c_res(ch, info, ctx):
    if info.kind != "image":
        return "skip", "n/a for PDF"
    m = min(info.w, info.h)
    return ("ok", f"{m}px") if m >= int(ch.arg or 0) else _miss(ch, f"{m}px < {ch.arg}px")


@check_type("portrait", "Portrait orientation", "")
def _c_portrait(ch, info, ctx):
    if info.kind != "image":
        return "skip", "n/a"
    return ("ok", "") if info.h >= info.w else _miss(ch, f"{info.w}x{info.h} is landscape")


@check_type("face", "A face is detected (OpenCV)", "Exactly one face must be found.")
def _c_face(ch, info, ctx):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return "skip", "OpenCV not installed"
    if info.kind != "image":
        return "skip", "n/a"
    try:
        src = info.img_bytes or info.path
        g = cv2.cvtColor(np.array(open_rgb(src)), cv2.COLOR_RGB2GRAY)
        cc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        n = len(cc.detectMultiScale(g, 1.1, 5))
        return ("ok", f"{n} face(s)") if n == 1 else _miss(ch, f"{n} faces found")
    except Exception as e:
        return "skip", str(e)


@check_type("passport_surname", "Surname present in the passport", "")
def _c_pp_surname(ch, info, ctx):
    sn, src = extract_surname(info.text)
    return ("ok", f"{sn} ({src})") if sn else _miss(ch, src)


@check_type("surname_matches", "Surname matches the form", "Compares the passport surname with the form.")
def _c_surname_matches(ch, info, ctx):
    sn, src = extract_surname(info.text)
    want = ctx.surname.strip()
    if not want:
        return _miss(ch, "surname is empty on the cover form")
    if not sn:
        return "warn", "could not read surname from passport"
    from .aidocs import names_same
    same, why = names_same(ctx, sn, want, lambda: same_name(sn, want, ctx.fuzzy_name))
    if not same:
        return _miss(ch, f"passport says '{sn}', form says '{want}'" + (f" ({why})" if why else ""))
    if ctx.name.strip() and norm_ascii(want) not in norm_ascii(ctx.name):
        return "warn", "surname is not part of the full name field"
    return "ok", f"{sn} matches" + (f" ({why})" if why else "")


@check_type("surname_in_text", "Surname appears in the document", "")
def _c_surname_in(ch, info, ctx):
    want = ctx.surname.strip()
    if not want:
        return _miss(ch, "surname is empty on the cover form")
    if name_in_text(want, "x", ctx.fuzzy_name) is None:
        return "skip", "surname too short to check"
    from .aidocs import name_in_text_check
    return name_in_text_check(ch, ctx, info, want, "surname", lambda: name_in_text(want, info.text, ctx.fuzzy_name),
                              f"'{want}' not found in document")


@check_type("name_in_text", "Full name appears in the document", "")
def _c_name_in(ch, info, ctx):
    if name_in_text(ctx.name, "x", ctx.fuzzy_name) is None:
        return "skip", "enter full name first"
    from .aidocs import name_in_text_check
    return name_in_text_check(ch, ctx, info, ctx.name, "name", lambda: name_in_text(ctx.name, info.text, ctx.fuzzy_name),
                              "name not found in document")


@check_type("no_sample_terms", "Sample data NOT used", "Fails if any 'sample term' (Settings) appears.")
def _c_sample(ch, info, ctx):
    terms = [x.strip() for x in ctx.sample_terms if x.strip()]
    if not terms:
        return "skip", "add sample terms in Settings"
    found = [x for x in terms if norm_ascii(x) in norm_ascii(info.text)]
    return (ch.status_if_failed, f"sample data found: {', '.join(found)}") if found else ("ok", "")


@check_type("min_pages", "Minimum number of pages", "", "Pages", "1")
def _c_minpages(ch, info, ctx):
    return ("ok", "") if info.pages >= int(ch.arg or 1) else _miss(ch, f"{info.pages} page(s)")


@check_type("max_pages", "Maximum number of pages", "", "Pages", "3")
def _c_maxpages(ch, info, ctx):
    return ("ok", "") if info.pages <= int(ch.arg or 99) else _miss(ch, f"{info.pages} page(s) - limit {ch.arg}")


@check_type("max_size_mb", "Maximum file size (MB)", "", "MB", "5")
def _c_size(ch, info, ctx):
    try:
        mb = Path(info.path).stat().st_size / 1e6
    except OSError:
        return "skip", "file not found"
    return ("ok", f"{mb:.1f} MB") if mb <= float(ch.arg or 5) else _miss(ch, f"{mb:.1f} MB > {ch.arg} MB")


def run_check(ch: Check, info: DocInfo, ctx: CheckContext) -> Result:
    ctype = CHECK_TYPES.get(ch.type)
    if ctype is None or ctype.func is None:
        return "skip", "unknown check"
    try:
        return ctype.func(ch, info, ctx)
    except Exception as exc:                       # a broken check must never break the package
        return "warn", f"check failed: {exc}"


# --------------------------------------------------------------------------- defaults
def _kw(label, words, **kw) -> Rule:
    return Rule(label, "keyword", words, match=kw.pop("match", "contains"), **kw)


def default_doctypes() -> list[dict]:
    types = [
        DocType("passport", "Passport copy (scanner, full page)", signals=[
            _kw("Passport words", "passport, passeport, date of birth, date of expiry, date of issue, nationality, surname, given names, جواز سفر"),
            Rule("MRZ start", "regex", r"P[A-Z<][A-Z]{3}", level="recommended", ignore_case=False, compact=True),
            Rule("MRZ filler", "regex", r"[A-Z0-9<]{20,}<<", level="recommended", ignore_case=False, compact=True),
            Rule("File name hints", "keyword", "passport, pp", scope="filename", match="prefix", weight=0.4),
        ], min_signals=2, ai_hint="Passport bio/identity page scan with MRZ lines, passport number, date of birth, and nationality", checks=[
            Check("Surname is not empty", "surname_filled"),
            Check("Surname present in passport", "passport_surname"),
            Check("Surname matches cover form", "surname_matches"),
            Check("Scanned, not a phone photo", "no_exif_camera"),
            Check("High enough resolution", "min_res", "1000", "recommended"),
            Check("MRZ (machine-readable zone) visible", "regex", "<<", "recommended"),
            Check("MRZ check digits valid", "mrz_valid", level="recommended"),
            Check("Passport valid 6+ months after joining", "passport_expiry", "6"),
        ]),
        DocType("photo", "Half-length photo", kinds=["image"], min_score=0.3, low_text_bonus=True, signals=[
            Rule("File name hints", "keyword", "photo, half, portrait, selfie, pic, img", scope="filename",
                 match="prefix", weight=0.4)],
            ai_hint="Portrait / ID / half-length photograph of a person with almost no text", checks=[
            Check("Portrait orientation", "portrait", level="recommended"),
            Check("Face detected", "face", level="recommended"),
            Check("Min. resolution", "min_res", "600", "recommended"),
        ]),
        DocType("bank", "Bank account letter", signals=[
            _kw("Bank words", "iban, swift, bic, account number, account holder, branch, bank, confidential, account number and iban confirmation"),
            Rule("IBAN pattern", "regex", r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", level="recommended", compact=True),
            Rule("Account number label", "regex", r"\b(?:a/c|acct\.?|account)\s*(?:no\.?|num(?:ber)?|#)\b", level="recommended"),
            Rule("File name hints", "keyword", "bank, iban, account", scope="filename", match="prefix", weight=0.4),
        ], min_signals=3, ai_hint="Letter or confirmation from a bank showing account number, IBAN, SWIFT/BIC, or branch details", checks=[
            Check("Subject: Account number and IBAN confirmation", "regex", r"account\s*number\s*and\s*iban\s*confirmation"),
            Check("IBAN present", "regex", r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", compact=True),
            Check("Swift / BIC present", "regex", r"swift|bic"),
            Check("Account number present", "regex", r"account\s*(no|number|#)"),
            Check("Date present", "regex", r"\d{1,2}[-/. ]\w{3,9}[-/. ]\d{2,4}|\w{3,9}\s+\d{1,2},?\s+\d{4}", "recommended"),
            Check("Confidentiality statement", "regex", "confidential"),
            Check("Name matches passport name", "name_in_text"),
            Check("Surname matches passport", "surname_in_text"),
            Check("Sample name/details NOT used", "no_sample_terms"),
            Check("Issued within the last 90 days", "doc_age", "90", "recommended"),
            Check("Letterhead & logo", "manual"),
            Check("Officer signature", "manual"),
            Check("Official bank/branch stamp", "manual"),
        ]),
        DocType("medical", "Medical report (IGRA, HIV, HCV, HBsAg)", signals=[
            _kw("Medical words", "igra, hiv, hcv, hbsag, hepatitis b, hepatitis c, quantiferon, qft, t-spot, medical report, laboratory, clinic, hospital, non-reactive, medically fit"),
            Rule("File name hints", "keyword", "medical, lab, report, health", scope="filename", match="prefix",
                 weight=0.4),
        ], min_signals=2, ai_hint="Medical fitness / laboratory report with tests such as IGRA, QuantiFERON, HIV, HCV, Hepatitis B/C, or HBsAg", checks=[
            Check("IGRA result", "regex", r"igra|interferon|quantiferon|qft|t[- ]?spot"),
            Check("HIV result", "regex", r"\bhiv\b"),
            Check("HCV result", "regex", r"\bhcv\b|hepatitis\s*c"),
            Check("HBsAg result", "regex", r"hbs\s*ag|hepatitis\s*b"),
            Check("Name matches passport name", "name_in_text", level="recommended"),
            Check("Surname matches passport", "surname_in_text", level="recommended"),
            Check("Issued within the last 180 days", "doc_age", "180", "recommended"),
        ]),
    ]
    return [t.to_dict() for t in types]
