// Clean-up Hub: Duplicate Finder (cluster table + dual side-by-side PageViewer) &
// Scan Cleaner (presets, analyse, clean all, undo + Full-Canvas Interactive CleanEditor Studio).

import { el, apiGet, apiPost, triggerDownload, openPopupWindow } from '../api.js';
import { showModal, closeModal, toast } from '../modal.js';
import { createDataGrid } from '../components/datagrid.js';
import { createPageViewer } from '../components/viewer.js';
import { createPathPickerInput, pickFiles, pickFolder, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountCleanup(container, activeTabId = 'duplicates') {
  if (activeTabId === 'scan_cleaner') {
    return mountScanCleaner(container);
  }
  return mountDuplicates(container);
}

// ========================================================================= Duplicate Finder
async function mountDuplicates(container) {
  let state = await apiGet('/api/tools/duplicates/state');

  function openDuplicateCompareModal(row) {
    const grp = (state.groups || []).find((g) => g.group === row.group);
    if (!grp) return;
    const dupRow = row.is_keeper ? (grp.members[0] || row) : row;
    const leftViewer = createPageViewer({ showTextTab: true, allowRotate: false });
    const rightViewer = createPageViewer({ showTextTab: true, allowRotate: false });
    leftViewer.style.flex = '1';
    rightViewer.style.flex = '1';

    showModal({
      title: `Compare Group #${grp.group} — ${grp.keeper.file} vs ${dupRow.file}`,
      size: 'xxl',
      body: el('div', { class: 'split-layout', style: { flex: 1, minHeight: 0 } }, [
        el('div', { class: 'split-col' }, [
          el('span', { class: 'badge ok', text: `Kept: ${grp.keeper.file}` }),
          leftViewer,
        ]),
        el('div', { class: 'split-col' }, [
          el('span', { class: 'badge warn', text: `Duplicate (${dupRow.score_pct || ''}): ${dupRow.file}` }),
          rightViewer,
        ]),
      ]),
      headerActions: [
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '↗ New Window',
          onClick: () => openPopupWindow(
            `/?popup=cv_compare&new_path=${encodeURIComponent(grp.keeper.path)}&old_path=${encodeURIComponent(dupRow.path)}`,
            `uh_dup_${Date.now()}`,
            1400,
            900
          ),
        }),
      ],
      footer: [
        !dupRow.is_keeper
          ? el('button', {
              class: 'btn btn-sm btn-primary',
              type: 'button',
              text: 'Keep duplicate instead',
              onClick: async () => {
                state = await apiPost('/api/tools/duplicates/keep', { id: dupRow.id });
                closeModal();
                render();
              },
            })
          : null,
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Open Kept', onClick: () => apiPost('/api/fs/open', { path: grp.keeper.path }) }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Open Duplicate', onClick: () => apiPost('/api/fs/open', { path: dupRow.path }) }),
      ].filter(Boolean),
    });

    leftViewer.load(grp.keeper.path);
    rightViewer.load(dupRow.path);
  }

  async function saveSetting(key, val) {
    await apiPost('/api/settings/set', { key: `duplicates.${key}`, value: val });
  }

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};

    const modeSel = el('select', { class: 'select select-sm', onChange: () => saveSetting('mode', modeSel.value) },
      (state.modes || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.mode }))
    );
    const keepSel = el('select', { class: 'select select-sm', onChange: () => saveSetting('keep', keepSel.value) },
      (state.keep_rules || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.keep }))
    );
    const revInp = el('input', { class: 'input input-sm', type: 'number', min: 30, max: 100, value: s.review || 70, style: { width: '68px' }, onChange: () => saveSetting('review', Number(revInp.value)) });
    const autoInp = el('input', { class: 'input input-sm', type: 'number', min: 50, max: 100, value: s.auto || 95, style: { width: '68px' }, onChange: () => saveSetting('auto', Number(autoInp.value)) });

    const toggles = [
      ['use_text', 'Text'],
      ['use_images', 'Images'],
      ['strict', 'Strict'],
      ['rotation', 'Rotated'],
      ['ocr', 'OCR'],
      ['recursive', 'Subfolders'],
    ].map(([k, lbl]) => {
      const chk = el('input', { type: 'checkbox', checked: Boolean(s[k]), onChange: () => saveSetting(k, chk.checked) });
      return el('label', { class: 'chk' }, [chk, el('span', { text: lbl })]);
    });

    const srcs = s.sources || [];
    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, [
        el('strong', { text: `Sources (${srcs.length})` }),
        el('button', {
          class: 'btn btn-xs btn-primary',
          type: 'button',
          text: '+ Add folder…',
          onClick: async () => {
            const p = await pickFolder();
            if (p) { state = await apiPost('/api/tools/duplicates/sources', { action: 'add', paths: [p] }); render(); }
          },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '+ Add files…',
          onClick: async () => {
            const p = await pickFiles({ multiple: true });
            if (p.length) { state = await apiPost('/api/tools/duplicates/sources', { action: 'add', paths: p }); render(); }
          },
        }),
        srcs.length ? el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Clear sources',
          onClick: async () => { state = await apiPost('/api/tools/duplicates/sources', { action: 'clear' }); render(); },
        }) : null,
        ...srcs.slice(0, 4).map((p) => el('span', { class: 'hub-file-chip truncate', title: p, text: p.split(/[\\/]/).pop() || p })),
      ]),
      el('div', { class: 'toolbar' }, [
        el('span', { class: 'field-label', text: 'Mode' }), modeSel,
        el('span', { class: 'field-label', text: 'Keep' }), keepSel,
        el('span', { class: 'field-label', text: 'Show >=' }), revInp,
        el('span', { class: 'field-label', text: 'Confident >=' }), autoInp,
        ...toggles,
      ]),
      el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '🔍 Scan',
          onClick: async () => {
            try { state = await apiPost('/api/tools/duplicates/scan', {}); render(); }
            catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm btn-danger',
          type: 'button',
          disabled: !state.ticked_count,
          text: `Move ticked (${state.ticked_count || 0} · ${state.reclaimable_ticked_str || '0 B'})`,
          onClick: async () => {
            try { const r = await apiPost('/api/tools/duplicates/apply', {}); state = r.state; toast(`Moved ${r.moved} duplicate(s)`, 'ok'); render(); }
            catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Tick confident', onClick: async () => { try { state = await apiPost('/api/tools/duplicates/tick-confident', {}); render(); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Untick all', onClick: async () => { state = await apiPost('/api/tools/duplicates/untick-all', {}); render(); } }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          disabled: !state.can_undo,
          text: '↶ Undo',
          onClick: async () => { const r = await apiPost('/api/tools/duplicates/undo', {}); state = r.state; toast(r.message, 'ok'); render(); },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Report XLSX', onClick: async () => { try { const r = await apiPost('/api/tools/duplicates/export-report', {}); triggerDownload(r.download_url); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Add to CSV', onClick: async () => { try { const r = await apiPost('/api/tools/duplicates/add-to-file', {}); triggerDownload(r.download_url); toast(`Added ${r.added} row(s)`, 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
        el('div', { class: 'toolbar-spacer' }),
        state.summary ? el('span', { class: 'badge info', text: state.summary }) : null,
      ]),
    ]));

    const grid = createDataGrid({
      searchable: true,
      searchPlaceholder: 'Filter clusters…',
      rows: state.rows || [],
      rowKey: (r) => r.id,
      emptyText: 'Add sources and click Scan to find duplicate files.',
      columns: [
        {
          key: 'ticked',
          label: 'Move',
          width: '50px',
          render: (r) => r.is_keeper
            ? el('span', { class: 'badge ok', text: 'KEEP' })
            : el('input', {
                type: 'checkbox',
                checked: Boolean(r.ticked),
                disabled: Boolean(r.protected),
                onClick: (ev) => ev.stopPropagation(),
                onChange: async () => { state = await apiPost('/api/tools/duplicates/toggle', { id: r.id }); render(); },
              }),
        },
        { key: 'group', label: 'Grp', width: '50px' },
        { key: 'file', label: 'File' },
        { key: 'score_pct', label: 'Match' },
        { key: 'why', label: 'Why' },
        { key: 'size_str', label: 'Size' },
        {
          key: 'actions',
          label: 'Actions',
          sortable: false,
          render: (r) => el('button', {
            class: 'btn btn-xs btn-primary',
            type: 'button',
            text: '⤢ Compare',
            onClick: (ev) => { ev.stopPropagation(); openDuplicateCompareModal(r); },
          }),
        },
      ],
      onDoubleClick: (r) => openDuplicateCompareModal(r),
      onToggleCheck: async (r) => {
        if (!r.is_keeper) {
          state = await apiPost('/api/tools/duplicates/toggle', { id: r.id });
          render();
        }
      },
      getContextMenu: (r) => [
        { label: '⤢ Compare side-by-side…', action: () => openDuplicateCompareModal(r) },
        !r.is_keeper ? { label: 'Keep this one instead', action: async () => { state = await apiPost('/api/tools/duplicates/keep', { id: r.id }); render(); } } : null,
        { label: 'Open file', action: () => apiPost('/api/fs/open', { path: r.path }) },
        { label: 'Reveal in folder', action: () => apiPost('/api/fs/reveal', { path: r.path }) },
      ].filter(Boolean),
    });

    container.appendChild(el('div', { style: { flex: 1, minHeight: '360px', display: 'flex', flexDirection: 'column' } }, grid));
  }

  render();
  return {
    refresh: async () => { state = await apiGet('/api/tools/duplicates/state'); render(); },
  };
}

