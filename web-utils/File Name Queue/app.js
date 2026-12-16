(() => {
  'use strict';

  const STORE = 'fnq_simple_v1';
  const $ = (id) => document.getElementById(id);

  let state = {
    files: [], // { raw, done }
    removeWords: 'package, pkg, pack, final, copy',
    sheetText: '',
    startRow: 2,
    theme: 'light',
  };

  let toastTimer = null;

  function toast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), 1800);
  }

  async function copy(text, label) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    toast(label || `Copied: ${text}`);
  }

  function cleanName(rawPath) {
    // Strip path (/ or \) and file extension
    let s = rawPath.split(/[\\/]/).pop() || rawPath;
    s = s.replace(/\.[^.]+$/, '');
    // Replace underscores and dots with spaces
    s = s.replace(/[_.]+/g, ' ');
    // Strip configured words (e.g. package, pkg)
    const words = state.removeWords
      .split(',')
      .map((w) => w.trim())
      .filter(Boolean);
    if (words.length) {
      const esc = words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|');
      const re = new RegExp(`(^|[\\s\\-/|,()\\[\\]])(?:${esc})(?=$|[\\s\\-/|,()\\[\\]])`, 'gi');
      s = s.replace(re, ' ').replace(re, ' ');
    }
    // Trim leftover dashes/slashes/spaces
    s = s.replace(/^[\s\-–—_/|,()\[\]]+|[\s\-–—_/|,()\[\]]+$/g, '').replace(/\s+/g, ' ').trim();
    return s || rawPath;
  }

  function norm(str) {
    return String(str || '')
      .toLowerCase()
      .replace(/[\u064B-\u065F\u0640]/g, '')
      .replace(/[أإآ]/g, 'ا')
      .replace(/ة/g, 'ه')
      .replace(/ى/g, 'ي')
      .replace(/[^\p{L}\p{N}\s]/gu, ' ')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function parseSheet() {
    const lines = state.sheetText.replace(/\r/g, '').split('\n');
    const start = Math.max(1, parseInt(state.startRow, 10) || 1);
    const rows = [];
    lines.forEach((line, i) => {
      const text = line.split('\t')[0].trim();
      if (text) rows.push({ row: start + i, name: text, key: norm(text) });
    });
    return rows;
  }

  function findRow(name, sheetRows) {
    if (!sheetRows.length) return null;
    const key = norm(name);
    if (!key) return null;
    // Exact normalized match
    let hit = sheetRows.find((r) => r.key === key);
    if (hit) return hit;
    // Word-order or contains match
    const words = key.split(' ').filter(Boolean);
    hit = sheetRows.find((r) => words.every((w) => r.key.includes(w)));
    return hit || null;
  }

  function save() {
    try { localStorage.setItem(STORE, JSON.stringify(state)); } catch {}
  }

  function load() {
    try {
      const saved = JSON.parse(localStorage.getItem(STORE) || 'null');
      if (saved) state = { ...state, ...saved };
    } catch {}
  }

  function applyTheme() {
    document.documentElement.setAttribute('data-theme', state.theme);
    $('btn-theme').textContent = state.theme === 'dark' ? 'Light' : 'Dark';
  }

  function addFiles(rawNames) {
    const existing = new Set(state.files.map((f) => f.raw));
    let added = 0;
    for (const raw of rawNames) {
      if (raw && !existing.has(raw)) {
        existing.add(raw);
        state.files.push({ raw, done: false });
        added++;
      }
    }
    if (added) {
      save();
      render();
      toast(`Added ${added} file${added === 1 ? '' : 's'}`);
    }
  }

  function render() {
    const listEl = $('name-list');
    const sheetRows = parseSheet();
    const hasSheet = sheetRows.length > 0;

    const doneCount = state.files.filter((f) => f.done).length;
    $('counter').textContent = state.files.length
      ? `${state.files.length} names (${doneCount} done)`
      : '0 names';

    if (!state.files.length) {
      listEl.innerHTML = '<li class="empty">Drop files above to extract clean names.</li>';
      return;
    }

    listEl.innerHTML = '';
    state.files.forEach((f, idx) => {
      const name = cleanName(f.raw);
      const match = findRow(name, sheetRows);
      const copyVal = match ? match.name : name;

      const li = document.createElement('li');
      if (f.done) li.className = 'done';

      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = f.done;
      cb.addEventListener('change', () => {
        f.done = cb.checked;
        save();
        render();
      });

      const main = document.createElement('div');
      main.className = 'name-main';

      const copyAndTick = () => {
        copy(copyVal);
        if (!f.done) {
          f.done = true;
          save();
          render();
        }
      };

      const nameEl = document.createElement('span');
      nameEl.className = 'name-text';
      nameEl.textContent = name;
      nameEl.title = 'Click to copy & tick off';
      nameEl.addEventListener('click', copyAndTick);

      const origEl = document.createElement('span');
      origEl.className = 'orig-text';
      origEl.textContent = f.raw;

      main.append(nameEl, origEl);
      li.append(cb, main);

      if (hasSheet) {
        const badge = document.createElement('span');
        badge.className = match ? 'row-badge' : 'row-badge miss';
        badge.textContent = match ? `Row ${match.row}` : 'Not found';
        if (match) badge.title = match.name;
        li.append(badge);
      }

      const copyBtn = document.createElement('button');
      copyBtn.className = 'btn';
      copyBtn.textContent = 'Copy';
      copyBtn.addEventListener('click', copyAndTick);

      li.append(copyBtn);
      listEl.append(li);
    });
  }

  // Wire events
  $('input-files').addEventListener('change', (e) => {
    addFiles(Array.from(e.target.files).map((f) => f.webkitRelativePath || f.name));
    e.target.value = '';
  });

  $('input-folder').addEventListener('change', (e) => {
    addFiles(Array.from(e.target.files).map((f) => f.webkitRelativePath || f.name));
    e.target.value = '';
  });

  const dz = $('dropzone');
  ['dragenter', 'dragover'].forEach((ev) =>
    dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add('over'); })
  );
  ['dragleave', 'drop'].forEach((ev) =>
    dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove('over'); })
  );
  dz.addEventListener('drop', (e) => {
    const files = Array.from(e.dataTransfer?.files || []);
    addFiles(files.map((f) => f.name));
  });

  $('remove-words').addEventListener('input', (e) => {
    state.removeWords = e.target.value;
    save();
    render();
  });

  $('sheet-input').addEventListener('input', (e) => {
    state.sheetText = e.target.value;
    save();
    render();
  });

  $('start-row').addEventListener('input', (e) => {
    state.startRow = Math.max(1, parseInt(e.target.value, 10) || 1);
    save();
    render();
  });

  $('btn-clear-sheet').addEventListener('click', () => {
    state.sheetText = '';
    $('sheet-input').value = '';
    save();
    render();
  });

  $('btn-copy-all').addEventListener('click', () => {
    const sheetRows = parseSheet();
    const text = state.files.map((f) => {
      const n = cleanName(f.raw);
      const m = findRow(n, sheetRows);
      return m ? m.name : n;
    }).join('\n');
    copy(text, `Copied ${state.files.length} names`);
  });

  $('btn-clear').addEventListener('click', () => {
    state.files = [];
    save();
    render();
  });

  $('btn-theme').addEventListener('click', () => {
    state.theme = state.theme === 'dark' ? 'light' : 'dark';
    save();
    applyTheme();
  });

  // Init
  load();
  $('remove-words').value = state.removeWords;
  $('sheet-input').value = state.sheetText;
  $('start-row').value = state.startRow;
  applyTheme();
  render();
})();
