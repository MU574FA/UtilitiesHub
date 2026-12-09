"""Nationality normalization and multi-tier detection (MRZ, explicit labels, phrases, and text cues)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

_log = logging.getLogger(__name__)

_BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_TATWEEL_RE = re.compile(r"\u0640+")
_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF]")

# Each tuple: (canonical_demonym, icao_codes, countries_and_variants, arabic_kurdish_terms)
_NATIONALITY_DATA: list[tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = [
    ("Afghan", ("AFG",), ("Afghanistan", "Islamic Republic of Afghanistan", "Afghani"), ("أفغاني", "أفغانية", "افغاني", "افغانية", "أفغانستان", "افغانستان")),
    ("Albanian", ("ALB",), ("Albania", "Republic of Albania"), ("ألباني", "ألبانية", "ألبانيا")),
    ("Algerian", ("DZA",), ("Algeria", "People's Democratic Republic of Algeria"), ("جزائري", "جزائرية", "الجزائر", "جزائر")),
    ("American", ("USA",), ("United States", "United States of America", "U.S.A.", "U.S.", "USA", "US Citizen"), ("أمريكي", "أمريكية", "امريكي", "امريكية", "أميركي", "الولايات المتحدة", "أمريكا", "امريكا")),
    ("Argentine", ("ARG",), ("Argentina", "Argentinian", "Argentine Republic"), ("أرجنتيني", "أرجنتينية", "الأرجنتين")),
    ("Armenian", ("ARM",), ("Armenia", "Republic of Armenia"), ("أرميني", "أرمني", "أرمينيا")),
    ("Australian", ("AUS",), ("Australia", "Commonwealth of Australia", "Aussie"), ("أسترالي", "أسترالية", "استرالي", "أستراليا")),
    ("Austrian", ("AUT",), ("Austria", "Republic of Austria"), ("نمساوي", "نمساوية", "النمسا")),
    ("Azerbaijani", ("AZE",), ("Azerbaijan", "Azeri", "Republic of Azerbaijan"), ("أذربيجاني", "أذربيجانية", "اذربيجاني", "أذربيجان")),
    ("Bahraini", ("BHR",), ("Bahrain", "Kingdom of Bahrain"), ("بحريني", "بحرينية", "البحرين")),
    ("Bangladeshi", ("BGD",), ("Bangladesh", "Bangali", "Bengali", "People's Republic of Bangladesh"), ("بنغلاديشي", "بنغلاديشية", "بنغالي", "بنغالية", "بنغلاديش", "بنجلاديش", "بنجلاديشي")),
    ("Belarusian", ("BLR",), ("Belarus", "Republic of Belarus"), ("بيلاروسي", "بيلاروسية", "بيلاروسيا")),
    ("Belgian", ("BEL",), ("Belgium", "Kingdom of Belgium"), ("بلجيكي", "بلجيكية", "بلجيكا")),
    ("Bosnian", ("BIH",), ("Bosnia", "Bosnia and Herzegovina", "Bosnian-Herzegovinian"), ("بوسني", "بوسنية", "البوسنة")),
    ("Brazilian", ("BRA",), ("Brazil", "Federative Republic of Brazil"), ("برازيلي", "برازيلية", "البرازيل")),
    ("British", ("GBR", "GBD", "GBN", "GBO", "GBP", "GBS"), ("United Kingdom", "Great Britain", "Britain", "UK", "U.K.", "Briton"), ("بريطاني", "بريطانية", "بريطانيا", "المملكة المتحدة")),
    ("Bulgarian", ("BGR",), ("Bulgaria", "Republic of Bulgaria"), ("بلغاري", "بلغارية", "بلغاريا")),
    ("Cambodian", ("KHM",), ("Cambodia", "Kingdom of Cambodia", "Khmer"), ("كمبودي", "كمبودية", "كمبوديا")),
    ("Cameroonian", ("CMR",), ("Cameroon", "Republic of Cameroon"), ("كاميروني", "كاميرونية", "الكاميرون")),
    ("Canadian", ("CAN",), ("Canada",), ("كندي", "كندية", "كندا")),
    ("Chilean", ("CHL",), ("Chile", "Republic of Chile"), ("تشيلي", "تشيلية")),
    ("Chinese", ("CHN",), ("China", "People's Republic of China", "PRC", "P.R.C."), ("صيني", "صينية", "الصين")),
    ("Colombian", ("COL",), ("Colombia", "Republic of Colombia"), ("كولومبي", "كولومبية", "كولومبيا")),
    ("Congolese", ("COD", "COG"), ("Congo", "DR Congo", "Democratic Republic of the Congo", "Republic of the Congo"), ("كونغولي", "كونغولية", "الكونغو")),
    ("Croatian", ("HRV",), ("Croatia", "Republic of Croatia"), ("كرواتي", "كرواتية", "كرواتيا")),
    ("Cuban", ("CUB",), ("Cuba", "Republic of Cuba"), ("كوبي", "كوبية", "كوبا")),
    ("Cypriot", ("CYP",), ("Cyprus", "Republic of Cyprus"), ("قبرصي", "قبرصية", "قبرص")),
    ("Czech", ("CZE",), ("Czechia", "Czech Republic"), ("تشيكي", "تشيكية", "التشيك")),
    ("Danish", ("DNK",), ("Denmark", "Dane", "Kingdom of Denmark"), ("دنماركي", "دنماركية", "الدنمارك")),
    ("Dutch", ("NLD",), ("Netherlands", "The Netherlands", "Holland", "Netherlander"), ("هولندي", "هولندية", "هولندا")),
    ("Ecuadorian", ("ECU",), ("Ecuador", "Republic of Ecuador"), ("إكوادوري", "الإكوادور")),
    ("Egyptian", ("EGY",), ("Egypt", "Arab Republic of Egypt"), ("مصري", "مصرية", "مصر")),
    ("Emirati", ("ARE",), ("United Arab Emirates", "UAE", "U.A.E."), ("إماراتي", "إماراتية", "اماراتي", "اماراتية", "الإمارات", "الامارات")),
    ("Eritrean", ("ERI",), ("Eritrea", "State of Eritrea"), ("إريتري", "إريترية", "اريتري", "إريتريا")),
    ("Estonian", ("EST",), ("Estonia", "Republic of Estonia"), ("إستوني", "إستونية", "إستونيا")),
    ("Ethiopian", ("ETH",), ("Ethiopia", "Federal Democratic Republic of Ethiopia"), ("إثيوبي", "إثيوبية", "اثيوبي", "اثيوبية", "إثيوبيا", "اثيوبيا")),
    ("Filipino", ("PHL",), ("Philippines", "The Philippines", "Republic of the Philippines", "Philippine", "Filipina", "Pinoy"), ("فلبيني", "فلبينية", "الفلبين", "فلبين")),
    ("Finnish", ("FIN",), ("Finland", "Finn", "Republic of Finland"), ("فنلندي", "فنلندية", "فنلندا")),
    ("French", ("FRA",), ("France", "French Republic"), ("فرنسي", "فرنسية", "فرنسا")),
    ("Georgian", ("GEO",), ("Georgia",), ("جورجي", "جورجية", "جورجيا")),
    ("German", ("DEU", "D", "D<<"), ("Germany", "Federal Republic of Germany"), ("ألماني", "ألمانية", "الماني", "المانية", "ألمانيا", "المانيا")),
    ("Ghanaian", ("GHA",), ("Ghana", "Republic of Ghana"), ("غاني", "غانية", "غانا")),
    ("Greek", ("GRC",), ("Greece", "Hellenic Republic"), ("يوناني", "يونانية", "اليونان")),
    ("Hungarian", ("HUN",), ("Hungary",), ("مجري", "مجرية", "المجر", "هنغاري", "هنغاريا")),
    ("Indian", ("IND",), ("India", "Republic of India"), ("هندي", "هندية", "الهند", "هندى")),
    ("Indonesian", ("IDN",), ("Indonesia", "Republic of Indonesia"), ("إندونيسي", "إندونيسية", "اندونيسي", "اندونيسية", "إندونيسيا", "اندونيسيا")),
    ("Iranian", ("IRN",), ("Iran", "Islamic Republic of Iran", "Persian"), ("إيراني", "إيرانية", "ايراني", "ايرانية", "إيران", "ايران")),
    ("Iraqi", ("IRQ",), ("Iraq", "Republic of Iraq"), ("عراقي", "عراقية", "العراق", "عراق")),
    ("Irish", ("IRL",), ("Ireland", "Republic of Ireland"), ("أيرلندي", "أيرلندية", "ايرلندي", "أيرلندا")),
    ("Italian", ("ITA",), ("Italy", "Italian Republic"), ("إيطالي", "إيطالية", "ايطالي", "إيطاليا", "ايطاليا")),
    ("Ivorian", ("CIV",), ("Ivory Coast", "Cote d'Ivoire", "Côte d'Ivoire"), ("إيفواري", "ساحل العاج")),
    ("Japanese", ("JPN",), ("Japan",), ("ياباني", "يابانية", "اليابان")),
    ("Jordanian", ("JOR",), ("Jordan", "Hashemite Kingdom of Jordan"), ("أردني", "أردنية", "اردني", "اردنية", "الأردن", "الاردن")),
    ("Kazakh", ("KAZ",), ("Kazakhstan", "Kazakhstani", "Republic of Kazakhstan"), ("كازاخستاني", "كازاخي", "كازاخستان")),
    ("Kenyan", ("KEN",), ("Kenya", "Republic of Kenya"), ("كيني", "كينية", "كينيا")),
    ("Kosovar", ("RKS", "XKX"), ("Kosovo", "Kosovan", "Republic of Kosovo"), ("كوسوفي", "كوسوفو")),
    ("Kuwaiti", ("KWT",), ("Kuwait", "State of Kuwait"), ("كويتي", "كويتية", "الكويت")),
    ("Kyrgyz", ("KGZ",), ("Kyrgyzstan", "Kyrgyzstani"), ("قيرغيزي", "قيرغيزستان")),
    ("Latvian", ("LVA",), ("Latvia", "Republic of Latvia"), ("لاتفي", "لاتفية", "لاتفيا")),
    ("Lebanese", ("LBN",), ("Lebanon", "Lebanese Republic"), ("لبناني", "لبنانية", "لبنان")),
    ("Libyan", ("LBY",), ("Libya", "State of Libya"), ("ليبي", "ليبية", "ليبيا")),
    ("Lithuanian", ("LTU",), ("Lithuania", "Republic of Lithuania"), ("ليتواني", "ليتوانية", "ليتوانيا")),
    ("Malaysian", ("MYS",), ("Malaysia",), ("ماليزي", "ماليزية", "ماليزيا")),
    ("Mauritanian", ("MRT",), ("Mauritania", "Islamic Republic of Mauritania"), ("موريتاني", "موريتانية", "موريتانيا")),
    ("Mexican", ("MEX",), ("Mexico", "United Mexican States"), ("مكسيكي", "مكسيكية", "المكسيك")),
    ("Moldovan", ("MDA",), ("Moldova", "Republic of Moldova"), ("مولدوفي", "مولدوفية", "مولدوفا")),
    ("Mongolian", ("MNG",), ("Mongolia",), ("منغولي", "منغولية", "منغوليا")),
    ("Moroccan", ("MAR",), ("Morocco", "Kingdom of Morocco"), ("مغربي", "مغربية", "المغرب")),
    ("Mozambican", ("MOZ",), ("Mozambique", "Republic of Mozambique"), ("موزمبيقي", "موزمبيق")),
    ("Myanmar", ("MMR",), ("Burma", "Burmese", "Republic of the Union of Myanmar"), ("بورمي", "بورمية", "ميانمار", "بورما")),
    ("Nepalese", ("NPL",), ("Nepal", "Nepali", "Federal Democratic Republic of Nepal"), ("نيبالي", "نيبالية", "نيبال")),
    ("New Zealander", ("NZL",), ("New Zealand", "Kiwi"), ("نيوزيلندي", "نيوزيلندية", "نيوزيلندا")),
    ("Nigerian", ("NGA",), ("Nigeria", "Federal Republic of Nigeria"), ("نيجيري", "نيجيرية", "نيجيريا")),
    ("Norwegian", ("NOR",), ("Norway", "Kingdom of Norway"), ("نرويجي", "نرويجية", "النرويج")),
    ("Omani", ("OMN",), ("Oman", "Sultanate of Oman"), ("عماني", "عمانية", "عُماني", "عمان", "سلطنة عمان")),
    ("Pakistani", ("PAK",), ("Pakistan", "Islamic Republic of Pakistan"), ("باكستاني", "باكستانية", "پاکستانی", "باكستان")),
    ("Palestinian", ("PSE",), ("Palestine", "State of Palestine"), ("فلسطيني", "فلسطينية", "فلسطين")),
    ("Peruvian", ("PER",), ("Peru", "Republic of Peru"), ("بيروفي", "بيروفية", "بيرو")),
    ("Polish", ("POL",), ("Poland", "Pole", "Republic of Poland"), ("بولندي", "بولندية", "بولندا")),
    ("Portuguese", ("PRT",), ("Portugal", "Portuguese Republic"), ("برتغالي", "برتغالية", "البرتغال")),
    ("Qatari", ("QAT",), ("Qatar", "State of Qatar"), ("قطري", "قطرية", "قطر")),
    ("Romanian", ("ROU",), ("Romania",), ("روماني", "رومانيا")),
    ("Russian", ("RUS",), ("Russia", "Russian Federation"), ("روسي", "روسية", "روسيا")),
    ("Rwandan", ("RWA",), ("Rwanda", "Republic of Rwanda"), ("رواندي", "رواندية", "رواندا")),
    ("Saudi", ("SAU",), ("Saudi Arabia", "Saudi Arabian", "Kingdom of Saudi Arabia", "KSA", "K.S.A."), ("سعودي", "سعودية", "السعودية")),
    ("Senegalese", ("SEN",), ("Senegal", "Republic of Senegal"), ("سنغالي", "سنغالية", "السنغال")),
    ("Serbian", ("SRB",), ("Serbia", "Republic of Serbia"), ("صربي", "صربية", "صربيا")),
    ("Sierra Leonean", ("SLE",), ("Sierra Leone",), ("سيراليوني", "سيراليون")),
    ("Singaporean", ("SGP",), ("Singapore", "Republic of Singapore"), ("سنغافوري", "سنغافورية", "سنغافورة")),
    ("Slovak", ("SVK",), ("Slovakia", "Slovak Republic"), ("سلوفاكي", "سلوفاكية", "سلوفاكيا")),
    ("Slovenian", ("SVN",), ("Slovenia", "Slovene", "Republic of Slovenia"), ("سلوفيني", "سلوفينية", "سلوفينيا")),
    ("Somali", ("SOM",), ("Somalia", "Somalian", "Federal Republic of Somalia"), ("صومالي", "صومالية", "الصومال")),
    ("South African", ("ZAF",), ("South Africa", "Republic of South Africa"), ("جنوب أفريقي", "جنوب افريقي", "جنوب أفريقيا", "جنوب افريقيا")),
    ("South Korean", ("KOR",), ("South Korea", "Korea", "Republic of Korea", "Korean"), ("كوري", "كورية", "كوري جنوبي", "كوريا الجنوبية", "كوريا")),
    ("Spanish", ("ESP",), ("Spain", "Spaniard", "Kingdom of Spain"), ("إسباني", "إسبانية", "اسباني", "إسبانيا", "اسبانيا")),
    ("Sri Lankan", ("LKA",), ("Sri Lanka", "Srilankan", "Ceylon", "Democratic Socialist Republic of Sri Lanka"), ("سريلانكي", "سريلانكية", "سيريلانكي", "سيريلانكية", "سريلانكا", "سيريلانكا")),
    ("Sudanese", ("SDN",), ("Sudan", "Republic of the Sudan"), ("سوداني", "سودانية", "السودان")),
    ("Swedish", ("SWE",), ("Sweden", "Swede", "Kingdom of Sweden"), ("سويدي", "سويدية", "السويد")),
    ("Swiss", ("CHE",), ("Switzerland", "Swiss Confederation"), ("سويسري", "سويسرية", "سويسرا")),
    ("Syrian", ("SYR",), ("Syria", "Syrian Arab Republic"), ("سوري", "سورية", "سوريا")),
    ("Tajik", ("TJK",), ("Tajikistan", "Tajikistani"), ("طاجيكي", "طاجيكستان")),
    ("Tanzanian", ("TZA",), ("Tanzania", "United Republic of Tanzania"), ("تنزاني", "تنزانية", "تنزانيا")),
    ("Thai", ("THA",), ("Thailand", "Kingdom of Thailand"), ("تايلاندي", "تايلاندية", "تايلندي", "تايلاند")),
    ("Tunisian", ("TUN",), ("Tunis", "Tunisia", "Tunisian Republic"), ("تونسي", "تونسية", "تونس")),
    ("Turkish", ("TUR",), ("Turkey", "Türkiye", "Turkiye", "Republic of Turkey", "Turk"), ("تركي", "تركية", "تركيا")),
    ("Turkmen", ("TKM",), ("Turkmenistan",), ("تركماني", "تركمانستان")),
    ("Ugandan", ("UGA",), ("Uganda", "Republic of Uganda"), ("أوغندي", "أوغندية", "اوغندي", "اوغندية", "أوغندا", "اوغندا")),
    ("Ukrainian", ("UKR",), ("Ukraine",), ("أوكراني", "أوكرانية", "اوكراني", "اوكرانية", "أوكرانيا", "اوكرانيا")),
    ("Uzbek", ("UZB",), ("Uzbekistan", "Uzbekistani", "Republic of Uzbekistan"), ("أوزبكي", "أوزبكية", "اوزبكي", "أوزبكستان")),
    ("Venezuelan", ("VEN",), ("Venezuela", "Bolivarian Republic of Venezuela"), ("فنزويلي", "فنزويلية", "فنزويلا")),
    ("Vietnamese", ("VNM",), ("Vietnam", "Viet Nam", "Socialist Republic of Vietnam"), ("فيتنامي", "فيتنامية", "فيتنام")),
    ("Yemeni", ("YEM",), ("Yemen", "Yemenite", "Republic of Yemen"), ("يمني", "يمنية", "اليمن")),
    ("Zambian", ("ZMB",), ("Zambia", "Republic of Zambia"), ("زامبي", "زامبية", "زامبيا")),
    ("Zimbabwean", ("ZWE",), ("Zimbabwe", "Republic of Zimbabwe"), ("زيمبابوي", "زيمبابوية")),
]

KNOWN_NATIONALITIES: list[str] = sorted(entry[0] for entry in _NATIONALITY_DATA)

_ICAO_MAP: dict[str, str] = {}
_EXACT_MAP: dict[str, str] = {}
_LATIN_DEMONYMS: list[tuple[str, str]] = []
_LATIN_COUNTRIES: list[tuple[str, str]] = []
_ARABIC_TERMS: list[tuple[str, str]] = []


def _norm_key(s: str) -> str:
    s = _BIDI_RE.sub("", s or "")
    s = _TATWEEL_RE.sub("", s)
    s = re.sub(r"[\s./_,;:\-–—()]+", " ", s).strip().casefold()
    return s


for _canon, _codes, _variants, _arabic in _NATIONALITY_DATA:
    for _c in _codes:
        _clean_code = _c.replace("<", "").strip().upper()
        if _clean_code:
            _ICAO_MAP[_clean_code] = _canon
        _ICAO_MAP[_c.strip().upper()] = _canon
    _EXACT_MAP[_norm_key(_canon)] = _canon
    _LATIN_DEMONYMS.append((_canon, _canon))
    for _v in _variants:
        _EXACT_MAP[_norm_key(_v)] = _canon
        # Short 2-letter acronyms like "US" are handled only in exact/label contexts, not weak text scans
        if len(_v) >= 3 and _v.lower() not in ("us", "uk", "prc", "ksa", "uae"):
            # Separate demonym-ish vs country names where helpful; both work in phrase/label,
            # while weak text scan checks unambiguous demonyms and address/origin countries.
            if any(w in _v.lower() for w in ("republic", "kingdom", "state", "federation", "union", "united", "land", "stan", "ia", "ea", "oa", "ca", "co", "il", "an", "on", "ey", "ye", "al", "ar", "el", "en", "in", "it", "ol", "ot", "ut", "uz")) and _v != "Jordan":
                _LATIN_COUNTRIES.append((_v, _canon))
            else:
                _LATIN_DEMONYMS.append((_v, _canon))
        elif _v.upper() in ("UAE", "USA", "UK", "KSA"):
            _LATIN_COUNTRIES.append((_v, _canon))
    for _ar in _arabic:
        _EXACT_MAP[_norm_key(_ar)] = _canon
        _ARABIC_TERMS.append((_ar, _canon))

# Ensure countries like India, Iraq, Egypt, Jordan, Yemen, Sudan, Nepal, China, Japan, Cuba, Oman, Qatar, Iran, etc.
# are matched in phrase/address cues and kept distinct from demonyms where needed.
_EXPLICIT_COUNTRIES = {
    "India", "Pakistan", "Iraq", "Egypt", "Syria", "Jordan", "Lebanon", "Yemen", "Sudan", "Turkey", "Türkiye",
    "Iran", "Saudi Arabia", "United Arab Emirates", "UAE", "Kuwait", "Oman", "Qatar", "Bahrain", "Sri Lanka",
    "Bangladesh", "Nepal", "Philippines", "Indonesia", "Malaysia", "Vietnam", "Thailand", "China", "Japan",
    "South Korea", "Korea", "Kenya", "Uganda", "Ethiopia", "Nigeria", "Ghana", "South Africa", "Morocco",
    "Tunisia", "Algeria", "Palestine", "Afghanistan", "United Kingdom", "Britain", "Great Britain", "UK",
    "United States", "USA", "Canada", "Australia", "Germany", "France", "Italy", "Spain", "Netherlands",
    "Poland", "Romania", "Russia", "Ukraine", "Brazil", "Mexico", "Uzbekistan", "Kazakhstan", "Azerbaijan",
    "Georgia", "Armenia", "Serbia", "Bosnia", "Croatia", "Greece", "Portugal", "Sweden", "Norway", "Denmark",
    "Finland", "Ireland", "Switzerland", "Austria", "Belgium", "Czechia", "Czech Republic", "Hungary", "Bulgaria",
    "Myanmar", "Burma", "Cambodia", "Singapore", "New Zealand", "Colombia", "Argentina", "Peru", "Venezuela",
    "Cameroon", "Tanzania", "Zimbabwe", "Rwanda", "Somalia", "Eritrea", "Libya",
}
_CANON_DEMONYMS_SET = {e[0] for e in _NATIONALITY_DATA}

_AMBIGUOUS_WEAK_TERMS = {
    "pole", "polish", "finn", "dane", "kiwi", "turk", "english", "persian", "burma", "us", "uk", "prc", "ksa", "uae",
}

# Build regexes sorted longest-first
_WEAK_DEMONYMS = sorted(
    {
        term: canon
        for term, canon in _LATIN_DEMONYMS
        if term not in _EXPLICIT_COUNTRIES and term.lower() not in _AMBIGUOUS_WEAK_TERMS
    }.items(),
    key=lambda kv: -len(kv[0]),
)
_WEAK_DEMONYM_RE = re.compile(
    r"(?<![A-Za-z])(" + "|".join(re.escape(t) for t, _ in _WEAK_DEMONYMS) + r")(?![A-Za-z])",
    re.I,
)
_WEAK_DEMONYM_LOOKUP = {t.casefold(): c for t, c in _WEAK_DEMONYMS}

_ALL_LATIN_TERMS = sorted(
    dict(_LATIN_DEMONYMS + _LATIN_COUNTRIES + [(c, _EXACT_MAP[_norm_key(c)]) for c in _EXPLICIT_COUNTRIES if _norm_key(c) in _EXACT_MAP]).items(),
    key=lambda kv: -len(kv[0]),
)
_ALL_LATIN_RE = re.compile(
    r"(?<![A-Za-z])(" + "|".join(re.escape(t) for t, _ in _ALL_LATIN_TERMS) + r")(?![A-Za-z])",
    re.I,
)
_ALL_LATIN_LOOKUP = {t.casefold(): c for t, c in _ALL_LATIN_TERMS}

_ARABIC_TERMS_SORTED = sorted(_ARABIC_TERMS, key=lambda kv: -len(kv[0]))
_ARABIC_TERM_RE = re.compile(
    r"(?<![\u0600-\u06FF])(" + "|".join(re.escape(t) for t, _ in _ARABIC_TERMS_SORTED) + r")(?![\u0600-\u06FF])"
)
_ARABIC_TERM_LOOKUP = {t: c for t, c in _ARABIC_TERMS_SORTED}


def _clean_text(text: str) -> str:
    s = _BIDI_RE.sub("", text or "")
    s = _TATWEEL_RE.sub("", s)
    return s.replace("\xa0", " ").replace("\r", "")


def icao_to_nationality(code: str) -> str:
    """Map an ICAO 9303 3-letter country/nationality code (e.g. 'IND', 'D<<') to canonical demonym, or ''."""
    raw = (code or "").strip().upper()
    if not raw:
        return ""
    if raw in _ICAO_MAP:
        return _ICAO_MAP[raw]
    stripped = raw.replace("<", "").strip()
    if stripped in _ICAO_MAP:
        return _ICAO_MAP[stripped]
    return ""


def normalize_nationality(raw: str) -> str:
    """Normalize a nationality or country string (including bilingual/Arabic/ISO codes) to a canonical demonym.

    Unknown non-empty values are returned cleaned rather than discarded so user custom values survive.
    """
    cleaned = re.sub(r"\s+", " ", _clean_text(raw or "")).strip(" :/-|,;•*")
    if not cleaned:
        return ""

    # Pure ICAO 3-letter code (or D<<)
    upper = cleaned.upper()
    if re.fullmatch(r"[A-Z<]{1,3}", upper):
        mapped = icao_to_nationality(upper)
        if mapped:
            return mapped

    # Exact match on the whole cleaned string
    exact = _EXACT_MAP.get(_norm_key(cleaned))
    if exact:
        return exact

    # Bilingual like "Indian  هندي" or "Republic of India / الهند": prefer Latin canonical match first
    m_lat = _ALL_LATIN_RE.search(cleaned)
    if m_lat:
        hit = _ALL_LATIN_LOOKUP.get(m_lat.group(1).casefold())
        if hit:
            return hit

    # Arabic/Kurdish match
    m_ar = _ARABIC_TERM_RE.search(cleaned)
    if m_ar:
        hit = _ARABIC_TERM_LOOKUP.get(m_ar.group(1))
        if hit:
            return hit

    # Strip Arabic part if Latin text remains
    if _ARABIC_CHAR_RE.search(cleaned):
        latin_parts = re.findall(r"[A-Za-z][A-Za-z0-9 .,'()\-&/]*", cleaned)
        best = " ".join(p.strip() for p in latin_parts if p.strip()).strip(" :/-|")
        if len(best) >= 2:
            return _EXACT_MAP.get(_norm_key(best), best)

    return cleaned


_LABEL_RE = re.compile(
    r"(?:country\s+of\s+(?:citizenship|nationality|origin)|"
    r"nationalit[yé]|citizenship|citizen\s+of|nationality\s*/\s*citizenship|"
    r"الجنسية|ڕ[ه‌ه]گ[ه‌ه]زنام[ه‌ه])\s*[:\-–/]?",
    re.I,
)

_OTHER_LABEL_RE = re.compile(
    r"^(?:full\s+name|name|date\s+of\s+birth|dob|passport\s*(?:no|number|type|issue|expiry)|"
    r"visa\s*(?:no|number|type|issue|expiry)|entry\s+visa|application\s+no|date\s+of\s+issue|"
    r"entry\s+validity|duration\s+of\s+stay|issuing\s+authority|requester|address|e-?mail|mobile|phone|"
    r"marital\s+status|gender|sex|religion|languages?|skills?|education|experience|"
    r"الاسم|تاريخ\s*الميلاد|رقم\s*الجواز|نوع\s*الجواز|رقم\s*سمة|تاريخ\s*[إا]صدار|البريد|رقم\s*الهاتف)\b",
    re.I,
)

_BOILERPLATE_LINE_RE = re.compile(
    r"republic\s+of\s+iraq|ministry\s+of\s+interior|directorate\s+of\s+nationality|"
    r"iraq\s+electronic\s+visa|electronic\s+visa|visa\s+information|requester\s+information|"
    r"جمهورية\s+العراق|وزارة\s+الداخلية|سمة\s+دخول\s+العراق|معلومات\s+الزائر|"
    r"passport\s+and\s+nationality|nationality\s+and\s+passports",
    re.I,
)

_LANGUAGE_LINE_RE = re.compile(
    r"\b(?:languages?|linguistic|fluent(?:\s+in)?|proficien(?:t|cy)|mother\s+tongue|native\s+speaker|"
    r"spoken|speak(?:s|ing)?|read(?:ing)?\s+and\s+writ(?:e|ing)|bilingual)\b|اللغات",
    re.I,
)

_LOCATION_HINT_RE = re.compile(
    r"\b(?:address|location|residence|residing|city|country|based\s+in|from|born\s+in|birth\s*place|place\s+of\s+birth|"
    r"home\s+country|passport\s+holder|citizenship)\b",
    re.I,
)

_PHRASE_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\b([A-Za-z][A-Za-z ]{2,24}?)\s+(?:national|citizen|passport(?:\s+holder)?)\b", re.I), 1),
    (re.compile(r"\b(?:passport\s+(?:of|country|issued\s+by)|citizen\s+of|national\s+of)\s*[:\-–]?\s*([A-Za-z][A-Za-z .]{2,32})", re.I), 1),
    (re.compile(r"\b(?:place\s+of\s+birth|birth\s*place|born\s+in|home\s+country|country\s+of\s+origin)\s*[:\-–]\s*(.+)$", re.I), 1),
]


def _extract_known_from_chunk(chunk: str) -> list[str]:
    """Extract all known canonical nationalities mentioned in `chunk` (Latin + Arabic), ordered by appearance."""
    hits: list[tuple[int, str]] = []
    for m in _ALL_LATIN_RE.finditer(chunk):
        canon = _ALL_LATIN_LOOKUP.get(m.group(1).casefold())
        if canon:
            hits.append((m.start(), canon))
    for m in _ARABIC_TERM_RE.finditer(chunk):
        canon = _ARABIC_TERM_LOOKUP.get(m.group(1))
        if canon:
            hits.append((m.start(), canon))
    hits.sort(key=lambda x: x[0])
    out: list[str] = []
    for _, c in hits:
        if c not in out:
            out.append(c)
    return out


def _strip_label_chunks(line: str) -> str:
    s = _LABEL_RE.sub(" ", line)
    # Also strip bilingual slash-separated labels like "الجنسيـــــــــة / ڕه‌گه‌زنامه‌ /"
    s = re.sub(r"(?:^|\s)[/:|]+(?:\s|$)", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" :/-|")
    return s


def _is_usable_value_line(line: str) -> bool:
    if not line.strip() or _BOILERPLATE_LINE_RE.search(line) or _OTHER_LABEL_RE.search(line):
        return False
    if _LABEL_RE.search(line):
        return False
    return True


def _detect_mrz_nationality(cleaned: str, record) -> None:
    try:
        from .mrz import parse_mrz
        mz = parse_mrz(cleaned)
    except (ImportError, ValueError, RuntimeError):
        _log.debug("MRZ parsing failed during nationality detection", exc_info=True)
        mz = None
    if mz:
        nat = icao_to_nationality(mz.get("nationality_code", "")) or icao_to_nationality(mz.get("country", ""))
        if nat:
            record([nat], "mrz", "high")


def _extract_value_from_line(line: str, *, allow_fallback: bool) -> list[str]:
    found = _extract_known_from_chunk(line)
    if not found and allow_fallback and len(line) <= 40 and not _OTHER_LABEL_RE.search(line):
        normed = normalize_nationality(line)
        if normed and len(normed) >= 2 and not any(ch.isdigit() for ch in normed):
            found = [normed]
    return found


def _detect_label_nationality(lines: list[str], record) -> None:
    for idx, line in enumerate(lines):
        if _BOILERPLATE_LINE_RE.search(line) or not _LABEL_RE.search(line):
            continue
        rem = _strip_label_chunks(line)
        found = _extract_value_from_line(rem, allow_fallback=True) if rem else []
        if not found and idx + 1 < len(lines) and _is_usable_value_line(lines[idx + 1]):
            nxt = lines[idx + 1]
            found = _extract_known_from_chunk(nxt)
            if not found and len(nxt) <= 40 and not any(ch.isdigit() for ch in nxt):
                found = [normalize_nationality(nxt)]
        if not found and idx > 0 and _is_usable_value_line(lines[idx - 1]):
            prv = lines[idx - 1]
            found = _extract_known_from_chunk(prv)
            if not found and len(prv) <= 40 and not any(ch.isdigit() for ch in prv):
                found = [normalize_nationality(prv)]
        if found:
            record(found, "label", "high")


def _detect_phrase_nationality(lines: list[str], record) -> None:
    for line in lines:
        if _BOILERPLATE_LINE_RE.search(line) or _LANGUAGE_LINE_RE.search(line):
            continue
        for rx, grp in _PHRASE_PATTERNS:
            for m in rx.finditer(line):
                hits = _extract_known_from_chunk(m.group(grp))
                if hits:
                    record(hits, "phrase", "medium")


def _detect_weak_nationality(lines: list[str], record) -> None:
    for line in lines:
        if _BOILERPLATE_LINE_RE.search(line) or _LANGUAGE_LINE_RE.search(line):
            continue
        line_hits: list[tuple[int, str]] = []
        for m in _WEAK_DEMONYM_RE.finditer(line):
            canon = _WEAK_DEMONYM_LOOKUP.get(m.group(1).casefold())
            if canon:
                line_hits.append((m.start(), canon))
        if _LOCATION_HINT_RE.search(line) or "," in line:
            for m in _ALL_LATIN_RE.finditer(line):
                canon = _ALL_LATIN_LOOKUP.get(m.group(1).casefold())
                if canon:
                    line_hits.append((m.start(), canon))
        for m in _ARABIC_TERM_RE.finditer(line):
            canon = _ARABIC_TERM_LOOKUP.get(m.group(1))
            if canon:
                line_hits.append((m.start(), canon))
        if line_hits:
            line_hits.sort(key=lambda x: x[0])
            record([c for _, c in line_hits], "text", "low")


def detect_nationality_detailed(text: str, *, include_weak: bool = True) -> dict[str, Any]:
    """Detect nationality from document text using tiered signals.

    Returns:
        {"nationality": str, "candidates": list[str], "source": str, "confidence": str}
    """
    cleaned = _clean_text(text or "")
    if not cleaned.strip():
        return {"nationality": "", "candidates": [], "source": "", "confidence": ""}

    candidates: list[str] = []
    primary = ""
    primary_source = ""
    primary_conf = ""

    def _record(vals: list[str], source: str, conf: str) -> None:
        nonlocal primary, primary_source, primary_conf
        for v in vals:
            if v and v not in candidates:
                candidates.append(v)
                if not primary:
                    primary = v
                    primary_source = source
                    primary_conf = conf

    _detect_mrz_nationality(cleaned, _record)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    _detect_label_nationality(lines, _record)
    _detect_phrase_nationality(lines, _record)
    if include_weak:
        _detect_weak_nationality(lines, _record)

    return {
        "nationality": primary,
        "candidates": candidates,
        "source": primary_source,
        "confidence": primary_conf,
    }


def detect_nationalities(text: str, *, include_weak: bool = True) -> list[str]:
    """Return candidate canonical nationalities ordered best-first."""
    return list(detect_nationality_detailed(text, include_weak=include_weak)["candidates"])


def detect_nationality(text: str, *, include_weak: bool = True) -> str:
    """Return the best detected canonical nationality, or '' if none found."""
    return str(detect_nationality_detailed(text, include_weak=include_weak)["nationality"])


@dataclass(frozen=True)
class NationalityCandidate:
    nationality: str
    source: str
    confidence: str
    context: str = ""


def _snippet_for(lines: list[str], nat: str, source: str) -> str:
    """Return a short human-readable context line from `lines` matching `nat` / `source`."""
    if not lines:
        return ""
    if source == "mrz":
        for ln in lines:
            if "<<" in ln and len(ln) >= 20:
                return ln[:64]
    if source == "label":
        for ln in lines:
            if _LABEL_RE.search(ln):
                return ln[:64]
    low = nat.casefold()
    for ln in lines:
        if low in ln.casefold():
            return ln[:64]
    for ln in lines:
        if nat in _extract_known_from_chunk(ln):
            return ln[:64]
    return lines[0][:64]


def extract_nationality_candidates(text: str) -> list[NationalityCandidate]:
    """Extract selectable nationality candidates from pasted/typed text (messages, MRZ, snippets, country/code)."""
    cleaned = _clean_text(text or "")
    stripped = cleaned.strip()
    if not stripped:
        return []

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    out: list[NationalityCandidate] = []
    seen: set[str] = set()

    def _add(nat: str, source: str, conf: str, ctx: str = "") -> None:
        if not nat or nat in seen:
            return
        seen.add(nat)
        out.append(NationalityCandidate(nationality=nat, source=source, confidence=conf, context=ctx))

    det = detect_nationality_detailed(cleaned, include_weak=True)
    for i, cand in enumerate(det["candidates"]):
        src = det["source"] if i == 0 else "text"
        conf = det["confidence"] if i == 0 else "low"
        _add(cand, src, conf, _snippet_for(lines, cand, src))

    # Also catch bare ICAO codes (e.g. "IND", "PHL") or bare country names (e.g. "India", "Philippines")
    # that weak-mode document detection intentionally skips when there is no location hint/comma.
    if not out:
        upper = stripped.upper()
        if re.fullmatch(r"[A-Z<]{1,3}", upper):
            mapped = icao_to_nationality(upper)
            if mapped:
                _add(mapped, "code", "high", stripped)
        if not out:
            for ln in lines:
                if _BOILERPLATE_LINE_RE.search(ln) or _LANGUAGE_LINE_RE.search(ln):
                    continue
                for hit in _extract_known_from_chunk(ln):
                    _add(hit, "text", "medium", ln[:64])
        if not out:
            # Check standalone 3-letter ICAO codes inside short pasted text (e.g. "Nationality IND")
            for m in re.finditer(r"\b([A-Z]{3})\b", stripped):
                mapped = icao_to_nationality(m.group(1))
                if mapped:
                    _add(mapped, "code", "medium", m.group(1))

    return out


def fetch_nationality_from_sheets(
    sources,
    *,
    name: str = "",
    passport_no: str = "",
    threshold: float = 0.55,
    limit: int = 5,
) -> dict[str, Any]:
    """Fetch canonical nationality candidate(s) from configured candidate sheet sources."""
    if not sources or (not (name or "").strip() and not (passport_no or "").strip()):
        return {"nationality": "", "candidates": [], "source": "", "confidence": ""}
    try:
        from .candidate_lookup import match_candidate_in_sources
        hits, _ = match_candidate_in_sources(
            sources,
            name=(name or "").strip(),
            passport_no=(passport_no or "").strip(),
            threshold=threshold,
            limit=limit,
        )
    except (OSError, ValueError, RuntimeError):
        _log.debug("Candidate sheet nationality lookup failed", exc_info=True)
        return {"nationality": "", "candidates": [], "source": "", "confidence": ""}

    cands: list[str] = []
    for h in hits:
        raw = h.field_map().get("nationality", "")
        if raw:
            nat = normalize_nationality(raw)
            if nat and nat not in cands:
                cands.append(nat)
    primary = cands[0] if cands else ""
    return {
        "nationality": primary,
        "candidates": cands,
        "source": "candidate sheet" if primary else "",
        "confidence": "medium" if primary else "",
    }


_SOURCE_RANK = {"mrz": 0, "label": 1, "phrase": 2, "text": 3}


def _infer_passport_from_text(text: str) -> str:
    try:
        from .mrz import parse_mrz
        mz = parse_mrz(text)
        if mz and mz.get("number"):
            return str(mz["number"]).strip()
    except (ImportError, ValueError, RuntimeError):
        _log.debug("MRZ passport extraction failed during nationality scan", exc_info=True)
    return ""


def _score_document_nationalities(
    docs: list[tuple[str, str, bool]],
    passport_no: str,
) -> tuple[list[tuple[int, int, int, str, str, str, list[str]]], str]:
    scored: list[tuple[int, int, int, str, str, str, list[str]]] = []
    inferred_pp = (passport_no or "").strip()

    for idx, (label, text, is_passport) in enumerate(docs):
        if not (text or "").strip():
            continue
        if not inferred_pp:
            inferred_pp = _infer_passport_from_text(text)
        det = detect_nationality_detailed(text, include_weak=True)
        if not det["nationality"]:
            continue
        src = det["source"] or "text"
        doc_prio = 0 if is_passport else (1 if "visa" in (label or "").lower() else 2)
        scored.append((
            _SOURCE_RANK.get(src, 9),
            doc_prio,
            idx,
            det["nationality"],
            f"{label} ({src})" if label else src,
            det["confidence"] or "low",
            list(det["candidates"]),
        ))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return scored, inferred_pp


def _merge_scored_nationalities(
    scored: list[tuple[int, int, int, str, str, str, list[str]]],
) -> tuple[str, str, str, list[str]]:
    candidates: list[str] = []
    primary = ""
    primary_source = ""
    primary_conf = ""
    for _sr, _dp, _idx, nat, src_label, conf, cands in scored:
        if not primary:
            primary = nat
            primary_source = src_label
            primary_conf = conf
        for c in cands:
            if c and c not in candidates:
                candidates.append(c)
    return primary, primary_source, primary_conf, candidates


def detect_nationality_from_documents(
    docs: list[tuple[str, str, bool]],
    *,
    name: str = "",
    passport_no: str = "",
    sheet_sources=None,
) -> dict[str, Any]:
    """Detect nationality across multiple documents (passports prioritized) with candidate-sheet fallback.

    Args:
        docs: Sequence of `(label, text, is_passport)` tuples.
        name: Candidate full name for sheet fallback.
        passport_no: Candidate passport number for sheet fallback (also extracted from MRZ if empty).
        sheet_sources: Optional list of `SheetSource` for fallback fetch.

    Returns:
        {"nationality": str, "candidates": list[str], "source": str, "confidence": str}
    """
    scored, inferred_pp = _score_document_nationalities(docs, passport_no)
    primary, primary_source, primary_conf, candidates = _merge_scored_nationalities(scored)

    if sheet_sources and not primary:
        sheet_res = fetch_nationality_from_sheets(sheet_sources, name=name, passport_no=inferred_pp)
        if sheet_res["nationality"]:
            primary = sheet_res["nationality"]
            primary_source = sheet_res["source"]
            primary_conf = sheet_res["confidence"]
            for c in sheet_res["candidates"]:
                if c and c not in candidates:
                    candidates.append(c)

    return {
        "nationality": primary,
        "candidates": candidates,
        "source": primary_source,
        "confidence": primary_conf,
    }
