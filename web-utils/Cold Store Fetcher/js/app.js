/* Main UI Controller & Application State */
(function (app) {
  'use strict';

  const store = new app.Store();
  let currentParsed = null;
  let currentBreakdownMode = 'category';
  let currentTraceFilter = 'all';
  let currentArchFilter = 'reports';
  let archiveResults = [];
  let teachingTarget = null;
  let parseDebounce = null;

  function $(id) { return document.getElementById(id); }
  function esc(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function toast(msg) {
    const c = $('toastContainer');
    const el = document.createElement('div');
    el.className = 'toast';
    el.textContent = msg;
    c.appendChild(el);
    setTimeout(function () {
      if (el.parentNode) el.parentNode.removeChild(el);
    }, 3200);
  }

  function openModal(id) { $(id).classList.add('open'); }
  function closeModal(id) { $(id).classList.remove('open'); }

  function applySettingsToUI() {
    const s = store.settings;
    document.body.classList.toggle('mode-simple', s.viewMode === 'simple');
    document.body.classList.toggle('mode-detail', s.viewMode === 'detail');
    $('btnModeSimple').classList.toggle('active', s.viewMode === 'simple');
    $('btnModeDetail').classList.toggle('active', s.viewMode === 'detail');

    // If user switches to Simple Mode while on a detail tab, switch back to Fetcher tab
    if (s.viewMode === 'simple') {
      activateTab('fetcher');
    }

    $('btnLangBi').classList.toggle('active', s.langMode === 'bilingual');
    $('btnLangEn').classList.toggle('active', s.langMode === 'en');
    $('btnLangAr').classList.toggle('active', s.langMode === 'ar');

    document.documentElement.setAttribute('data-theme', s.theme || 'light');
    $('btnTheme').textContent = s.theme === 'dark' ? 'Light Mode' : 'Dark Mode';
    $('chkAutoParse').checked = s.autoParse !== false;
    $('chkHideZero').checked = !!s.hideZeroQty;
    $('selectGroupBy').value = s.groupBy || 'category';

    // Show/hide EN/AR columns based on langMode
    const showEn = s.langMode !== 'ar';
    const showAr = s.langMode !== 'en';
    document.querySelectorAll('.col-en').forEach(function (el) { el.style.display = showEn ? '' : 'none'; });
    document.querySelectorAll('.col-ar').forEach(function (el) { el.style.display = showAr ? '' : 'none'; });
  }

  function updateHeaderBadges() {
    $('storageStatus').textContent = 'Offline · ' + store.storageBackend + ' (' + store.dictionary.length + ' items · ' + store.patterns.length + ' rules)';
    $('dirtyBadge').style.display = store.dirty ? 'inline-flex' : 'none';
    if (store.linkedFileHandle) {
      $('linkedFileBadge').style.display = 'inline-flex';
      $('linkedFileBadge').textContent = 'Auto-Save: ' + store.linkedFileHandle.name;
    } else {
      $('linkedFileBadge').style.display = 'none';
    }
    $('tabCountDict').textContent = store.dictionary.length;
    $('tabCountPat').textContent = store.patterns.length;
    $('tabCountLearn').textContent = Object.keys(store.learnedOverrides).length + store.learningLog.length;
  }

  function activateTab(tabName) {
    document.querySelectorAll('.nav-tab').forEach(function (b) {
      b.classList.toggle('active', b.dataset.tab === tabName);
    });
    document.querySelectorAll('.tab-panel').forEach(function (p) {
      p.classList.toggle('active', p.id === 'tab-' + tabName);
    });
    if (tabName === 'dictionary') renderDictionary();
    if (tabName === 'patterns') renderPatterns();
    if (tabName === 'learning') renderLearning();
  }

  // ==================== FETCHER & PARSER RENDERING ====================
  function runParse() {
    const raw = $('msgInput').value;
    if (!raw.trim()) {
      currentParsed = null;
      renderEmptyOutput();
      return;
    }
    const msgs = app.Parser.splitWhatsAppExport(raw);
    if (msgs.length > 1) {
      // If user dropped/pasted a multi-message export into single box, parse the latest non-system report
      let chosen = msgs[msgs.length - 1];
      for (let i = msgs.length - 1; i >= 0; i--) {
        if (!msgs[i].isSystem && msgs[i].lines.length >= 3) {
          chosen = msgs[i];
          break;
        }
      }
      currentParsed = app.Parser.parseMessage(chosen.lines, chosen, store);
      toast('Detected multi-message export (' + msgs.length + ' msgs) — showing latest report. Use Batch Archive tab to process all!');
    } else {
      currentParsed = app.Parser.parseMessage(msgs[0].lines, msgs[0], store);
    }
    renderParsedOutput();
  }

  function renderEmptyOutput() {
    $('kpiReportType').textContent = '—';
    $('kpiDatesCount').textContent = '0 dates';
    $('kpiTotalQty').textContent = '0';
    $('kpiItemCount').textContent = '0 line items';
    $('kpiChecksum').textContent = 'No Total Line';
    $('kpiChecksum').style.color = '';
    $('kpiChecksumSub').textContent = '—';
    $('kpiAccuracy').textContent = '—';
    $('kpiFlagsSub').textContent = '0 unparsed · 0 fallback';
    $('breakdownChips').innerHTML = '';
    $('stockTableBody').innerHTML = '<tr><td colspan="11" style="text-align:center;color:var(--text-muted);padding:26px;">Paste a message or click a Quick Sample on the left to fetch &amp; organize stock.</td></tr>';
    $('traceTableBody').innerHTML = '';
  }

  function populateFilterDropdowns(items) {
    const cats = new Set();
    const dates = new Set();
    const rooms = new Set();
    items.forEach(function (it) {
      if (it.category) cats.add(it.category);
      if (it.date) dates.add(it.date);
      if (it.room) rooms.add(it.room);
    });
    const prevCat = $('filterCategory').value;
    const prevDate = $('filterDate').value;
    const prevRoom = $('filterRoom').value;

    $('filterCategory').innerHTML = '<option value="">All Categories</option>' +
      Array.from(cats).sort().map(function (c) { return '<option value="' + esc(c) + '">' + esc(c) + '</option>'; }).join('');
    $('filterDate').innerHTML = '<option value="">All Dates</option>' +
      Array.from(dates).map(function (d) { return '<option value="' + esc(d) + '">' + esc(d) + '</option>'; }).join('');
    $('filterRoom').innerHTML = '<option value="">All Rooms</option>' +
      Array.from(rooms).sort().map(function (r) { return '<option value="' + esc(r) + '">' + esc(r) + '</option>'; }).join('');

    if (cats.has(prevCat)) $('filterCategory').value = prevCat;
    if (dates.has(prevDate)) $('filterDate').value = prevDate;
    if (rooms.has(prevRoom)) $('filterRoom').value = prevRoom;
  }

  function renderParsedOutput() {
    if (!currentParsed) return;
    const p = currentParsed;
    const cs = p.checksum;
    const datesSet = new Set(p.items.map(function (i) { return i.date; }).filter(Boolean));

    $('kpiReportType').textContent = p.reportType || 'Stock Report';
    $('kpiDatesCount').textContent = datesSet.size + ' production date(s)';
    $('kpiTotalQty').textContent = cs.parsedTotal;
    $('kpiItemCount').textContent = p.items.length + ' line items';

    if (cs.status === 'verified') {
      $('kpiChecksum').innerHTML = '<span class="badge badge-success">✓ Verified (' + cs.parsedTotal + ' / ' + cs.reportedTotal + ')</span>';
      $('kpiChecksumSub').textContent = '100% match with reported Total';
    } else if (cs.status === 'verified_unit') {
      const uSum = (cs.unitTotals && cs.unitTotals[cs.matchedUnit]) || cs.reportedTotal;
      $('kpiChecksum').innerHTML = '<span class="badge badge-success">✓ Verified (' + esc(cs.matchedUnit) + ': ' + uSum + ' / ' + cs.reportedTotal + ')</span>';
      $('kpiChecksumSub').textContent = 'Unit-matched ' + cs.matchedUnit + ' total (all units = ' + cs.parsedTotal + ')';
    } else if (cs.status === 'mismatch') {
      $('kpiChecksum').innerHTML = '<span class="badge badge-danger">⚠ Mismatch (' + (cs.diff > 0 ? '+' : '') + cs.diff + ')</span>';
      $('kpiChecksumSub').textContent = 'Parsed ' + cs.parsedTotal + ' vs Reported ' + cs.reportedTotal;
    } else {
      $('kpiChecksum').innerHTML = '<span class="badge badge-muted">No Footer Total</span>';
      $('kpiChecksumSub').textContent = 'Sum of parsed items = ' + cs.parsedTotal;
    }

    const highConf = p.items.filter(function (i) { return i.confidence >= 0.85; }).length;
    const accPct = p.items.length ? Math.round((highConf / p.items.length) * 100) : 100;
    $('kpiAccuracy').textContent = accPct + '% High Conf';
    $('kpiFlagsSub').textContent = p.stats.unparsedCount + ' unparsed · ' + p.stats.fallbackCount + ' fallback · ' + p.stats.conflictCount + ' conflicts';

    populateFilterDropdowns(p.items);
    renderBreakdownChips(p.items);
    renderStockTable();
    renderTraceTable();
    applySettingsToUI();
  }

  function renderBreakdownChips(items) {
    const mode = currentBreakdownMode;
    const map = Object.create(null);
    items.forEach(function (it) {
      const k = mode === 'date' ? (it.date || '(No Date)') : (mode === 'room' ? (it.room || '(Unspecified)') : (it.category || 'Uncategorized'));
      map[k] = (map[k] || 0) + (Number(it.qty) || 0);
    });
    const entries = Object.entries(map).sort(function (a, b) { return b[1] - a[1]; });
    $('breakdownChips').innerHTML = entries.map(function (kv) {
      return '<div class="summary-chip" data-bdval="' + esc(kv[0]) + '"><span>' + esc(kv[0]) + '</span><strong>' + Math.round(kv[1] * 100) / 100 + '</strong></div>';
    }).join('') || '<span style="color:var(--text-muted);font-size:12px;">No items</span>';

    $('breakdownChips').querySelectorAll('.summary-chip').forEach(function (chip) {
      chip.addEventListener('click', function () {
        const v = chip.dataset.bdval;
        if (v.startsWith('(')) return;
        if (mode === 'category') $('filterCategory').value = v;
        if (mode === 'date') $('filterDate').value = v;
        if (mode === 'room') $('filterRoom').value = v;
        renderStockTable();
      });
    });
  }

  function tierBadge(tier) {
    if (tier === 'learned') return '<span class="badge badge-purple">Learned</span>';
    if (tier === 'dict' || tier === 'rule') return '<span class="badge badge-success">' + esc(tier) + '</span>';
    if (tier === 'fuzzy') return '<span class="badge badge-info">Fuzzy</span>';
    if (tier === 'fallback' || tier === 'unmapped') return '<span class="badge badge-warn">' + esc(tier) + '</span>';
    return '<span class="badge badge-danger">' + esc(tier) + '</span>';
  }

  function renderStockTable() {
    if (!currentParsed) return;
    const q = $('filterSearch').value.trim().toLowerCase();
    const fCat = $('filterCategory').value;
    const fDate = $('filterDate').value;
    const fRoom = $('filterRoom').value;
    const hideZero = $('chkHideZero').checked;
    const groupBy = $('selectGroupBy').value;

    const filtered = currentParsed.items.filter(function (it) {
      if (hideZero && Number(it.qty) === 0) return false;
      if (fCat && it.category !== fCat) return false;
      if (fDate && it.date !== fDate) return false;
      if (fRoom && it.room !== fRoom) return false;
      if (q) {
        const hay = ((it.canonicalEn || '') + ' ' + (it.canonicalAr || '') + ' ' + (it.room || '') + ' ' + (it.note || '') + ' ' + (it.raw || '')).toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });

    if (!filtered.length) {
      $('stockTableBody').innerHTML = '<tr><td colspan="11" style="text-align:center;color:var(--text-muted);padding:20px;">No items match current filters.</td></tr>';
      return;
    }

    const groups = Object.create(null);
    filtered.forEach(function (it, idx) {
      it._tmpIdx = currentParsed.items.indexOf(it);
      let gk = 'All';
      if (groupBy === 'category') gk = it.category || 'Uncategorized';
      else if (groupBy === 'date') gk = it.date ? ('Date ' + it.date) : '(No Date)';
      else if (groupBy === 'room') gk = it.room || '(Unspecified Room)';
      if (!groups[gk]) groups[gk] = [];
      groups[gk].push(it);
    });

    const showEn = store.settings.langMode !== 'ar';
    const showAr = store.settings.langMode !== 'en';
    let html = '';

    Object.keys(groups).forEach(function (gk) {
      const list = groups[gk];
      if (groupBy !== 'none') {
        const gSum = list.reduce(function (a, b) { return a + (Number(b.qty) || 0); }, 0);
        html += '<tr class="group-row"><td colspan="11">' + esc(gk) + ' — ' + list.length + ' items · Subtotal: ' + Math.round(gSum * 100) / 100 + '</td></tr>';
      }
      list.forEach(function (it) {
        const warnCls = it.tier === 'fallback' || it.tier === 'unmapped' || it.bilingualConflict ? 'row-warn' : '';
        const conflictTag = it.bilingualConflict ? ' <span class="badge badge-warn" title="English and Arabic differed — picked more specific term">EN≠AR</span>' : '';
        const noteTag = it.note ? ' <span class="badge badge-muted">' + esc(it.note) + '</span>' : '';
        html += '<tr class="' + warnCls + '">' +
          '<td class="mono">' + it.lineNo + '</td>' +
          '<td>' + esc(it.date || '—') + '</td>' +
          '<td>' + (it.room ? '<span class="badge badge-info">' + esc(it.room) + '</span>' : '—') + '</td>' +
          '<td><span class="badge badge-muted">' + esc(it.category) + '</span></td>' +
          '<td class="col-en" style="' + (showEn ? '' : 'display:none') + '"><strong>' + esc(it.canonicalEn) + '</strong>' + conflictTag + noteTag + '</td>' +
          '<td class="col-ar ar-text" style="' + (showAr ? '' : 'display:none') + '"><strong>' + esc(it.canonicalAr) + '</strong></td>' +
          '<td class="qty-cell">' + it.qty + '</td>' +
          '<td>' + esc(it.unit || 'Pallet') + '</td>' +
          '<td class="detail-only">' + tierBadge(it.tier) + ' <span style="font-size:11px;color:var(--text-muted);">' + esc(it.ruleName || '') + '</span></td>' +
          '<td class="detail-only mono">' + Math.round((it.confidence || 0) * 100) + '%</td>' +
          '<td><button class="btn btn-sm btn-fix-item" data-idx="' + it._tmpIdx + '">Fix / Teach</button></td>' +
          '</tr>';
      });
    });

    $('stockTableBody').innerHTML = html;
    $('stockTableBody').querySelectorAll('.btn-fix-item').forEach(function (btn) {
      btn.addEventListener('click', function () {
        const it = currentParsed.items[parseInt(btn.dataset.idx, 10)];
        openTeachModal(it.raw, it);
      });
    });
  }

  function renderTraceTable() {
    if (!currentParsed) return;
    const tf = currentTraceFilter;
    const rows = currentParsed.trace.filter(function (t) {
      if (tf === 'all') return true;
      if (tf === 'unparsed') return t.kind === 'unparsed';
      if (tf === 'conflicts') return t.item && t.item.bilingualConflict;
      if (tf === 'issues') return t.kind === 'unparsed' || (t.item && (t.item.confidence < 0.85 || t.item.tier === 'fallback' || t.item.tier === 'unmapped' || t.item.bilingualConflict));
      return true;
    });

    $('traceTableBody').innerHTML = rows.map(function (t, i) {
      const cls = t.kind === 'unparsed' ? 'row-danger' : (t.item && t.confidence < 0.85 ? 'row-warn' : '');
      const resolved = t.item
        ? (esc(t.item.canonicalEn) + ' / <span class="ar-text">' + esc(t.item.canonicalAr) + '</span> → <strong>' + t.item.qty + ' ' + esc(t.item.unit) + '</strong>')
        : (t.value !== undefined ? ('<strong>' + esc(t.value) + '</strong>') : '<span style="color:var(--text-muted);">(' + esc(t.kind) + ')</span>');
      return '<tr class="' + cls + '">' +
        '<td class="mono">' + t.lineNo + '</td>' +
        '<td class="mono" style="max-width:300px;word-break:break-word;">' + esc(t.raw) + '</td>' +
        '<td>' + tierBadge(t.tier) + ' ' + Math.round((t.confidence || 0) * 100) + '%</td>' +
        '<td style="font-size:11.5px;">' + esc(t.ruleName) + '</td>' +
        '<td>' + resolved + '</td>' +
        '<td><button class="btn btn-sm btn-trace-teach" data-tidx="' + currentParsed.trace.indexOf(t) + '">Fix &amp; Teach</button></td>' +
        '</tr>';
    }).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:16px;">No matching trace lines.</td></tr>';

    $('traceTableBody').querySelectorAll('.btn-trace-teach').forEach(function (btn) {
      btn.addEventListener('click', function () {
        const t = currentParsed.trace[parseInt(btn.dataset.tidx, 10)];
        openTeachModal(t.raw, t.item || null);
      });
    });
  }

  // ==================== FIX & TEACH MODAL ====================
  function openTeachModal(rawLine, existingItem) {
    teachingTarget = { rawLine: rawLine, item: existingItem };
    $('teachRawLine').textContent = rawLine;

    // Populate dict select
    const opts = ['<option value="">-- Create New Dictionary Item --</option>'].concat(
      store.dictionary.slice().sort(function (a, b) {
        return a.canonicalEn.localeCompare(b.canonicalEn);
      }).map(function (e) {
        return '<option value="' + esc(e.id) + '">' + esc(e.canonicalEn) + ' (' + esc(e.canonicalAr) + ')</option>';
      })
    );
    $('teachDictSelect').innerHTML = opts.join('');

    if (existingItem) {
      $('teachDictSelect').value = existingItem.canonicalId || '';
      $('teachCategory').value = existingItem.category || '';
      $('teachEn').value = existingItem.canonicalEn || '';
      $('teachAr').value = existingItem.canonicalAr || '';
      $('teachQty').value = existingItem.qty != null ? existingItem.qty : 0;
      $('teachUnit').value = existingItem.unit || 'Pallet';
      $('teachRoom').value = existingItem.room || '';
      $('teachDate').value = existingItem.date || '';
    } else {
      const mNum = app.Normalizer.toWesternDigits(rawLine).match(/(\d+(?:\.\d+)?)/);
      $('teachDictSelect').value = '';
      $('teachCategory').value = 'Custom / Learned';
      $('teachEn').value = '';
      $('teachAr').value = '';
      $('teachQty').value = mNum ? mNum[1] : 0;
      $('teachUnit').value = 'Pallet';
      $('teachRoom').value = app.Normalizer.normRoom(rawLine) || '';
      $('teachDate').value = app.Normalizer.extractDateString(rawLine) || '';
    }

    $('teachIgnore').checked = false;
    $('teachAddAlias').checked = true;
    $('teachMakeRule').checked = false;
    $('teachRuleBox').style.display = 'none';
    // Suggest a generalized regex from the raw line
    const escaped = app.Normalizer.stripMarkdown(app.Normalizer.cleanRawLine(rawLine))
      .replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      .replace(/\d+/g, '(\\d+)');
    $('teachRegex').value = '^' + escaped + '$';

    openModal('modalTeach');
  }

  // ==================== DICTIONARY MANAGER ====================
  function renderDictionary() {
    const cats = new Set(store.dictionary.map(function (e) { return e.category; }).filter(Boolean));
    const prev = $('dictCategoryFilter').value;
    $('dictCategoryFilter').innerHTML = '<option value="">All Categories (' + store.dictionary.length + ')</option>' +
      Array.from(cats).sort().map(function (c) { return '<option value="' + esc(c) + '">' + esc(c) + '</option>'; }).join('');
    if (cats.has(prev)) $('dictCategoryFilter').value = prev;

    const q = $('dictSearch').value.trim().toLowerCase();
    const cat = $('dictCategoryFilter').value;
    const list = store.dictionary.filter(function (e) {
      if (cat && e.category !== cat) return false;
      if (q) {
        const hay = [e.canonicalEn, e.canonicalAr, e.category, (e.aliasesEn || []).join(' '), (e.aliasesAr || []).join(' '), e.notes || ''].join(' ').toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });

    $('dictTableBody').innerHTML = list.map(function (e) {
      const enTags = (e.aliasesEn || []).map(function (a) { return '<span class="tag">' + esc(a) + '</span>'; }).join('');
      const arTags = (e.aliasesAr || []).map(function (a) { return '<span class="tag ar-text">' + esc(a) + '</span>'; }).join('');
      return '<tr>' +
        '<td><strong>' + esc(e.canonicalEn) + '</strong>' + (e.isBuiltin ? '' : ' <span class="badge badge-purple">Custom</span>') + '</td>' +
        '<td class="ar-text"><strong>' + esc(e.canonicalAr) + '</strong></td>' +
        '<td><span class="badge badge-muted">' + esc(e.category) + '</span></td>' +
        '<td>' + esc(e.defaultUnit) + '</td>' +
        '<td><div class="tag-list">' + enTags + '</div></td>' +
        '<td><div class="tag-list">' + arTags + '</div></td>' +
        '<td style="font-size:11.5px;color:var(--text-muted);">' + esc(e.notes || '') + '</td>' +
        '<td style="white-space:nowrap;">' +
          '<button class="btn btn-sm btn-dict-edit" data-id="' + esc(e.id) + '">Edit</button> ' +
          '<button class="btn btn-sm btn-dict-del" data-id="' + esc(e.id) + '">Del</button>' +
        '</td></tr>';
    }).join('') || '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:20px;">No matching dictionary entries.</td></tr>';

    $('dictTableBody').querySelectorAll('.btn-dict-edit').forEach(function (b) {
      b.addEventListener('click', function () {
        const entry = store.dictionary.find(function (x) { return x.id === b.dataset.id; });
        if (entry) openDictModal(entry);
      });
    });
    $('dictTableBody').querySelectorAll('.btn-dict-del').forEach(function (b) {
      b.addEventListener('click', async function () {
        if (!confirm('Delete this dictionary entry?')) return;
        await store.deleteDictionaryEntry(b.dataset.id);
        updateHeaderBadges();
        renderDictionary();
        if (currentParsed) runParse();
      });
    });
  }

  function openDictModal(entry) {
    $('modalDictTitle').textContent = entry ? 'Edit Dictionary Entry' : 'Add Dictionary Entry';
    $('dictEditId').value = entry ? entry.id : '';
    $('dictEditEn').value = entry ? entry.canonicalEn : '';
    $('dictEditAr').value = entry ? entry.canonicalAr : '';
    $('dictEditCat').value = entry ? entry.category : 'Custom / Learned';
    $('dictEditUnit').value = entry ? entry.defaultUnit : 'Pallet';
    $('dictEditSpec').value = entry ? (entry.specificity || 2) : 2;
    $('dictEditNotes').value = entry ? (entry.notes || '') : '';
    $('dictEditAliasesEn').value = entry ? (entry.aliasesEn || []).join(', ') : '';
    $('dictEditAliasesAr').value = entry ? (entry.aliasesAr || []).join(', ') : '';
    openModal('modalDict');
  }

  // ==================== PATTERN WORKBENCH ====================
  function renderPatterns() {
    const sorted = store.patterns.slice().sort(function (a, b) { return (a.priority || 500) - (b.priority || 500); });
    $('patternTableBody').innerHTML = sorted.map(function (p) {
      return '<tr>' +
        '<td><input type="checkbox" class="chk-pat-enable" data-id="' + esc(p.id) + '" ' + (p.enabled ? 'checked' : '') + ' /></td>' +
        '<td class="mono">' + p.priority + '</td>' +
        '<td><strong>' + esc(p.name) + '</strong>' + (p.isBuiltin ? '' : ' <span class="badge badge-purple">Custom</span>') +
          '<div class="mono" style="color:var(--text-muted);font-size:11px;word-break:break-all;">/' + esc(p.regex) + '/' + esc(p.flags || '') + '</div></td>' +
        '<td><span class="badge badge-muted">' + esc(p.type) + '</span></td>' +
        '<td style="white-space:nowrap;">' +
          '<button class="btn btn-sm btn-pat-edit" data-id="' + esc(p.id) + '">Edit</button> ' +
          '<button class="btn btn-sm btn-pat-del" data-id="' + esc(p.id) + '">Del</button>' +
        '</td></tr>';
    }).join('');

    $('patternTableBody').querySelectorAll('.chk-pat-enable').forEach(function (chk) {
      chk.addEventListener('change', async function () {
        const pat = store.patterns.find(function (x) { return x.id === chk.dataset.id; });
        if (pat) {
          pat.enabled = chk.checked;
          await store.upsertPattern(pat);
          updateHeaderBadges();
          if (currentParsed) runParse();
        }
      });
    });
    $('patternTableBody').querySelectorAll('.btn-pat-edit').forEach(function (b) {
      b.addEventListener('click', function () {
        const pat = store.patterns.find(function (x) { return x.id === b.dataset.id; });
        if (pat) openPatternModal(pat);
      });
    });
    $('patternTableBody').querySelectorAll('.btn-pat-del').forEach(function (b) {
      b.addEventListener('click', async function () {
        if (!confirm('Delete this pattern rule?')) return;
        await store.deletePattern(b.dataset.id);
        updateHeaderBadges();
        renderPatterns();
        if (currentParsed) runParse();
      });
    });
  }

  function openPatternModal(pat) {
    $('modalPatternTitle').textContent = pat ? 'Edit Pattern Rule' : 'Add Custom Pattern Rule';
    $('patEditId').value = pat ? pat.id : '';
    $('patEditName').value = pat ? pat.name : '';
    $('patEditCat').value = pat ? pat.category : 'Custom Rules';
    $('patEditPri').value = pat ? pat.priority : 190;
    $('patEditType').value = pat ? pat.type : 'item';
    $('patEditRegex').value = pat ? pat.regex : '';
    $('patEditFlags').value = pat ? (pat.flags || '') : 'i';
    $('patEditGroups').value = pat ? JSON.stringify(pat.groups || {}) : '{"labelEn":1,"qty":2}';
    $('patEditDesc').value = pat ? (pat.description || '') : '';
    $('patEditError').textContent = '';
    openModal('modalPattern');
  }

  function runPatternTester() {
    const customReStr = $('patTestRegex').value.trim();
    const lines = $('patTestInput').value.split('\n').filter(function (l) { return l.trim(); });
    if (customReStr) {
      let re;
      try {
        re = new RegExp(customReStr, 'i');
      } catch (e) {
        $('patTestOutput').innerHTML = '<div style="padding:12px;color:var(--danger);">Invalid regex: ' + esc(e.message) + '</div>';
        return;
      }
      const rows = lines.map(function (l) {
        const clean = app.Normalizer.stripMarkdown(app.Normalizer.cleanRawLine(l));
        const m = clean.match(re);
        return '<tr><td class="mono">' + esc(clean) + '</td><td>' +
          (m ? '<span class="badge badge-success">MATCH</span> <span class="mono">' + esc(JSON.stringify(m.slice(1))) + '</span>' : '<span class="badge badge-muted">NO MATCH</span>') +
          '</td></tr>';
      }).join('');
      $('patTestOutput').innerHTML = '<table><thead><tr><th>Normalized Line</th><th>Regex Result</th></tr></thead><tbody>' + rows + '</tbody></table>';
    } else {
      const res = app.Parser.parseMessage(lines, {}, store);
      const rows = res.trace.map(function (t) {
        return '<tr><td class="mono">' + esc(t.raw) + '</td><td>' + tierBadge(t.tier) + ' ' + esc(t.ruleName) + '</td><td>' +
          (t.item ? ('<strong>' + esc(t.item.canonicalEn) + '</strong> (' + t.item.qty + ' ' + esc(t.item.unit) + ')') : esc(t.kind)) +
          '</td></tr>';
      }).join('');
      $('patTestOutput').innerHTML = '<table><thead><tr><th>Line</th><th>Rule</th><th>Parsed</th></tr></thead><tbody>' + rows + '</tbody></table>';
    }
  }

  // ==================== LEARNING MEMORY ====================
  function renderLearning() {
    const ovCount = Object.keys(store.learnedOverrides).length;
    $('learnStatsBadge').textContent = ovCount + ' Overrides · ' + store.learningLog.length + ' Log Actions';
    $('learningTableBody').innerHTML = store.learningLog.map(function (l) {
      const canUndo = !!l.undoData;
      return '<tr>' +
        '<td style="font-size:11.5px;white-space:nowrap;">' + new Date(l.timestamp).toLocaleString() + '</td>' +
        '<td><span class="badge badge-info">' + esc(l.action) + '</span></td>' +
        '<td>' + esc(l.summary) + '</td>' +
        '<td class="mono" style="max-width:260px;word-break:break-word;">' + esc(l.rawLine || '—') + '</td>' +
        '<td>' + (canUndo ? '<button class="btn btn-sm btn-learn-undo" data-id="' + esc(l.id) + '">Undo</button>' : '—') + '</td>' +
        '</tr>';
    }).join('') || '<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:20px;">No learned edits yet. Use "Fix &amp; Teach" on any parsed line to start teaching!</td></tr>';

    $('learningTableBody').querySelectorAll('.btn-learn-undo').forEach(function (b) {
      b.addEventListener('click', async function () {
        await store.revertLearning(b.dataset.id);
        updateHeaderBadges();
        renderLearning();
        if (currentParsed) runParse();
        toast('Reverted learned edit.');
      });
    });
  }

  // ==================== SAVED SNAPSHOTS ====================
  function renderSavedReports() {
    if (!store.savedReports.length) {
      $('savedReportsList').innerHTML = 'No saved snapshots yet.';
      return;
    }
    $('savedReportsList').innerHTML = store.savedReports.map(function (r, idx) {
      return '<div style="display:flex;justify-content:space-between;align-items:center;padding:5px 0;border-bottom:1px solid var(--border);gap:6px;">' +
        '<div><strong>' + esc(r.title) + '</strong><div style="font-size:11px;color:var(--text-muted);">' + r.itemCount + ' items · Total ' + r.totalQty + '</div></div>' +
        '<button class="btn btn-sm btn-load-snap" data-idx="' + idx + '">Load</button>' +
        '</div>';
    }).join('');
    $('savedReportsList').querySelectorAll('.btn-load-snap').forEach(function (b) {
      b.addEventListener('click', function () {
        const r = store.savedReports[parseInt(b.dataset.idx, 10)];
        if (r) {
          $('msgInput').value = r.rawText;
          runParse();
          toast('Loaded snapshot: ' + r.title);
        }
      });
    });
  }

  // ==================== BATCH ARCHIVE & BENCHMARK ====================
  async function handleFileDropOrPick(file, targetMode) {
    if (!file) return;
    let text = '';
    try {
      if (file.name.toLowerCase().endsWith('.zip')) {
        toast('Extracting .txt from ZIP...');
        const buf = await file.arrayBuffer();
        const extracted = await app.ZipReader.extractTxtFromZip(buf);
        text = extracted.text;
        toast('Extracted ' + extracted.name);
      } else {
        text = await file.text();
      }
    } catch (err) {
      alert('Failed to read file: ' + err.message);
      return;
    }

    if (targetMode === 'single') {
      const msgs = app.Parser.splitWhatsAppExport(text);
      if (msgs.length <= 1) {
        $('msgInput').value = text;
        runParse();
      } else {
        // Load latest report into Fetcher & offer Batch Archive
        let latest = msgs[msgs.length - 1];
        for (let i = msgs.length - 1; i >= 0; i--) {
          if (!msgs[i].isSystem && msgs[i].lines.length >= 4) { latest = msgs[i]; break; }
        }
        $('msgInput').value = latest.lines.join('\n');
        runParse();
        if (store.settings.viewMode === 'detail') {
          await runBatchArchive(msgs);
        } else {
          toast('Loaded latest report (' + msgs.length + ' msgs in archive). Switch to Full Detail View -> Batch Archive to benchmark all.');
        }
      }
    } else {
      const msgs = app.Parser.splitWhatsAppExport(text);
      await runBatchArchive(msgs);
    }
  }

  async function runBatchArchive(messages) {
    const userMsgs = messages.filter(function (m) { return !m.isSystem; });
    const compiled = app.Parser.compilePatterns(store.patterns);
    archiveResults = [];

    $('archiveProgressBox').style.display = 'block';
    $('archiveStatsGrid').style.display = 'grid';
    $('archiveResultsCard').style.display = 'block';

    const chunkSize = 120;
    let totalReports = 0;
    let withTotal = 0;
    let verifiedCount = 0;
    let totalItems = 0;
    let totalNumericLines = 0;
    let totalParsedNumericLines = 0;

    for (let i = 0; i < userMsgs.length; i += chunkSize) {
      const end = Math.min(i + chunkSize, userMsgs.length);
      for (let j = i; j < end; j++) {
        const m = userMsgs[j];
        const parsed = app.Parser.parseMessage(m.lines, m, store, compiled);
        const isReport = parsed.items.length >= 2 || parsed.checksum.reportedTotal !== null;
        if (isReport) totalReports++;
        if (parsed.checksum.status !== 'none') {
          withTotal++;
          if (parsed.checksum.status === 'verified' || parsed.checksum.status === 'verified_unit') verifiedCount++;
        }
        totalItems += parsed.items.length;

        const parsedItemLines = parsed.trace.filter(function (t) { return t.kind === 'item'; }).length;
        const unparsedLines = parsed.trace.filter(function (t) { return t.kind === 'unparsed'; }).length;
        totalParsedNumericLines += parsedItemLines;
        totalNumericLines += (parsedItemLines + unparsedLines);

        archiveResults.push({
          idx: archiveResults.length,
          msg: m,
          parsed: parsed,
          isReport: isReport
        });
      }
      const pct = Math.round((end / userMsgs.length) * 100);
      $('archiveProgressFill').style.width = pct + '%';
      $('archiveProgressPct').textContent = pct + '%';
      $('archiveProgressLabel').textContent = 'Processed ' + end + ' / ' + userMsgs.length + ' messages...';
      await new Promise(function (r) { setTimeout(r, 0); });
    }

    $('archiveProgressLabel').textContent = 'Completed ' + userMsgs.length + ' messages';
    $('archMsgs').textContent = userMsgs.length;
    $('archMsgsSub').textContent = (messages.length - userMsgs.length) + ' system msgs skipped';
    $('archReports').textContent = totalReports;
    $('archReportsSub').textContent = withTotal + ' with Total checksum';
    const vPct = withTotal ? Math.round((verifiedCount / withTotal) * 1000) / 10 : 0;
    $('archChecksums').textContent = vPct + '%';
    $('archChecksumsSub').textContent = verifiedCount + ' / ' + withTotal + ' verified';
    const covPct = totalNumericLines ? Math.round((totalParsedNumericLines / totalNumericLines) * 1000) / 10 : 100;
    $('archCoverage').textContent = covPct + '%';
    $('archCoverageSub').textContent = totalParsedNumericLines + ' / ' + totalNumericLines + ' data lines';
    $('archRows').textContent = totalItems;
    $('archRowsSub').textContent = 'Extracted stock rows';
    $('btnExportArchiveCsv').disabled = false;

    renderArchiveTable();
    toast('Archive benchmark complete: ' + verifiedCount + '/' + withTotal + ' checksums verified (' + vPct + '%)');
  }

  function renderArchiveTable() {
    const af = currentArchFilter;
    const q = $('archSearch').value.trim().toLowerCase();

    const filtered = archiveResults.filter(function (r) {
      if (af === 'reports' && !r.isReport) return false;
      if (af === 'mismatches' && r.parsed.checksum.status !== 'mismatch') return false;
      if (af === 'unparsed' && r.parsed.stats.unparsedCount === 0) return false;
      if (q) {
        const hay = ((r.msg.sender || '') + ' ' + (r.msg.date || '') + ' ' + r.parsed.reportType + ' ' + r.msg.lines.join(' ')).toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });

    const capped = filtered.slice(0, 300);
    $('archiveTableBody').innerHTML = capped.map(function (r) {
      const cs = r.parsed.checksum;
      let csBadge = '<span class="badge badge-muted">None</span>';
      if (cs.status === 'verified') csBadge = '<span class="badge badge-success">✓ Verified</span>';
      if (cs.status === 'verified_unit') csBadge = '<span class="badge badge-success">✓ ' + esc(cs.matchedUnit) + '</span>';
      if (cs.status === 'mismatch') csBadge = '<span class="badge badge-danger">⚠ ' + (cs.diff > 0 ? '+' : '') + cs.diff + '</span>';
      return '<tr>' +
        '<td style="white-space:nowrap;">' + esc(r.msg.date) + ' ' + esc(r.msg.time) + '</td>' +
        '<td>' + esc(r.msg.sender) + '</td>' +
        '<td>' + esc(r.parsed.reportType) + '</td>' +
        '<td class="mono">' + r.parsed.items.length + '</td>' +
        '<td class="mono">' + cs.parsedTotal + '</td>' +
        '<td class="mono">' + (cs.reportedTotal != null ? cs.reportedTotal : '—') + '</td>' +
        '<td>' + csBadge + '</td>' +
        '<td class="mono">' + r.parsed.stats.unparsedCount + '</td>' +
        '<td><button class="btn btn-sm btn-arch-load" data-aidx="' + r.idx + '">Inspect</button></td>' +
        '</tr>';
    }).join('') || '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:20px;">No messages match filter.</td></tr>';

    if (filtered.length > 300) {
      $('archiveTableBody').innerHTML += '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);">Showing first 300 of ' + filtered.length + ' matching messages. Use search filter to narrow down.</td></tr>';
    }

    $('archiveTableBody').querySelectorAll('.btn-arch-load').forEach(function (b) {
      b.addEventListener('click', function () {
        const r = archiveResults[parseInt(b.dataset.aidx, 10)];
        if (r) {
          $('msgInput').value = r.msg.lines.join('\n');
          runParse();
          activateTab('fetcher');
          toast('Loaded message from ' + r.msg.date + ' (' + r.msg.sender + ')');
        }
      });
    });
  }

  // ==================== SHIFT DIFF ====================
  function runShiftDiff() {
    const txtA = $('diffInputA').value.trim();
    const txtB = $('diffInputB').value.trim();
    if (!txtA || !txtB) {
      toast('Please provide both Report A and Report B.');
      return;
    }
    const pA = app.Parser.parseMessage(txtA, {}, store);
    const pB = app.Parser.parseMessage(txtB, {}, store);

    function aggregate(items) {
      const m = Object.create(null);
      items.forEach(function (it) {
        const k = (it.canonicalEn || '') + '||' + (it.canonicalAr || '') + '||' + (it.unit || 'Pallet');
        if (!m[k]) m[k] = { en: it.canonicalEn, ar: it.canonicalAr, unit: it.unit || 'Pallet', qty: 0 };
        m[k].qty += Number(it.qty) || 0;
      });
      return m;
    }

    const mapA = aggregate(pA.items);
    const mapB = aggregate(pB.items);
    const keys = Array.from(new Set(Object.keys(mapA).concat(Object.keys(mapB))));

    const rows = [];
    let changedCount = 0;
    keys.forEach(function (k) {
      const a = mapA[k] ? mapA[k].qty : 0;
      const b = mapB[k] ? mapB[k].qty : 0;
      const ref = mapB[k] || mapA[k];
      const delta = Math.round((b - a) * 100) / 100;
      if (delta !== 0) changedCount++;
      let status = 'Unchanged';
      let badge = 'badge-muted';
      if (a === 0 && b > 0) { status = 'Added'; badge = 'badge-success'; }
      else if (b === 0 && a > 0) { status = 'Removed'; badge = 'badge-danger'; }
      else if (delta > 0) { status = 'Increased'; badge = 'badge-info'; }
      else if (delta < 0) { status = 'Decreased'; badge = 'badge-warn'; }
      rows.push({ status: status, badge: badge, en: ref.en, ar: ref.ar, unit: ref.unit, a: a, b: b, delta: delta });
    });

    rows.sort(function (x, y) { return Math.abs(y.delta) - Math.abs(x.delta); });

    const net = Math.round((pB.checksum.parsedTotal - pA.checksum.parsedTotal) * 100) / 100;
    $('diffSummary').style.display = 'grid';
    $('diffTableWrap').style.display = 'block';
    $('diffTotA').textContent = pA.checksum.parsedTotal;
    $('diffTotB').textContent = pB.checksum.parsedTotal;
    $('diffNet').textContent = (net > 0 ? '+' : '') + net;
    $('diffChangedCount').textContent = changedCount;

    $('diffTableBody').innerHTML = rows.map(function (r) {
      return '<tr>' +
        '<td><span class="badge ' + r.badge + '">' + r.status + '</span></td>' +
        '<td><strong>' + esc(r.en) + '</strong></td>' +
        '<td class="ar-text">' + esc(r.ar) + '</td>' +
        '<td>' + esc(r.unit) + '</td>' +
        '<td class="mono">' + r.a + '</td>' +
        '<td class="mono">' + r.b + '</td>' +
        '<td class="mono" style="font-weight:700;">' + (r.delta > 0 ? '+' : '') + r.delta + '</td>' +
        '</tr>';
    }).join('');
  }

  // ==================== WIRE EVENTS & INIT ====================
  function bindDropZone(zoneEl, inputEl, mode) {
    zoneEl.addEventListener('click', function () { inputEl.click(); });
    inputEl.addEventListener('change', function () {
      if (inputEl.files && inputEl.files[0]) handleFileDropOrPick(inputEl.files[0], mode);
      inputEl.value = '';
    });
    zoneEl.addEventListener('dragover', function (e) { e.preventDefault(); zoneEl.classList.add('dragover'); });
    zoneEl.addEventListener('dragleave', function () { zoneEl.classList.remove('dragover'); });
    zoneEl.addEventListener('drop', function (e) {
      e.preventDefault();
      zoneEl.classList.remove('dragover');
      if (e.dataTransfer.files && e.dataTransfer.files[0]) handleFileDropOrPick(e.dataTransfer.files[0], mode);
    });
  }

  function wireEvents() {
    // View mode & Language & Theme
    $('btnModeSimple').addEventListener('click', function () { store.settings.viewMode = 'simple'; store.save(false); applySettingsToUI(); });
    $('btnModeDetail').addEventListener('click', function () { store.settings.viewMode = 'detail'; store.save(false); applySettingsToUI(); });

    ['btnLangBi', 'btnLangEn', 'btnLangAr'].forEach(function (id) {
      $(id).addEventListener('click', function () {
        store.settings.langMode = $(id).dataset.lang;
        store.save(false);
        applySettingsToUI();
        renderStockTable();
      });
    });

    $('btnTheme').addEventListener('click', function () {
      store.settings.theme = store.settings.theme === 'dark' ? 'light' : 'dark';
      store.save(false);
      applySettingsToUI();
    });

    // Tabs
    document.querySelectorAll('.nav-tab').forEach(function (b) {
      b.addEventListener('click', function () { activateTab(b.dataset.tab); });
    });

    // Modals close
    document.querySelectorAll('.modal-close').forEach(function (b) {
      b.addEventListener('click', function () { closeModal(b.dataset.modal); });
    });
    document.querySelectorAll('.modal-backdrop').forEach(function (bd) {
      bd.addEventListener('click', function (e) { if (e.target === bd) bd.classList.remove('open'); });
    });

    $('btnHelp').addEventListener('click', function () { openModal('modalHelp'); });

    // Input & Parse
    $('btnParse').addEventListener('click', runParse);
    $('msgInput').addEventListener('input', function () {
      if (!$('chkAutoParse').checked) return;
      clearTimeout(parseDebounce);
      parseDebounce = setTimeout(runParse, 180);
    });
    $('chkAutoParse').addEventListener('change', function () {
      store.settings.autoParse = $('chkAutoParse').checked;
      store.save(false);
    });
    $('btnClearInput').addEventListener('click', function () {
      $('msgInput').value = '';
      runParse();
    });
    $('btnPasteClip').addEventListener('click', async function () {
      try {
        const t = await navigator.clipboard.readText();
        $('msgInput').value = t;
        runParse();
      } catch (e) {
        toast('Clipboard permission denied — press Ctrl+V inside the box.');
      }
    });

    // Filters
    ['filterSearch', 'filterCategory', 'filterDate', 'filterRoom'].forEach(function (id) {
      $(id).addEventListener('input', renderStockTable);
      $(id).addEventListener('change', renderStockTable);
    });
    $('chkHideZero').addEventListener('change', function () {
      store.settings.hideZeroQty = $('chkHideZero').checked;
      store.save(false);
      renderStockTable();
    });
    $('selectGroupBy').addEventListener('change', function () {
      store.settings.groupBy = $('selectGroupBy').value;
      store.save(false);
      renderStockTable();
    });

    document.querySelectorAll('.btn-breakdown').forEach(function (b) {
      b.addEventListener('click', function () {
        document.querySelectorAll('.btn-breakdown').forEach(function (x) { x.classList.remove('active'); });
        b.classList.add('active');
        currentBreakdownMode = b.dataset.bd;
        if (currentParsed) renderBreakdownChips(currentParsed.items);
      });
    });

    document.querySelectorAll('.trace-filter').forEach(function (b) {
      b.addEventListener('click', function () {
        document.querySelectorAll('.trace-filter').forEach(function (x) { x.classList.remove('active'); });
        b.classList.add('active');
        currentTraceFilter = b.dataset.tfilter;
        renderTraceTable();
      });
    });

    // Exports
    $('btnExportXlsx').addEventListener('click', function () {
      if (!currentParsed || !currentParsed.items.length) return toast('Nothing to export.');
      app.Exporter.exportXlsx(currentParsed);
      toast('Downloaded Excel (.xlsx) workbook.');
    });
    $('btnExportCsv').addEventListener('click', function () {
      if (!currentParsed || !currentParsed.items.length) return toast('Nothing to export.');
      app.Exporter.exportCsv(currentParsed);
      toast('Downloaded UTF-8 CSV.');
    });
    $('btnCopyWhatsApp').addEventListener('click', async function () {
      if (!currentParsed || !currentParsed.items.length) return toast('Nothing to copy.');
      const formatted = app.Exporter.formatCleanWhatsApp(currentParsed, store.settings.langMode, store.settings.groupBy);
      try {
        await navigator.clipboard.writeText(formatted);
        toast('Copied clean organized report to clipboard!');
      } catch (e) {
        prompt('Copy clean WhatsApp report:', formatted);
      }
    });
    $('btnPrint').addEventListener('click', function () { window.print(); });

    // Knowledge Pack Export/Import & Linked File
    $('btnLinkFile').addEventListener('click', async function () {
      try {
        const name = await store.linkSaveFile();
        updateHeaderBadges();
        toast('Linked auto-save file: ' + name);
      } catch (e) {
        toast(e.message);
      }
    });
    $('btnExportPack').addEventListener('click', function () {
      app.Exporter.exportJson(store.exportKnowledgePack(), 'cold-store-knowledge-pack.json');
      store.dirty = false;
      updateHeaderBadges();
      toast('Downloaded Knowledge Pack (.json).');
    });
    $('btnImportPack').addEventListener('click', function () { $('inputImportPack').click(); });
    $('inputImportPack').addEventListener('change', async function () {
      const f = $('inputImportPack').files[0];
      if (!f) return;
      try {
        const pack = JSON.parse(await f.text());
        const replace = confirm('Click OK to MERGE with existing dictionary/rules, or Cancel to abort.');
        if (replace) {
          await store.importKnowledgePack(pack, 'merge');
          updateHeaderBadges();
          if (currentParsed) runParse();
          toast('Knowledge Pack imported & merged!');
        }
      } catch (e) {
        alert('Invalid Knowledge Pack JSON: ' + e.message);
      }
      $('inputImportPack').value = '';
    });

    // Save snapshot
    $('btnSaveSnapshot').addEventListener('click', async function () {
      if (!currentParsed) return toast('Parse a report first.');
      const title = prompt('Snapshot title:', (currentParsed.reportType || 'Report') + ' (' + new Date().toLocaleTimeString() + ')');
      if (title === null) return;
      await store.saveReportSnapshot(title, $('msgInput').value, currentParsed);
      renderSavedReports();
      toast('Snapshot saved.');
    });

    // Fix & Teach Modal wiring
    $('teachDictSelect').addEventListener('change', function () {
      const id = $('teachDictSelect').value;
      const entry = store.dictionary.find(function (e) { return e.id === id; });
      if (entry) {
        $('teachCategory').value = entry.category;
        $('teachEn').value = entry.canonicalEn;
        $('teachAr').value = entry.canonicalAr;
        $('teachUnit').value = entry.defaultUnit || 'Pallet';
      }
    });
    $('teachMakeRule').addEventListener('change', function () {
      $('teachRuleBox').style.display = $('teachMakeRule').checked ? 'block' : 'none';
    });
    $('btnSaveTeach').addEventListener('click', async function () {
      if (!teachingTarget) return;
      const isIgn = $('teachIgnore').checked;
      const makeRule = $('teachMakeRule').checked;
      const regexStr = $('teachRegex').value.trim();
      if (makeRule && regexStr) {
        try { new RegExp(regexStr, 'i'); } catch (e) {
          alert('Invalid Regex: ' + e.message);
          return;
        }
      }
      await store.learnCorrection({
        rawLine: teachingTarget.rawLine,
        rawLabelEn: teachingTarget.item ? teachingTarget.item.rawLabelEn : '',
        rawLabelAr: teachingTarget.item ? teachingTarget.item.rawLabelAr : '',
        canonicalId: $('teachDictSelect').value,
        canonicalEn: $('teachEn').value.trim(),
        canonicalAr: $('teachAr').value.trim(),
        category: $('teachCategory').value.trim(),
        qty: parseFloat($('teachQty').value || 0),
        unit: $('teachUnit').value,
        room: $('teachRoom').value.trim(),
        date: $('teachDate').value.trim(),
        addAlias: $('teachAddAlias').checked,
        ignore: isIgn,
        synthesizeRule: makeRule && !!regexStr,
        customRegex: regexStr
      });
      closeModal('modalTeach');
      updateHeaderBadges();
      runParse();
      toast('Saved correction & updated parser!');
    });

    // Dictionary Manager wiring
    $('dictSearch').addEventListener('input', renderDictionary);
    $('dictCategoryFilter').addEventListener('change', renderDictionary);
    $('btnAddDictEntry').addEventListener('click', function () { openDictModal(null); });
    $('btnSaveDict').addEventListener('click', async function () {
      const en = $('dictEditEn').value.trim();
      const ar = $('dictEditAr').value.trim();
      if (!en && !ar) return alert('Enter at least an English or Arabic canonical name.');
      const splitTags = function (v) {
        return v.split(',').map(function (x) { return x.trim(); }).filter(Boolean);
      };
      await store.upsertDictionaryEntry({
        id: $('dictEditId').value || undefined,
        canonicalEn: en || ar,
        canonicalAr: ar || en,
        category: $('dictEditCat').value.trim() || 'Custom / Learned',
        defaultUnit: $('dictEditUnit').value,
        specificity: parseInt($('dictEditSpec').value, 10) || 2,
        notes: $('dictEditNotes').value.trim(),
        aliasesEn: splitTags($('dictEditAliasesEn').value),
        aliasesAr: splitTags($('dictEditAliasesAr').value)
      });
      closeModal('modalDict');
      updateHeaderBadges();
      renderDictionary();
      if (currentParsed) runParse();
      toast('Dictionary updated.');
    });
    $('btnResetDict').addEventListener('click', async function () {
      if (!confirm('Reset dictionary to factory defaults? Custom items will be removed.')) return;
      await store.resetDictionaryToDefault();
      updateHeaderBadges();
      renderDictionary();
      if (currentParsed) runParse();
    });
    $('btnDiscoverUnmapped').addEventListener('click', function () {
      if (!currentParsed) return toast('Parse a message in Fetcher first.');
      const unmapped = currentParsed.items.filter(function (i) { return !i.canonicalId; });
      if (!unmapped.length) return toast('All items in current message are already mapped!');
      openTeachModal(unmapped[0].raw, unmapped[0]);
      toast('Found ' + unmapped.length + ' unmapped item(s) — opened first one to teach.');
    });

    // Pattern Workbench wiring
    $('btnAddPattern').addEventListener('click', function () { openPatternModal(null); });
    $('btnSavePattern').addEventListener('click', async function () {
      const name = $('patEditName').value.trim();
      const regex = $('patEditRegex').value;
      const flags = $('patEditFlags').value.trim();
      if (!name || !regex) {
        $('patEditError').textContent = 'Name and Regex are required.';
        return;
      }
      try { new RegExp(regex, flags); } catch (e) {
        $('patEditError').textContent = 'Invalid Regex: ' + e.message;
        return;
      }
      let groups = {};
      try { groups = JSON.parse($('patEditGroups').value || '{}'); } catch (e) {
        $('patEditError').textContent = 'Invalid JSON in Capture Group Mapping: ' + e.message;
        return;
      }
      await store.upsertPattern({
        id: $('patEditId').value || undefined,
        name: name,
        category: $('patEditCat').value.trim() || 'Custom Rules',
        priority: parseInt($('patEditPri').value, 10) || 190,
        type: $('patEditType').value,
        regex: regex,
        flags: flags,
        groups: groups,
        description: $('patEditDesc').value.trim(),
        enabled: true
      });
      closeModal('modalPattern');
      updateHeaderBadges();
      renderPatterns();
      if (currentParsed) runParse();
      toast('Pattern rule saved.');
    });
    $('btnTestAllPatterns').addEventListener('click', runPatternTester);
    $('btnExportPatterns').addEventListener('click', function () {
      app.Exporter.exportJson({ format: 'ColdStorePatterns', patterns: store.patterns }, 'cold-store-patterns.json');
      toast('Exported patterns JSON.');
    });
    $('btnImportPatterns').addEventListener('click', function () { $('inputImportPatterns').click(); });
    $('inputImportPatterns').addEventListener('change', async function () {
      const f = $('inputImportPatterns').files[0];
      if (!f) return;
      try {
        const data = JSON.parse(await f.text());
        const arr = Array.isArray(data) ? data : data.patterns;
        if (!Array.isArray(arr)) throw new Error('Expected patterns array');
        await store.importKnowledgePack({ patterns: arr }, 'merge');
        updateHeaderBadges();
        renderPatterns();
        if (currentParsed) runParse();
        toast('Imported ' + arr.length + ' rules.');
      } catch (e) {
        alert('Invalid patterns JSON: ' + e.message);
      }
      $('inputImportPatterns').value = '';
    });
    $('btnResetPatterns').addEventListener('click', async function () {
      if (!confirm('Reset all pattern rules to factory defaults?')) return;
      await store.resetPatternsToDefault();
      updateHeaderBadges();
      renderPatterns();
      if (currentParsed) runParse();
    });

    // Learning clear
    $('btnClearOverrides').addEventListener('click', async function () {
      if (!confirm('Clear all learned line overrides and edit history?')) return;
      store.learnedOverrides = {};
      store.learningLog = [];
      await store.save(true);
      updateHeaderBadges();
      renderLearning();
      if (currentParsed) runParse();
    });

    // Archive filters & export
    document.querySelectorAll('.arch-filter').forEach(function (b) {
      b.addEventListener('click', function () {
        document.querySelectorAll('.arch-filter').forEach(function (x) { x.classList.remove('active'); });
        b.classList.add('active');
        currentArchFilter = b.dataset.af;
        renderArchiveTable();
      });
    });
    $('archSearch').addEventListener('input', renderArchiveTable);
    $('btnExportArchiveCsv').addEventListener('click', function () {
      if (!archiveResults.length) return;
      const allItems = [];
      archiveResults.forEach(function (r) {
        r.parsed.items.forEach(function (it) {
          allItems.push(Object.assign({}, it, { note: (r.msg.date + ' ' + r.msg.sender + ' | ' + (it.note || '')).trim() }));
        });
      });
      app.Exporter.exportCsv({ items: allItems }, 'cold-store-archive-all.csv');
      toast('Exported ' + allItems.length + ' rows to CSV.');
    });

    // Shift Diff wiring
    $('btnLoadCurrentToA').addEventListener('click', function () { $('diffInputA').value = $('msgInput').value; });
    $('btnLoadCurrentToB').addEventListener('click', function () { $('diffInputB').value = $('msgInput').value; });
    $('btnRunDiff').addEventListener('click', runShiftDiff);

    // Dropzones
    bindDropZone($('dropZoneSingle'), $('fileSingleInput'), 'single');
    bindDropZone($('dropZoneArchive'), $('fileArchiveInput'), 'archive');

    // Keyboard shortcuts
    document.addEventListener('keydown', function (e) {
      if (e.ctrlKey && e.key === 'Enter') {
        e.preventDefault();
        runParse();
      } else if (e.ctrlKey && e.key.toLowerCase() === 'd') {
        e.preventDefault();
        store.settings.viewMode = store.settings.viewMode === 'simple' ? 'detail' : 'simple';
        store.save(false);
        applySettingsToUI();
      } else if (e.ctrlKey && e.key.toLowerCase() === 'e') {
        e.preventDefault();
        if (currentParsed && currentParsed.items.length) app.Exporter.exportXlsx(currentParsed);
      } else if (e.key === '?' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) {
        openModal('modalHelp');
      }
    });
  }

  function renderSamplePills() {
    const samples = app.SAMPLE_MESSAGES || [];
    $('samplePills').innerHTML = samples.map(function (s, idx) {
      return '<button class="pill-btn" data-sidx="' + idx + '">' + esc(s.label) + '</button>';
    }).join('');
    $('samplePills').querySelectorAll('.pill-btn').forEach(function (b) {
      b.addEventListener('click', function () {
        const s = samples[parseInt(b.dataset.sidx, 10)];
        if (s) {
          $('msgInput').value = s.text;
          runParse();
        }
      });
    });
  }

  async function init() {
    wireEvents();
    renderSamplePills();
    applySettingsToUI();
    updateHeaderBadges();
    if (app.SAMPLE_MESSAGES && app.SAMPLE_MESSAGES.length && !$('msgInput').value) {
      $('msgInput').value = app.SAMPLE_MESSAGES[0].text;
      runParse();
    }
    await store.load();
    renderSavedReports();
    applySettingsToUI();
    updateHeaderBadges();
    runParse();
  }

  document.addEventListener('DOMContentLoaded', init);
})(window.ColdStoreApp = window.ColdStoreApp || {});
