// File Picker & Print Center: Names list (Paste, From file with sheet/column picker, Clear, count),
// Match & folder settings, Preview/Apply/Undo/Duplicates/Missing XLSX/Add to CSV, selectable results grid,
// and full WYSIWYG Print Center Modal (/api/print/* + /api/preview/print).

import { el, apiGet, apiPost, triggerDownload } from '../api.js';
import { showModal, closeModal, toast } from '../modal.js';
import { createDataGrid } from '../components/datagrid.js';
import { createPageViewer } from '../components/viewer.js';
import { createPathPickerInput, pickFiles, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountFilePicker(container) {
  let state = await apiGet('/api/tools/file_picker/state');

  async function saveSetting(key, val) {
    await apiPost('/api/settings/set', { key: `file_picker.${key}`, value: val });
  }

  async function loadNamesFromFileFlow() {
    const picked = await pickFiles({ title: 'Load names from TXT, CSV, or Excel', multiple: false });
    if (!picked[0]) return;
    let res = await apiPost('/api/tools/file_picker/names/from-file', { path: picked[0] });
    if (res.needs_column) {
      const sheetSel = el('select', { class: 'select select-sm' }, (res.sheets || []).map((s) => el('option', { value: s, text: s, selected: s === res.sheet })));
      const colSel = el('select', { class: 'select select-sm' }, (res.headers || []).map((h) => el('option', { value: h, text: h })));
      const appendChk = el('input', { type: 'checkbox' });
      sheetSel.onchange = async () => {
        const next = await apiPost('/api/tools/file_picker/names/from-file', { path: res.path, sheet: sheetSel.value });
        colSel.innerHTML = '';
        (next.headers || []).forEach((h) => colSel.appendChild(el('option', { value: h, text: h })));
      };
      showModal({
        title: 'Choose Sheet & Column',
        body: el('div', { class: 'form-grid' }, [
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Sheet' }), sheetSel]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Name column' }), colSel]),
          el('label', { class: 'chk' }, [appendChk, el('span', { text: 'Append to existing names' })]),
        ]),
        footer: [
          el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
          el('button', {
            class: 'btn btn-primary',
            type: 'button',
            text: 'Load Names',
            onClick: async () => {
              const fin = await apiPost('/api/tools/file_picker/names/from-file', {
                path: res.path,
                sheet: sheetSel.value,
                column: colSel.value,
                append: appendChk.checked,
              });
              state = fin.state;
              closeModal();
              toast(`Loaded ${fin.loaded_count} names`, 'ok');
              render();
            },
          }),
        ],
      });
    } else {
      state = res.state;
      toast(`Loaded ${res.loaded_count} names`, 'ok');
      render();
    }
  }

  async function openPrintCenterModal() {
    const selectedItems = (state.rows || []).filter((r) => r.sel).map((r) => ({ path: r.path, label: r.name }));
    let [printersData, printData] = await Promise.all([
      apiGet('/api/print/printers'),
      apiGet('/api/print/settings'),
    ]);
    if (selectedItems.length) {
      const updated = await apiPost('/api/print/settings', { items: selectedItems });
      printData = { ...printData, ...updated };
    }

    const ps = printData.settings || {};
    const ch = printData.choices || {};
    let excluded = new Set(printData.excluded_sheets || []);
    let previewData = printData.preview || null;
    const printViewer = createPageViewer({ showTextTab: false, showThumbs: true, allowRotate: false });

    const body = el('div', { class: 'split-layout wide-right', style: { minHeight: '64vh' } });
    const leftPane = el('div', { class: 'split-col', style: { overflowY: 'auto', maxHeight: '68vh' } });
    const rightPane = el('div', { class: 'split-col' });

    function drawLeft() {
      leftPane.innerHTML = '';
      const selOpt = (key, label, options) => {
        const sel = el('select', { class: 'select select-sm', onChange: () => { ps[key] = sel.value; } },
          options.map(([v, t]) => el('option', { value: v, text: t, selected: String(ps[key]) === String(v) }))
        );
        return el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: label }), sel]);
      };

      const printerSel = el('select', {
        class: 'select select-sm',
        onChange: () => { ps.printer = printerSel.value; },
      }, [
        el('option', { value: '', text: `Default (${printersData.default_printer || 'none'})` }),
        ...(printersData.printers || []).map((p) =>
          el('option', { value: p.name, text: `${p.name} [${p.status}, ${p.jobs} jobs]`, selected: ps.printer === p.name })
        ),
      ]);

      const copiesInp = el('input', { class: 'input input-sm', type: 'number', min: 1, value: ps.copies || 1, onChange: () => { ps.copies = Number(copiesInp.value || 1); } });
      const dpiInp = el('input', { class: 'input input-sm', type: 'number', min: 72, max: 1200, value: ps.dpi || 200, onChange: () => { ps.dpi = Number(dpiInp.value || 200); } });
      const rangeInp = el('input', { class: 'input input-sm', value: ps.page_range || '', placeholder: 'e.g. 1-3, 5', onChange: () => { ps.page_range = rangeInp.value; } });
      const hdrInp = el('input', { class: 'input input-sm', value: ps.header_text || '', placeholder: 'Header text', onChange: () => { ps.header_text = hdrInp.value; } });
      const ftrInp = el('input', { class: 'input input-sm', value: ps.footer_text || '', placeholder: 'Footer text', onChange: () => { ps.footer_text = ftrInp.value; } });
      const delayInp = el('input', { class: 'input input-sm', type: 'number', step: '0.5', min: 0, value: ps.delay_seconds || 0, onChange: () => { ps.delay_seconds = Number(delayInp.value || 0); } });

      const marginInp = (key, lbl) => el('div', { class: 'field-row' }, [
        el('label', { class: 'field-label', text: lbl }),
        el('input', { class: 'input input-sm', type: 'number', step: '0.5', min: 0, value: ps[key] ?? 6, onChange: (e) => { ps[key] = Number(e.target.value || 0); } }),
      ]);

      leftPane.appendChild(el('div', { class: 'card', style: { padding: '10px' } }, [
        el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, [
          el('div', { style: { flex: 1 } }, printerSel),
          el('button', { class: 'btn btn-xs', type: 'button', text: 'Test page', onClick: async () => { try { await apiPost('/api/print/test-page', { printer: ps.printer }); toast('Test page sent', 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
          el('button', { class: 'btn btn-xs', type: 'button', text: 'Pause', onClick: async () => { try { await apiPost('/api/print/printer-pause', { printer: ps.printer, pause: true }); toast('Printer paused', 'info'); } catch (e) { toast(e.message, 'error'); } } }),
          el('button', { class: 'btn btn-xs', type: 'button', text: 'Queue', onClick: async () => { try { await apiPost('/api/print/printer-queue', { printer: ps.printer }); } catch (e) { toast(e.message, 'error'); } } }),
          el('button', { class: 'btn btn-xs', type: 'button', text: 'Props', onClick: async () => { try { await apiPost('/api/print/printer-props', { printer: ps.printer }); } catch (e) { toast(e.message, 'error'); } } }),
        ]),
        el('div', { class: 'form-grid' }, [
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Copies' }), copiesInp]),
          selOpt('duplex', 'Duplex', ch.duplex || []),
          selOpt('color_mode', 'Color', ch.color_mode || []),
          selOpt('paper_size', 'Paper size', ch.paper_size || []),
          selOpt('orientation', 'Orientation', ch.orientation || []),
          selOpt('scale_mode', 'Scaling', ch.scale_mode || []),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'N-up' }), el('select', { class: 'select select-sm', onChange: (e) => { ps.nup = Number(e.target.value); } }, [1, 2, 4].map((n) => el('option', { value: n, text: `${n}-up`, selected: Number(ps.nup || 1) === n })))]),
          selOpt('page_scope', 'Page scope', ch.page_scope || []),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Range' }), rangeInp]),
          selOpt('page_subset', 'Subset', ch.page_subset || []),
          selOpt('separator', 'Separator', ch.separator || []),
          selOpt('job_mode', 'Batching', ch.job_mode || []),
          selOpt('method', 'Engine', ch.method || []),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'DPI' }), dpiInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Delay (s)' }), delayInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Header' }), hdrInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Footer' }), ftrInp]),
          marginInp('margin_left_mm', 'Left mm'),
          marginInp('margin_top_mm', 'Top mm'),
          marginInp('margin_right_mm', 'Right mm'),
          marginInp('margin_bottom_mm', 'Bottom mm'),
        ]),
        el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
          el('label', { class: 'chk' }, [el('input', { type: 'checkbox', checked: Boolean(ps.collate), onChange: (e) => { ps.collate = e.target.checked; } }), el('span', { text: 'Collate' })]),
          el('label', { class: 'chk' }, [el('input', { type: 'checkbox', checked: Boolean(ps.reverse_order), onChange: (e) => { ps.reverse_order = e.target.checked; } }), el('span', { text: 'Reverse' })]),
          el('label', { class: 'chk' }, [el('input', { type: 'checkbox', checked: Boolean(ps.nup_border), onChange: (e) => { ps.nup_border = e.target.checked; } }), el('span', { text: 'N-up border' })]),
        ]),
      ]));

      // Sheet exclusions if preview built
      if (previewData?.sheet_labels?.length) {
        leftPane.appendChild(el('div', { class: 'card', style: { padding: '8px 10px' } }, [
          el('strong', { style: { fontSize: '12px' }, text: `Sheets (${previewData.total_sheets})` }),
          el('div', { class: 'toolbar', style: { marginTop: '6px', maxHeight: '120px', overflowY: 'auto' } },
            previewData.sheet_labels.map((lbl, idx) =>
              el('label', { class: 'chk', style: { fontSize: '11.5px' } }, [
                el('input', {
                  type: 'checkbox',
                  checked: !excluded.has(idx),
                  onChange: (e) => { if (e.target.checked) excluded.delete(idx); else excluded.add(idx); },
                }),
                el('span', { text: `#${idx + 1} ${lbl}` }),
              ])
            )
          ),
        ]));
      }
    }

    function drawRight() {
      rightPane.innerHTML = '';
      rightPane.appendChild(el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-sm btn-primary',
          type: 'button',
          text: '👁 Build WYSIWYG Preview',
          onClick: async () => {
            try {
              previewData = await apiPost('/api/print/preview/build', {
                settings: ps,
                items: printData.items,
                excluded_sheets: Array.from(excluded),
              });
              drawLeft();
              printViewer.load(previewData.pdf_path);
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '💾 Save Print PDF',
          onClick: async () => {
            try {
              const res = await apiPost('/api/print/save-pdf', { settings: ps, excluded_sheets: Array.from(excluded) });
              triggerDownload(res.download_url);
              toast(`Saved ${res.total_sheets} sheet(s)`, 'ok');
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Spool Jobs',
          onClick: async () => {
            const sp = await apiGet(`/api/print/spool-jobs?printer=${encodeURIComponent(ps.printer || '')}`);
            showModal({
              title: `Spool Jobs — ${sp.printer || 'Default'}`,
              body: !(sp.jobs || []).length
                ? el('p', { class: 'muted', text: 'No active spool jobs.' })
                : el('div', {}, sp.jobs.map((j) => el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
                    el('span', { text: `#${j.job_id} ${j.document} (${j.status})` }),
                    el('div', { class: 'toolbar-spacer' }),
                    el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: 'Cancel', onClick: () => apiPost('/api/print/spool-cancel', { printer: sp.printer, job_id: j.job_id }) }),
                  ]))),
              footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
            });
          },
        }),
      ]));
      rightPane.appendChild(printViewer);
      if (previewData?.pdf_path) printViewer.load(previewData.pdf_path);
    }

    drawLeft();
    drawRight();
    body.appendChild(leftPane);
    body.appendChild(rightPane);

    showModal({
      title: `Print Center (${(printData.items || []).length} files)`,
      size: 'xl',
      body,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel Print', onClick: () => apiPost('/api/print/cancel', {}) }),
        el('button', { class: 'btn', type: 'button', text: 'Retry Failed', onClick: async () => { try { await apiPost('/api/print/retry-failed', { settings: ps }); toast('Retried failed items', 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: '🖨 Start Print',
          onClick: async () => {
            try {
              const res = await apiPost('/api/print/start', { settings: ps, excluded_sheets: Array.from(excluded) });
              toast(`Printed ${res.printed_files}/${res.total_files} file(s)`, res.failed_files ? 'warn' : 'ok');
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
    });
  }

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};

    const namesTa = el('textarea', {
      class: 'textarea',
      rows: 7,
      placeholder: 'Paste one name per line…',
      text: s.names || '',
    });
    namesTa.onchange = () => saveSetting('names', namesTa.value);

    const srcPicker = createPathPickerInput({
      value: s.source || '',
      kind: 'folder',
      placeholder: 'Source folder…',
      onChange: (v) => saveSetting('source', v),
    });
    const dstPicker = createPathPickerInput({
      value: s.dest || '',
      kind: 'folder',
      placeholder: 'Destination folder…',
      onChange: (v) => saveSetting('dest', v),
    });

    const modeSel = el('select', { class: 'select select-sm', onChange: () => saveSetting('mode', modeSel.value) },
      (state.modes || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.mode }))
    );
    const thrInp = el('input', { class: 'input input-sm', type: 'number', min: 30, max: 100, value: s.threshold || 85, style: { width: '74px' }, onChange: () => saveSetting('threshold', Number(thrInp.value)) });
    const extInp = el('input', { class: 'input input-sm', value: s.extensions || '', placeholder: 'e.g. pdf, docx (blank=all)', onChange: () => saveSetting('extensions', extInp.value) });
    const actionSel = el('select', { class: 'select select-sm', onChange: () => saveSetting('action', actionSel.value) },
      [['copy', 'Copy'], ['move', 'Move']].map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.action }))
    );
    const policySel = el('select', { class: 'select select-sm', onChange: () => saveSetting('policy', policySel.value) },
      [['number', 'Number duplicates'], ['overwrite', 'Overwrite'], ['skip', 'Skip existing']].map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.policy }))
    );

    const recChk = el('input', { type: 'checkbox', checked: Boolean(s.recursive), onChange: () => saveSetting('recursive', recChk.checked) });
    const icChk = el('input', { type: 'checkbox', checked: Boolean(s.ignore_case), onChange: () => saveSetting('ignore_case', icChk.checked) });
    const fullChk = el('input', { type: 'checkbox', checked: Boolean(s.use_fullname), onChange: () => saveSetting('use_fullname', fullChk.checked) });
    const subChk = el('input', { type: 'checkbox', checked: Boolean(s.subfolder_per_name), onChange: () => saveSetting('subfolder_per_name', subChk.checked) });

    const leftCol = el('div', { class: 'split-col' }, [
      el('div', { class: 'card' }, [
        el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
          el('strong', { text: `Names list (${state.names_count || 0})` }),
          el('div', { class: 'toolbar-spacer' }),
          el('button', { class: 'btn btn-xs', type: 'button', text: 'From file…', onClick: loadNamesFromFileFlow }),
          el('button', { class: 'btn btn-xs', type: 'button', text: 'Clear', onClick: async () => { namesTa.value = ''; await saveSetting('names', ''); state = await apiGet('/api/tools/file_picker/state'); render(); } }),
        ]),
        namesTa,
      ]),
      el('div', { class: 'card' }, [
        el('div', { class: 'form-grid' }, [
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Source folder' }), srcPicker]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Destination folder' }), dstPicker]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Match mode' }), modeSel]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Fuzzy threshold %' }), thrInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Extensions' }), extInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Action' }), actionSel]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'If exists' }), policySel]),
        ]),
        el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
          el('label', { class: 'chk' }, [recChk, el('span', { text: 'Subfolders' })]),
          el('label', { class: 'chk' }, [icChk, el('span', { text: 'Ignore case/accents' })]),
          el('label', { class: 'chk' }, [fullChk, el('span', { text: 'Full filename' })]),
          el('label', { class: 'chk' }, [subChk, el('span', { text: 'Subfolder per name' })]),
        ]),
      ]),
    ]);

    const grid = createDataGrid({
      searchable: true,
      searchPlaceholder: 'Filter found files…',
      rows: state.rows || [],
      rowKey: (r) => r.id,
      emptyText: 'Click Preview to scan for matching files.',
      columns: [
        {
          key: 'sel',
          label: '✔',
          width: '40px',
          render: (r) => el('input', {
            type: 'checkbox',
            checked: Boolean(r.sel),
            onClick: (ev) => ev.stopPropagation(),
            onChange: async () => { state = await apiPost('/api/tools/file_picker/toggle-row', { id: r.id }); render(); },
          }),
        },
        { key: 'name', label: 'Name' },
        { key: 'file', label: 'File' },
        { key: 'score_pct', label: 'Match' },
        { key: 'size_str', label: 'Size' },
        { key: 'folder', label: 'Folder' },
      ],
      onToggleCheck: async (r) => { state = await apiPost('/api/tools/file_picker/toggle-row', { id: r.id }); render(); },
      getContextMenu: (r) => [
        { label: 'Toggle tick', action: async () => { state = await apiPost('/api/tools/file_picker/toggle-row', { id: r.id }); render(); } },
        { label: 'Open file', action: () => apiPost('/api/fs/open', { path: r.path }) },
        { label: 'Reveal in folder', action: () => apiPost('/api/fs/reveal', { path: r.path }) },
      ],
    });

    const rightCol = el('div', { class: 'split-col' }, [
      el('div', { class: 'card', style: { padding: '8px 12px' } }, [
        el('div', { class: 'toolbar' }, [
          el('button', {
            class: 'btn btn-primary btn-sm',
            type: 'button',
            text: '🔍 Preview',
            onClick: async () => {
              try {
                state = await apiPost('/api/tools/file_picker/preview', {
                  names: namesTa.value,
                  source: srcPicker.input.value,
                  mode: modeSel.value,
                  threshold: Number(thrInp.value),
                  extensions: extInp.value,
                  recursive: recChk.checked,
                  ignore_case: icChk.checked,
                  use_fullname: fullChk.checked,
                });
                render();
              } catch (err) { toast(err.message, 'error'); }
            },
          }),
          el('button', {
            class: 'btn btn-sm btn-ok',
            type: 'button',
            text: `▶ Apply (${state.selected_count || 0})`,
            onClick: async () => {
              try {
                const res = await apiPost('/api/tools/file_picker/apply', {
                  dest: dstPicker.input.value,
                  action: actionSel.value,
                  policy: policySel.value,
                  subfolder_per_name: subChk.checked,
                });
                state = res.state;
                render();
              } catch (err) { toast(err.message, 'error'); }
            },
          }),
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            disabled: !state.can_undo,
            text: '↶ Undo',
            onClick: async () => {
              try { const r = await apiPost('/api/tools/file_picker/undo', {}); state = r.state; toast(r.message, 'ok'); render(); }
              catch (err) { toast(err.message, 'error'); }
            },
          }),
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: 'Duplicates',
            onClick: async () => {
              try { const r = await apiPost('/api/tools/file_picker/duplicates', { source: srcPicker.input.value }); state = r.state; render(); }
              catch (err) { toast(err.message, 'error'); }
            },
          }),
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: 'Missing XLSX',
            onClick: async () => {
              try { const r = await apiPost('/api/tools/file_picker/export-missing', {}); triggerDownload(r.download_url); }
              catch (err) { toast(err.message, 'error'); }
            },
          }),
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: 'Add to CSV',
            onClick: async () => {
              try { const r = await apiPost('/api/tools/file_picker/add-to-file', {}); triggerDownload(r.download_url); toast(`Added ${r.added} row(s)`, 'ok'); }
              catch (err) { toast(err.message, 'error'); }
            },
          }),
          el('div', { class: 'toolbar-spacer' }),
          el('button', { class: 'btn btn-sm btn-primary', type: 'button', text: '🖨 Print Center…', onClick: openPrintCenterModal }),
        ]),
        state.summary ? el('div', { class: 'muted', style: { fontSize: '12px', marginTop: '6px' }, text: state.summary }) : null,
      ]),
      el('div', { style: { flex: 1, minHeight: '260px', display: 'flex', flexDirection: 'column' } }, grid),
    ]);

    container.appendChild(el('div', { class: 'split-layout' }, [leftCol, rightCol]));
  }

  render();
  return {
    refresh: async () => { state = await apiGet('/api/tools/file_picker/state'); render(); },
  };
}
