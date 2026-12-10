/* Persistent storage (IndexedDB + localStorage fallback), dictionary index, self-learning engine, and knowledge-pack I/O */
(function (app) {
  'use strict';

  const DB_NAME = 'ColdStoreFetcherDB';
  const DB_VERSION = 1;
  const STORE_NAME = 'appState';
  const LS_KEY = 'ColdStoreFetcher_State_v1';

  const DEFAULT_SETTINGS = {
    viewMode: 'simple',       // 'simple' | 'detail'
    langMode: 'bilingual',    // 'bilingual' | 'en' | 'ar'
    theme: 'light',           // 'light' | 'dark'
    fuzzyThreshold: 0.76,
    autoParse: true,
    hideZeroQty: false,
    groupBy: 'category'       // 'none' | 'category' | 'date' | 'room'
  };

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function Store() {
    this.dictionary = deepClone(app.SEED_DICTIONARY || []);
    this.patterns = deepClone(app.SEED_PATTERNS || []);
    this.learnedOverrides = {}; // normalizedLineKey -> { canonicalId, canonicalEn, canonicalAr, category, unit, weightG, room, date, note, createdAt }
    this.learningLog = [];      // [{ id, timestamp, action, summary, rawLine, payload, snapshot }]
    this.savedReports = [];     // [{ id, title, savedAt, rawText, summary }]
    this.settings = Object.assign({}, DEFAULT_SETTINGS);

    this.dirty = false;
    this.linkedFileHandle = null;
    this.storageBackend = 'memory';
    this._index = null;
    this._listeners = [];
  }

  Store.prototype.onChange = function (fn) {
    this._listeners.push(fn);
  };

  Store.prototype._emit = function (reason) {
    this.rebuildIndex();
    for (let i = 0; i < this._listeners.length; i++) {
      try { this._listeners[i](reason, this); } catch (e) { console.error(e); }
    }
  };

  Store.prototype.rebuildIndex = function () {
    const N = app.Normalizer;
    const byId = Object.create(null);
    const exactEn = Object.create(null);
    const exactAr = Object.create(null);
    const tokenEn = Object.create(null);
    const tokenAr = Object.create(null);

    function setPreferSpecific(map, key, entry) {
      if (!key) return;
      const prev = map[key];
      if (!prev || (entry.specificity || 1) >= (prev.specificity || 1)) {
        map[key] = entry;
      }
    }

    for (let i = 0; i < this.dictionary.length; i++) {
      const e = this.dictionary[i];
      byId[e.id] = e;
      const aen = e.aliasesEn || [];
      for (let j = 0; j < aen.length; j++) {
        const kExact = N.normEnLight(aen[j]);
        const kNorm = N.normEn(aen[j]);
        const kTok = N.tokenSetKey(aen[j], 'en');
        setPreferSpecific(exactEn, kExact, e);
        setPreferSpecific(exactEn, kNorm, e);
        setPreferSpecific(tokenEn, kTok, e);
      }
      const aar = e.aliasesAr || [];
      for (let j = 0; j < aar.length; j++) {
        const kAr = N.normAr(aar[j]);
        const kTok = N.tokenSetKey(aar[j], 'ar');
        setPreferSpecific(exactAr, kAr, e);
        setPreferSpecific(tokenAr, kTok, e);
      }
    }

    this._index = {
      byId: byId,
      exactEn: exactEn,
      exactAr: exactAr,
      tokenEn: tokenEn,
      tokenAr: tokenAr
    };
  };

  Store.prototype.getIndex = function () {
    if (!this._index) this.rebuildIndex();
    return this._index;
  };

  Store.prototype._openIDB = function () {
    return new Promise(function (resolve, reject) {
      if (typeof indexedDB === 'undefined') {
        reject(new Error('IndexedDB unavailable'));
        return;
      }
      var settled = false;
      var timer = setTimeout(function () {
        if (!settled) {
          settled = true;
          reject(new Error('IndexedDB open timeout'));
        }
      }, 600);
      try {
        const req = indexedDB.open(DB_NAME, DB_VERSION);
        req.onupgradeneeded = function (ev) {
          const db = ev.target.result;
          if (!db.objectStoreNames.contains(STORE_NAME)) {
            db.createObjectStore(STORE_NAME, { keyPath: 'key' });
          }
        };
        req.onsuccess = function () {
          if (!settled) { settled = true; clearTimeout(timer); resolve(req.result); }
        };
        req.onerror = function () {
          if (!settled) { settled = true; clearTimeout(timer); reject(req.error || new Error('IDB open error')); }
        };
        req.onblocked = function () {
          if (!settled) { settled = true; clearTimeout(timer); reject(new Error('IDB blocked')); }
        };
      } catch (err) {
        if (!settled) { settled = true; clearTimeout(timer); reject(err); }
      }
    });
  };

  Store.prototype.load = async function () {
    let loaded = null;
    try {
      const db = await this._openIDB();
      loaded = await new Promise(function (resolve, reject) {
        const tx = db.transaction(STORE_NAME, 'readonly');
        const store = tx.objectStore(STORE_NAME);
        const req = store.get('main');
        req.onsuccess = function () { resolve(req.result ? req.result.value : null); };
        req.onerror = function () { reject(req.error); };
      });
      this.storageBackend = 'IndexedDB';
    } catch (e) {
      try {
        const raw = localStorage.getItem(LS_KEY);
        if (raw) loaded = JSON.parse(raw);
        this.storageBackend = 'localStorage';
      } catch (e2) {
        this.storageBackend = 'memory';
      }
    }

    if (loaded) {
      if (Array.isArray(loaded.dictionary) && loaded.dictionary.length) {
        this.dictionary = loaded.dictionary;
      }
      if (Array.isArray(loaded.patterns) && loaded.patterns.length) {
        this.patterns = loaded.patterns;
      }
      if (loaded.learnedOverrides && typeof loaded.learnedOverrides === 'object') {
        this.learnedOverrides = loaded.learnedOverrides;
      }
      if (Array.isArray(loaded.learningLog)) {
        this.learningLog = loaded.learningLog;
      }
      if (Array.isArray(loaded.savedReports)) {
        this.savedReports = loaded.savedReports;
      }
      if (loaded.settings && typeof loaded.settings === 'object') {
        this.settings = Object.assign({}, DEFAULT_SETTINGS, loaded.settings);
      }
    }
    this.dirty = false;
    this.rebuildIndex();
    return this;
  };

  Store.prototype.save = async function (markDirty) {
    if (markDirty !== false) this.dirty = true;
    const payload = {
      dictionary: this.dictionary,
      patterns: this.patterns,
      learnedOverrides: this.learnedOverrides,
      learningLog: this.learningLog,
      savedReports: this.savedReports.slice(0, 40),
      settings: this.settings,
      updatedAt: new Date().toISOString()
    };

    try {
      const db = await this._openIDB();
      await new Promise(function (resolve, reject) {
        const tx = db.transaction(STORE_NAME, 'readwrite');
        const store = tx.objectStore(STORE_NAME);
        const req = store.put({ key: 'main', value: payload });
        req.onsuccess = function () { resolve(); };
        req.onerror = function () { reject(req.error); };
      });
      this.storageBackend = 'IndexedDB';
    } catch (e) {
      try {
        localStorage.setItem(LS_KEY, JSON.stringify(payload));
        this.storageBackend = 'localStorage';
      } catch (e2) {
        console.warn('Could not persist to localStorage:', e2);
      }
    }

    if (this.linkedFileHandle) {
      await this.writeLinkedFile();
    }
  };

  Store.prototype.linkSaveFile = async function () {
    if (!window.showSaveFilePicker) {
      throw new Error('File System Access API is not supported in this browser (use Export Knowledge Pack instead).');
    }
    const handle = await window.showSaveFilePicker({
      suggestedName: 'cold-store-knowledge-pack.json',
      types: [{ description: 'JSON Knowledge Pack', accept: { 'application/json': ['.json'] } }]
    });
    this.linkedFileHandle = handle;
    await this.writeLinkedFile();
    this.dirty = false;
    this._emit('linked-file');
    return handle.name;
  };

  Store.prototype.writeLinkedFile = async function () {
    if (!this.linkedFileHandle) return false;
    try {
      const writable = await this.linkedFileHandle.createWritable();
      await writable.write(JSON.stringify(this.exportKnowledgePack(), null, 2));
      await writable.close();
      this.dirty = false;
      return true;
    } catch (e) {
      console.warn('Auto-save to linked file failed:', e);
      return false;
    }
  };

  Store.prototype.makeOverrideKey = function (rawLine) {
    const N = app.Normalizer;
    return N.normAr(N.stripMarkdown(N.cleanRawLine(rawLine))).toLowerCase();
  };

  Store.prototype._pushLog = function (action, summary, rawLine, payload, undoData) {
    this.learningLog.unshift({
      id: 'log_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7),
      timestamp: new Date().toISOString(),
      action: action,
      summary: summary,
      rawLine: rawLine || '',
      payload: payload || {},
      undoData: undoData || null
    });
    if (this.learningLog.length > 500) {
      this.learningLog.length = 500;
    }
  };

  /**
   * Core self-learning method called when the user corrects or teaches a line.
   */
  Store.prototype.learnCorrection = async function (opts) {
    const N = app.Normalizer;
    const rawLine = opts.rawLine || '';
    const key = this.makeOverrideKey(rawLine);
    const idx = this.getIndex();

    let targetEntry = opts.canonicalId ? idx.byId[opts.canonicalId] : null;
    let createdEntryId = null;

    if (!targetEntry && (opts.canonicalEn || opts.canonicalAr)) {
      const newId = 'custom_' + Date.now().toString(36);
      targetEntry = {
        id: newId,
        canonicalEn: (opts.canonicalEn || opts.canonicalAr).trim(),
        canonicalAr: (opts.canonicalAr || opts.canonicalEn).trim(),
        category: opts.category || 'Custom / Learned',
        defaultUnit: opts.unit || 'Pallet',
        specificity: 3,
        aliasesEn: opts.canonicalEn ? [opts.canonicalEn.trim()] : [],
        aliasesAr: opts.canonicalAr ? [opts.canonicalAr.trim()] : [],
        notes: 'Learned from user edit',
        isBuiltin: false
      };
      this.dictionary.push(targetEntry);
      createdEntryId = newId;
    }

    const addedAliases = [];
    if (targetEntry && opts.addAlias) {
      const candidateEn = (opts.rawLabelEn || '').trim();
      const candidateAr = (opts.rawLabelAr || '').trim();
      if (candidateEn && !targetEntry.aliasesEn.some(function (a) { return N.normEn(a) === N.normEn(candidateEn); })) {
        targetEntry.aliasesEn.push(candidateEn);
        addedAliases.push({ side: 'en', value: candidateEn, entryId: targetEntry.id });
      }
      if (candidateAr && !targetEntry.aliasesAr.some(function (a) { return N.normAr(a) === N.normAr(candidateAr); })) {
        targetEntry.aliasesAr.push(candidateAr);
        addedAliases.push({ side: 'ar', value: candidateAr, entryId: targetEntry.id });
      }
    }

    let createdPatternId = null;
    if (opts.synthesizeRule && opts.customRegex) {
      createdPatternId = 'pat_learned_' + Date.now().toString(36);
      this.patterns.push({
        id: createdPatternId,
        name: opts.ruleName || ('Learned: ' + (targetEntry ? targetEntry.canonicalEn : rawLine.slice(0, 28))),
        category: 'Learned Rules',
        enabled: true,
        priority: 195,
        type: 'item',
        regex: opts.customRegex,
        flags: 'i',
        groups: opts.customGroups || { labelEn: 1, qty: 2 },
        description: 'Auto-synthesized from user correction on: ' + rawLine.slice(0, 60),
        isBuiltin: false
      });
    }

    const prevOverride = this.learnedOverrides[key] ? deepClone(this.learnedOverrides[key]) : null;
    const overrideObj = {
      key: key,
      rawSample: rawLine,
      canonicalId: targetEntry ? targetEntry.id : (opts.canonicalId || ''),
      canonicalEn: targetEntry ? targetEntry.canonicalEn : (opts.canonicalEn || opts.rawLabelEn || 'Custom Item'),
      canonicalAr: targetEntry ? targetEntry.canonicalAr : (opts.canonicalAr || opts.rawLabelAr || ''),
      category: (targetEntry && targetEntry.category) || opts.category || 'Uncategorized',
      qty: typeof opts.qty === 'number' ? opts.qty : parseFloat(opts.qty || 0),
      unit: opts.unit || (targetEntry && targetEntry.defaultUnit) || 'Pallet',
      weightG: opts.weightG || null,
      room: opts.room || '',
      date: opts.date || '',
      ignore: !!opts.ignore,
      createdAt: new Date().toISOString()
    };

    if (opts.saveOverride !== false && key) {
      this.learnedOverrides[key] = overrideObj;
    }

    this._pushLog(
      opts.ignore ? 'learn_ignore' : 'learn_correction',
      (opts.ignore ? 'Marked line as noise: ' : 'Taught "' + overrideObj.canonicalEn + '" (' + overrideObj.qty + ' ' + overrideObj.unit + ')') +
        (addedAliases.length ? ' + ' + addedAliases.length + ' alias(es)' : '') +
        (createdPatternId ? ' + new regex rule' : ''),
      rawLine,
      overrideObj,
      {
        overrideKey: opts.saveOverride !== false ? key : null,
        prevOverride: prevOverride,
        createdEntryId: createdEntryId,
        addedAliases: addedAliases,
        createdPatternId: createdPatternId
      }
    );

    await this.save(true);
    this._emit('learn');
    return overrideObj;
  };

  Store.prototype.revertLearning = async function (logId) {
    const idx = this.learningLog.findIndex(function (l) { return l.id === logId; });
    if (idx === -1) return false;
    const item = this.learningLog[idx];
    const u = item.undoData || {};

    if (u.overrideKey) {
      if (u.prevOverride) this.learnedOverrides[u.overrideKey] = u.prevOverride;
      else delete this.learnedOverrides[u.overrideKey];
    }
    if (u.createdEntryId) {
      this.dictionary = this.dictionary.filter(function (e) { return e.id !== u.createdEntryId; });
    }
    if (Array.isArray(u.addedAliases)) {
      for (let i = 0; i < u.addedAliases.length; i++) {
        const a = u.addedAliases[i];
        const entry = this.dictionary.find(function (e) { return e.id === a.entryId; });
        if (entry) {
          if (a.side === 'en') entry.aliasesEn = entry.aliasesEn.filter(function (x) { return x !== a.value; });
          if (a.side === 'ar') entry.aliasesAr = entry.aliasesAr.filter(function (x) { return x !== a.value; });
        }
      }
    }
    if (u.createdPatternId) {
      this.patterns = this.patterns.filter(function (p) { return p.id !== u.createdPatternId; });
    }

    this.learningLog.splice(idx, 1);
    await this.save(true);
    this._emit('revert-learn');
    return true;
  };

  Store.prototype.upsertDictionaryEntry = async function (entry) {
    const existingIdx = this.dictionary.findIndex(function (e) { return e.id === entry.id; });
    if (existingIdx >= 0) {
      this.dictionary[existingIdx] = Object.assign({}, this.dictionary[existingIdx], entry);
      this._pushLog('dict_edit', 'Updated dictionary entry: ' + entry.canonicalEn, '', entry);
    } else {
      const newEntry = Object.assign({
        id: 'dict_' + Date.now().toString(36),
        category: 'Custom / Learned',
        defaultUnit: 'Pallet',
        specificity: 2,
        aliasesEn: [],
        aliasesAr: [],
        notes: '',
        isBuiltin: false
      }, entry);
      this.dictionary.unshift(newEntry);
      this._pushLog('dict_add', 'Added dictionary entry: ' + newEntry.canonicalEn, '', newEntry);
    }
    await this.save(true);
    this._emit('dict-update');
  };

  Store.prototype.deleteDictionaryEntry = async function (id) {
    const target = this.dictionary.find(function (e) { return e.id === id; });
    this.dictionary = this.dictionary.filter(function (e) { return e.id !== id; });
    if (target) {
      this._pushLog('dict_delete', 'Deleted dictionary entry: ' + target.canonicalEn, '', { id: id });
    }
    await this.save(true);
    this._emit('dict-update');
  };

  Store.prototype.upsertPattern = async function (pat) {
    const existingIdx = this.patterns.findIndex(function (p) { return p.id === pat.id; });
    if (existingIdx >= 0) {
      this.patterns[existingIdx] = Object.assign({}, this.patterns[existingIdx], pat);
      this._pushLog('pattern_edit', 'Updated rule: ' + pat.name, '', pat);
    } else {
      const newPat = Object.assign({
        id: 'pat_custom_' + Date.now().toString(36),
        category: 'Custom Rules',
        enabled: true,
        priority: 190,
        type: 'item',
        flags: 'i',
        groups: { labelEn: 1, qty: 2 },
        description: '',
        isBuiltin: false
      }, pat);
      this.patterns.push(newPat);
      this._pushLog('pattern_add', 'Added custom rule: ' + newPat.name, '', newPat);
    }
    await this.save(true);
    this._emit('pattern-update');
  };

  Store.prototype.deletePattern = async function (id) {
    const target = this.patterns.find(function (p) { return p.id === id; });
    this.patterns = this.patterns.filter(function (p) { return p.id !== id; });
    if (target) {
      this._pushLog('pattern_delete', 'Deleted rule: ' + target.name, '', { id: id });
    }
    await this.save(true);
    this._emit('pattern-update');
  };

  Store.prototype.resetPatternsToDefault = async function () {
    this.patterns = deepClone(app.SEED_PATTERNS || []);
    this._pushLog('pattern_reset', 'Reset all patterns to factory defaults', '', {});
    await this.save(true);
    this._emit('pattern-update');
  };

  Store.prototype.resetDictionaryToDefault = async function () {
    this.dictionary = deepClone(app.SEED_DICTIONARY || []);
    this._pushLog('dict_reset', 'Reset dictionary to factory defaults', '', {});
    await this.save(true);
    this._emit('dict-update');
  };

  Store.prototype.saveReportSnapshot = async function (title, rawText, parsed) {
    this.savedReports.unshift({
      id: 'rep_' + Date.now().toString(36),
      title: title || ('Report ' + new Date().toLocaleString()),
      savedAt: new Date().toISOString(),
      rawText: rawText,
      reportType: parsed.reportType,
      totalQty: parsed.checksum.parsedTotal,
      itemCount: parsed.items.length
    });
    if (this.savedReports.length > 35) this.savedReports.length = 35;
    await this.save(false);
    this._emit('report-saved');
  };

  Store.prototype.exportKnowledgePack = function () {
    return {
      format: 'ColdStoreFetcherKnowledgePack',
      version: 1,
      exportedAt: new Date().toISOString(),
      dictionary: this.dictionary,
      patterns: this.patterns,
      learnedOverrides: this.learnedOverrides,
      learningLog: this.learningLog
    };
  };

  Store.prototype.importKnowledgePack = async function (pack, mode) {
    if (!pack || typeof pack !== 'object') throw new Error('Invalid JSON knowledge pack');
    if (mode === 'replace') {
      if (Array.isArray(pack.dictionary)) this.dictionary = pack.dictionary;
      if (Array.isArray(pack.patterns)) this.patterns = pack.patterns;
      if (pack.learnedOverrides) this.learnedOverrides = pack.learnedOverrides;
      if (Array.isArray(pack.learningLog)) this.learningLog = pack.learningLog;
    } else {
      // Merge mode: preserve existing, add new entries and union aliases
      if (Array.isArray(pack.dictionary)) {
        const byId = Object.create(null);
        this.dictionary.forEach(function (e) { byId[e.id] = e; });
        pack.dictionary.forEach(function (incoming) {
          if (!byId[incoming.id]) {
            this.dictionary.push(incoming);
          } else {
            const cur = byId[incoming.id];
            cur.aliasesEn = Array.from(new Set([].concat(cur.aliasesEn || [], incoming.aliasesEn || [])));
            cur.aliasesAr = Array.from(new Set([].concat(cur.aliasesAr || [], incoming.aliasesAr || [])));
          }
        }, this);
      }
      if (Array.isArray(pack.patterns)) {
        const pById = Object.create(null);
        this.patterns.forEach(function (p) { pById[p.id] = p; });
        pack.patterns.forEach(function (incoming) {
          if (!pById[incoming.id]) this.patterns.push(incoming);
        }, this);
      }
      if (pack.learnedOverrides) {
        Object.assign(this.learnedOverrides, pack.learnedOverrides);
      }
      if (Array.isArray(pack.learningLog)) {
        this.learningLog = pack.learningLog.concat(this.learningLog).slice(0, 500);
      }
    }
    this._pushLog('import_pack', 'Imported knowledge pack (' + (mode || 'merge') + ')', '', {});
    await this.save(false);
    this.dirty = false;
    this._emit('import-pack');
  };

  app.Store = Store;
})(window.ColdStoreApp = window.ColdStoreApp || {});
