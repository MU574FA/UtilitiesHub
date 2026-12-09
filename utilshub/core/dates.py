"""Date helpers: find dates in free text, month arithmetic, formatting."""
from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass

from .textutil import arabic_fold

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_MONTH_WORDS: dict[str, int] = {}
for _i, _m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                         "september", "october", "november", "december"], 1):
    _MONTH_WORDS[_m] = _i
    _MONTH_WORDS[_m[:3]] = _i
_MONTH_WORDS["sept"] = 9

_AR_MONTHS: dict[str, int] = {
    "كانون الثاني": 1,
    "كانون الاول": 12,
    "تشرين الاول": 10,
    "تشرين الثاني": 11,
    "يناير": 1,
    "فبراير": 2,
    "شباط": 2,
    "مارس": 3,
    "اذار": 3,
    "ابريل": 4,
    "نيسان": 4,
    "مايو": 5,
    "ايار": 5,
    "يونيو": 6,
    "يونيه": 6,
    "حزيران": 6,
    "يوليو": 7,
    "يوليه": 7,
    "تموز": 7,
    "اغسطس": 8,
    "اب": 8,
    "سبتمبر": 9,
    "ايلول": 9,
    "اكتوبر": 10,
    "نوفمبر": 11,
    "ديسمبر": 12,
}
_AR_MONTH_ALT = "|".join(re.escape(k) for k in sorted(_AR_MONTHS, key=len, reverse=True))
_EN_MONTH_ALT = "|".join(re.escape(k) for k in sorted(_MONTH_WORDS, key=len, reverse=True))
_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
_NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_INVIS = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_POS_CUES = re.compile(
    r"\b(?:join|joining|start|starting|arrival|arrive|flight|travel|ticket|onboard|onboarding|report|reporting|expected|doj)\b"
    r"|(?:مباشره|وصول|سفر|تذكره|انضمام)",
    re.I,
)
_NEG_CUES = re.compile(
    r"\b(?:birth|dob|born|passport|expir\w*|valid\s+until|issued|issue\s+date|sent|updated)\b"
    r"|(?:ميلاد|انتهاء|اصدار)",
    re.I,
)
_WA_TS_RE = re.compile(r"^\s*\[?\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4},?\s+\d{1,2}:\d{2}")


@dataclass(frozen=True)
class DateCandidate:
    date: dt.date
    raw: str
    context: str
    note: str = ""
    score: int = 0

    @property
    def iso(self) -> str:
        return self.date.isoformat()


def mkdate(y: int, m: int, d: int) -> dt.date | None:
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None


