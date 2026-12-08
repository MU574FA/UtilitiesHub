// Extract Hub: Screenshot Extractor, OCR & Match, Passport & MRZ, Similarity Search, and Badge Extractor.

import { el, apiGet, apiPost, apiPut, copyText, escHtml, triggerDownload } from '../api.js';
import { showModal, closeModal, confirmDialog, promptDialog, toast } from '../modal.js';
import { emit } from '../state.js';
import { createDataGrid } from '../components/datagrid.js';
import { createPageViewer } from '../components/viewer.js';
import { attachAutocomplete } from '../components/autocomplete.js';
import { attachSelectionPopover } from '../components/selection_popover.js';
import { createPathPickerInput, pickFiles, pickFolder, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountExtractHub(container, activeTabId = 'screenshot') {
  if (activeTabId === 'ocr_match') return mountOcrMatch(container);
  if (activeTabId === 'passport') return mountPassport(container);
  if (activeTabId === 'similarity_search') return mountSimilaritySearch(container);
  if (activeTabId === 'badge_extractor') return mountBadgeExtractor(container);
  return mountScreenshot(container);
}

// ========================================================================= 1. Screenshot Extractor
async function mountScreenshot(container) {
  let state = await apiGet('/api/tools/screenshot/state');
  let capOpenForId = null;

  function openCaptureModal(cap) {
    if (!cap || capOpenForId === cap.id) return;
    capOpenForId = cap.id;
    let curCap = cap;
    const specs = (state.columns || []).filter((c) => c.key !== '_time');
    const inputs = {};

    const body = el('div', { class: 'split-layout' });
    const left = el('div', { class: 'split-col' });
    const right = el('div', { class: 'split-col' });

    function draw() {
      left.innerHTML = '';
      right.innerHTML = '';
      const formGrid = el('div', { class: 'form-grid' });
      for (const sp of specs) {
        const inp = el('input', {
          class: 'input input-sm',
          value: curCap.joined?.[sp.key] || '',
        });
        attachAutocomplete(inp, `screenshot.${sp.key}`);
        inputs[sp.key] = inp;
        formGrid.appendChild(el('div', { class: 'field-row' }, [
          el('label', { class: 'field-label', text: sp.label }),
          inp,
        ]));
      }
      const collect = () => Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value]));

      left.appendChild(el('div', { class: 'toolbar' }, [
        el('span', { class: 'badge info', text: `Source: ${curCap.source}` }),
        ...(curCap.ai_fields || []).map((f) => el('span', { class: 'badge accent', text: `AI: ${f}` })),
      ]));
      left.appendChild(formGrid);
      left.appendChild(el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '⟲ Rotate -90° & Re-OCR',
          onClick: async () => {
            const r = await apiPost('/api/tools/screenshot/capture/rotate', { capture_id: curCap.id, deg: -90 });
            curCap = r.capture; state = r.state; draw();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '⟳ Rotate +90° & Re-OCR',
          onClick: async () => {
            const r = await apiPost('/api/tools/screenshot/capture/rotate', { capture_id: curCap.id, deg: 90 });
            curCap = r.capture; state = r.state; draw();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '↻ Re-run extraction',
          onClick: async () => {
            const r = await apiPost('/api/tools/screenshot/capture/rerun', { capture_id: curCap.id, text: curCap.text });
            curCap = r.capture; state = r.state; draw();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '📋 Copy formatted',
          onClick: async () => {
            const r = await apiPost('/api/tools/screenshot/capture/render-copy', { fields: collect(), source: curCap.source });
            if (r.text) { await copyText(r.text); toast('Copied formatted text', 'ok'); }
          },
        }),
      ]));

      const textBox = el('pre', {
        class: 'viewer-text-wrap',
        style: { maxHeight: '220px', border: '1px solid var(--line)', borderRadius: 'var(--radius)' },
        text: curCap.text || '(no OCR text)',
      });
      attachSelectionPopover(textBox, () => specs, (key, txt, append) => {
        const inp = inputs[key];
        if (inp) inp.value = append && inp.value.trim() ? `${inp.value.trim()}, ${txt}` : txt;
      });

      if (curCap.image_base64) {
        right.appendChild(el('img', {
          src: `data:${curCap.mime || 'image/png'};base64,${curCap.image_base64}`,
          style: { maxWidth: '100%', maxHeight: '300px', objectFit: 'contain', border: '1px solid var(--line)', borderRadius: 'var(--radius)' },
        }));
      }
      right.appendChild(textBox);
    }

    draw();
    showModal({
      title: 'Capture Review Studio',
      size: 'xl',
      body,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Discard', onClick: () => { capOpenForId = null; closeModal(); } }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Add to Session Table',
          onClick: async () => {
            const values = Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value]));
            const res = await apiPost('/api/tools/screenshot/capture/accept', { capture_id: curCap.id, values, source: curCap.source });
            if (res.clipboard_text) await copyText(res.clipboard_text);
            state = res.state;
            capOpenForId = null;
            closeModal();
            render();
          },
        }),
      ],
      onClose: () => { capOpenForId = null; },
    });
  }

  function editRowModal(row) {
    const specs = (state.columns || []).filter((c) => c.key !== '_time');
    const inputs = {};
    const form = el('div', { class: 'form-grid' }, specs.map((sp) => {
      const inp = el('input', { class: 'input input-sm', value: row[sp.key] || '' });
      inputs[sp.key] = inp;
      return el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: sp.label }), inp]);
    }));
    showModal({
      title: 'Edit Captured Row',
      body: form,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Save Row',
          onClick: async () => {
            const values = Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value]));
            const r = await apiPut(`/api/tools/screenshot/row/${encodeURIComponent(row._id)}`, { values });
            state = r.state;
            closeModal();
            render();
          },
        }),
      ],
    });
  }

  function render() {
    container.innerHTML = '';
    const fileInput = el('input', { type: 'file', accept: 'image/*', multiple: true, class: 'hidden' });
    fileInput.onchange = async () => {
      if (!fileInput.files?.length) return;
      for (const f of fileInput.files) {
        const reader = new FileReader();
        reader.onload = async () => {
          const r = await apiPost('/api/tools/screenshot/upload-image', { image_base64: reader.result, filename: f.name });
          state = r.state;
          render();
          if (r.capture && !r.auto_added) openCaptureModal(r.capture);
        };
        reader.readAsDataURL(f);
      }
      fileInput.value = '';
    };

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: `btn btn-sm ${state.watching ? 'btn-ok' : ''}`,
          type: 'button',
          text: state.watching ? '● Watching Clipboard (Stop)' : '○ Watch Clipboard',
          onClick: async () => { const r = await apiPost('/api/tools/screenshot/watch/toggle', {}); state = r.state; render(); },
        }),
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '📋 Read Clipboard (Ctrl+V)',
          onClick: async () => {
            try {
              const r = await apiPost('/api/tools/screenshot/paste-clipboard', {});
              state = r.state; render();
              if (r.capture && !r.auto_added) openCaptureModal(r.capture);
            } catch (err) { toast(err.message, 'warn'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '+ Open image…',
          onClick: async () => {
            const p = await pickFiles({ multiple: true });
            if (p.length) {
              state = await apiPost('/api/tools/screenshot/add-paths', { paths: p });
              render();
              if (state.pending_capture) openCaptureModal(state.pending_capture);
            }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⬆ Upload image', onClick: () => fileInput.click() }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Export XLSX', onClick: async () => { try { const r = await apiPost('/api/tools/screenshot/export', { format: 'xlsx' }); triggerDownload(r.download_url); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Copy table', onClick: async () => { const r = await apiPost('/api/tools/screenshot/copy-matrix', {}); await copyText(r.text); toast('Copied table', 'ok'); } }),
        el('button', { class: 'btn btn-sm btn-danger', type: 'button', text: 'Clear', onClick: async () => { state = await apiPost('/api/tools/screenshot/clear', {}); render(); } }),
        el('div', { class: 'toolbar-spacer' }),
        el('span', { class: 'badge info', text: `${state.row_count || 0} row(s)` }),
      ]),
      fileInput,
    ]));

    const grid = createDataGrid({
      searchable: true,
      rows: state.rows || [],
      rowKey: (r) => r._id,
      emptyText: 'Paste an image (Ctrl+V), watch clipboard, or open an image to extract fields.',
      columns: (state.columns || []).map((c) => ({ key: c.key, label: c.label })),
      onDoubleClick: (r) => editRowModal(r),
      getContextMenu: (r) => [
        { label: 'Edit row…', action: () => editRowModal(r) },
        { label: 'Delete row', action: async () => { state = await apiPost('/api/tools/screenshot/delete-rows', { ids: [r._id] }); render(); } },
      ],
    });
    container.appendChild(el('div', { style: { flex: 1, minHeight: '240px', display: 'flex', flexDirection: 'column' } }, grid));
  }

  const onPaste = async (ev) => {
    if (!container.isConnected) { document.removeEventListener('paste', onPaste); return; }
    const items = ev.clipboardData?.items || [];
    for (const it of items) {
      if (it.type.startsWith('image/')) {
        ev.preventDefault();
        const file = it.getAsFile();
        if (!file) continue;
        const reader = new FileReader();
        reader.onload = async () => {
          const r = await apiPost('/api/tools/screenshot/paste-clipboard', { image_base64: reader.result, source: 'browser-clipboard' });
          state = r.state; render();
          if (r.capture && !r.auto_added) openCaptureModal(r.capture);
        };
        reader.readAsDataURL(file);
        break;
      }
    }
  };
  document.addEventListener('paste', onPaste);

  render();
  return {
    refresh: async () => {
      state = await apiGet('/api/tools/screenshot/state');
      render();
      if (state.pending_capture) openCaptureModal(state.pending_capture);
    },
  };
}