// ========================================================================= Scan Cleaner + CleanEditor
async function mountScanCleaner(container) {
  let state = await apiGet('/api/tools/scan_cleaner/state');

  async function saveSetting(key, val) {
    await apiPost('/api/settings/set', { key: `scan_cleaner.${key}`, value: val });
  }

  async function openCleanEditor(entry) {
    let page = 0;
    let view = 'edit'; // 'original' | 'edit' | 'result'
    let payload = await apiGet(`/api/tools/scan_cleaner/editor/${encodeURIComponent(entry.id)}/page/${page}?view=${view}`);

    const canvas = el('canvas');
    const ctx2d = canvas.getContext('2d');
    const imgObj = new Image();
    let dragging = false;
    let startPt = null;
    let dragRect = null;

    function drawCanvas() {
      if (!imgObj.complete || !imgObj.naturalWidth) return;
      canvas.width = imgObj.naturalWidth;
      canvas.height = imgObj.naturalHeight;
      ctx2d.clearRect(0, 0, canvas.width, canvas.height);
      ctx2d.drawImage(imgObj, 0, 0);

      const box = dragRect || (payload.crop_box && view === 'edit' ? {
        x: payload.crop_box[0] * canvas.width,
        y: payload.crop_box[1] * canvas.height,
        w: (payload.crop_box[2] - payload.crop_box[0]) * canvas.width,
        h: (payload.crop_box[3] - payload.crop_box[1]) * canvas.height,
      } : null);
      if (box && view === 'edit') {
        ctx2d.strokeStyle = '#2563eb';
        ctx2d.lineWidth = Math.max(2, canvas.width / 350);
        ctx2d.setLineDash([8, 5]);
        ctx2d.strokeRect(box.x, box.y, box.w, box.h);
        ctx2d.setLineDash([]);
      }
    }

    function canvasPt(ev) {
      const r = canvas.getBoundingClientRect();
      return {
        x: Math.max(0, Math.min(canvas.width, ((ev.clientX - r.left) / r.width) * canvas.width)),
        y: Math.max(0, Math.min(canvas.height, ((ev.clientY - r.top) / r.height) * canvas.height)),
      };
    }

    canvas.addEventListener('mousedown', (ev) => {
      if (view !== 'edit') return;
      dragging = true;
      startPt = canvasPt(ev);
      dragRect = { x: startPt.x, y: startPt.y, w: 0, h: 0 };
    });
    canvas.addEventListener('mousemove', (ev) => {
      if (!dragging) return;
      const p = canvasPt(ev);
      dragRect = {
        x: Math.min(startPt.x, p.x),
        y: Math.min(startPt.y, p.y),
        w: Math.abs(p.x - startPt.x),
        h: Math.abs(p.y - startPt.y),
      };
      drawCanvas();
    });
    canvas.addEventListener('mouseup', async () => {
      if (!dragging) return;
      dragging = false;
      if (dragRect && dragRect.w > 12 && dragRect.h > 12) {
        const norm = [
          dragRect.x / canvas.width,
          dragRect.y / canvas.height,
          (dragRect.x + dragRect.w) / canvas.width,
          (dragRect.y + dragRect.h) / canvas.height,
        ];
        dragRect = null;
        await applyEdit({ crop: norm });
      } else {
        dragRect = null;
        drawCanvas();
      }
    });

    async function loadPage(p = page, v = view) {
      page = p; view = v;
      payload = await apiGet(`/api/tools/scan_cleaner/editor/${encodeURIComponent(entry.id)}/page/${page}?view=${view}`);
      refreshEditorUi();
    }

    async function applyEdit(patch) {
      payload = await apiPost(`/api/tools/scan_cleaner/editor/${encodeURIComponent(entry.id)}/page/${page}/edit`, { ...patch, view });
      refreshEditorUi();
    }

    const controlsHost = el('div', { class: 'card', style: { overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: '10px' } });
    const headerInfo = el('div', { class: 'toolbar' });

    function refreshEditorUi() {
      imgObj.onload = drawCanvas;
      imgObj.src = `data:${payload.mime};base64,${payload.image_base64}`;
      const eff = payload.effective || {};

      headerInfo.innerHTML = '';
      headerInfo.appendChild(el('strong', { text: `${payload.file} — Page ${payload.page + 1}/${payload.pages}` }));
      headerInfo.appendChild(el('div', { class: 'toolbar-spacer' }));
      headerInfo.appendChild(el('div', { class: 'seg-tabs' }, ['original', 'edit', 'result'].map((v) =>
        el('button', {
          class: `seg-tab ${view === v ? 'active' : ''}`,
          type: 'button',
          text: v[0].toUpperCase() + v.slice(1),
          onClick: () => loadPage(page, v),
        })
      )));
      headerInfo.appendChild(el('button', { class: 'btn btn-xs', type: 'button', disabled: page <= 0, text: '◀ Prev', onClick: () => loadPage(page - 1, view) }));
      headerInfo.appendChild(el('button', { class: 'btn btn-xs', type: 'button', disabled: page >= payload.pages - 1, text: 'Next ▶', onClick: () => loadPage(page + 1, view) }));

      controlsHost.innerHTML = '';
      const keepChk = el('input', { type: 'checkbox', checked: Boolean(payload.keep), onChange: () => applyEdit({ keep: keepChk.checked }) });
      const skewRange = el('input', { type: 'range', min: -10, max: 10, step: 0.2, value: eff.skew ?? 0, onChange: () => applyEdit({ skew: Number(skewRange.value) }) });
      const brightRange = el('input', { type: 'range', min: -50, max: 50, step: 2, value: eff.brightness ?? 0, onChange: () => applyEdit({ brightness: Number(brightRange.value) }) });
      const contrastRange = el('input', { type: 'range', min: -50, max: 50, step: 2, value: eff.contrast ?? 0, onChange: () => applyEdit({ contrast: Number(contrastRange.value) }) });
      const cropSel = el('select', { class: 'select select-sm', onChange: () => applyEdit({ crop: cropSel.value }) },
        (state.crop_modes || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === eff.crop }))
      );
      const lookSel = el('select', { class: 'select select-sm', onChange: () => applyEdit({ enhance: lookSel.value }) },
        (state.enhance_modes || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === eff.enhance }))
      );

      controlsHost.appendChild(el('label', { class: 'chk' }, [keepChk, el('span', { text: 'Keep this page in output' })]));
      controlsHost.appendChild(el('div', { class: 'toolbar' }, [
        el('button', { class: 'btn btn-sm', type: 'button', text: '⟲ 90°', onClick: () => applyEdit({ rot: ((eff.rot || 0) + 270) % 360 }) }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⟳ 90°', onClick: () => applyEdit({ rot: ((eff.rot || 0) + 90) % 360 }) }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Auto rot', onClick: () => applyEdit({ rot: null }) }),
      ]));
      controlsHost.appendChild(el('div', { class: 'field-row' }, [
        el('div', { class: 'toolbar' }, [
          el('label', { class: 'field-label', text: `Tilt (${eff.skew ?? 0}°)` }),
          el('div', { class: 'toolbar-spacer' }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Auto-detect',
            onClick: async () => {
              payload = await apiPost(`/api/tools/scan_cleaner/editor/${encodeURIComponent(entry.id)}/detect-tilt`, { page, view });
              refreshEditorUi();
            },
          }),
        ]),
        skewRange,
      ]));
      controlsHost.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Crop (drag on Edit canvas to draw box)' }), cropSel]));
      controlsHost.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Look' }), lookSel]));
      controlsHost.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: `Brightness (${eff.brightness ?? 0})` }), brightRange]));
      controlsHost.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: `Contrast (${eff.contrast ?? 0})` }), contrastRange]));
      controlsHost.appendChild(el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Apply to all pages',
          onClick: async () => {
            const res = await apiPost(`/api/tools/scan_cleaner/editor/${encodeURIComponent(entry.id)}/apply-all`, { page });
            state = res.state;
            toast('Applied page settings to all pages', 'ok');
          },
        }),
        el('button', {
          class: 'btn btn-sm btn-danger',
          type: 'button',
          text: 'Reset page',
          onClick: async () => {
            payload = await apiPost(`/api/tools/scan_cleaner/editor/${encodeURIComponent(entry.id)}/reset-page`, { page, view });
            refreshEditorUi();
          },
        }),
      ]));
    }

    refreshEditorUi();

    showModal({
      title: `CleanEditor Studio — ${entry.file}`,
      size: 'xl',
      body: el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } }, [
        headerInfo,
        el('div', { class: 'clean-studio' }, [
          el('div', { class: 'clean-canvas-stage' }, canvas),
          controlsHost,
        ]),
      ]),
      footer: el('button', {
        class: 'btn btn-primary',
        type: 'button',
        text: 'Done',
        onClick: async () => {
          closeModal();
          state = await apiGet('/api/tools/scan_cleaner/state');
          render();
        },
      }),
    });
  }

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};
    const fileInput = el('input', { type: 'file', multiple: true, class: 'hidden' });
    fileInput.onchange = async () => {
      if (!fileInput.files?.length) return;
      const paths = await uploadBrowserFiles(fileInput.files);
      if (paths.length) { state = await apiPost('/api/tools/scan_cleaner/add-paths', { paths }); render(); }
      fileInput.value = '';
    };

    const presetSel = el('select', {
      class: 'select select-sm',
      onChange: async () => {
        if (presetSel.value === 'custom') return;
        state = await apiPost('/api/tools/scan_cleaner/preset', { preset: presetSel.value });
        render();
      },
    }, (state.presets || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.preset })));

    const onAddSel = el('select', { class: 'select select-sm', onChange: () => saveSetting('on_add', onAddSel.value) },
      (state.on_add_choices || []).map(([k, lbl]) => el('option', { value: k, text: lbl, selected: k === s.on_add }))
    );

    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '+ Add files…',
          onClick: async () => {
            const p = await pickFiles({ multiple: true });
            if (p.length) { state = await apiPost('/api/tools/scan_cleaner/add-paths', { paths: p }); render(); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '📁 Add folder…',
          onClick: async () => {
            const p = await pickFolder();
            if (p) { state = await apiPost('/api/tools/scan_cleaner/add-paths', { paths: [p] }); render(); }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⬆ Upload', onClick: () => fileInput.click() }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Analyse', onClick: async () => { try { state = await apiPost('/api/tools/scan_cleaner/analyse', {}); render(); } catch (e) { toast(e.message, 'error'); } } }),
        el('button', {
          class: 'btn btn-sm btn-ok',
          type: 'button',
          text: '✨ Clean all',
          onClick: async () => {
            try { const r = await apiPost('/api/tools/scan_cleaner/clean-all', {}); state = r.state; toast(`Cleaned ${r.cleaned} file(s)`, 'ok'); render(); }
            catch (e) { toast(e.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          disabled: !state.can_undo,
          text: '↶ Undo',
          onClick: async () => { const r = await apiPost('/api/tools/scan_cleaner/undo', {}); state = r.state; toast(`Restored ${r.removed} file(s)`, 'ok'); render(); },
        }),
        el('button', { class: 'btn btn-sm btn-danger', type: 'button', text: 'Clear', onClick: async () => { state = await apiPost('/api/tools/scan_cleaner/clear', {}); render(); } }),
        el('div', { class: 'toolbar-spacer' }),
        el('span', { class: 'field-label', text: 'Preset' }), presetSel,
        el('span', { class: 'field-label', text: 'On add' }), onAddSel,
      ]),
      fileInput,
    ]));

    const grid = createDataGrid({
      searchable: true,
      rows: state.entries || [],
      rowKey: (r) => r.id,
      emptyText: 'Add scanned images or PDFs to analyse and clean.',
      columns: [
        { key: 'file', label: 'File' },
        { key: 'pages', label: 'Pages', width: '64px' },
        { key: 'size_str', label: 'Size', width: '80px' },
        { key: 'found', label: 'Found issues' },
        { key: 'status', label: 'Status' },
        {
          key: 'adjust',
          label: '',
          sortable: false,
          render: (r) => el('div', { class: 'toolbar', style: { gap: '4px' } }, [
            el('button', { class: 'btn btn-xs btn-primary', type: 'button', text: 'Adjust…', onClick: (ev) => { ev.stopPropagation(); openCleanEditor(r); } }),
            el('button', {
              class: 'btn btn-xs btn-danger',
              type: 'button',
              text: '✕',
              onClick: async (ev) => { ev.stopPropagation(); state = await apiPost('/api/tools/scan_cleaner/remove', { ids: [r.id] }); render(); },
            }),
          ]),
        },
      ],
      onDoubleClick: (r) => openCleanEditor(r),
    });

    container.appendChild(el('div', { style: { flex: 1, minHeight: '260px', display: 'flex', flexDirection: 'column' } }, grid));
  }

  render();
  return {
    refresh: async () => { state = await apiGet('/api/tools/scan_cleaner/state'); render(); },
  };
}
