// All 8 Custom Record Editors for Settings Center:
// fields (with RuleTester + library), checks, doctypes (nested signals + checks),
// csv_columns, clipboard, links, rules, candidate_sheets (dynamic workbook sheet/column inspector).

import { el, apiGet, apiPost } from '../api.js';
import { showModal, closeModal, toast } from '../modal.js';
import { createPathPickerInput } from '../components/dropzone.js';

let _libsCache = null;
async function getLibraries() {
  if (!_libsCache) {
    _libsCache = await apiGet('/api/settings/libraries');
  }
  return _libsCache;
}

export async function createRecordEditor(opt, initialVal, onSave) {
  const editorKind = opt.editor || 'rules';
  const libs = await getLibraries();
  let items = Array.isArray(initialVal) ? JSON.parse(JSON.stringify(initialVal)) : [];

  const wrap = el('div', { class: 'card', style: { padding: '10px', marginTop: '4px' } });

  async function commit() {
    await onSave(items);
  }

  function openRuleTester(record, isField = false) {
    const sampleTa = el('textarea', { class: 'textarea', rows: 5, placeholder: 'Paste sample document text here…' });
    const fnameInp = el('input', { class: 'input input-sm', placeholder: 'Optional filename (e.g. passport_john.pdf)' });
    const outBox = el('div', { class: 'card', style: { background: 'var(--surface2)', marginTop: '8px' }, text: 'Enter sample text and click Test Rule.' });

    const runTest = async () => {
      try {
        const res = await apiPost('/api/settings/rules/test', {
          sample: sampleTa.value,
          filename: fnameInp.value,
          ...(isField ? { field: record } : { rule: record }),
        });
        outBox.innerHTML = '';
        if (res.error) {
          outBox.appendChild(el('span', { class: 'badge err', text: res.error }));
        } else if (res.hit) {
          outBox.appendChild(el('span', { class: 'badge ok', text: `Matched (${(res.values || []).length})` }));
          outBox.appendChild(el('div', { class: 'mono', style: { marginTop: '6px', fontSize: '12px' }, text: (res.values || []).join(' | ') || '(boolean match)' }));
        } else {
          outBox.appendChild(el('span', { class: 'badge warn', text: 'No match' }));
        }
      } catch (err) { toast(err.message, 'error'); }
    };

    showModal({
      title: `Rule Tester — ${record.label || record.key || 'Rule'}`,
      size: 'lg',
      body: el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } }, [
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Sample filename' }), fnameInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Sample text' }), sampleTa]),
        outBox,
      ]),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
        el('button', { class: 'btn btn-primary', type: 'button', text: '▶ Test Rule', onClick: runTest }),
      ],
    });
  }

  function openLibraryModal(libKey, title) {
    const entries = libs[libKey] || [];
    const list = el('div', { style: { maxHeight: '360px', overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: '6px' } },
      entries.map((entry) => el('div', {
        class: 'ac-item',
        style: { border: '1px solid var(--line)', padding: '6px 10px' },
        onClick: async () => {
          items.push(JSON.parse(JSON.stringify(entry.record)));
          await commit();
          closeModal();
          draw();
        },
      }, [
        el('strong', { text: entry.label }),
        el('span', { class: 'badge', text: entry.group }),
      ]))
    );
    showModal({ title, body: list, footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }) });
  }

  function editCandidateSheetModal(idx) {
    const rec = idx >= 0 ? JSON.parse(JSON.stringify(items[idx])) : {
      path: '',
      tab: '',
      all_sheets: false,
      header_row: 1,
      name_column: '',
      label: '',
    };
    let bookInfo = null;
    const sheetSel = el('select', { class: 'select select-sm' });
    const colSel = el('select', { class: 'select select-sm' });
    const allChk = el('input', { type: 'checkbox', checked: Boolean(rec.all_sheets), onChange: () => { rec.all_sheets = allChk.checked; } });
    const hdrInp = el('input', { class: 'input input-sm', type: 'number', min: 1, max: 50, value: rec.header_row || 1 });
    const lblInp = el('input', { class: 'input input-sm', value: rec.label || '', placeholder: 'Optional display label' });

    const inspectSheet = async () => {
      if (!rec.path) return;
      try {
        bookInfo = await apiPost('/api/settings/sheets/inspect', { path: rec.path, header_row: Number(hdrInp.value || 1) });
        sheetSel.innerHTML = '<option value="">(First / Active)</option>';
        (bookInfo.sheets || []).forEach((s) => sheetSel.appendChild(el('option', { value: s, text: s, selected: rec.tab === s })));
        const cols = rec.all_sheets ? (bookInfo.all_columns || []) : ((bookInfo.columns_by_tab?.[rec.tab || bookInfo.sheets?.[0]]) || bookInfo.all_columns || []);
        colSel.innerHTML = '<option value="">(Auto-detect)</option>';
        cols.forEach((c) => colSel.appendChild(el('option', { value: c, text: c, selected: rec.name_column === c })));
      } catch (err) { toast(err.message, 'error'); }
    };

    const pathPicker = createPathPickerInput({
      value: rec.path || '',
      kind: 'file',
      onChange: (v) => { rec.path = v; inspectSheet(); },
    });
    hdrInp.onchange = () => { rec.header_row = Number(hdrInp.value || 1); inspectSheet(); };
    sheetSel.onchange = () => { rec.tab = sheetSel.value; inspectSheet(); };
    colSel.onchange = () => { rec.name_column = colSel.value; };
    lblInp.oninput = () => { rec.label = lblInp.value; };
    if (rec.path) inspectSheet();

    showModal({
      title: idx >= 0 ? 'Edit Candidate Sheet' : 'Add Candidate Sheet',
      size: 'lg',
      body: el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row', style: { gridColumn: '1 / -1' } }, [el('label', { class: 'field-label', text: 'Spreadsheet file' }), pathPicker]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Sheet / Tab' }), sheetSel]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Header row' }), hdrInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Name / Search column' }), colSel]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Label' }), lblInp]),
        el('label', { class: 'chk' }, [allChk, el('span', { text: 'Search all tabs' })]),
      ]),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Save Sheet',
          onClick: async () => {
            rec.path = pathPicker.input.value.trim();
            if (!rec.path) { toast('Choose a spreadsheet file.', 'warn'); return; }
            if (idx >= 0) items[idx] = rec; else items.push(rec);
            await commit();
            closeModal();
            draw();
          },
        }),
      ],
    });
  }

  function editGenericModal(idx) {
    const blankByKind = {
      fields: { key: `field_${items.length + 1}`, label: 'New Field', kind: 'regex', pattern: '', level: 'optional', enabled: true, searched: true, multiple: false, ignore_case: true },
      checks: { label: 'New check', kind: 'min_words', arg: '20', enabled: true },
      doctypes: { id: `doc_${items.length + 1}`, name: 'New Document Type', required: false, enabled: true, signals: [], checks: [] },
      csv_columns: { header: 'Column', value: '{name}', enabled: true },
      clipboard: { name: 'Summary', template: '{name} - {phone}' },
      links: { name: 'WhatsApp', template: 'wa.me/{phone}' },
      rules: { label: 'New rule', kind: 'keywords', pattern: '', ignore_case: true, multiple: false },
    };
    const rec = idx >= 0 ? JSON.parse(JSON.stringify(items[idx])) : (blankByKind[editorKind] || {});
    const body = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } });

    if (editorKind === 'fields') {
      const keyInp = el('input', { class: 'input input-sm', value: rec.key || '' });
      const lblInp = el('input', { class: 'input input-sm', value: rec.label || '' });
      const kindSel = el('select', { class: 'select select-sm' }, (libs.field_kinds || []).map(([k, l]) => el('option', { value: k, text: l, selected: k === rec.kind })));
      const patTa = el('textarea', { class: 'textarea', rows: 3, text: rec.pattern || '' });
      const lvlSel = el('select', { class: 'select select-sm' }, (libs.levels || []).map(([k, l]) => el('option', { value: k, text: l, selected: k === rec.level })));
      const enChk = el('input', { type: 'checkbox', checked: rec.enabled !== false });
      const multChk = el('input', { type: 'checkbox', checked: Boolean(rec.multiple) });
      body.appendChild(el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Key' }), keyInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Label' }), lblInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Kind' }), kindSel]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Level' }), lvlSel]),
        el('div', { class: 'field-row', style: { gridColumn: '1 / -1' } }, [el('label', { class: 'field-label', text: 'Pattern / Rules' }), patTa]),
        el('label', { class: 'chk' }, [enChk, el('span', { text: 'Enabled' })]),
        el('label', { class: 'chk' }, [multChk, el('span', { text: 'Allow multiple values' })]),
      ]));
      showModal({
        title: idx >= 0 ? `Edit Field — ${rec.label}` : 'New Field',
        size: 'lg',
        body,
        footer: [
          el('button', {
            class: 'btn',
            type: 'button',
            text: 'Test Rule…',
            onClick: () => openRuleTester({ ...rec, key: keyInp.value, label: lblInp.value, kind: kindSel.value, pattern: patTa.value }, true),
          }),
          el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
          el('button', {
            class: 'btn btn-primary',
            type: 'button',
            text: 'Save',
            onClick: async () => {
              Object.assign(rec, { key: keyInp.value.trim(), label: lblInp.value.trim(), kind: kindSel.value, pattern: patTa.value, level: lvlSel.value, enabled: enChk.checked, multiple: multChk.checked });
              if (idx >= 0) items[idx] = rec; else items.push(rec);
              await commit(); closeModal(); draw();
            },
          }),
        ],
      });
      return;
    }

    if (editorKind === 'doctypes') {
      const idInp = el('input', { class: 'input input-sm', value: rec.id || '' });
      const nmInp = el('input', { class: 'input input-sm', value: rec.name || '' });
      const reqChk = el('input', { type: 'checkbox', checked: Boolean(rec.required) });
      const enChk = el('input', { type: 'checkbox', checked: rec.enabled !== false });
      const sigTa = el('textarea', { class: 'textarea mono', rows: 5, text: JSON.stringify(rec.signals || [], null, 2) });
      const chkTa = el('textarea', { class: 'textarea mono', rows: 5, text: JSON.stringify(rec.checks || [], null, 2) });
      body.appendChild(el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'ID' }), idInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Name' }), nmInp]),
        el('label', { class: 'chk' }, [reqChk, el('span', { text: 'Required in package' })]),
        el('label', { class: 'chk' }, [enChk, el('span', { text: 'Enabled' })]),
      ]));
      body.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Recognition Signals (JSON)' }), sigTa]));
      body.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Checks (JSON)' }), chkTa]));
      showModal({
        title: idx >= 0 ? `Edit DocType — ${rec.name}` : 'New Document Type',
        size: 'lg',
        body,
        footer: [
          el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
          el('button', {
            class: 'btn btn-primary',
            type: 'button',
            text: 'Save',
            onClick: async () => {
              try {
                rec.id = idInp.value.trim();
                rec.name = nmInp.value.trim();
                rec.required = reqChk.checked;
                rec.enabled = enChk.checked;
                rec.signals = JSON.parse(sigTa.value || '[]');
                rec.checks = JSON.parse(chkTa.value || '[]');
                if (idx >= 0) items[idx] = rec; else items.push(rec);
                await commit(); closeModal(); draw();
              } catch (e) { toast(`Invalid JSON: ${e.message}`, 'error'); }
            },
          }),
        ],
      });
      return;
    }

    // Generic key/value editor for checks, csv_columns, clipboard, links, rules
    const keys = Object.keys(rec);
    const inputs = {};
    for (const k of keys) {
      const val = rec[k];
      if (typeof val === 'boolean') {
        const chk = el('input', { type: 'checkbox', checked: val });
        inputs[k] = () => chk.checked;
        body.appendChild(el('label', { class: 'chk' }, [chk, el('span', { text: k })]));
      } else if (k === 'kind' && editorKind === 'checks') {
        const sel = el('select', { class: 'select select-sm' }, (libs.check_types || []).map((c) => el('option', { value: c.id, text: c.label, selected: c.id === val })));
        inputs[k] = () => sel.value;
        body.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Check type' }), sel]));
      } else if (k === 'kind' && editorKind === 'rules') {
        const sel = el('select', { class: 'select select-sm' }, (libs.rule_kinds || []).map(([rk, rl]) => el('option', { value: rk, text: rl, selected: rk === val })));
        inputs[k] = () => sel.value;
        body.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Kind' }), sel]));
      } else if (k === 'template' || k === 'pattern') {
        const ta = el('textarea', { class: 'textarea', rows: 3, text: String(val ?? '') });
        inputs[k] = () => ta.value;
        body.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: k }), ta]));
      } else {
        const inp = el('input', { class: 'input input-sm', value: String(val ?? '') });
        inputs[k] = () => inp.value;
        body.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: k }), inp]));
      }
    }
    showModal({
      title: idx >= 0 ? `Edit ${opt.label}` : `Add ${opt.label}`,
      body,
      footer: [
        editorKind === 'rules'
          ? el('button', { class: 'btn', type: 'button', text: 'Test Rule…', onClick: () => openRuleTester(Object.fromEntries(keys.map((k) => [k, inputs[k]()])), false) })
          : null,
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Save',
          onClick: async () => {
            for (const k of keys) rec[k] = inputs[k]();
            if (idx >= 0) items[idx] = rec; else items.push(rec);
            await commit(); closeModal(); draw();
          },
        }),
      ],
    });
  }

  function summarize(rec) {
    if (editorKind === 'fields') return `${rec.label || rec.key} [${rec.kind}]`;
    if (editorKind === 'doctypes') return `${rec.name || rec.id} (${(rec.checks || []).length} checks)`;
    if (editorKind === 'csv_columns') return `${rec.header} → ${rec.value}`;
    if (editorKind === 'clipboard' || editorKind === 'links') return `${rec.name}: ${(rec.template || '').slice(0, 50)}`;
    if (editorKind === 'candidate_sheets') return `${rec.label || rec.path} (${rec.tab || 'active'}${rec.name_column ? ' · ' + rec.name_column : ''})`;
    return `${rec.label || rec.kind || ''}: ${rec.pattern || rec.arg || ''}`;
  }

  function draw() {
    wrap.innerHTML = '';
    wrap.appendChild(el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
      el('button', {
        class: 'btn btn-xs btn-primary',
        type: 'button',
        text: '+ Add…',
        onClick: () => editorKind === 'candidate_sheets' ? editCandidateSheetModal(-1) : editGenericModal(-1),
      }),
      editorKind === 'fields' ? el('button', { class: 'btn btn-xs', type: 'button', text: '📚 From Library…', onClick: () => openLibraryModal('field_library', 'Field Library') }) : null,
      editorKind === 'csv_columns' ? el('button', { class: 'btn btn-xs', type: 'button', text: '📚 From Library…', onClick: () => openLibraryModal('csv_library', 'CSV Column Library') }) : null,
      editorKind === 'rules' ? el('button', { class: 'btn btn-xs', type: 'button', text: '📚 From Library…', onClick: () => openLibraryModal('rule_library', 'Rule Library') }) : null,
      el('span', { class: 'muted', style: { fontSize: '12px' }, text: `${items.length} item(s)` }),
    ]));

    if (!items.length) {
      wrap.appendChild(el('div', { class: 'muted', style: { fontSize: '12px' }, text: 'No entries configured.' }));
      return;
    }

    items.forEach((rec, idx) => {
      wrap.appendChild(el('div', {
        class: 'toolbar',
        style: { padding: '4px 6px', borderBottom: '1px solid color-mix(in srgb, var(--line) 50%, transparent)' },
      }, [
        el('span', { class: 'truncate', style: { flex: 1, fontSize: '12.5px' }, text: summarize(rec) }),
        el('button', { class: 'btn btn-xs', type: 'button', disabled: idx === 0, text: '▲', onClick: async () => { [items[idx - 1], items[idx]] = [items[idx], items[idx - 1]]; await commit(); draw(); } }),
        el('button', { class: 'btn btn-xs', type: 'button', disabled: idx === items.length - 1, text: '▼', onClick: async () => { [items[idx + 1], items[idx]] = [items[idx], items[idx + 1]]; await commit(); draw(); } }),
        el('button', { class: 'btn btn-xs', type: 'button', text: 'Edit', onClick: () => editorKind === 'candidate_sheets' ? editCandidateSheetModal(idx) : editGenericModal(idx) }),
        el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: '✕', onClick: async () => { items.splice(idx, 1); await commit(); draw(); } }),
      ]));
    });
  }

  draw();
  return wrap;
}
