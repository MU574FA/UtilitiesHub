// PDF Desk: Visual Light-Table Thumbnail Grid (HTML5 drag reorder, multi-select, hover rotate/delete), synced PageViewer, sticky Merge & Save / Split & Extract tabs.

import { el, apiGet, apiPost, tokenUrl, triggerDownload } from '../api.js';
import { toast } from '../modal.js';
import { createPageViewer } from '../components/viewer.js';
import { pickFiles, pickFolder, pickSave, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountPdfDesk(container) {
  let state = await apiGet('/api/tools/pdf_desk/state');
  let selectedIds = new Set();
  let activeId = null;
  let rightTab = 'merge'; // 'merge' | 'split'
  let dragItemId = null;

  const viewer = createPageViewer({
    showTextTab: true,
    showThumbs: false,
    allowRotate: true,
    onRotate: async (page, rot) => {
      if (!activeId) return;
      state = await apiPost('/api/tools/pdf_desk/rotate', { ids: [activeId], rotation: rot });
      renderGrid();
    },
  });

  const fileInput = el('input', { type: 'file', multiple: true, class: 'hidden' });
  fileInput.onchange = async () => {
    if (!fileInput.files?.length) return;
    try {
      const paths = await uploadBrowserFiles(fileInput.files);
      if (paths.length) {
        state = await apiPost('/api/tools/pdf_desk/add-paths', { paths });
        render();
      }
    } catch (err) { toast(err.message, 'error'); }
    fileInput.value = '';
  };

  function getSelectedItem() {
    return (state.items || []).find((i) => i.id === activeId) || (state.items || [])[0] || null;
  }

  let gridHost = null;
  function renderGrid() {
    if (!gridHost) return;
    gridHost.innerHTML = '';
    const items = state.items || [];
    if (!items.length) {
      gridHost.appendChild(el('div', {
        style: { gridColumn: '1 / -1', textAlign: 'center', padding: '48px 16px' },
        class: 'muted',
        text: 'Drop PDFs, images, or Office files here — or click + Add files…',
      }));
      return;
    }

    for (const it of items) {
      const isSel = selectedIds.has(it.id);
      const qs = new URLSearchParams({
        path: it.path,
        page: String(it.page),
        size: '140',
        rot: String(it.rotation || 0),
        fmt: 'jpeg',
      });
      const tile = el('div', {
        class: `thumb-tile ${isSel ? 'selected' : ''}`,
        draggable: 'true',
        onClick: (ev) => {
          if (ev.ctrlKey || ev.metaKey) {
            if (selectedIds.has(it.id)) selectedIds.delete(it.id);
            else selectedIds.add(it.id);
          } else {
            selectedIds = new Set([it.id]);
          }
          activeId = it.id;
          renderGrid();
          viewer.load(it.path, { page: it.page, rotations: { [it.page]: it.rotation } });
        },
      }, [
        el('div', { class: 'thumb-tile-img-wrap' }, [
          el('img', { src: tokenUrl(`/api/preview/thumb?${qs.toString()}`), loading: 'lazy', alt: it.label }),
        ]),
        el('div', { class: 'truncate', style: { fontSize: '11.5px', fontWeight: 600 }, title: it.file, text: it.label }),
        el('div', { class: 'thumb-tile-actions' }, [
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            title: 'Rotate 90°',
            text: '⟳',
            onClick: async (ev) => {
              ev.stopPropagation();
              state = await apiPost('/api/tools/pdf_desk/rotate', { ids: [it.id], delta: 90 });
              renderGrid();
            },
          }),
          it.rotation ? el('span', { class: 'badge', text: `${it.rotation}°` }) : null,
          el('button', {
            class: 'btn btn-xs btn-danger',
            type: 'button',
            title: 'Remove page',
            text: '✕',
            onClick: async (ev) => {
              ev.stopPropagation();
              state = await apiPost('/api/tools/pdf_desk/delete-pages', { ids: [it.id] });
              selectedIds.delete(it.id);
              render();
            },
          }),
        ]),
      ]);

      tile.addEventListener('dragstart', () => { dragItemId = it.id; });
      tile.addEventListener('dragover', (e) => { e.preventDefault(); tile.classList.add('drag-over'); });
      tile.addEventListener('dragleave', () => tile.classList.remove('drag-over'));
      tile.addEventListener('drop', async (e) => {
        e.preventDefault();
        tile.classList.remove('drag-over');
        if (!dragItemId || dragItemId === it.id) return;
        const order = items.map((x) => x.id).filter((id) => id !== dragItemId);
        const idx = order.indexOf(it.id);
        order.splice(idx, 0, dragItemId);
        dragItemId = null;
        state = await apiPost('/api/tools/pdf_desk/reorder', { order });
        renderGrid();
      });

      gridHost.appendChild(tile);
    }
  }

  function render() {
    container.innerHTML = '';
    const s = state.settings || {};

    // Top Toolbar
    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '+ Add files…',
          onClick: async () => {
            const paths = await pickFiles({ multiple: true });
            if (paths.length) {
              state = await apiPost('/api/tools/pdf_desk/add-paths', { paths });
              render();
            }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '📁 Add folder…',
          onClick: async () => {
            const p = await pickFolder();
            if (p) {
              state = await apiPost('/api/tools/pdf_desk/add-paths', { paths: [p] });
              render();
            }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⬆ Upload', onClick: () => fileInput.click() }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Sort by name',
          onClick: async () => { state = await apiPost('/api/tools/pdf_desk/sort-by-name', {}); renderGrid(); },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Reverse',
          onClick: async () => { state = await apiPost('/api/tools/pdf_desk/reverse', {}); renderGrid(); },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '⟳ Rotate all 90°',
          onClick: async () => { state = await apiPost('/api/tools/pdf_desk/rotate', { delta: 90 }); renderGrid(); },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Keep selected',
          onClick: async () => {
            if (!selectedIds.size) { toast('Select pages first.', 'warn'); return; }
            state = await apiPost('/api/tools/pdf_desk/keep-selected', { ids: Array.from(selectedIds) });
            render();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Remove file(s)',
          onClick: async () => {
            if (!selectedIds.size) { toast('Select a page first.', 'warn'); return; }
            state = await apiPost('/api/tools/pdf_desk/remove-files', { ids: Array.from(selectedIds) });
            selectedIds.clear();
            render();
          },
        }),
        el('button', {
          class: 'btn btn-sm btn-danger',
          type: 'button',
          text: 'Clear',
          onClick: async () => {
            state = await apiPost('/api/tools/pdf_desk/clear', {});
            selectedIds.clear(); activeId = null;
            render();
          },
        }),
        el('div', { class: 'toolbar-spacer' }),
        el('span', { class: 'badge info', text: state.summary || '' }),
      ]),
      fileInput,
    ]));

    // Main Split: Light-table left, Viewer + Merge/Split right
    gridHost = el('div', { class: 'light-table' });
    gridHost.addEventListener('dragover', (e) => { e.preventDefault(); });
    gridHost.addEventListener('drop', async (e) => {
      if (e.dataTransfer?.files?.length) {
        e.preventDefault();
        const paths = await uploadBrowserFiles(e.dataTransfer.files);
        if (paths.length) {
          state = await apiPost('/api/tools/pdf_desk/add-paths', { paths });
          render();
        }
      }
    });
    renderGrid();

    const leftCol = el('div', { class: 'split-col' }, gridHost);

    // Sticky Merge & Split action panel
    const tabs = el('div', { class: 'seg-tabs' }, [
      el('button', { class: `seg-tab ${rightTab === 'merge' ? 'active' : ''}`, type: 'button', text: 'Merge & Save', onClick: () => { rightTab = 'merge'; render(); } }),
      el('button', { class: `seg-tab ${rightTab === 'split' ? 'active' : ''}`, type: 'button', text: 'Split & Extract', onClick: () => { rightTab = 'split'; render(); } }),
    ]);

    const panelBody = el('div', { class: 'card' });
    if (rightTab === 'merge') {
      const pageSizeSel = el('select', { class: 'select select-sm' }, ['a4', 'letter', 'keep'].map((v) =>
        el('option', { value: v, text: v.toUpperCase(), selected: s.page_size === v })
      ));
      const pgNumInp = el('input', { class: 'input input-sm', type: 'text', value: s.page_numbers || '', placeholder: 'e.g. Page {n} of {total}' });
      const wmInp = el('input', { class: 'input input-sm', type: 'text', value: s.watermark || '', placeholder: 'Watermark text (optional)' });
      const compSel = el('select', { class: 'select select-sm' }, [0, 1, 2, 3, 4].map((v) =>
        el('option', { value: v, text: v === 0 ? 'None' : `Level ${v}`, selected: Number(s.compression || 0) === v })
      ));
      const maxMbInp = el('input', { class: 'input input-sm', type: 'number', step: '0.5', min: '0', value: s.max_mb || 0 });
      const bmChk = el('input', { type: 'checkbox', checked: Boolean(s.bookmarks) });
      const ocrChk = el('input', { type: 'checkbox', checked: Boolean(s.searchable) });

      panelBody.appendChild(el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Page size' }), pageSizeSel]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Compression' }), compSel]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Target max MB (0=off)' }), maxMbInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Page numbers' }), pgNumInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Watermark' }), wmInp]),
      ]));
      panelBody.appendChild(el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
        el('label', { class: 'chk' }, [bmChk, el('span', { text: 'Bookmarks' })]),
        el('label', { class: 'chk' }, [ocrChk, el('span', { text: 'Searchable OCR' })]),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Merge & Save PDF',
          onClick: async () => {
            try {
              const dest_path = await pickSave({ initialfile: 'merged.pdf', defaultextension: '.pdf' });
              const res = await apiPost('/api/tools/pdf_desk/merge-save', {
                page_size: pageSizeSel.value,
                page_numbers: pgNumInp.value,
                watermark: wmInp.value,
                compression: Number(compSel.value),
                max_mb: Number(maxMbInp.value || 0),
                bookmarks: bmChk.checked,
                searchable: ocrChk.checked,
                dest_path: dest_path || '',
              });
              state = res.state;
              toast(`Saved ${res.pages} page(s)`, 'ok');
              if (res.download_url && !dest_path) triggerDownload(res.download_url);
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ]));
    } else {
      const rangesInp = el('input', { class: 'input input-sm', type: 'text', placeholder: 'e.g. 1-3, 4-6, 7-' });
      const everyInp = el('input', { class: 'input input-sm', type: 'number', min: 1, value: 1, style: { width: '80px' } });
      panelBody.appendChild(el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } }, [
        el('div', { class: 'toolbar' }, [
          el('button', {
            class: 'btn btn-sm btn-primary',
            type: 'button',
            text: `Extract selected (${selectedIds.size})`,
            onClick: async () => {
              try {
                const dest_path = await pickSave({ initialfile: 'extract.pdf', defaultextension: '.pdf' });
                const res = await apiPost('/api/tools/pdf_desk/extract-selected', {
                  ids: Array.from(selectedIds),
                  dest_path: dest_path || '',
                });
                state = res.state;
                toast(`Extracted ${res.pages} page(s)`, 'ok');
                if (res.download_url && !dest_path) triggerDownload(res.download_url);
                render();
              } catch (err) { toast(err.message, 'error'); }
            },
          }),
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: 'Reveal last result',
            onClick: async () => {
              try { await apiPost('/api/tools/pdf_desk/reveal-last', {}); }
              catch (err) { toast(err.message, 'error'); }
            },
          }),
        ]),
        el('div', { class: 'input-group' }, [
          rangesInp,
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: 'Split by ranges',
            onClick: async () => {
              try {
                const res = await apiPost('/api/tools/pdf_desk/split-ranges', { ranges: rangesInp.value });
                state = res.state;
                toast(`Split into ${res.count} file(s)`, 'ok');
                (res.files || []).forEach((f) => triggerDownload(f.download_url, f.name));
                render();
              } catch (err) { toast(err.message, 'error'); }
            },
          }),
        ]),
        el('div', { class: 'toolbar' }, [
          el('span', { class: 'field-label', text: 'Split every' }),
          everyInp,
          el('span', { class: 'field-label', text: 'page(s)' }),
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: 'Split',
            onClick: async () => {
              try {
                const res = await apiPost('/api/tools/pdf_desk/split-every', { every: Number(everyInp.value || 1) });
                state = res.state;
                toast(`Split into ${res.count} file(s)`, 'ok');
                (res.files || []).forEach((f) => triggerDownload(f.download_url, f.name));
                render();
              } catch (err) { toast(err.message, 'error'); }
            },
          }),
        ]),
      ]));
    }

    const rightCol = el('div', { class: 'split-col' }, [
      el('div', { style: { flex: 1, minHeight: '280px', display: 'flex' } }, viewer),
      tabs,
      panelBody,
    ]);

    container.appendChild(el('div', { class: 'split-layout wide-right' }, [leftCol, rightCol]));

    const cur = getSelectedItem();
    if (cur) {
      activeId = cur.id;
      viewer.load(cur.path, { page: cur.page, rotations: { [cur.page]: cur.rotation } });
    }
  }

  render();
  return {
    refresh: async () => {
      state = await apiGet('/api/tools/pdf_desk/state');
      render();
    },
  };
}
