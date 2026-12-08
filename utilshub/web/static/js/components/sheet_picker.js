// Reusable SheetPicker widget for Name Matcher and Sheet Sync (/api/sheets/inspect).

import { el, apiPost } from '../api.js';
import { toast } from '../modal.js';
import { pickFiles, openDirectoryBrowser, uploadBrowserFiles } from './dropzone.js';

export function createSheetPicker({
  label = 'Spreadsheet',
  path = '',
  sheet = '',
  headerRow = 1,
  column = '',
  showColumn = true,
  onChange = null,
} = {}) {
  const state = {
    path: path || '',
    sheets: [],
    sheet: sheet || '',
    headerRow: headerRow || 1,
    headers: [],
    column: column || '',
    rowCount: 0,
  };

  const pathInp = el('input', { class: 'input input-sm', type: 'text', value: state.path, placeholder: 'Select .xlsx / .xlsm / .csv…' });
  const sheetSel = el('select', { class: 'select select-sm' });
  const hdrInp = el('input', { class: 'input input-sm', type: 'number', min: 1, max: 50, value: state.headerRow, style: { width: '68px' }, title: 'Header row (1-based)' });
  const colSel = el('select', { class: 'select select-sm' });
  const infoBadge = el('span', { class: 'muted', style: { fontSize: '11.5px' }, text: '' });
  const fileUp = el('input', { type: 'file', accept: '.xlsx,.xlsm,.csv,.tsv,.txt', class: 'hidden' });

  async function inspect(newPath = state.path, newSheet = state.sheet, newHdr = state.headerRow) {
    if (!newPath) return;
    try {
      const res = await apiPost('/api/sheets/inspect', {
        path: newPath,
        sheet: newSheet,
        header_row: Number(newHdr || 1),
      });
      state.path = res.path;
      state.sheets = res.sheets || [];
      state.sheet = res.sheet || '';
      state.headerRow = res.header_row || 1;
      state.headers = res.headers || [];
      state.rowCount = res.row_count || 0;
      if (!state.headers.includes(state.column)) {
        state.column = res.guessed_name_column || state.headers[0] || '';
      }
      pathInp.value = state.path;
      hdrInp.value = state.headerRow;
      renderDropdowns();
      onChange && onChange({ ...state });
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  function renderDropdowns() {
    sheetSel.innerHTML = '';
    for (const s of state.sheets) {
      sheetSel.appendChild(el('option', { value: s, text: s, selected: s === state.sheet }));
    }
    colSel.innerHTML = '';
    for (const h of state.headers) {
      colSel.appendChild(el('option', { value: h, text: h, selected: h === state.column }));
    }
    infoBadge.textContent = state.path ? `${state.rowCount} rows` : '';
  }

  pathInp.onchange = () => { state.path = pathInp.value.trim(); inspect(state.path, '', hdrInp.value); };
  sheetSel.onchange = () => { state.sheet = sheetSel.value; inspect(state.path, state.sheet, hdrInp.value); };
  hdrInp.onchange = () => { state.headerRow = Number(hdrInp.value || 1); inspect(state.path, state.sheet, state.headerRow); };
  colSel.onchange = () => { state.column = colSel.value; onChange && onChange({ ...state }); };

  fileUp.onchange = async () => {
    if (!fileUp.files?.length) return;
    try {
      const paths = await uploadBrowserFiles(fileUp.files);
      if (paths[0]) await inspect(paths[0], '', 1);
    } catch (err) { toast(err.message, 'error'); }
    fileUp.value = '';
  };

  const root = el('div', { class: 'card', style: { padding: '10px' } }, [
    el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
      el('strong', { style: { fontSize: '13px' }, text: label }),
      el('div', { class: 'toolbar-spacer' }),
      infoBadge,
    ]),
    el('div', { class: 'input-group', style: { marginBottom: '6px' } }, [
      pathInp,
      el('button', {
        class: 'btn btn-sm',
        type: 'button',
        text: 'Pick…',
        onClick: async () => {
          const p = await pickFiles({ multiple: false, filetypes: [['Spreadsheets', '*.xlsx *.xlsm *.csv *.tsv'], ['All files', '*.*']] });
          if (p[0]) inspect(p[0], '', 1);
        },
      }),
      el('button', {
        class: 'btn btn-sm',
        type: 'button',
        text: '📁',
        title: 'Browse server files',
        onClick: async () => {
          const p = await openDirectoryBrowser({ mode: 'files', multiple: false, filter: 'xlsx,xlsm,csv,tsv' });
          if (p[0]) inspect(p[0], '', 1);
        },
      }),
      el('button', { class: 'btn btn-sm', type: 'button', text: '⬆', title: 'Upload spreadsheet', onClick: () => fileUp.click() }),
    ]),
    el('div', { class: 'toolbar' }, [
      el('span', { class: 'field-label', text: 'Sheet' }),
      el('div', { style: { flex: 1, minWidth: '120px' } }, sheetSel),
      el('span', { class: 'field-label', text: 'Header row' }),
      hdrInp,
      showColumn ? el('span', { class: 'field-label', text: 'Column' }) : null,
      showColumn ? el('div', { style: { flex: 1, minWidth: '120px' } }, colSel) : null,
    ]),
    fileUp,
  ]);

  if (state.path) inspect(state.path, state.sheet, state.headerRow);
  root.getState = () => ({ ...state });
  root.inspect = inspect;
  return root;
}