def find_dates(text: str, allow2: bool = False) -> list[dt.date]:
    """Dates in free text: 10-Oct-2026, 10 October 2026, October 10, 2026, 2026-10-10, 10/10/2026 (day first)."""
    out: list[dt.date] = []
    yr = r"(\d{4}|\d{2})" if allow2 else r"(\d{4})"

    def fix(y: int) -> int:
        return (2000 + y if y < 70 else 1900 + y) if y < 100 else y

    for m in re.finditer(r"\b(\d{1,2})[\s\-/.]*([A-Za-z]{3,9})\.?[\s\-/.,]*" + yr + r"\b", text):
        mon = _MONTH_WORDS.get(m.group(2).lower())
        if mon and (d := mkdate(fix(int(m.group(3))), mon, int(m.group(1)))):
            out.append(d)
    for m in re.finditer(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", text):
        mon = _MONTH_WORDS.get(m.group(1).lower())
        if mon and (d := mkdate(int(m.group(3)), mon, int(m.group(2)))):
            out.append(d)
    for m in re.finditer(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", text):
        if d := mkdate(int(m.group(1)), int(m.group(2)), int(m.group(3))):
            out.append(d)
    for m in re.finditer(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b", text):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        d = mkdate(y, b, a) if b <= 12 else mkdate(y, a, b)      # day first, unless that is impossible
        if d:
            out.append(d)
    return out


def add_months(d: dt.date, n: int) -> dt.date:
    y, mi = d.year + (d.month - 1 + n) // 12, (d.month - 1 + n) % 12 + 1
    return dt.date(y, mi, min(d.day, calendar.monthrange(y, mi)[1]))


def fmt_date(d: dt.date | None, fmt: str = "") -> str:
    if not d:
        return ""
    return d.strftime(fmt) if fmt else f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def parse_any_date(text: str) -> dt.date | None:
    found = find_dates(text or "", allow2=True)
    return found[0] if found else None


def _fix_year(y: int) -> int:
    return (2000 + y if y < 70 else 1900 + y) if y < 100 else y


def _overlaps(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(s < end and start < e for s, e in spans)


def _line_context(line: str, start: int, end: int, max_len: int = 48) -> str:
    clean = " ".join(line.split())
    if len(clean) <= max_len:
        return clean
    lo = max(0, start - 22)
    hi = min(len(line), end + 18)
    snippet = " ".join(line[lo:hi].split())
    if lo > 0:
        snippet = "…" + snippet
    if hi < len(line):
        snippet = snippet + "…"
    return snippet[:max_len + 2]


def _infer_year_date(month: int, day: int, today: dt.date) -> dt.date | None:
    cutoff = today - dt.timedelta(days=7)
    for year in range(today.year, today.year + 9):
        d = mkdate(year, month, day)
        if d is not None and d >= cutoff:
            return d
        if month != 2 or day != 29:
            break
    return mkdate(today.year + 1, month, day)


def _upcoming_month(month: int, today: dt.date, end_of_month: bool = False) -> dt.date:
    year = today.year
    last_day = calendar.monthrange(year, month)[1]
    cand = dt.date(year, month, last_day if end_of_month else 1)
    if cand < today:
        year += 1
        last_day = calendar.monthrange(year, month)[1]
        cand = dt.date(year, month, last_day if end_of_month else 1)
    return cand


def _score_candidate(d: dt.date, line: str, start: int, end: int, today: dt.date,
                     visa_days: int, extra_bias: int = 0) -> int:
    lo = max(0, start - 45)
    hi = min(len(line), end + 25)
    window = arabic_fold(line[lo:hi]).lower()
    score = extra_bias
    if _POS_CUES.search(window):
        score += 40
    if _NEG_CUES.search(window):
        score -= 25
    ts_m = _WA_TS_RE.match(line)
    if ts_m and start < ts_m.end():
        score -= 30
    delta = (d - today).days
    max_window = max(visa_days + 90, 365)
    if 0 <= delta <= max_window:
        score += 20
    elif -14 <= delta < 0:
        score += 5
    elif delta < -365 or delta > 730:
        score -= 20
    return score


def _extract_iso_and_month_dates(
    line: str,
    folded: str,
    covered: list[tuple[int, int]],
    covered_ar: list[tuple[int, int]],
    add,
) -> None:
    """Extract ISO, compact YYYYMMDD, English month-name, and Arabic month-name dates with explicit years."""
    # 1. ISO YYYY-MM-DD (including Excel YYYY-MM-DD HH:MM:SS)
    for m in re.finditer(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)", line):
        d = mkdate(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            covered.append(m.span())
            add(d, line, m.start(), m.end())

    # 2. Compact YYYYMMDD
    for m in re.finditer(r"(?<![+\d])(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)", line):
        if _overlaps(covered, m.start(), m.end()):
            continue
        d = mkdate(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            covered.append(m.span())
            add(d, line, m.start(), m.end())

    # 3. English Day + Month + Year (including 1st of March 2027, 15JAN27)
    for m in re.finditer(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?[\s\-/.]*({_EN_MONTH_ALT})\.?[\s\-/.,]*(\d{{4}}|\d{{2}})\b",
        line,
        re.I,
    ):
        if _overlaps(covered, m.start(), m.end()):
            continue
        mon = _MONTH_WORDS.get(m.group(2).lower())
        yr = _fix_year(int(m.group(3)))
        d = mkdate(yr, mon, int(m.group(1))) if mon else None
        if d:
            covered.append(m.span())
            add(d, line, m.start(), m.end())

    # 4. English Month + Day + Year
    for m in re.finditer(
        rf"\b({_EN_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}}|\d{{2}})\b",
        line,
        re.I,
    ):
        if _overlaps(covered, m.start(), m.end()):
            continue
        mon = _MONTH_WORDS.get(m.group(1).lower())
        yr = _fix_year(int(m.group(3)))
        d = mkdate(yr, mon, int(m.group(2))) if mon else None
        if d:
            covered.append(m.span())
            add(d, line, m.start(), m.end())

    # 5. Arabic Day + Month + Year / Month + Day + Year
    for m in re.finditer(rf"(?<!\d)(\d{{1,2}})[\s\-/.]+({_AR_MONTH_ALT})[\s\-/.,]+(\d{{4}}|\d{{2}})(?!\d)", folded):
        mon = _AR_MONTHS.get(m.group(2))
        yr = _fix_year(int(m.group(3)))
        d = mkdate(yr, mon, int(m.group(1))) if mon else None
        if d:
            covered_ar.append(m.span())
            add(d, folded, m.start(), m.end(), note="Arabic")
    for m in re.finditer(rf"({_AR_MONTH_ALT})\s+(\d{{1,2}})[\s,،]+(\d{{4}}|\d{{2}})(?!\d)", folded):
        if _overlaps(covered_ar, m.start(), m.end()):
            continue
        mon = _AR_MONTHS.get(m.group(1))
        yr = _fix_year(int(m.group(3)))
        d = mkdate(yr, mon, int(m.group(2))) if mon else None
        if d:
            covered_ar.append(m.span())
            add(d, folded, m.start(), m.end(), note="Arabic")


def _extract_numeric_dates(line: str, covered: list[tuple[int, int]], add) -> None:
    """Extract numeric D/M/Y or M/D/Y dates."""
    for m in re.finditer(r"(?<!\d)(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})(?!\d)", line):
        if _overlaps(covered, m.start(), m.end()):
            continue
        a, b, yr = int(m.group(1)), int(m.group(2)), _fix_year(int(m.group(3)))
        if 1 <= a <= 12 and 1 <= b <= 12 and a != b:
            covered.append(m.span())
            add(mkdate(yr, b, a), line, m.start(), m.end(), note="DD/MM", bias=2)
            add(mkdate(yr, a, b), line, m.start(), m.end(), note="MM/DD", bias=0)
        else:
            d = mkdate(yr, b, a) if b <= 12 else mkdate(yr, a, b)
            if d:
                covered.append(m.span())
                add(d, line, m.start(), m.end())


def _extract_partial_dates(
    line: str,
    folded: str,
    covered: list[tuple[int, int]],
    covered_ar: list[tuple[int, int]],
    today: dt.date,
    add,
) -> None:
    """Extract year-less dates (inferred year) and English/Arabic relative date expressions."""
    # Year-less English & Arabic dates (inferred year)
    for m in re.finditer(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?[\s\-/.]*({_EN_MONTH_ALT})\b",
        line,
        re.I,
    ):
        if _overlaps(covered, m.start(), m.end()):
            continue
        mon = _MONTH_WORDS.get(m.group(2).lower())
        d = _infer_year_date(mon, int(m.group(1)), today) if mon else None
        if d:
            covered.append(m.span())
            add(d, line, m.start(), m.end(), note="inferred year")
    for m in re.finditer(rf"\b({_EN_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", line, re.I):
        if _overlaps(covered, m.start(), m.end()):
            continue
        mon = _MONTH_WORDS.get(m.group(1).lower())
        d = _infer_year_date(mon, int(m.group(2)), today) if mon else None
        if d:
            covered.append(m.span())
            add(d, line, m.start(), m.end(), note="inferred year")
    for m in re.finditer(rf"(?<!\d)(\d{{1,2}})[\s\-/.]+({_AR_MONTH_ALT})(?!\S)", folded):
        if _overlaps(covered_ar, m.start(), m.end()):
            continue
        mon = _AR_MONTHS.get(m.group(2))
        d = _infer_year_date(mon, int(m.group(1)), today) if mon else None
        if d:
            covered_ar.append(m.span())
            add(d, folded, m.start(), m.end(), note="inferred year")
    for m in re.finditer(rf"({_AR_MONTH_ALT})\s+(\d{{1,2}})(?!\d)", folded):
        if _overlaps(covered_ar, m.start(), m.end()):
            continue
        mon = _AR_MONTHS.get(m.group(1))
        d = _infer_year_date(mon, int(m.group(2)), today) if mon else None
        if d:
            covered_ar.append(m.span())
            add(d, folded, m.start(), m.end(), note="inferred year")

    # Relative & natural-language dates
    for m in re.finditer(rf"\b(end|start|beginning)\s+of\s+(?:(this)\s+month|month|({_EN_MONTH_ALT}))\b", line, re.I):
        if _overlaps(covered, m.start(), m.end()):
            continue
        kind, _is_this, mon_name = m.group(1).lower(), m.group(2), m.group(3)
        end_of_mon = kind == "end"
        if mon_name:
            mon = _MONTH_WORDS.get(mon_name.lower())
            d = _upcoming_month(mon, today, end_of_month=end_of_mon) if mon else None
        else:
            last_day = calendar.monthrange(today.year, today.month)[1]
            d = dt.date(today.year, today.month, last_day if end_of_mon else 1)
        if d:
            covered.append(m.span())
            add(d, line, m.start(), m.end(), note="relative")

    for m in re.finditer(r"\b(next|this)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", line, re.I):
        if _overlaps(covered, m.start(), m.end()):
            continue
        wd = _WEEKDAYS[m.group(2).lower()]
        delta = (wd - today.weekday()) % 7
        if m.group(1).lower() == "next" and delta == 0:
            delta = 7
        covered.append(m.span())
        add(today + dt.timedelta(days=delta), line, m.start(), m.end(), note="relative")

    for m in re.finditer(
        r"(?:(?<=\s)|^)(?:in|after|within)\s+(\d+|a|an|one|two|three|four|five|six)\s*"
        r"(days?|d|weeks?|wks?|w|months?|mos?|m)\b",
        line,
        re.I,
    ):
        if _overlaps(covered, m.start(), m.end()):
            continue
        qty_raw, unit = m.group(1).lower(), m.group(2).lower()
        n = _NUM_WORDS.get(qty_raw) if qty_raw in _NUM_WORDS else int(qty_raw)
        if unit.startswith("m") and n <= 24:
            d = add_months(today, n)
        elif unit.startswith("w") and n <= 104:
            d = today + dt.timedelta(days=n * 7)
        elif unit.startswith("d") and n <= 730:
            d = today + dt.timedelta(days=n)
        else:
            continue
        covered.append(m.span())
        add(d, line, m.start(), m.end(), note="relative")

    for m in re.finditer(r"(?<!\S)([+-])\s*(\d{1,3})\s*([dwm]?)(?=\s|$|[,.;:!?])", line, re.I):
        if _overlaps(covered, m.start(), m.end()):
            continue
        sign = -1 if m.group(1) == "-" else 1
        n = int(m.group(2))
        unit = (m.group(3) or "d").lower()
        if not m.group(3) and re.match(r"\s+\d", line[m.end():]):
            continue                                    # likely phone country code like +20 100...
        if unit == "m" and n <= 24:
            d = add_months(today, sign * n)
        elif unit == "w" and n <= 104:
            d = today + dt.timedelta(days=sign * n * 7)
        elif unit == "d" and n <= 730:
            d = today + dt.timedelta(days=sign * n)
        else:
            continue
        covered.append(m.span())
        add(d, line, m.start(), m.end(), note="relative")

    for m in re.finditer(r"\b(next\s+week|next\s+month|tomorrow|tmrw|today)\b", line, re.I):
        if _overlaps(covered, m.start(), m.end()):
            continue
        phrase = " ".join(m.group(1).lower().split())
        if phrase == "today":
            d = today
        elif phrase in ("tomorrow", "tmrw"):
            d = today + dt.timedelta(days=1)
        elif phrase == "next week":
            d = today + dt.timedelta(days=7)
        else:
            d = add_months(today, 1)
        covered.append(m.span())
        add(d, line, m.start(), m.end(), note="relative")

    # Arabic relative expressions
    for m in re.finditer(r"بعد\s+(\d+)\s*(يوم|ايام|اسبوع|اسابيع|شهر|اشهر|شهور)", folded):
        if _overlaps(covered_ar, m.start(), m.end()):
            continue
        n, unit = int(m.group(1)), m.group(2)
        if unit in ("شهر", "اشهر", "شهور") and n <= 24:
            d = add_months(today, n)
        elif unit in ("اسبوع", "اسابيع") and n <= 104:
            d = today + dt.timedelta(days=n * 7)
        elif unit in ("يوم", "ايام") and n <= 730:
            d = today + dt.timedelta(days=n)
        else:
            continue
        covered_ar.append(m.span())
        add(d, folded, m.start(), m.end(), note="relative")

    ar_rel_words = {
        "بعد يومين": today + dt.timedelta(days=2),
        "بعد يوم": today + dt.timedelta(days=1),
        "بعد اسبوعين": today + dt.timedelta(days=14),
        "بعد اسبوع": today + dt.timedelta(days=7),
        "بعد شهرين": add_months(today, 2),
        "بعد شهر": add_months(today, 1),
        "الاسبوع القادم": today + dt.timedelta(days=7),
        "الاسبوع الجاي": today + dt.timedelta(days=7),
        "الشهر القادم": add_months(today, 1),
        "الشهر الجاي": add_months(today, 1),
        "غدا": today + dt.timedelta(days=1),
        "بكرا": today + dt.timedelta(days=1),
        "بكره": today + dt.timedelta(days=1),
        "اليوم": today,
    }
    ar_rel_alt = "|".join(re.escape(k) for k in sorted(ar_rel_words, key=len, reverse=True))
    for m in re.finditer(rf"(?<!\w)({ar_rel_alt})(?!\w)", folded):
        if _overlaps(covered_ar, m.start(), m.end()):
            continue
        covered_ar.append(m.span())
        add(ar_rel_words[m.group(1)], folded, m.start(), m.end(), note="relative")


def _rank_and_dedupe_candidates(
    raw_items: list[tuple[int, DateCandidate]],
    today: dt.date,
) -> list[DateCandidate]:
    """Deduplicate by date, keeping highest-ranked occurrence per unique date."""
    best_by_date: dict[dt.date, tuple[tuple[int, int, int], int, DateCandidate]] = {}
    for idx, cand in raw_items:
        rank = (cand.score, 1 if cand.note in ("", "DD/MM", "Arabic") else 0, -abs((cand.date - today).days))
        prev = best_by_date.get(cand.date)
        if prev is None or rank > prev[0]:
            best_by_date[cand.date] = (rank, idx, cand)

    ranked = sorted(best_by_date.values(), key=lambda item: (item[0], -item[1]), reverse=True)
    return [cand for _r, _i, cand in ranked]


def extract_date_candidates(text: str, today: dt.date | None = None, visa_days: int = 90) -> list[DateCandidate]:
    """Extract and rank all plausible date candidates from copied/pasted text."""
    if not text or not text.strip():
        return []
    today = today or dt.date.today()
    visa_days = max(1, int(visa_days or 90))
    norm = _INVIS.sub("", text.translate(_AR_DIGITS)).replace("\u00a0", " ")
    raw_items: list[tuple[int, DateCandidate]] = []
    order = 0

    def add(d: dt.date | None, line: str, start: int, end: int, note: str = "", bias: int = 0) -> None:
        nonlocal order
        if d is None:
            return
        raw_str = line[start:end].strip()
        ctx = _line_context(line, start, end)
        sc = _score_candidate(d, line, start, end, today, visa_days, bias)
        raw_items.append((order, DateCandidate(d, raw_str, ctx, note, sc)))
        order += 1

    for raw_line in norm.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        covered: list[tuple[int, int]] = []
        covered_ar: list[tuple[int, int]] = []
        folded = arabic_fold(line)

        _extract_iso_and_month_dates(line, folded, covered, covered_ar, add)
        _extract_numeric_dates(line, covered, add)
        _extract_partial_dates(line, folded, covered, covered_ar, today, add)

    return _rank_and_dedupe_candidates(raw_items, today)
