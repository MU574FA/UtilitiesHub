/* Zero-dependency fuzzy string & token-set matching for fallback resolution */
(function (app) {
  'use strict';

  function levenshtein(a, b) {
    if (a === b) return 0;
    const alen = a.length;
    const blen = b.length;
    if (alen === 0) return blen;
    if (blen === 0) return alen;

    let prev = new Array(blen + 1);
    let curr = new Array(blen + 1);
    for (let j = 0; j <= blen; j++) prev[j] = j;

    for (let i = 1; i <= alen; i++) {
      curr[0] = i;
      const ca = a.charCodeAt(i - 1);
      for (let j = 1; j <= blen; j++) {
        const cost = ca === b.charCodeAt(j - 1) ? 0 : 1;
        const del = prev[j] + 1;
        const ins = curr[j - 1] + 1;
        const sub = prev[j - 1] + cost;
        curr[j] = del < ins ? (del < sub ? del : sub) : (ins < sub ? ins : sub);
      }
      const tmp = prev;
      prev = curr;
      curr = tmp;
    }
    return prev[blen];
  }

  function ratio(a, b) {
    if (!a || !b) return 0;
    if (a === b) return 1;
    const maxLen = Math.max(a.length, b.length);
    if (maxLen === 0) return 1;
    return 1 - levenshtein(a, b) / maxLen;
  }

  function tokenSetRatio(a, b) {
    if (!a || !b) return 0;
    const ta = a.split(/\s+/).filter(Boolean);
    const tb = b.split(/\s+/).filter(Boolean);
    if (!ta.length || !tb.length) return 0;

    const setA = new Set(ta);
    const setB = new Set(tb);
    const inter = [];
    setA.forEach(function (t) {
      if (setB.has(t)) inter.push(t);
    });
    inter.sort();
    const sInter = inter.join(' ');
    const sA = Array.from(setA).sort().join(' ');
    const sB = Array.from(setB).sort().join(' ');

    const r1 = ratio(sA, sB);
    if (!sInter) return r1;
    const r2 = ratio(sInter, sA);
    const r3 = ratio(sInter, sB);
    // Boost when intersection covers most tokens
    const jaccard = inter.length / (new Set([...ta, ...tb])).size;
    return Math.max(r1, (r2 + r3) * 0.5 * 0.92 + jaccard * 0.08);
  }

  /**
   * Finds top 3 candidate dictionary entries for a query label.
   */
  function findBestMatch(query, dictionary, langHint, threshold) {
    const N = app.Normalizer;
    const isAr = langHint === 'ar' || (!langHint && N.hasArabic(query));
    const qNorm = isAr ? N.normAr(query) : N.normEn(query);
    if (!qNorm || qNorm.length < 2) return { best: null, candidates: [] };

    const thresh = typeof threshold === 'number' ? threshold : 0.76;
    const scored = [];

    for (let i = 0; i < dictionary.length; i++) {
      const entry = dictionary[i];
      const aliases = isAr ? (entry.aliasesAr || []) : (entry.aliasesEn || []);
      let bestScore = 0;
      let bestAlias = '';
      for (let j = 0; j < aliases.length; j++) {
        const aliasRaw = aliases[j];
        const aNorm = isAr ? N.normAr(aliasRaw) : N.normEn(aliasRaw);
        if (!aNorm) continue;
        const rChar = ratio(qNorm, aNorm);
        const rTok = tokenSetRatio(qNorm, aNorm);
        const s = Math.max(rChar, rTok);
        if (s > bestScore) {
          bestScore = s;
          bestAlias = aliasRaw;
        }
      }
      if (bestScore >= 0.45) {
        scored.push({
          entry: entry,
          score: bestScore,
          matchedAlias: bestAlias,
          method: 'fuzzy'
        });
      }
    }

    scored.sort(function (a, b) {
      if (Math.abs(b.score - a.score) > 0.01) return b.score - a.score;
      return (b.entry.specificity || 1) - (a.entry.specificity || 1);
    });

    const candidates = scored.slice(0, 3);
    const best = candidates.length && candidates[0].score >= thresh ? candidates[0] : null;
    return { best: best, candidates: candidates };
  }

  app.Fuzzy = {
    levenshtein: levenshtein,
    ratio: ratio,
    tokenSetRatio: tokenSetRatio,
    findBestMatch: findBestMatch
  };
})(window.ColdStoreApp = window.ColdStoreApp || {});
