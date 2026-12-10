/* Text normalization, digit unification, room/unit mapping, and multi-item line splitting */
(function (app) {
  'use strict';

  const ARABIC_DIGITS = {
    '٠': '0', '١': '1', '٢': '2', '٣': '3', '٤': '4',
    '٥': '5', '٦': '6', '٧': '7', '٨': '8', '٩': '9',
    '۰': '0', '۱': '1', '۲': '2', '۳': '3', '۴': '4',
    '۵': '5', '۶': '6', '۷': '7', '۸': '8', '۹': '9'
  };

  function toWesternDigits(str) {
    if (!str) return '';
    return String(str).replace(/[٠-٩۰-۹]/g, function (d) {
      return ARABIC_DIGITS[d] || d;
    });
  }

  function cleanRawLine(str) {
    if (!str) return '';
    let s = toWesternDigits(str);
    // Strip invisible bidi/zero-width formatting marks and narrow NBSP
    s = s.replace(/[\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF\u00A0\u202F]/g, ' ');
    // Normalize curly quotes/apostrophes (e.g. Mother’s -> Mother's)
    s = s.replace(/[\u2018\u2019\u02BC]/g, "'").replace(/[\u201C\u201D]/g, '"');
    // Strip WhatsApp status markers
    s = s.replace(/<This message was edited>/gi, '')
         .replace(/<Media omitted>/gi, '')
         .replace(/This message was deleted/gi, '');
    // Strip leading bullets (●, •, ▪, ▸) and trailing status emojis (❌, 🚫, 👈, 👉, ✅, ⚠️)
    s = s.replace(/^[\s●•▪▸\-*]+(?=\S)/, function (m) {
      // Preserve leading '*' markdown if directly attached to text/digits, only strip bullet symbols
      return m.replace(/[●•▪▸]/g, '');
    });
    s = s.replace(/[❌🚫👈👉✅⚠️\uFE0F]+/g, ' ');
    return s.replace(/[ \t]+/g, ' ').trim();
  }

  function stripMarkdown(str) {
    if (!str) return '';
    return String(str).replace(/[*_~`]/g, '');
  }

  function normAr(str) {
    if (!str) return '';
    let s = toWesternDigits(str);
    // Remove Arabic diacritics (tashkeel) and tatweel
    s = s.replace(/[\u064B-\u065F\u0670\u0640]/g, '');
    // Unify alef, taa marbuta, alif maqsura, hamza forms
    s = s.replace(/[أإآ]/g, 'ا')
         .replace(/ة/g, 'ه')
         .replace(/ى/g, 'ي')
         .replace(/ؤ/g, 'و')
         .replace(/ئ/g, 'ي');
    // Unify glued domain words
    s = s.replace(/عصاطبل/g, 'عصا طبل')
         .replace(/بثلاجه/g, 'ثلاجه')
         .replace(/للانفاق/g, 'للانفاق')
         .replace(/والعصا/g, 'و العصا')
         .replace(/وورك/g, 'و ورك')
         .replace(/وصدر/g, 'و صدر')
         .replace(/وجناح/g, 'و جناح');
    s = s.replace(/[.:،,;؛"'*()\[\]{}]/g, ' ');
    return s.replace(/\s+/g, ' ').trim();
  }

  const EN_TYPO_MAP = [
    [/\bcartoons?\b/g, 'carton'],
    [/\bbalk\b|\bballk\b/g, 'bulk'],
    [/\bshawerma\b|\bshawrema\b/g, 'shawarma'],
    [/\bfilets?\b|\bfillets?\b/g, 'fillet'],
    [/\bkentucky\b/g, 'kfc'],
    [/\bbalts?\b|\bpallets?\b/g, 'pallet'],
    [/\btunel\b/g, 'tunnel'],
    [/\bdegraed\b|\bdrgrade\b|\bdegrad\b/g, 'degrade'],
    [/\bpisces\b|\bpices\b/g, 'pieces'],
    [/\bbreaths\b/g, 'breast'],
    [/\btinder\b/g, 'tender'],
    [/\bmather'?s?\b|\bmothers'?s?\b/g, 'mother'],
    [/\bmother'?s\b/g, 'mother'],
    [/\bhealing\b/g, 'deboning'],
    [/\bunsanded\b/g, 'uncleaned'],
    [/\bsoupr\b/g, 'super'],
    [/\bdash\b/g, 'dishes'],
    [/\bmanid\b/g, 'mandi'],
    [/\bboxes\b/g, 'box'],
    [/\bstands\b/g, 'stand'],
    [/\bwings\b/g, 'wing'],
    [/\bdrumsticks\b/g, 'drumstick'],
    [/\bthighs\b/g, 'thigh'],
    [/\breturns\b|\breturned\b/g, 'return'],
    [/\bweights\b/g, 'weight'],
    [/\blivers\b/g, 'liver'],
    [/\bhearts\b/g, 'heart'],
    [/\bgizzards\b/g, 'gizzard'],
    [/\bskips\b/g, 'skip'],
    [/\btrolleys\b/g, 'trolley'],
    [/\bfor\b|\band\b|\bwith\b|\bfrom\b|\bof\b|\bthe\b/g, ' ']
  ];

  function normEn(str) {
    if (!str) return '';
    let s = toWesternDigits(str).toLowerCase();
    s = stripMarkdown(s);
    s = s.replace(/ريش/g, 'feathers');
    s = s.replace(/[+&,./\\:;()\[\]{}'"`\-]+/g, ' ');
    for (let i = 0; i < EN_TYPO_MAP.length; i++) {
      s = s.replace(EN_TYPO_MAP[i][0], EN_TYPO_MAP[i][1]);
    }
    return s.replace(/\s+/g, ' ').trim();
  }

  function normEnLight(str) {
    if (!str) return '';
    return stripMarkdown(toWesternDigits(str))
      .toLowerCase()
      .replace(/ريش/g, 'feathers')
      .replace(/[^\w\s+/\-']/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function tokenSetKey(str, lang) {
    const n = lang === 'ar' ? normAr(str) : normEn(str);
    if (!n) return '';
    const tokens = n.split(/\s+/).filter(Boolean);
    const seen = Object.create(null);
    const uniq = [];
    for (let i = 0; i < tokens.length; i++) {
      if (!seen[tokens[i]]) {
        seen[tokens[i]] = true;
        uniq.push(tokens[i]);
      }
    }
    uniq.sort();
    return uniq.join(' ');
  }

  function hasArabic(str) {
    return /[\u0600-\u06FF]/.test(str || '');
  }

  function hasEnglish(str) {
    return /[A-Za-z]/.test(str || '');
  }

  function normRoom(str) {
    if (!str) return '';
    const s = normAr(toWesternDigits(str));
    // F 13 / F13 / f 9
    let m = s.match(/\b[fF]\s*[-#]?\s*(\d{1,2})\b/);
    if (m) return 'F' + parseInt(m[1], 10);
    // ثلاجه 13 / بثلاجه 13 / ثلاجه13
    m = s.match(/(?:ثلاجه|fridge|room)\s*[-#]?\s*(\d{1,2})\b/i);
    if (m) return 'F' + parseInt(m[1], 10);
    if (/ثلاجه\s*الفريش/i.test(s)) return 'Fresh Fridge';
    if (/بوكس\s*فريزر|box\s*freez/i.test(s)) return 'Box Freezer';
    if (/للانفاق|انفاق|tunnel/i.test(s)) return 'Tunnel';
    if (/الصاله|صاله|hall/i.test(s)) return 'Hall';
    if (/المجزر|مجزر|slaughter/i.test(s)) return 'Slaughterhouse';
    return '';
  }

  const UNIT_MAP = {
    'pallet': 'Pallet', 'pallets': 'Pallet', 'plt': 'Pallet', 'balt': 'Pallet', 'balts': 'Pallet',
    'بالته': 'Pallet', 'باليت': 'Pallet', 'باليته': 'Pallet', 'باليتات': 'Pallet',
    'box': 'Box', 'boxes': 'Box', 'بوكس': 'Box', 'صندوق': 'Box',
    'cartoon': 'Carton', 'cartoons': 'Carton', 'carton': 'Carton', 'cartons': 'Carton',
    'كرتون': 'Carton', 'كرتونه': 'Carton', 'كراتين': 'Carton',
    'stand': 'Stand', 'stands': 'Stand', 'ستاند': 'Stand',
    'skip': 'Skip', 'skips': 'Skip', 'سكيب': 'Skip', 'اسكيبه': 'Skip', 'سكيبه': 'Skip',
    'trolley': 'Trolley', 'trolleys': 'Trolley', 'ترولي': 'Trolley', 'تروليات': 'Trolley',
    'tray': 'Tray', 'trays': 'Tray', 'dish': 'Tray', 'dishes': 'Tray', 'اطباق': 'Tray', 'طبق': 'Tray',
    'bag': 'Bag', 'bags': 'Bag', 'اكياس': 'Bag', 'كيس': 'Bag',
    'kg': 'Kg', 'kgs': 'Kg', 'كجم': 'Kg', 'كيلو': 'Kg',
    'drum': 'Drum', 'حلل': 'Drum', 'حله': 'Drum',
    'pcs': 'Pcs', 'piece': 'Pcs', 'pieces': 'Pcs'
  };

  function normUnit(str, fallback) {
    if (!str) return fallback || 'Pallet';
    const raw = normAr(String(str)).toLowerCase().trim();
    if (UNIT_MAP[raw]) return UNIT_MAP[raw];
    const parts = raw.split(/\s+/);
    for (let i = 0; i < parts.length; i++) {
      if (UNIT_MAP[parts[i]]) return UNIT_MAP[parts[i]];
    }
    return fallback || 'Pallet';
  }

  /**
   * Splits lines containing two horizontal items or an inline Date + Item separated by >=3 spaces,
   * e.g. "أحشاء. 3    مندي 5" or "**Date 01/11*          Grilled Mother's: 6"
   */
  function splitMultiItemLine(rawLine) {
    const cleaned = cleanRawLine(rawLine);
    const spaced = toWesternDigits(rawLine)
      .replace(/[\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF\u202F]/g, ' ')
      .replace(/[\u2018\u2019\u02BC]/g, "'")
      .replace(/<This message was edited>/gi, '')
      .replace(/[❌🚫👈👉✅⚠️\uFE0F]/g, ' ')
      .trim();
    // 1. Inline Date header + item on same line
    const md = spaced.match(/^([*\s]*(?:Date|تاريخ)\s*[*:\s]*\d{1,2}\/\d{1,2}(?:\/\d{2,4})?[*]*)\s{3,}(.+)$/i);
    if (md) {
      return [md[1].trim(), md[2].trim()];
    }
    // 2. Two horizontal items separated by 4+ spaces
    const m = spaced.match(/^([^\d\n]{2,}?[\s.:،]+\*?\d+\*?)\s{4,}([^\d\n]{2,}?[\s.:،]+\*?\d+\*?.*)$/);
    if (m) {
      return [m[1].trim(), m[2].trim()];
    }
    return [cleaned];
  }

  function extractWeightGrade(str) {
    if (!str) return null;
    const s = toWesternDigits(str);
    // Match 3-4 digit poultry weights like 800, 1200, 1700g, ١٦٠٠ غم
    const m = s.match(/(?:^|\s|[^\d/])(\d{3,4})\s*(?:g|gm|gram|غم|جم|جرام)?(?=\s|$|[^\d/])/i);
    if (!m) return null;
    const val = parseInt(m[1], 10);
    if (val >= 600 && val <= 2600 && val % 50 === 0) {
      return val;
    }
    return null;
  }

  function extractDateString(str) {
    if (!str) return '';
    const s = stripMarkdown(toWesternDigits(str));
    // Matches 6/12, 28/07/2026, 3/11 + 4/11, 1.2.3.4/11
    const m = s.match(/(?:date|تاريخ)\s*[:.]?\s*([\d./\s+']+)/i);
    if (m) {
      return m[1].replace(/\s+/g, ' ').replace(/[.\s]+$/, '').trim();
    }
    const d = s.match(/\b(\d{1,2}\/\d{1,2}(?:\/\d{2,4})?)\b/);
    return d ? d[1] : '';
  }

  app.Normalizer = {
    toWesternDigits: toWesternDigits,
    cleanRawLine: cleanRawLine,
    stripMarkdown: stripMarkdown,
    normAr: normAr,
    normEn: normEn,
    normEnLight: normEnLight,
    tokenSetKey: tokenSetKey,
    hasArabic: hasArabic,
    hasEnglish: hasEnglish,
    normRoom: normRoom,
    normUnit: normUnit,
    splitMultiItemLine: splitMultiItemLine,
    extractWeightGrade: extractWeightGrade,
    extractDateString: extractDateString
  };
})(window.ColdStoreApp = window.ColdStoreApp || {});