// ========================================================================= 2. OCR & Match
async function mountOcrMatch(container) {
  let state = await apiGet('/api/tools/ocr_match/state');
  let selectedDocPath = null;

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};
    const curDoc = (state.docs || []).find((d) => d.path === selectedDocPath) || (state.docs || [])[0] || null;
    if (curDoc) selectedDocPath = curDoc.path;

    const patsTa = el('textarea', { class: 'textarea', rows: 4, placeholder: 'Patterns (one per line)…', text: s.patterns || '' });
    const modeSel = el('select', { class: 'select select-sm' }, [['regex', 'Regex'], ['similar', 'Similarity']].map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.mode })));
    const thrInp = el('input', { class: 'input input-sm', type: 'number', min: 30, max: 100, value: s.threshold || 80, style: { width: '70px' } });
    const icChk = el('input', { type: 'checkbox', checked: Boolean(s.ignore_case) });
    const allChk = el('input', { type: 'checkbox', checked: true });

    const runFind = async () => {
      try {
        const res = await apiPost('/api/tools/ocr_match/find', {
          patterns: patsTa.value,
          mode: modeSel.value,
          threshold: Number(thrInp.value || 80),
          ignore_case: icChk.checked,
          all_files: allChk.checked,
          selected_paths: selectedDocPath ? [selectedDocPath] : [],
        });
        state = res.state;
        render();
      } catch (err) { toast(err.message, 'error'); }
    };

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '+ Add files…',
          onClick: async () => { const p = await pickFiles({ multiple: true }); if (p.length) { state = await apiPost('/api/tools/ocr_match/add-paths', { paths: p }); render(); } },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '📁 Add folder…',
          onClick: async () => { const p = await pickFolder(); if (p) { state = await apiPost('/api/tools/ocr_match/add-paths', { paths: [p] }); render(); } },
        }),
        el('button', { class: 'btn btn-sm btn-danger', type: 'button', text: 'Clear', onClick: async () => { state = await apiPost('/api/tools/ocr_match/clear', {}); selectedDocPath = null; render(); } }),
        el('div', { class: 'toolbar-spacer' }),
        state.summary ? el('span', { class: 'badge info', text: state.summary }) : null,
      ]),
    ]));

    const docsGrid = createDataGrid({
      searchable: false,
      rows: state.docs || [],
      rowKey: (d) => d.path,
      selectedKeys: new Set(selectedDocPath ? [selectedDocPath] : []),
      columns: [
        { key: 'file', label: 'File' },
        { key: 'pages', label: 'Pages', width: '60px' },
        { key: 'chars', label: 'Chars', width: '70px' },
        { key: 'how', label: 'Read by', width: '90px' },
        { key: 'note', label: 'Note' },
      ],
      onSelect: (d) => { selectedDocPath = d.path; render(); },
    });

    const hitsGrid = createDataGrid({
      searchable: true,
      rows: state.hits || [],
      rowKey: (h, i) => `${h.path}:${h.page}:${h.line}:${i}`,
      columns: [
        { key: 'file', label: 'File' },
        { key: 'pattern', label: 'Looked for' },
        { key: 'found', label: 'Found' },
        { key: 'score_pct', label: 'Score', width: '60px' },
        { key: 'page', label: 'Page', width: '55px' },
        { key: 'line', label: 'Line', width: '55px' },
        { key: 'context', label: 'Line text' },
      ],
    });

    container.appendChild(el('div', { class: 'split-layout' }, [
      el('div', { class: 'split-col' }, [
        el('div', { style: { maxHeight: '200px', display: 'flex', flexDirection: 'column' } }, docsGrid),
        el('div', { class: 'card', style: { flex: 1, display: 'flex', flexDirection: 'column', gap: '6px' } }, [
          el('div', { class: 'toolbar' }, [
            el('strong', { text: curDoc ? curDoc.file : 'Extracted text' }),
            el('div', { class: 'toolbar-spacer' }),
            el('button', { class: 'btn btn-xs', type: 'button', text: 'Copy text', onClick: async () => { if (curDoc) { await copyText(curDoc.formatted_text); toast('Copied text', 'ok'); } } }),
            el('button', { class: 'btn btn-xs', type: 'button', text: 'Save text…', onClick: async () => { if (curDoc) { const r = await apiPost('/api/tools/ocr_match/save-text', { path: curDoc.path }); triggerDownload(r.download_url); } } }),
          ]),
          el('pre', { class: 'viewer-text-wrap', style: { flex: 1, minHeight: '160px', border: '1px solid var(--line)' }, text: curDoc ? curDoc.formatted_text : '(select a file)' }),
        ]),
      ]),
      el('div', { class: 'split-col' }, [
        el('div', { class: 'card' }, [
          patsTa,
          el('div', { class: 'toolbar', style: { marginTop: '6px' } }, [
            modeSel,
            thrInp,
            el('label', { class: 'chk' }, [icChk, el('span', { text: 'Ignore case' })]),
            el('label', { class: 'chk' }, [allChk, el('span', { text: 'All files' })]),
            el('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '🔍 Find (F5)', onClick: runFind }),
            el('button', { class: 'btn btn-sm', type: 'button', text: 'Add to CSV', onClick: async () => { try { const r = await apiPost('/api/tools/ocr_match/add-to-file', {}); triggerDownload(r.download_url); toast(`Added ${r.added} row(s)`, 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
          ]),
        ]),
        el('div', { style: { flex: 1, minHeight: '220px', display: 'flex', flexDirection: 'column' } }, hitsGrid),
      ]),
    ]));
  }

  render();
  return { refresh: async () => { state = await apiGet('/api/tools/ocr_match/state'); render(); } };
}

// ========================================================================= 3. Passport & MRZ
async function mountPassport(container) {
  let state = await apiGet('/api/tools/passport/state');
  let selectedPath = null;
  let mrzResult = null;

  function render() {
    container.innerHTML = '';
    const mrzTa = el('textarea', { class: 'textarea mono', rows: 3, placeholder: 'Paste 2×44 MRZ lines here…' });

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '+ Add passport scans…',
          onClick: async () => { const p = await pickFiles({ multiple: true }); if (p.length) { state = await apiPost('/api/tools/passport/add-paths', { paths: p }); render(); } },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '📁 Add folder…',
          onClick: async () => { const p = await pickFolder(); if (p) { state = await apiPost('/api/tools/passport/add-paths', { paths: [p] }); render(); } },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Add to CSV', onClick: async () => { try { const r = await apiPost('/api/tools/passport/add-to-file', {}); triggerDownload(r.download_url); toast(`Added ${r.added} row(s)`, 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm btn-danger', type: 'button', text: 'Clear', onClick: async () => { state = await apiPost('/api/tools/passport/clear', {}); selectedPath = null; render(); } }),
        el('div', { class: 'toolbar-spacer' }),
        state.summary ? el('span', { class: 'badge info', text: state.summary }) : null,
      ]),
      el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
        el('div', { style: { flex: 1 } }, mrzTa),
        el('button', {
          class: 'btn btn-sm btn-primary',
          type: 'button',
          text: 'Check MRZ (F5)',
          onClick: async () => {
            try {
              mrzResult = await apiPost('/api/tools/passport/check-mrz', { text: mrzTa.value });
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ]),
    ]));

    const curRow = (state.rows || []).find((r) => r.path === selectedPath) || (state.rows || [])[0] || null;
    const grid = createDataGrid({
      searchable: true,
      rows: state.rows || [],
      rowKey: (r) => r.path,
      selectedKeys: new Set(curRow ? [curRow.path] : []),
      columns: [
        { key: 'file', label: 'File' },
        { key: 'surname', label: 'Surname' },
        { key: 'given', label: 'Given names' },
        { key: 'number', label: 'Passport #' },
        { key: 'country', label: 'Nat' },
        { key: 'expiry', label: 'Expiry' },
        {
          key: 'status',
          label: 'Status',
          render: (r) => el('span', { class: `badge ${r.tag === 'valid' ? 'ok' : (r.tag === 'soon' ? 'warn' : 'err')}`, text: r.status || r.mrz }),
        },
        { key: 'mrz', label: 'MRZ' },
        { key: 'issues_str', label: 'Issues' },
      ],
      onSelect: (r) => { selectedPath = r.path; mrzResult = null; render(); },
    });

    const detailsText = mrzResult ? mrzResult.details : (curRow ? curRow.details : 'Select a passport row or paste MRZ text above.');
    const checksBadges = mrzResult?.parsed?.checks
      ? el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, mrzResult.parsed.checks.map(([nm, ok]) =>
          el('span', { class: `badge ${ok ? 'ok' : 'err'}`, text: `${ok ? '✔' : '✘'} ${nm}` })
        ))
      : null;

    container.appendChild(el('div', { class: 'split-layout' }, [
      el('div', { class: 'split-col' }, grid),
      el('div', { class: 'split-col' }, [
        el('div', { class: 'card', style: { flex: 1 } }, [
          el('h3', { class: 'card-title', text: 'MRZ Check-Digit Breakdown' }),
          checksBadges,
          el('pre', { class: 'mono', style: { whiteSpace: 'pre-wrap', fontSize: '12.5px' }, text: detailsText }),
        ]),
      ]),
    ]));
  }

  render();
  return { refresh: async () => { state = await apiGet('/api/tools/passport/state'); render(); } };
}

