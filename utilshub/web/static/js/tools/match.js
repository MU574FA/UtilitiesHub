// Match & Sync Hub: Name Matcher (List A/B SheetPicker + pasted names, Compare, Duplicates modal, inline manual match popover, Mark no match, Export)
// & Sheet Sync (Old/New SheetPicker, Key + Update columns, 7 sync flags, color-coded diff grid, Save updated, Change log).

import { el, apiGet, apiPost, triggerDownload } from '../api.js';
import { showModal, closeModal, toast } from '../modal.js';
import { createDataGrid } from '../components/datagrid.js';
import { createSheetPicker } from '../components/sheet_picker.js';

export async function mountMatchHub(container, activeTabId = 'name_matcher') {
  if (activeTabId === 'sheet_sync') return mountSheetSync(container);
  return mountNameMatcher(container);
}

// ========================================================================= Name Matcher
async function mountNameMatcher(container) {
  let state = await apiGet('/api/tools/name_matcher/state');

  function openManualMatchModal(row) {
    const filterInp = el('input', { class: 'input input-sm', type: 'search', placeholder: 'Search List B names…' });
    const listBox = el('div', { style: { maxHeight: '320px', overflowY: 'auto', marginTop: '8px' } });
    const candMap = new Map((row.candidates || []).map((c) => [c.b_index, c.score_pct]));

    function drawList() {
      listBox.innerHTML = '';
      const q = filterInp.value.trim().toLowerCase();
      const allB = (state.b_names || []).map((name, idx) => ({ name, idx, pct: candMap.get(idx) || '' }));
      const shown = q ? allB.filter((x) => x.name.toLowerCase().includes(q)) : allB;
      for (const item of shown.slice(0, 150)) {
        listBox.appendChild(el('div', {
          class: 'ac-item',
          onClick: async () => {
            state = await apiPost('/api/tools/name_matcher/manual-match', { a_index: row.a_index, b_index: item.idx });
            closeModal();
            render();
          },
        }, [
          el('span', { text: item.name }),
          item.pct ? el('span', { class: 'badge accent', text: item.pct }) : null,
        ]));
      }
    }

    filterInp.oninput = drawList;
    drawList();
    showModal({
      title: `Pick match for "${row.a}"`,
      body: [filterInp, listBox],
      footer: [
        el('button', {
          class: 'btn btn-danger',
          type: 'button',
          text: 'Mark as no match',
          onClick: async () => {
            state = await apiPost('/api/tools/name_matcher/clear-choice', { a_index: row.a_index });
            closeModal();
            render();
          },
        }),
        el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
      ],
    });
    setTimeout(() => filterInp.focus(), 20);
  }

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};

    let pickerAState = { path: s.a_path || '', sheet: state.a_sheet || '', headerRow: state.a_header_row || 1, column: state.a_column || '' };
    let pickerBState = { path: s.b_path || '', sheet: state.b_sheet || '', headerRow: state.b_header_row || 1, column: state.b_column || '' };

    const aModeSel = el('select', {
      class: 'select select-sm',
      onChange: async () => {
        await apiPost('/api/settings/set', { key: 'name_matcher.a_mode', value: aModeSel.value });
        s.a_mode = aModeSel.value;
        render();
      },
    }, [['file', 'Spreadsheet file'], ['text', 'Typed / pasted list']].map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.a_mode })));

    const aText = el('textarea', { class: 'textarea', rows: 5, placeholder: 'Paste names (one per line or semicolon-separated)…', text: s.a_text || '' });
    const pickerA = createSheetPicker({
      label: 'List A (file)',
      path: pickerAState.path,
      sheet: pickerAState.sheet,
      headerRow: pickerAState.headerRow,
      column: pickerAState.column,
      onChange: (st) => { pickerAState = st; },
    });
    const pickerB = createSheetPicker({
      label: 'List B (master)',
      path: pickerBState.path,
      sheet: pickerBState.sheet,
      headerRow: pickerBState.headerRow,
      column: pickerBState.column,
      onChange: (st) => { pickerBState = st; },
    });

    const thrInp = el('input', { class: 'input input-sm', type: 'number', min: 30, max: 100, value: s.threshold || 80, style: { width: '68px' } });
    const oneChk = el('input', { type: 'checkbox', checked: Boolean(s.one_to_one) });
    const showSel = el('select', {
      class: 'select select-sm',
      onChange: async () => { state = await apiPost('/api/tools/name_matcher/rebuild', { show: showSel.value }); render(); },
    }, [['all', 'All'], ['matched', 'Matched'], ['unmatched', 'Unmatched'], ['review', 'Needs review']].map(([k, lbl]) =>
      el('option', { value: k, text: lbl, selected: k === s.show })
    ));

    container.appendChild(el('div', { class: 'split-layout' }, [
      el('div', { class: 'card' }, [
        el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
          el('strong', { text: 'List A source' }),
          aModeSel,
        ]),
        s.a_mode === 'text' ? aText : pickerA,
      ]),
      pickerB,
    ]));

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('span', { class: 'field-label', text: 'Threshold %' }), thrInp,
        el('label', { class: 'chk' }, [oneChk, el('span', { text: '1-to-1' })]),
        el('span', { class: 'field-label', text: 'Filter' }), showSel,
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '🔍 Compare',
          onClick: async () => {
            try {
              state = await apiPost('/api/tools/name_matcher/compare', {
                a_mode: aModeSel.value,
                a_text: aText.value,
                a_path: pickerAState.path,
                a_sheet: pickerAState.sheet,
                a_header_row: pickerAState.headerRow,
                a_column: pickerAState.column,
                b_path: pickerBState.path,
                b_sheet: pickerBState.sheet,
                b_header_row: pickerBState.headerRow,
                b_column: pickerBState.column,
                threshold: Number(thrInp.value || 80),
                one_to_one: oneChk.checked,
              });
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Internal Duplicates',
          onClick: async () => {
            try {
              const r = await apiPost('/api/tools/name_matcher/duplicates', {
                a_mode: aModeSel.value,
                a_text: aText.value,
                a_path: pickerAState.path,
                a_sheet: pickerAState.sheet,
                a_header_row: pickerAState.headerRow,
                a_column: pickerAState.column,
              });
              showModal({
                title: `Internal Duplicates in List A (${r.count})`,
                body: !r.pairs.length
                  ? el('p', { class: 'muted', text: 'No internal duplicates found.' })
                  : el('table', { class: 'datagrid' }, el('tbody', {}, r.pairs.map((p) =>
                      el('tr', {}, [el('td', { text: p.a }), el('td', { text: p.b }), el('td', { text: p.score_pct })])
                    ))),
                footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
              });
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Export XLSX', onClick: async () => { try { const r = await apiPost('/api/tools/name_matcher/export', { format: 'xlsx' }); triggerDownload(r.download_url); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Export CSV', onClick: async () => { try { const r = await apiPost('/api/tools/name_matcher/export', { format: 'csv' }); triggerDownload(r.download_url); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Add to CSV', onClick: async () => { try { const r = await apiPost('/api/tools/name_matcher/add-to-file', {}); triggerDownload(r.download_url); toast(`Added ${r.added} row(s)`, 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
        el('div', { class: 'toolbar-spacer' }),
        state.summary ? el('span', { class: 'badge info', text: state.summary }) : null,
      ]),
    ]));

    const grid = createDataGrid({
      searchable: true,
      rows: state.rows || [],
      rowKey: (r) => r.id,
      emptyText: 'Choose List A and List B, then click Compare.',
      columns: [
        { key: 'n', label: '#', width: '48px' },
        { key: 'a', label: 'Name in A' },
        { key: 'b', label: 'Matched in B' },
        { key: 'score_pct', label: 'Score', width: '72px' },
        {
          key: 'status_label',
          label: 'Status',
          render: (r) => el('span', { class: `badge ${r.status === 'strong' || r.status === 'manual' ? 'ok' : (r.status === 'none' ? 'err' : 'warn')}`, text: r.status_label }),
        },
        { key: 'alt', label: 'Other candidates' },
      ],
      onDoubleClick: (r) => openManualMatchModal(r),
      getContextMenu: (r) => [
        { label: 'Pick match manually…', action: () => openManualMatchModal(r) },
        { label: "Mark as 'no match'", action: async () => { state = await apiPost('/api/tools/name_matcher/clear-choice', { a_index: r.a_index }); render(); } },
      ],
    });
    container.appendChild(el('div', { style: { flex: 1, minHeight: '240px', display: 'flex', flexDirection: 'column' } }, grid));
  }

  render();
  return { refresh: async () => { state = await apiGet('/api/tools/name_matcher/state'); render(); } };
}

