/* Multi-tier parsing engine: Normalization -> Learned Overrides -> Pattern Rules -> Dictionary & Conflict Resolver -> Fuzzy/Heuristic Fallbacks -> Checksum Verifier */
(function (app) {
  'use strict';

  function compilePatterns(patterns) {
    const compiled = [];
    const sorted = (patterns || []).slice().sort(function (a, b) {
      return (a.priority || 500) - (b.priority || 500);
    });
    for (let i = 0; i < sorted.length; i++) {
      const p = sorted[i];
      if (!p.enabled) continue;
      try {
        compiled.push({
          rule: p,
          re: new RegExp(p.regex, p.flags || '')
        });
      } catch (err) {
        console.warn('Invalid pattern regex skipped:', p.id, p.name, err.message);
      }
    }
    return compiled;
  }

  function sumExpr(expr) {
    if (!expr) return 0;
    const parts = String(expr).split('+');
    let total = 0;
    for (let i = 0; i < parts.length; i++) {
      const n = parseFloat(parts[i].trim());
      if (!isNaN(n)) total += n;
    }
    return total;
  }

  function cleanItemLabel(raw, lang) {
    const N = app.Normalizer;
    let s = N.stripMarkdown(N.cleanRawLine(raw || ''));
    // Extract trailing/embedded batch date like 10/2026 or شهر 5
    let note = '';
    const batchM = s.match(/\b(\d{1,2}\/20\d{2})\b/);
    if (batchM) {
      note = batchM[1];
      s = s.replace(batchM[0], ' ');
    }
    const monthM = s.match(/شهر\s*\d{1,2}/);
    if (monthM) {
      note = (note ? note + ' ' : '') + monthM[0];
      s = s.replace(monthM[0], ' ');
    }
    // Extract inline room mention like بثلاجة 13
    const room = N.normRoom(s);
    if (room) {
      s = s.replace(/(?:ب?ثلاج[ةه]|fridge|room)\s*\d{1,2}/gi, ' ');
    }
    // Extract inline weight like 1400, 1700g
    let weightG = null;
    const wm = s.match(/(?:^|\s)(\d{3,4})\s*(?:g|gm|غم|جم)?(?=\s|$)/i);
    if (wm) {
      const wv = parseInt(wm[1], 10);
      if (wv >= 600 && wv <= 2600 && wv % 50 === 0) {
        weightG = wv;
        s = s.replace(wm[0], ' ');
      }
    }
    s = s.replace(/[.:،,\s]+$/, '').replace(/^[.:،,\s]+/, '').replace(/\s+/g, ' ').trim();
    return { cleaned: s, weightG: weightG, room: room, note: note };
  }

  function lookupLabel(rawLabel, lang, idx, dictionary, fuzzyThresh) {
    const N = app.Normalizer;
    if (!rawLabel) return { entry: null, method: 'none', score: 0, candidates: [] };

    const kExact = lang === 'ar' ? N.normAr(rawLabel) : N.normEnLight(rawLabel);
    const kNorm = lang === 'ar' ? N.normAr(rawLabel) : N.normEn(rawLabel);
    const kTok = N.tokenSetKey(rawLabel, lang);

    const exactMap = lang === 'ar' ? idx.exactAr : idx.exactEn;
    const tokenMap = lang === 'ar' ? idx.tokenAr : idx.tokenEn;

    if (exactMap[kExact]) return { entry: exactMap[kExact], method: 'exact', score: 1.0, candidates: [] };
    if (exactMap[kNorm]) return { entry: exactMap[kNorm], method: 'normalized', score: 0.98, candidates: [] };
    if (tokenMap[kTok]) return { entry: tokenMap[kTok], method: 'token_set', score: 0.94, candidates: [] };

    // Fallback: Fuzzy match
    const fuzz = app.Fuzzy.findBestMatch(rawLabel, dictionary, lang, fuzzyThresh);
    if (fuzz.best) {
      return {
        entry: fuzz.best.entry,
        method: 'fuzzy',
        score: fuzz.best.score,
        matchedAlias: fuzz.best.matchedAlias,
        candidates: fuzz.candidates
      };
    }
    return { entry: null, method: 'unmapped', score: 0, candidates: fuzz.candidates };
  }

  function resolveLabels(opts, store) {
    const N = app.Normalizer;
    const idx = store.getIndex();
    const dictionary = store.dictionary;
    const fuzzyThresh = (store.settings && store.settings.fuzzyThreshold) || 0.76;

    // Case 1: Pure weight grade (e.g. "800 : 1")
    if (opts.pureWeight) {
      const weightEntry = idx.byId['chicken_' + opts.pureWeight + 'g'];
      if (weightEntry) {
        return {
          entry: weightEntry,
          canonicalEn: weightEntry.canonicalEn,
          canonicalAr: weightEntry.canonicalAr,
          category: weightEntry.category,
          weightG: opts.pureWeight,
          tier: 'rule',
          confidence: 0.99,
          bilingualConflict: null,
          candidates: []
        };
      }
      return {
        entry: idx.byId['whole_chicken'] || null,
        canonicalEn: 'Whole Chicken ' + opts.pureWeight + 'g',
        canonicalAr: 'دجاج ' + opts.pureWeight + ' غم',
        category: 'Weight & Grading',
        weightG: opts.pureWeight,
        tier: 'rule',
        confidence: 0.95,
        bilingualConflict: null,
        candidates: []
      };
    }

    // Case 2: Context default item (e.g. Cartoon Box Freeze / Tunnel Accumulation)
    if (!opts.rawEn && !opts.rawAr && opts.defaultItemId && idx.byId[opts.defaultItemId]) {
      const defEntry = idx.byId[opts.defaultItemId];
      return {
        entry: defEntry,
        canonicalEn: defEntry.canonicalEn,
        canonicalAr: defEntry.canonicalAr,
        category: defEntry.category,
        weightG: null,
        tier: 'rule',
        confidence: 0.98,
        bilingualConflict: null,
        candidates: []
      };
    }

    const enInfo = cleanItemLabel(opts.rawEn, 'en');
    const arInfo = cleanItemLabel(opts.rawAr, 'ar');

    // Special case: if rawEn had "Chicken 1000" and rawAr is "للمصنعات"
    let enRes = enInfo.cleaned ? lookupLabel(enInfo.cleaned, 'en', idx, dictionary, fuzzyThresh) : { entry: null, method: 'none', score: 0, candidates: [] };
    let arRes = arInfo.cleaned ? lookupLabel(arInfo.cleaned, 'ar', idx, dictionary, fuzzyThresh) : { entry: null, method: 'none', score: 0, candidates: [] };

    // If rawEn had weight AND label was just "Chicken" while rawAr had specific modifier like "للمصنعات"
    if (!enRes.entry && enInfo.weightG && !enInfo.cleaned && idx.byId['chicken_' + enInfo.weightG + 'g']) {
      enRes = { entry: idx.byId['chicken_' + enInfo.weightG + 'g'], method: 'exact', score: 0.98, candidates: [] };
    }

    let chosen = null;
    let tier = 'rule';
    let confidence = 0.95;
    let bilingualConflict = null;
    let candidates = [];

    if (enRes.entry && arRes.entry) {
      if (enRes.entry.id === arRes.entry.id) {
        chosen = enRes.entry;
        confidence = Math.min(1, (enRes.score + arRes.score) / 2);
        tier = (enRes.method === 'fuzzy' || arRes.method === 'fuzzy') ? 'fuzzy' : 'dict';
      } else {
        // Conflict resolution: pick higher specificity (e.g. "صدور كسر" beats generic "Breast")
        const specEn = (enRes.entry.specificity || 1) + (enRes.method === 'fuzzy' ? -0.3 : 0);
        const specAr = (arRes.entry.specificity || 1) + (arRes.method === 'fuzzy' ? -0.3 : 0);
        chosen = specAr > specEn ? arRes.entry : enRes.entry;
        bilingualConflict = {
          enEntry: enRes.entry,
          arEntry: arRes.entry,
          chosenId: chosen.id
        };
        confidence = 0.88;
        tier = 'dict';
      }
    } else if (enRes.entry) {
      chosen = enRes.entry;
      confidence = enRes.score;
      tier = enRes.method === 'fuzzy' ? 'fuzzy' : 'dict';
      candidates = enRes.candidates || [];
    } else if (arRes.entry) {
      chosen = arRes.entry;
      confidence = arRes.score;
      tier = arRes.method === 'fuzzy' ? 'fuzzy' : 'dict';
      candidates = arRes.candidates || [];
    } else {
      candidates = (enRes.candidates || []).concat(arRes.candidates || []).slice(0, 3);
      confidence = opts.fromFallback ? 0.55 : 0.7;
      tier = opts.fromFallback ? 'fallback' : 'unmapped';
    }

    const weightG = enInfo.weightG || arInfo.weightG || opts.weightG || null;
    const extraRoom = enInfo.room || arInfo.room || '';
    const extraNote = [enInfo.note, arInfo.note].filter(Boolean).join(' ');

    // Append weight suffix if item has a specific weight grade (e.g. Mandi + 1300g)
    let canonicalEn = chosen ? chosen.canonicalEn : (enInfo.cleaned || arInfo.cleaned || opts.rawEn || opts.rawAr || 'Unknown Item');
    let canonicalAr = chosen ? chosen.canonicalAr : (arInfo.cleaned || enInfo.cleaned || opts.rawAr || opts.rawEn || 'صنف غير معرف');
    if (weightG && chosen && chosen.category !== 'Weight & Grading') {
      canonicalEn += ' (' + weightG + 'g)';
      canonicalAr += ' (' + weightG + ' غم)';
    }

    return {
      entry: chosen,
      canonicalEn: canonicalEn,
      canonicalAr: canonicalAr,
      category: chosen ? chosen.category : 'Unmapped',
      weightG: weightG,
      extraRoom: extraRoom,
      extraNote: extraNote,
      tier: tier,
      confidence: Number(confidence.toFixed(2)),
      bilingualConflict: bilingualConflict,
      candidates: candidates
    };
  }

  /**
   * Splits a full WhatsApp chat export into individual messages.
   */
  function splitWhatsAppExport(rawText) {
    const N = app.Normalizer;
    const lines = String(rawText || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
    const msgHeaderRe = /^(\d{1,2}\/\d{1,2}\/\d{2,4}),\s*(\d{1,2}:\d{2}(?:[\s\u202f]?[AP]M)?)\s*-\s*(.*)$/i;

    const messages = [];
    let current = null;
    let detectedMulti = false;

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const cleanedForHeader = N.toWesternDigits(line).replace(/\u202f/g, ' ');
      const m = cleanedForHeader.match(msgHeaderRe);
      if (m) {
        detectedMulti = true;
        if (current) messages.push(current);
        const rest = m[3];
        const colonIdx = rest.indexOf(': ');
        if (colonIdx !== -1) {
          current = {
            date: m[1],
            time: m[2].trim(),
            sender: rest.slice(0, colonIdx).trim(),
            isSystem: false,
            lines: [rest.slice(colonIdx + 2)]
          };
        } else {
          current = {
            date: m[1],
            time: m[2].trim(),
            sender: 'System',
            isSystem: true,
            lines: [rest]
          };
        }
      } else if (current) {
        current.lines.push(line);
      }
    }
    if (current) messages.push(current);

    if (!detectedMulti) {
      return [{
        date: '',
        time: '',
        sender: 'Pasted Message',
        isSystem: false,
        lines: lines
      }];
    }
    return messages;
  }

  /**
   * Main parser for a single WhatsApp message.
   */
  function parseMessage(rawText, meta, store, precompiledPatterns) {
    const N = app.Normalizer;
    const compiled = precompiledPatterns || compilePatterns(store.patterns);
    const rawLines = Array.isArray(rawText)
      ? rawText
      : String(rawText || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');

    const ctx = {
      reportType: 'General Stock Report',
      defaultItemId: '',
      defaultUnit: 'Pallet',
      currentDate: (meta && meta.date) || '',
      currentRoom: ''
    };

    const items = [];
    const trace = [];
    const totalLines = [];

    for (let lineIdx = 0; lineIdx < rawLines.length; lineIdx++) {
      const rawLine = rawLines[lineIdx];
      if (!rawLine || !rawLine.trim()) continue;

      const subLines = N.splitMultiItemLine(rawLine);
      for (let sIdx = 0; sIdx < subLines.length; sIdx++) {
        const subRaw = subLines[sIdx];
        const cleaned = N.cleanRawLine(subRaw);
        const noMd = N.stripMarkdown(cleaned).trim();

        if (!noMd) {
          trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'ignored', tier: 'noise', ruleName: 'Blank / Tag Only', confidence: 1 });
          continue;
        }

        // Tier 0.5: Learned exact/normalized line override
        const ovKey = store.makeOverrideKey(subRaw);
        const override = store.learnedOverrides && store.learnedOverrides[ovKey];
        if (override) {
          if (override.ignore) {
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'ignored', tier: 'learned', ruleName: 'Learned Ignore', confidence: 1 });
            continue;
          }
          const learnedItem = {
            lineNo: lineIdx + 1,
            raw: subRaw,
            canonicalId: override.canonicalId || '',
            canonicalEn: override.canonicalEn,
            canonicalAr: override.canonicalAr,
            category: override.category || 'Learned',
            qty: override.qty,
            unit: override.unit || ctx.defaultUnit,
            weightG: override.weightG || null,
            room: override.room || ctx.currentRoom || '',
            date: override.date || ctx.currentDate || '',
            note: 'Learned override',
            tier: 'learned',
            ruleName: 'Learned Memory',
            confidence: 1.0,
            bilingualConflict: null,
            candidates: []
          };
          items.push(learnedItem);
          trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'item', item: learnedItem, tier: 'learned', ruleName: 'Learned Memory', confidence: 1.0 });
          continue;
        }

        // Tier 1: Pattern Rules
        let matched = null;
        let matchGroups = null;
        for (let r = 0; r < compiled.length; r++) {
          const c = compiled[r];
          const m = noMd.match(c.re);
          if (m) {
            matched = c.rule;
            matchGroups = m;
            break;
          }
        }

        if (matched) {
          const g = matched.groups || {};
          if (matched.type === 'noise') {
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'ignored', tier: 'rule', ruleName: matched.name, confidence: 1 });
            continue;
          }
          if (matched.type === 'report_header') {
            ctx.reportType = g.reportType || noMd;
            if (g.defaultItemId) ctx.defaultItemId = g.defaultItemId;
            if (g.defaultUnit) ctx.defaultUnit = g.defaultUnit;
            const inlineRoom = N.normRoom(noMd);
            if (inlineRoom) ctx.currentRoom = inlineRoom;
            const inlineDate = N.extractDateString(noMd);
            if (inlineDate) ctx.currentDate = inlineDate;
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'header', tier: 'rule', ruleName: matched.name, confidence: 1 });
            continue;
          }
          if (matched.type === 'date_header') {
            ctx.currentDate = (matchGroups[g.date] || '').replace(/\s+/g, ' ').trim();
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'context_date', value: ctx.currentDate, tier: 'rule', ruleName: matched.name, confidence: 1 });
            continue;
          }
          if (matched.type === 'room_header') {
            ctx.currentRoom = 'F' + parseInt(matchGroups[g.roomNum], 10);
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'context_room', value: ctx.currentRoom, tier: 'rule', ruleName: matched.name, confidence: 1 });
            continue;
          }
          if (matched.type === 'room_date_header') {
            ctx.currentRoom = 'F' + parseInt(matchGroups[g.roomNum], 10);
            ctx.currentDate = (matchGroups[g.date] || '').replace(/\s+/g, ' ').trim();
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'context_room_date', value: ctx.currentRoom + ' / ' + ctx.currentDate, tier: 'rule', ruleName: matched.name, confidence: 1 });
            continue;
          }
          if (matched.type === 'total') {
            const tVal = parseFloat(String(matchGroups[g.qty] || '0').replace(/,/g, ''));
            const tUnit = N.normUnit(g.unit ? matchGroups[g.unit] : '', ctx.defaultUnit);
            totalLines.push({ lineNo: lineIdx + 1, raw: subRaw, total: tVal, unit: tUnit });
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'total', value: tVal, unit: tUnit, tier: 'rule', ruleName: matched.name, confidence: 1 });
            continue;
          }
          if (matched.type === 'item_compound') {
            const roomVal = N.normRoom(matchGroups[g.room]) || ctx.currentRoom;
            const dateVal = (g.date && matchGroups[g.date]) ? matchGroups[g.date].trim() : ctx.currentDate;
            const res = resolveLabels({ defaultItemId: ctx.defaultItemId || 'tunnel_accumulation' }, store);
            const q1 = parseFloat(matchGroups[g.qty1]);
            const u1 = N.normUnit(matchGroups[g.unit1], ctx.defaultUnit);
            const q2 = parseFloat(matchGroups[g.qty2]);
            const u2 = N.normUnit(matchGroups[g.unit2], ctx.defaultUnit);

            const it1 = {
              lineNo: lineIdx + 1, raw: subRaw, canonicalId: res.entry ? res.entry.id : '',
              canonicalEn: res.canonicalEn, canonicalAr: res.canonicalAr, category: res.category,
              qty: q1, unit: u1, weightG: null, room: roomVal, date: dateVal,
              note: 'Compound part 1', tier: 'rule', ruleName: matched.name, confidence: 0.98,
              bilingualConflict: null, candidates: []
            };
            const it2 = {
              lineNo: lineIdx + 1, raw: subRaw, canonicalId: res.entry ? res.entry.id : '',
              canonicalEn: res.canonicalEn, canonicalAr: res.canonicalAr, category: res.category,
              qty: q2, unit: u2, weightG: null, room: roomVal, date: dateVal,
              note: 'Compound part 2', tier: 'rule', ruleName: matched.name, confidence: 0.98,
              bilingualConflict: null, candidates: []
            };
            items.push(it1, it2);
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'item', item: it1, extraItems: [it2], tier: 'rule', ruleName: matched.name, confidence: 0.98 });
            continue;
          }
          if (matched.type === 'item_weight_expr') {
            const w = parseInt(matchGroups[g.weight], 10);
            const exprSum = sumExpr(matchGroups[g.expr]);
            const eqTot = g.eqTotal && matchGroups[g.eqTotal] ? parseFloat(matchGroups[g.eqTotal]) : null;
            const qty = eqTot !== null ? eqTot : exprSum;
            const tail = g.tail ? matchGroups[g.tail] : '';
            const roomVal = N.normRoom(tail) || ctx.currentRoom;
            const res = resolveLabels({ pureWeight: w }, store);
            const itemObj = {
              lineNo: lineIdx + 1, raw: subRaw, canonicalId: res.entry ? res.entry.id : '',
              canonicalEn: res.canonicalEn, canonicalAr: res.canonicalAr, category: res.category,
              qty: qty, unit: ctx.defaultUnit, weightG: w, room: roomVal, date: ctx.currentDate,
              note: matchGroups[g.expr], tier: res.tier, ruleName: matched.name, confidence: res.confidence,
              bilingualConflict: null, candidates: []
            };
            items.push(itemObj);
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'item', item: itemObj, tier: res.tier, ruleName: matched.name, confidence: res.confidence });
            continue;
          }
          if (matched.type === 'item_weight') {
            const w = parseInt(matchGroups[g.weight], 10);
            const qty = parseFloat(matchGroups[g.qty]);
            const unit = N.normUnit(g.unit ? matchGroups[g.unit] : '', ctx.defaultUnit);
            const res = resolveLabels({ pureWeight: w }, store);
            const itemObj = {
              lineNo: lineIdx + 1, raw: subRaw, canonicalId: res.entry ? res.entry.id : '',
              canonicalEn: res.canonicalEn, canonicalAr: res.canonicalAr, category: res.category,
              qty: qty, unit: unit, weightG: w, room: ctx.currentRoom, date: ctx.currentDate,
              note: '', tier: res.tier, ruleName: matched.name, confidence: res.confidence,
              bilingualConflict: null, candidates: []
            };
            items.push(itemObj);
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'item', item: itemObj, tier: res.tier, ruleName: matched.name, confidence: res.confidence });
            continue;
          }
          if (matched.type === 'item_sum') {
            const qty = sumExpr(matchGroups[g.expr]);
            const roomVal = g.roomNum && matchGroups[g.roomNum] ? 'F' + parseInt(matchGroups[g.roomNum], 10) : ctx.currentRoom;
            const res = resolveLabels({ rawAr: matchGroups[g.labelAr] }, store);
            const itemObj = {
              lineNo: lineIdx + 1, raw: subRaw, canonicalId: res.entry ? res.entry.id : '',
              canonicalEn: res.canonicalEn, canonicalAr: res.canonicalAr, category: res.category,
              qty: qty, unit: ctx.defaultUnit, weightG: res.weightG, room: roomVal, date: ctx.currentDate,
              note: matchGroups[g.expr], tier: res.tier, ruleName: matched.name, confidence: res.confidence,
              bilingualConflict: null, candidates: res.candidates
            };
            items.push(itemObj);
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'item', item: itemObj, tier: res.tier, ruleName: matched.name, confidence: res.confidence });
            continue;
          }
          if (matched.type === 'item') {
            const rawEn = g.labelEn ? (matchGroups[g.labelEn] || '').trim() : '';
            const rawAr = g.labelAr ? (matchGroups[g.labelAr] || '').trim() : '';
            const qty = parseFloat(String(matchGroups[g.qty] || '0').replace(/,/g, ''));
            const roomCapture = g.room ? N.normRoom(matchGroups[g.room]) : (g.roomNum && matchGroups[g.roomNum] ? 'F' + parseInt(matchGroups[g.roomNum], 10) : '');
            const dateCapture = g.date && matchGroups[g.date] ? matchGroups[g.date].replace(/\s+/g, ' ').trim() : '';
            let unitCapture = g.unit && matchGroups[g.unit] ? N.normUnit(matchGroups[g.unit], '') : '';
            if (!unitCapture && rawAr) {
              const arUnitHead = N.normAr(rawAr).match(/^(ترولي|تروليات|سكيب|اسكيبه|ستاند|بوكس)\b/);
              if (arUnitHead) unitCapture = N.normUnit(arUnitHead[1], '');
            }

            const res = resolveLabels({
              rawEn: rawEn,
              rawAr: rawAr,
              defaultItemId: ctx.defaultItemId
            }, store);

            const resolvedUnit = unitCapture || (res.entry && res.entry.defaultUnit) || ctx.defaultUnit;
            const itemObj = {
              lineNo: lineIdx + 1,
              raw: subRaw,
              rawLabelEn: rawEn,
              rawLabelAr: rawAr,
              canonicalId: res.entry ? res.entry.id : '',
              canonicalEn: res.canonicalEn,
              canonicalAr: res.canonicalAr,
              category: res.category,
              qty: isNaN(qty) ? 0 : qty,
              unit: resolvedUnit,
              weightG: res.weightG,
              room: roomCapture || res.extraRoom || ctx.currentRoom || '',
              date: dateCapture || ctx.currentDate || '',
              note: res.extraNote || '',
              tier: res.tier,
              ruleName: matched.name,
              confidence: res.confidence,
              bilingualConflict: res.bilingualConflict,
              candidates: res.candidates
            };
            items.push(itemObj);
            trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'item', item: itemObj, tier: res.tier, ruleName: matched.name, confidence: res.confidence });
            continue;
          }
        }

        // Tier 3B: Structural Heuristic Fallback for lines containing digits
        // Ignore pure URLs, phone numbers, or conversational sentences with no clear item-number structure
        const hasDigit = /\d/.test(noMd);
        const isLikelyPhoneOrTime = /^\+?\d[\d\s\-]{7,}$/.test(noMd) || /^\d{1,2}:\d{2}/.test(noMd);
        if (hasDigit && !isLikelyPhoneOrTime) {
          // Try extracting trailing quantity (not part of DD/MM)
          const fbTrail = noMd.match(/^(.{2,50}?)\s*[:.\-،,\s]+\s*(\d+(?:\.\d+)?)\s*([A-Za-z\u0600-\u06FF]*)$/);
          const fbLead = !fbTrail ? noMd.match(/^(\d+(?:\.\d+)?)\s*[:.\-،,\s]+\s*(.{2,50})$/) : null;

          if (fbTrail || fbLead) {
            const lbl = fbTrail ? fbTrail[1].trim() : fbLead[2].trim();
            const qVal = parseFloat(fbTrail ? fbTrail[2] : fbLead[1]);
            const uTail = fbTrail ? fbTrail[3].trim() : '';

            // Avoid matching pure date strings or huge timestamps
            if (!isNaN(qVal) && qVal < 100000 && !/^(?:date|تاريخ)$/i.test(lbl)) {
              const isAr = N.hasArabic(lbl);
              const res = resolveLabels({
                rawEn: isAr ? '' : lbl,
                rawAr: isAr ? lbl : '',
                fromFallback: true
              }, store);
              const itemObj = {
                lineNo: lineIdx + 1,
                raw: subRaw,
                rawLabelEn: isAr ? '' : lbl,
                rawLabelAr: isAr ? lbl : '',
                canonicalId: res.entry ? res.entry.id : '',
                canonicalEn: res.canonicalEn,
                canonicalAr: res.canonicalAr,
                category: res.category,
                qty: qVal,
                unit: uTail ? N.normUnit(uTail, ctx.defaultUnit) : ((res.entry && res.entry.defaultUnit) || ctx.defaultUnit),
                weightG: res.weightG,
                room: res.extraRoom || ctx.currentRoom || '',
                date: ctx.currentDate || '',
                note: 'Heuristic fallback',
                tier: 'fallback',
                ruleName: 'Heuristic Fallback',
                confidence: Math.min(res.confidence, 0.72),
                bilingualConflict: null,
                candidates: res.candidates
              };
              items.push(itemObj);
              trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'item', item: itemObj, tier: 'fallback', ruleName: 'Heuristic Fallback', confidence: itemObj.confidence });
              continue;
            }
          }

          trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'unparsed', tier: 'unparsed', ruleName: 'Unmatched Numeric Line', confidence: 0 });
        } else {
          trace.push({ lineNo: lineIdx + 1, raw: subRaw, kind: 'ignored', tier: 'chat', ruleName: 'Text / Chat Line', confidence: 1 });
        }
      }
    }

    // Unit-aware checksum verification
    let parsedTotal = 0;
    const unitTotals = Object.create(null);
    for (let i = 0; i < items.length; i++) {
      const q = Number(items[i].qty) || 0;
      const u = items[i].unit || 'Pallet';
      parsedTotal += q;
      unitTotals[u] = Math.round(((unitTotals[u] || 0) + q) * 100) / 100;
    }
    parsedTotal = Math.round(parsedTotal * 100) / 100;

    let checksum = {
      status: 'none', // 'verified' | 'verified_unit' | 'mismatch' | 'none'
      parsedTotal: parsedTotal,
      reportedTotal: null,
      diff: 0,
      unitTotals: unitTotals,
      matchedUnit: '',
      totalLines: totalLines
    };

    if (totalLines.length > 0) {
      const lastLine = totalLines[totalLines.length - 1];
      const lastTotal = lastLine.total;
      const sumTotals = totalLines.reduce(function (acc, t) { return acc + t.total; }, 0);
      let chosenReported = lastTotal;
      if (totalLines.length > 1 && Math.abs(parsedTotal - lastTotal) > 0.01 && Math.abs(parsedTotal - sumTotals) <= 0.01) {
        chosenReported = sumTotals;
      }
      const diff = Math.round((parsedTotal - chosenReported) * 100) / 100;
      checksum.reportedTotal = chosenReported;
      checksum.diff = diff;

      if (Math.abs(diff) < 0.01) {
        checksum.status = 'verified';
      } else {
        const targetUnit = lastLine.unit || 'Pallet';
        const targetUnitSum = unitTotals[targetUnit] || 0;
        if (Math.abs(targetUnitSum - chosenReported) < 0.01) {
          checksum.status = 'verified_unit';
          checksum.matchedUnit = targetUnit;
          checksum.diff = 0;
        } else {
          checksum.status = 'mismatch';
        }
      }
    }

    const unparsedCount = trace.filter(function (t) { return t.kind === 'unparsed'; }).length;
    const fallbackCount = items.filter(function (it) { return it.tier === 'fallback' || it.tier === 'unmapped'; }).length;
    const conflictCount = items.filter(function (it) { return !!it.bilingualConflict; }).length;

    return {
      meta: meta || {},
      reportType: ctx.reportType,
      items: items,
      trace: trace,
      checksum: checksum,
      stats: {
        totalLines: rawLines.length,
        itemCount: items.length,
        unparsedCount: unparsedCount,
        fallbackCount: fallbackCount,
        conflictCount: conflictCount
      }
    };
  }

  app.Parser = {
    compilePatterns: compilePatterns,
    splitWhatsAppExport: splitWhatsAppExport,
    parseMessage: parseMessage,
    resolveLabels: resolveLabels
  };
})(window.ColdStoreApp = window.ColdStoreApp || {});