// ========================================================================= 4. Similarity Search
async function mountSimilaritySearch(container) {
  let state = await apiGet('/api/tools/similarity_search/state');
  let selectedHit = null;
  let docDetail = null;
  let curSpanIdx = 0;
  let inspTab = 'text'; // 'text' | 'preview'
  const viewer = createPageViewer({ showTextTab: false, allowRotate: false });

  async function saveSetting(k, v) {
    await apiPost('/api/settings/set', { key: `similarity_search.${k}`, value: v });
  }

  async function openChangedDialog(changed) {
    const chosen = new Set(changed.map((c) => c.path));
    const list = el('div', { style: { maxHeight: '320px', overflowY: 'auto' } }, changed.map((c) => {
      const chk = el('input', { type: 'checkbox', checked: true, onChange: () => { if (chk.checked) chosen.add(c.path); else chosen.delete(c.path); } });
      return el('label', { class: 'chk', style: { display: 'flex', padding: '4px 0' } }, [chk, el('span', { text: `${c.name} — ${c.reason}` })]);
    }));
    showModal({
      title: `${changed.length} Modified File(s) Detected`,
      body: list,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Re-OCR Selected',
          onClick: async () => {
            state = await apiPost('/api/tools/similarity_search/resolve-changed', { chosen_paths: Array.from(chosen), then_search: true });
            closeModal();
            render();
          },
        }),
      ],
    });
  }

  async function openCacheManager() {
    let data = await apiGet('/api/tools/similarity_search/cache/list');
    const body = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } });
    function draw() {
      body.innerHTML = '';
      body.appendChild(el('div', { class: 'toolbar' }, [
        el('span', { class: 'badge info', text: `${data.stats?.docs || 0} cached docs` }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Prune missing', onClick: async () => { data = await apiPost('/api/tools/similarity_search/cache/prune', {}); draw(); } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Export JSON', onClick: async () => { const r = await apiPost('/api/tools/similarity_search/cache/export', { format: 'json' }); triggerDownload(r.download_url); } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Export TXT', onClick: async () => { const r = await apiPost('/api/tools/similarity_search/cache/export', { format: 'txt' }); triggerDownload(r.download_url); } }),
        el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: 'Clear all', onClick: async () => { if (await confirmDialog('Clear Cache', 'Delete all cached OCR texts?', 'Clear', true)) { data = await apiPost('/api/tools/similarity_search/cache/clear', {}); draw(); } } }),
      ]));
      const grid = createDataGrid({
        searchable: true,
        rows: data.docs || [],
        rowKey: (d) => d.norm_path,
        columns: [
          { key: 'name', label: 'File' },
          { key: 'pages', label: 'Pages', width: '60px' },
          { key: 'char_count', label: 'Chars', width: '70px' },
          {
            key: 'del',
            label: '',
            sortable: false,
            render: (d) => el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: '✕', onClick: async () => { data = await apiPost('/api/tools/similarity_search/cache/delete', { norm_paths: [d.norm_path] }); draw(); } }),
          },
        ],
      });
      body.appendChild(el('div', { style: { height: '320px', display: 'flex', flexDirection: 'column' } }, grid));
    }
    draw();
    showModal({ title: 'OCR Cache Manager', size: 'lg', body, footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: () => { closeModal(); render(); } }) });
  }

  async function selectHit(hit) {
    selectedHit = hit;
    curSpanIdx = 0;
    try {
      docDetail = await apiGet(`/api/tools/similarity_search/doc/${encodeURIComponent(hit.norm_path)}?hit_id=${encodeURIComponent(hit.id)}`);
    } catch { docDetail = null; }
    renderInspector();
    if (!hit.is_virtual) viewer.load(hit.path, { page: Math.max(0, (hit.page || 1) - 1) });
  }

  let inspHost = null;
  function renderInspector() {
    if (!inspHost) return;
    inspHost.innerHTML = '';
    inspHost.appendChild(el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
      el('div', { class: 'seg-tabs' }, [
        el('button', { class: `seg-tab ${inspTab === 'text' ? 'active' : ''}`, type: 'button', text: 'OCR Text & Highlights', onClick: () => { inspTab = 'text'; renderInspector(); } }),
        el('button', { class: `seg-tab ${inspTab === 'preview' ? 'active' : ''}`, type: 'button', text: 'Document Preview', onClick: () => { inspTab = 'preview'; renderInspector(); } }),
      ]),
      el('div', { class: 'toolbar-spacer' }),
      docDetail?.spans?.length ? el('button', { class: 'btn btn-xs', type: 'button', text: '◀ Hit', onClick: () => { curSpanIdx = (curSpanIdx - 1 + docDetail.spans.length) % docDetail.spans.length; renderInspector(); } }) : null,
      docDetail?.spans?.length ? el('span', { class: 'muted', style: { fontSize: '12px' }, text: `${curSpanIdx + 1}/${docDetail.spans.length}` }) : null,
      docDetail?.spans?.length ? el('button', { class: 'btn btn-xs', type: 'button', text: 'Hit ▶', onClick: () => { curSpanIdx = (curSpanIdx + 1) % docDetail.spans.length; renderInspector(); } }) : null,
      docDetail ? el('button', { class: 'btn btn-xs', type: 'button', text: 'Save text', onClick: async () => { const r = await apiPost('/api/tools/similarity_search/save-doc-text', { norm_path: docDetail.norm_path }); triggerDownload(r.download_url); } }) : null,
    ]));

    if (inspTab === 'preview') {
      inspHost.appendChild(viewer);
    } else if (docDetail) {
      const txt = docDetail.display_text || '';
      const spans = docDetail.spans || [];
      let html = '';
      let pos = 0;
      spans.forEach(([s, e], i) => {
        if (s > pos) html += escHtml(txt.slice(pos, s));
        html += `<mark class="hl ${i === curSpanIdx ? 'current' : ''}">${escHtml(txt.slice(s, e))}</mark>`;
        pos = e;
      });
      if (pos < txt.length) html += escHtml(txt.slice(pos));
      const pre = el('pre', { class: 'viewer-text-wrap', style: { flex: 1, minHeight: '200px', border: '1px solid var(--line)' }, html });
      inspHost.appendChild(pre);
      const curMark = pre.querySelector('mark.hl.current');
      if (curMark) setTimeout(() => curMark.scrollIntoView({ block: 'center' }), 10);
    } else {
      inspHost.appendChild(el('div', { class: 'muted', style: { padding: '20px' }, text: 'Select a search result to inspect highlighted OCR text.' }));
    }
  }

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};

    const qInp = el('input', { class: 'input input-sm', type: 'search', value: state.query_text || '', placeholder: 'Search across indexed documents…', style: { flex: 1 } });
    const exInp = el('input', { class: 'input input-sm', value: state.exclude || '', placeholder: 'Exclude terms (comma-sep)', style: { maxWidth: '180px' } });
    const modeSel = el('select', { class: 'select select-sm' }, (state.search_modes || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.mode })));
    const thrInp = el('input', { class: 'input input-sm', type: 'number', min: 10, max: 100, value: s.threshold || 60, style: { width: '68px' } });

    const runSearch = async (live = false) => {
      try {
        state = await apiPost('/api/tools/similarity_search/search', {
          query: qInp.value,
          exclude: exInp.value,
          mode: modeSel.value,
          threshold: Number(thrInp.value || 60),
          live,
        });
        render();
      } catch (err) { if (!live) toast(err.message, 'error'); }
    };
    qInp.addEventListener('keydown', (e) => { if (e.key === 'Enter') runSearch(false); });

    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, [
        el('strong', { text: `Corpus (${state.active_count || 0} docs)` }),
        el('button', { class: 'btn btn-xs btn-primary', type: 'button', text: '+ Add folder…', onClick: async () => { const p = await pickFolder(); if (p) { const r = await apiPost('/api/tools/similarity_search/sources', { action: 'add', paths: [p] }); if (r.needs_changed_decision) openChangedDialog(r.changed); else { state = r.state || r; render(); } } } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '+ Add files…', onClick: async () => { const p = await pickFiles({ multiple: true }); if (p.length) { const r = await apiPost('/api/tools/similarity_search/sources', { action: 'add', paths: p }); if (r.needs_changed_decision) openChangedDialog(r.changed); else { state = r.state || r; render(); } } } }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '+ Paste snippet',
          onClick: async () => {
            const txt = await promptDialog('Add Pasted Text', 'Paste text snippet to index:');
            if (txt) { const r = await apiPost('/api/tools/similarity_search/add-pasted', { text: txt }); state = r.state; render(); }
          },
        }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Index / Check', onClick: async () => { try { const r = await apiPost('/api/tools/similarity_search/index', {}); if (r.needs_changed_decision) openChangedDialog(r.changed); else { state = r.state; render(); } } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Re-OCR all', onClick: async () => { const r = await apiPost('/api/tools/similarity_search/force-reocr-all', {}); state = r.state || r; render(); } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Cache Manager…', onClick: openCacheManager }),
        el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: 'Clear sources', onClick: async () => { state = await apiPost('/api/tools/similarity_search/sources', { action: 'clear' }); render(); } }),
      ]),
      el('div', { class: 'toolbar' }, [
        qInp,
        exInp,
        modeSel,
        thrInp,
        el('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '🔍 Search', onClick: () => runSearch(false) }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Query by file…', onClick: async () => { const p = await pickFiles({ multiple: true }); if (p.length) { state = await apiPost('/api/tools/similarity_search/search-by-paths', { paths: p }); render(); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Export XLSX', onClick: async () => { try { const r = await apiPost('/api/tools/similarity_search/export-excel', {}); triggerDownload(r.download_url); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Add to CSV', onClick: async () => { try { const r = await apiPost('/api/tools/similarity_search/add-to-file', {}); triggerDownload(r.download_url); toast(`Added ${r.added} row(s)`, 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
      ]),
      state.summary ? el('div', { class: 'muted', style: { fontSize: '12px', marginTop: '6px' }, text: state.summary }) : null,
    ]));

    const grid = createDataGrid({
      searchable: false,
      rows: state.hits || [],
      rowKey: (h) => h.id,
      selectedKeys: new Set(selectedHit ? [selectedHit.id] : []),
      columns: [
        { key: 'score_pct', label: 'Score', width: '64px' },
        { key: 'band', label: 'Band', width: '80px' },
        { key: 'file', label: 'File' },
        { key: 'page', label: 'Page', width: '55px' },
        { key: 'snippet', label: 'Snippet' },
      ],
      onSelect: (h) => selectHit(h),
      getContextMenu: (h) => [
        { label: 'Open file', action: () => apiPost('/api/fs/open', { path: h.path }) },
        { label: 'Reveal in folder', action: () => apiPost('/api/fs/reveal', { path: h.path }) },
        { label: 'Find more like this', action: async () => { state = await apiPost('/api/tools/similarity_search/search-by-paths', { paths: [h.path] }); render(); } },
        { label: 'Force re-OCR', action: async () => { state = await apiPost('/api/tools/similarity_search/force-reocr-one', { path: h.path }); render(); } },
        { separator: true },
        { label: 'Send to DocPacker', action: () => apiPost('/api/tools/similarity_search/send-to', { target_id: 'docpacker', paths: [h.path] }) },
        { label: 'Send to PDF Desk', action: () => apiPost('/api/tools/similarity_search/send-to', { target_id: 'pdf_desk', paths: [h.path] }) },
      ],
    });

    inspHost = el('div', { class: 'card', style: { flex: 1, display: 'flex', flexDirection: 'column', minHeight: '240px' } });
    renderInspector();

    container.appendChild(el('div', { class: 'split-layout' }, [
      el('div', { class: 'split-col' }, grid),
      el('div', { class: 'split-col' }, inspHost),
    ]));
  }

  render();
  return { refresh: async () => { state = await apiGet('/api/tools/similarity_search/state'); render(); } };
}

// ========================================================================= 5. Badge Extractor
async function mountBadgeExtractor(container) {
  let state = await apiGet('/api/tools/badge_extractor/state');
  let foldersOpen = false;
  let rightTab = 'matches'; // 'matches' | 'ocr'
  let badgeModalHandle = null;

  function currentItem() {
    return (state.items || []).find((i) => i.id === state.current_id) || (state.items || [])[0] || null;
  }

  async function openBadgeReviewModal(itemId) {
    if (itemId) {
      state = await apiPost(`/api/tools/badge_extractor/select/${encodeURIComponent(itemId)}`, {});
    }
    const cur = currentItem();
    if (!cur) return;

    if (badgeModalHandle) {
      const prev = badgeModalHandle;
      badgeModalHandle = null;
      prev.close();
    }

    const viewer = createPageViewer({ showTextTab: false, allowRotate: false });
    viewer.style.flex = '1';
    const formHost = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px', overflowY: 'auto', minHeight: 0 } });

    function drawModalBody() {
      formHost.innerHTML = '';
      const active = currentItem();
      if (!active) return;
      const s = state.settings || {};
      const items = state.items || [];
      const curIdx = items.findIndex((i) => i.id === active.id);
      const navRow = el('div', { class: 'toolbar' }, [
        el('strong', { text: active.file }),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          disabled: curIdx <= 0,
          text: '◀ Prev',
          onClick: () => curIdx > 0 && openBadgeReviewModal(items[curIdx - 1].id),
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          disabled: curIdx >= items.length - 1,
          text: 'Next ▶',
          onClick: () => curIdx < items.length - 1 && openBadgeReviewModal(items[curIdx + 1].id),
        }),
      ]);
      formHost.appendChild(navRow);
      formHost.appendChild(renderBadgeReviewCard(active, s, () => {
        drawModalBody();
        const fresh = currentItem();
        if (fresh) viewer.load(fresh.path, { rotations: { 0: fresh.rotation || 0 } });
      }));
    }

    drawModalBody();
    badgeModalHandle = showModal({
      title: `Review Badge — ${cur.file}`,
      size: 'xxl',
      body: el('div', { class: 'split-layout', style: { flex: 1, minHeight: 0 } }, [
        el('div', { class: 'split-col' }, viewer),
        formHost,
      ]),
      onClose: () => { badgeModalHandle = null; render(); },
    });
    viewer.load(cur.path, { rotations: { 0: cur.rotation || 0 } });
  }

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};
    const cur = currentItem();
    const nextPending = (state.items || []).find((i) => i.status === 'pending') || cur;

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: `btn btn-sm ${state.watching ? 'btn-ok' : ''}`,
          type: 'button',
          text: state.watching ? '● Watching (Stop)' : '○ Watch folder',
          onClick: async () => { try { const r = await apiPost('/api/tools/badge_extractor/watch/toggle', {}); state = r.state; render(); } catch (e) { toast(e.message, 'error'); } },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Scan folder', onClick: async () => { try { state = await apiPost('/api/tools/badge_extractor/scan', {}); render(); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '+ Add badges…',
          onClick: async () => { const p = await pickFiles({ multiple: true }); if (p.length) { state = await apiPost('/api/tools/badge_extractor/add-paths', { paths: p }); render(); } },
        }),
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          disabled: !nextPending,
          text: '▶ Review badge',
          onClick: () => nextPending && openBadgeReviewModal(nextPending.id),
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: foldersOpen ? '▲ Folders' : '▼ Folders', onClick: () => { foldersOpen = !foldersOpen; render(); } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Sheets…', onClick: () => emit('open_settings', { page: 'badge_extractor' }) }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Export CSV', onClick: async () => { try { const r = await apiPost('/api/tools/badge_extractor/export-csv', {}); triggerDownload(r.download_url); toast(`Exported ${r.added} row(s)`, 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', disabled: !state.can_undo, text: '↶ Undo', onClick: async () => { const r = await apiPost('/api/tools/badge_extractor/undo', {}); state = r.state; toast(r.message, 'ok'); render(); } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Clear done', onClick: async () => { state = await apiPost('/api/tools/badge_extractor/clear-done', {}); render(); } }),
        el('button', { class: 'btn btn-sm btn-danger', type: 'button', text: 'Clear all', onClick: async () => { state = await apiPost('/api/tools/badge_extractor/clear-all', {}); render(); } }),
        el('div', { class: 'toolbar-spacer' }),
        el('span', { class: 'badge info', text: state.summary || '' }),
      ]),
      foldersOpen
        ? el('div', { class: 'form-grid', style: { marginTop: '8px', paddingTop: '8px', borderTop: '1px solid var(--line)' } }, [
            el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Watch / Input folder' }), createPathPickerInput({ value: s.input_folder, kind: 'folder', onChange: (v) => apiPost('/api/settings/set', { key: 'badge_extractor.input_folder', value: v }) })]),
            el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Output folder' }), createPathPickerInput({ value: s.output_folder, kind: 'folder', onChange: (v) => apiPost('/api/settings/set', { key: 'badge_extractor.output_folder', value: v }) })]),
            el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'CVs folder' }), createPathPickerInput({ value: s.cv_folder, kind: 'folder', onChange: (v) => apiPost('/api/settings/set', { key: 'badge_extractor.cv_folder', value: v }) })]),
          ])
        : null,
    ]));

    const queueGrid = createDataGrid({
      searchable: true,
      searchPlaceholder: 'Filter badges…',
      rows: state.items || [],
      rowKey: (i) => i.id,
      selectedKeys: new Set(cur ? [cur.id] : []),
      emptyText: 'Add badge photos or scan your folder to start reviewing.',
      columns: [
        { key: 'file', label: 'File' },
        { key: 'ar_name', label: 'Arabic Name' },
        { key: 'en_name', label: 'English Name' },
        { key: 'job_title', label: 'Job Title' },
        { key: 'badge_no', label: 'Badge #' },
        { key: 'status', label: 'Status', render: (i) => el('span', { class: `badge ${i.status === 'saved' ? 'ok' : (i.status === 'pending' ? 'warn' : '')}`, text: i.status }) },
        {
          key: 'actions',
          label: 'Actions',
          sortable: false,
          render: (i) => el('button', {
            class: 'btn btn-xs btn-primary',
            type: 'button',
            text: 'Review',
            onClick: (ev) => { ev.stopPropagation(); openBadgeReviewModal(i.id); },
          }),
        },
      ],
      onDoubleClick: (i) => openBadgeReviewModal(i.id),
    });

    container.appendChild(el('div', { style: { flex: 1, minHeight: '360px', display: 'flex', flexDirection: 'column' } }, queueGrid));
  }

  function renderBadgeReviewCard(cur, s, onModalRedraw) {
    const refreshView = () => (onModalRedraw ? onModalRedraw() : render());
    const arInp = el('input', { class: 'input input-sm rtl-input', value: cur.ar_name || '', placeholder: 'الاسم بالعربي' });
    const enInp = el('input', { class: 'input input-sm', value: cur.en_name || '', placeholder: 'English Name' });
    const jobInp = el('input', { class: 'input input-sm', value: cur.job_title || '', placeholder: 'Job Title' });
    const bnInp = el('input', { class: 'input input-sm', value: cur.badge_no || '', placeholder: 'Badge #' });
    const tplInp = el('input', { class: 'input input-sm mono', value: s.filename_template || '' });
    const predEl = el('div', { class: 'mono muted', style: { fontSize: '12px' }, text: `Output: ${cur.predicted_filename || ''}` });

    const pushUpdate = async () => {
      const r = await apiPost(`/api/tools/badge_extractor/update/${encodeURIComponent(cur.id)}`, {
        ar_name: arInp.value,
        en_name: enInp.value,
        job_title: jobInp.value,
        badge_no: bnInp.value,
        filename_template: tplInp.value,
      });
      state = r.state;
      predEl.textContent = `Output: ${r.item.predicted_filename || ''}`;
    };
    [arInp, enInp, jobInp, bnInp, tplInp].forEach((inp) => { inp.onchange = pushUpdate; });

    const tabBox = el('div', { class: 'card', style: { flex: 1, minHeight: '160px', overflowY: 'auto' } });
    if (rightTab === 'matches') {
      tabBox.appendChild(el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '🔍 Check Excel',
          onClick: async () => {
            try { const r = await apiPost(`/api/tools/badge_extractor/check-matches/${encodeURIComponent(cur.id)}`, {}); state = r.state; refreshView(); }
            catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '📄 Find CVs',
          onClick: async () => {
            try {
              const r = await apiPost('/api/tools/badge_extractor/find-cvs', { id: cur.id });
              showModal({
                title: `Matching CVs (${r.hits.length})`,
                body: !r.hits.length ? el('p', { class: 'muted', text: 'No matching CVs found.' }) : el('div', {}, r.hits.map((h) =>
                  el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
                    el('span', { class: 'badge accent', text: `${h.percent}%` }),
                    el('span', { text: h.name }),
                    el('div', { class: 'toolbar-spacer' }),
                    el('button', { class: 'btn btn-xs', type: 'button', text: 'Open', onClick: () => apiPost('/api/fs/open', { path: h.path }) }),
                  ])
                )),
                footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
              });
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ]));
      for (const m of cur.matches || []) {
        tabBox.appendChild(el('div', { class: 'ac-item', style: { border: '1px solid var(--line)', marginBottom: '4px', padding: '6px' } }, [
          el('div', {}, [
            el('strong', { text: `${m.percent}% — ${m.name_value || m.matched_value}` }),
            el('div', { class: 'muted', style: { fontSize: '11.5px' }, text: `${m.sheet} row ${m.row}` }),
          ]),
          el('button', {
            class: 'btn btn-xs btn-primary',
            type: 'button',
            text: 'Use',
            onClick: async () => { const r = await apiPost(`/api/tools/badge_extractor/apply-match/${encodeURIComponent(cur.id)}`, { match_index: m.index }); state = r.state; refreshView(); },
          }),
        ]));
      }
    } else {
      const pre = el('pre', { class: 'viewer-text-wrap', text: cur.raw_text || '(no OCR text)' });
      attachSelectionPopover(pre, () => [
        { key: 'ar_name', label: 'Arabic Name' },
        { key: 'en_name', label: 'English Name' },
        { key: 'job_title', label: 'Job Title' },
        { key: 'badge_no', label: 'Badge #' },
      ], (key, txt) => {
        if (key === 'ar_name') arInp.value = txt;
        if (key === 'en_name') enInp.value = txt;
        if (key === 'job_title') jobInp.value = txt;
        if (key === 'badge_no') bnInp.value = txt;
        pushUpdate();
      });
      tabBox.appendChild(pre);
    }

    return el('div', { class: 'card', style: { flex: 1, display: 'flex', flexDirection: 'column', gap: '10px', overflowY: 'auto' } }, [
      el('div', { class: 'toolbar' }, [
        el('strong', { text: cur.file }),
        cur.duplicate_warning ? el('span', { class: 'badge warn', text: cur.duplicate_warning }) : null,
        el('div', { class: 'toolbar-spacer' }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '⟲', onClick: async () => { const r = await apiPost(`/api/tools/badge_extractor/rotate/${encodeURIComponent(cur.id)}`, { deg: -90 }); state = r.state; refreshView(); } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '⟳', onClick: async () => { const r = await apiPost(`/api/tools/badge_extractor/rotate/${encodeURIComponent(cur.id)}`, { deg: 90 }); state = r.state; refreshView(); } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Re-OCR (F5)', onClick: async () => { const r = await apiPost(`/api/tools/badge_extractor/reocr/${encodeURIComponent(cur.id)}`, {}); state = r.state; refreshView(); } }),
      ]),
      el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row' }, [
          el('div', { class: 'toolbar' }, [
            el('label', { class: 'field-label', text: 'Arabic Name (RTL)' }),
            el('div', { class: 'toolbar-spacer' }),
            el('button', { class: 'btn btn-xs', type: 'button', text: '⇅ Swap w/ Job', onClick: async () => { const r = await apiPost(`/api/tools/badge_extractor/swap/${encodeURIComponent(cur.id)}`, {}); state = r.state; refreshView(); } }),
          ]),
          arInp,
        ]),
        el('div', { class: 'field-row' }, [
          el('div', { class: 'toolbar' }, [
            el('label', { class: 'field-label', text: 'English Name' }),
            el('div', { class: 'toolbar-spacer' }),
            el('button', { class: 'btn btn-xs', type: 'button', text: '↻ Auto', onClick: async () => { const r = await apiPost(`/api/tools/badge_extractor/retransliterate/${encodeURIComponent(cur.id)}`, {}); state = r.state; refreshView(); } }),
            el('button', { class: 'btn btn-xs', type: 'button', text: '✨ AI', onClick: async () => { try { const r = await apiPost(`/api/tools/badge_extractor/ai-transliterate/${encodeURIComponent(cur.id)}`, {}); state = r.state; refreshView(); } catch (e) { toast(e.message, 'error'); } } }),
          ]),
          enInp,
        ]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Job Title' }), jobInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Badge #' }), bnInp]),
      ]),
      el('div', { class: 'field-row' }, [
        el('div', { class: 'toolbar' }, [
          el('label', { class: 'field-label', text: 'Filename Template' }),
          ...['{en_name}', '{ar_name}', '{badge_no}', '{job_title}'].map((tok) =>
            el('button', { class: 'btn btn-xs', type: 'button', text: `+ ${tok}`, onClick: () => { tplInp.value += ` ${tok}`; pushUpdate(); } })
          ),
        ]),
        tplInp,
        predEl,
      ]),
      el('div', { class: 'seg-tabs' }, [
        el('button', { class: `seg-tab ${rightTab === 'matches' ? 'active' : ''}`, type: 'button', text: `📋 Excel Matches (${cur.matches?.length || 0})`, onClick: () => { rightTab = 'matches'; refreshView(); } }),
        el('button', { class: `seg-tab ${rightTab === 'ocr' ? 'active' : ''}`, type: 'button', text: '📝 Raw OCR', onClick: () => { rightTab = 'ocr'; refreshView(); } }),
      ]),
      tabBox,
      el('div', { class: 'toolbar' }, [
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Skip', onClick: async () => { state = await apiPost(`/api/tools/badge_extractor/skip/${encodeURIComponent(cur.id)}`, {}); refreshView(); } }),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '💾 Save & Next',
          onClick: async () => {
            try {
              const r = await apiPost(`/api/tools/badge_extractor/save/${encodeURIComponent(cur.id)}`, {
                ar_name: arInp.value,
                en_name: enInp.value,
                job_title: jobInp.value,
                badge_no: bnInp.value,
                filename_template: tplInp.value,
              });
              state = r.state;
              toast(r.status === 'saved' ? 'Badge saved' : 'Skipped', 'ok');
              refreshView();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ]),
    ]);
  }

  render();
  return {
    refresh: async () => { state = await apiGet('/api/tools/badge_extractor/state'); render(); },
  };
}