// ========================================================================= Sheet Sync
async function mountSheetSync(container) {
  let state = await apiGet('/api/tools/sheet_sync/state');
  let oldInfo = { path: state.settings?.old_path || '', sheet: state.old_sheet || '', headerRow: state.old_header_row || 1, headers: state.shared_columns || [] };
  let newInfo = { path: state.settings?.new_path || '', sheet: state.new_sheet || '', headerRow: state.new_header_row || 1, headers: state.shared_columns || [] };
  let keyCol = state.key || '';
  let selectedCols = new Set(state.selected_columns || []);

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};

    const pickerOld = createSheetPicker({
      label: 'Old (target) spreadsheet',
      path: oldInfo.path,
      sheet: oldInfo.sheet,
      headerRow: oldInfo.headerRow,
      showColumn: false,
      onChange: (st) => { oldInfo = st; refreshShared(); },
    });
    const pickerNew = createSheetPicker({
      label: 'New (source) spreadsheet',
      path: newInfo.path,
      sheet: newInfo.sheet,
      headerRow: newInfo.headerRow,
      showColumn: false,
      onChange: (st) => { newInfo = st; refreshShared(); },
    });

    const shared = (oldInfo.headers || []).filter((h) => (newInfo.headers || []).includes(h));
    if (!shared.includes(keyCol)) keyCol = shared[0] || '';

    const keySel = el('select', { class: 'select select-sm', onChange: () => { keyCol = keySel.value; } },
      shared.map((h) => el('option', { value: h, text: h, selected: h === keyCol }))
    );

    const colsBox = el('div', { class: 'toolbar', style: { flexWrap: 'wrap', gap: '6px' } },
      shared.filter((h) => h !== keyCol).map((h) => {
        const chk = el('input', {
          type: 'checkbox',
          checked: selectedCols.size ? selectedCols.has(h) : true,
          onChange: () => { if (chk.checked) selectedCols.add(h); else selectedCols.delete(h); },
        });
        return el('label', { class: 'chk' }, [chk, el('span', { text: h })]);
      })
    );

    function refreshShared() {
      const sh = (oldInfo.headers || []).filter((h) => (newInfo.headers || []).includes(h));
      keySel.innerHTML = '';
      sh.forEach((h) => keySel.appendChild(el('option', { value: h, text: h, selected: h === keyCol })));
    }

    const flags = [
      ['ignore_case', 'Ignore case'],
      ['add_new', 'Add new rows'],
      ['skip_blank', 'Skip blank cells'],
      ['add_columns', 'Add new columns'],
      ['keep_missing', 'Keep missing rows'],
      ['tag_missing', 'Tag missing rows'],
      ['status_column', 'Add Sync status column'],
    ];
    const flagInputs = {};
    const flagEls = flags.map(([k, lbl]) => {
      const chk = el('input', { type: 'checkbox', checked: Boolean(s[k]) });
      flagInputs[k] = chk;
      return el('label', { class: 'chk' }, [chk, el('span', { text: lbl })]);
    });

    container.appendChild(el('div', { class: 'split-layout' }, [pickerOld, pickerNew]));
    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, [
        el('span', { class: 'field-label', text: 'Key column' }),
        el('div', { style: { width: '200px' } }, keySel),
        el('span', { class: 'field-label', text: 'Update columns:' }),
        colsBox,
      ]),
      el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, flagEls),
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '🔍 Preview changes',
          onClick: async () => {
            try {
              const payload = {
                old_path: oldInfo.path,
                old_sheet: oldInfo.sheet,
                old_header_row: oldInfo.headerRow,
                new_path: newInfo.path,
                new_sheet: newInfo.sheet,
                new_header_row: newInfo.headerRow,
                key: keySel.value,
                columns: Array.from(selectedCols),
              };
              for (const [k, chk] of Object.entries(flagInputs)) payload[k] = chk.checked;
              state = await apiPost('/api/tools/sheet_sync/preview', payload);
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Accept all', onClick: async () => { try { state = await apiPost('/api/tools/sheet_sync/set-all', { accepted: true }); render(); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Reject all', onClick: async () => { try { state = await apiPost('/api/tools/sheet_sync/set-all', { accepted: false }); render(); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', {
          class: 'btn btn-sm btn-ok',
          type: 'button',
          text: '💾 Save updated…',
          onClick: async () => {
            try { const r = await apiPost('/api/tools/sheet_sync/apply', {}); triggerDownload(r.download_url); toast('Saved updated sheet', 'ok'); }
            catch (e) { toast(e.message, 'error'); }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Change log XLSX', onClick: async () => { try { const r = await apiPost('/api/tools/sheet_sync/export-log', { format: 'xlsx' }); triggerDownload(r.download_url); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Add log CSV', onClick: async () => { try { const r = await apiPost('/api/tools/sheet_sync/add-log', {}); if (r.download_url) triggerDownload(r.download_url); toast(`Added ${r.added} row(s)`, 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
        el('div', { class: 'toolbar-spacer' }),
        state.summary ? el('span', { class: 'badge info', text: state.summary }) : null,
      ]),
    ]));

    const grid = createDataGrid({
      searchable: true,
      rows: state.changes || [],
      rowKey: (c) => c.id,
      emptyText: 'Pick Old & New sheets and click Preview changes.',
      columns: [
        {
          key: 'accepted',
          label: 'Use',
          width: '48px',
          render: (c) => c.kind === 'missing'
            ? el('span', { class: 'muted', text: '—' })
            : el('input', {
                type: 'checkbox',
                checked: Boolean(c.accepted),
                onClick: (ev) => ev.stopPropagation(),
                onChange: async () => { state = await apiPost('/api/tools/sheet_sync/toggle', { id: c.id }); render(); },
              }),
        },
        {
          key: 'kind_label',
          label: 'Kind',
          render: (c) => el('span', { class: `badge ${c.kind === 'add' ? 'ok' : (c.kind === 'missing' ? 'warn' : 'info')}`, text: c.kind_label }),
        },
        { key: 'key', label: 'Key' },
        { key: 'column', label: 'Column' },
        { key: 'old', label: 'Old value' },
        { key: 'new', label: 'New value' },
      ],
      onDoubleClick: async (c) => {
        if (c.kind !== 'missing') {
          state = await apiPost('/api/tools/sheet_sync/toggle', { id: c.id });
          render();
        }
      },
    });
    container.appendChild(el('div', { style: { flex: 1, minHeight: '240px', display: 'flex', flexDirection: 'column' } }, grid));
  }

  render();
  return { refresh: async () => { state = await apiGet('/api/tools/sheet_sync/state'); render(); } };
}
