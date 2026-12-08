// DocPacker: Candidate strip (DateFetch + live Visa meter + custom fields), Checks panel, Documents table,
// Pages modal, Split document studio, PageViewer, Build package (Ctrl+B), Report modal, & Embedded WhatsApp Import Studio.

import { el, apiGet, apiPost, triggerDownload } from '../api.js';
import { showModal, closeModal, confirmDialog, promptDialog, toast } from '../modal.js';
import { createDataGrid } from '../components/datagrid.js';
import { createPageViewer } from '../components/viewer.js';
import { attachAutocomplete } from '../components/autocomplete.js';
import { attachDateFetch } from '../components/date_fetch.js';
import { pickFiles, pickFolder, pickSave, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountDocPacker(container) {
  let state = await apiGet('/api/tools/docpacker/state');
  let selectedKey = null;
  let checksOpen = true;
  let waModalOpen = false;

  const viewer = createPageViewer({
    showTextTab: true,
    allowRotate: true,
    onRotate: async (pg, rot) => {
      if (!selectedKey) return;
      await apiPost('/api/tools/docpacker/entry/rotate', { key: selectedKey, page: pg, rotation: rot });
      state = await apiGet('/api/tools/docpacker/state');
      render();
    },
  });

  function currentEntry() {
    return (state.entries || []).find((e) => e.key === selectedKey) || (state.entries || [])[0] || null;
  }

  async function syncCandidateFields(patch) {
    try {
      const res = await apiPost('/api/tools/docpacker/candidate-fields', patch);
      state = res.state;
      renderCandidateBadge();
      renderChecksOnly();
    } catch (err) { toast(err.message, 'error'); }
  }

  let visaBadgeEl = null;
  function renderCandidateBadge() {
    if (!visaBadgeEl) return;
    const c = state.candidate || {};
    visaBadgeEl.textContent = c.visa_text || 'Visa: —';
    visaBadgeEl.className = `badge ${c.visa_level === 'err' ? 'err' : (c.visa_level === 'warn' ? 'warn' : (c.visa_level === 'ok' ? 'ok' : ''))}`;
  }

  let checksHost = null;
  function renderChecksOnly() {
    if (!checksHost) return;
    checksHost.innerHTML = '';
    const entry = currentEntry();
    if (!entry) {
      checksHost.appendChild(el('div', { class: 'muted', text: 'Select a document to view checks.' }));
      return;
    }
    if (entry.reason) {
      checksHost.appendChild(el('div', { class: 'badge info', style: { marginBottom: '6px' }, text: `AI: ${entry.reason}` }));
    }
    if (entry.conflict) {
      checksHost.appendChild(el('div', { class: 'badge warn', style: { marginBottom: '6px' }, text: `Conflict with: ${entry.conflict_name || entry.conflict}` }));
    }
    for (const r of entry.results || []) {
      const cls = r.status === 'fail' ? 'err' : (r.status === 'warn' ? 'warn' : (r.status === 'manual' ? 'info' : 'ok'));
      checksHost.appendChild(el('div', {
        class: 'ac-item',
        style: { border: '1px solid var(--line)', marginBottom: '4px', padding: '6px 8px' },
        title: r.status === 'manual' || r.status === 'manual_ok' ? 'Double-click or click Confirm to toggle' : '',
        onDblclick: async () => {
          const res = await apiPost('/api/tools/docpacker/entry/manual-check', { key: entry.key, label: r.label });
          state = res.state;
          render();
        },
      }, [
        el('div', {}, [
          el('strong', { style: { fontSize: '12.5px' }, text: `${r.symbol} ${r.label}` }),
          r.detail ? el('div', { class: 'muted', style: { fontSize: '11.5px' }, text: r.detail }) : null,
        ]),
        (r.status === 'manual' || r.status === 'manual_ok')
          ? el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: r.status === 'manual_ok' ? 'Confirmed ✔' : 'Confirm',
              onClick: async () => {
                const res = await apiPost('/api/tools/docpacker/entry/manual-check', { key: entry.key, label: r.label });
                state = res.state;
                render();
              },
            })
          : el('span', { class: `badge ${cls}`, text: r.status }),
      ]));
    }
  }

  async function openPagesModal(entry) {
    const total = entry.total_pages || 1;
    let pages = entry.pages ? [...entry.pages] : Array.from({ length: total }, (_, i) => i);
    const rotations = {};
    for (const [k, v] of Object.entries(entry.rotations || {})) rotations[Number(k)] = Number(v);

    const grid = el('div', { class: 'light-table', style: { maxHeight: '420px' } });
    function draw() {
      grid.innerHTML = '';
      pages.forEach((pg, idx) => {
        grid.appendChild(el('div', { class: 'thumb-tile' }, [
          el('div', { style: { fontWeight: 700, textAlign: 'center', padding: '14px 0' }, text: `Page ${pg + 1}` }),
          el('div', { class: 'muted', style: { textAlign: 'center', fontSize: '11px' }, text: rotations[pg] ? `${rotations[pg]}°` : '0°' }),
          el('div', { class: 'thumb-tile-actions' }, [
            el('button', { class: 'btn btn-xs', type: 'button', text: '◀', disabled: idx === 0, onClick: () => { [pages[idx - 1], pages[idx]] = [pages[idx], pages[idx - 1]]; draw(); } }),
            el('button', { class: 'btn btn-xs', type: 'button', text: '⟳', onClick: () => { rotations[pg] = ((rotations[pg] || 0) + 90) % 360; draw(); } }),
            el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: '✕', disabled: pages.length <= 1, onClick: () => { pages.splice(idx, 1); draw(); } }),
            el('button', { class: 'btn btn-xs', type: 'button', text: '▶', disabled: idx === pages.length - 1, onClick: () => { [pages[idx + 1], pages[idx]] = [pages[idx], pages[idx + 1]]; draw(); } }),
          ]),
        ]));
      });
    }
    draw();

    showModal({
      title: `Pages — ${entry.name}`,
      size: 'lg',
      body: grid,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Reset all', onClick: () => { pages = Array.from({ length: total }, (_, i) => i); draw(); } }),
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Apply Pages',
          onClick: async () => {
            const res = await apiPost('/api/tools/docpacker/entry/pages', { key: entry.key, pages, rotations });
            state = res.state;
            closeModal();
            render();
          },
        }),
      ],
    });
  }

  async function openSplitStudio(entry) {
    let groups = [{ dtype: entry.dtype || '', pages: `1-${entry.total_pages || 1}` }];
    try {
      const sug = await apiPost('/api/tools/docpacker/entry/split-suggest', { key: entry.key });
      if (sug.groups?.length) {
        groups = sug.groups.map((g) => ({ dtype: g.dtype || '', pages: g.ranges || '' }));
      }
    } catch { /* fallback to single group */ }

    const listEl = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } });
    function draw() {
      listEl.innerHTML = '';
      groups.forEach((g, idx) => {
        const sel = el('select', { class: 'select select-sm' }, [
          el('option', { value: '', text: '(recognise automatically)' }),
          ...(state.doctypes || []).map((t) => el('option', { value: t.id, text: t.name, selected: g.dtype === t.id })),
          el('option', { value: '__skip__', text: '(exclude)', selected: g.dtype === '__skip__' }),
        ]);
        sel.onchange = () => { g.dtype = sel.value; };
        const pgInp = el('input', { class: 'input input-sm', value: g.pages, placeholder: 'e.g. 1-2, 4', onInput: () => { g.pages = pgInp.value; } });
        listEl.appendChild(el('div', { class: 'toolbar' }, [
          el('strong', { text: `#${idx + 1}` }),
          el('div', { style: { flex: 1 } }, sel),
          el('div', { style: { width: '160px' } }, pgInp),
          el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: '✕', disabled: groups.length <= 1, onClick: () => { groups.splice(idx, 1); draw(); } }),
        ]));
      });
    }
    draw();

    showModal({
      title: `Split Document — ${entry.name} (${entry.total_pages} pages)`,
      size: 'lg',
      body: [
        el('div', { class: 'toolbar', style: { marginBottom: '10px' } }, [
          el('button', { class: 'btn btn-sm', type: 'button', text: '+ Add part', onClick: () => { groups.push({ dtype: '', pages: '' }); draw(); } }),
          entry.is_part ? el('button', {
            class: 'btn btn-sm btn-danger',
            type: 'button',
            text: 'Undo split',
            onClick: async () => {
              const res = await apiPost('/api/tools/docpacker/entry/unsplit', { key: entry.key });
              state = res.state;
              closeModal();
              render();
            },
          }) : null,
        ]),
        listEl,
      ],
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Apply Split',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/docpacker/entry/split', { key: entry.key, groups });
              state = res.state;
              closeModal();
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
    });
  }

  async function buildPackage(checkConfirm = true) {
    try {
      const res = await apiPost('/api/tools/docpacker/build-package', { check_confirm: checkConfirm });
      state = res.state;
      toast(res.message, 'ok');
      if (res.download_url) triggerDownload(res.download_url);
      render();
    } catch (err) {
      if (err.code === 'confirm_required') {
        const lines = [...(err.data?.issues || []), ...(err.data?.ai_warnings || [])].join('\n• ');
        const ok = await confirmDialog('Confirm Package Build', `Please review before building:\n\n• ${lines}`, 'Build anyway');
        if (ok) return buildPackage(false);
      } else {
        toast(err.message, 'error');
      }
    }
  }

  async function openWhatsAppStudio(initialZips = []) {
    if (initialZips.length) {
      try {
        await apiPost('/api/tools/docpacker/wa/open-zips', { paths: initialZips });
      } catch (err) { toast(err.message, 'error'); return; }
    }
    let wa = await apiGet('/api/tools/docpacker/wa/state');
    if (!wa.open) {
      const picked = await pickFiles({ title: 'Open WhatsApp Chat ZIP(s)', multiple: true, filetypes: [['ZIP files', '*.zip']] });
      if (!picked.length) return;
      const res = await apiPost('/api/tools/docpacker/wa/open-zips', { paths: picked });
      wa = res.wa;
      state = res.state;
    }

    waModalOpen = true;
    const body = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px' } });
    const msgSearch = { q: '' };
    const checkedMerge = new Set();

    function drawWa() {
      body.innerHTML = '';
      const curPkg = (wa.packages || []).find((p) => p.index === wa.cur_index) || (wa.packages || [])[0];

      // Top WA bar: chat selector, person selector, date order, fill person
      const chatSel = el('select', { class: 'select select-sm' }, (wa.packages || []).map((p) =>
        el('option', { value: p.index, text: p.title, selected: p.index === wa.cur_index })
      ));
      chatSel.onchange = async () => {
        const r = await apiPost('/api/tools/docpacker/wa/select-chat', { index: Number(chatSel.value) });
        wa = r.wa; drawWa();
      };

      const personSel = el('select', { class: 'select select-sm' }, [
        el('option', { value: '', text: '(pick person)' }),
        ...(curPkg?.participants || []).map((pt) => el('option', { value: pt.name, text: `${pt.name} (${pt.count})`, selected: pt.name === curPkg.selected_person })),
      ]);
      personSel.onchange = async () => {
        const r = await apiPost('/api/tools/docpacker/wa/select-person', { index: curPkg.index, sender: personSel.value });
        wa = r.wa; drawWa();
      };

      const orderSel = el('select', { class: 'select select-sm' }, ['auto', 'dmy', 'mdy'].map((o) =>
        el('option', { value: o, text: `Dates: ${o.toUpperCase()}`, selected: wa.date_order === o })
      ));
      orderSel.onchange = async () => {
        const r = await apiPost('/api/tools/docpacker/wa/date-order', { order: orderSel.value });
        wa = r.wa; drawWa();
      };

      body.appendChild(el('div', { class: 'toolbar' }, [
        chatSel,
        personSel,
        orderSel,
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Fill name & phone',
          onClick: async () => {
            const r = await apiPost('/api/tools/docpacker/wa/fill-person', { replace: true });
            state = r.state; wa = r.wa;
            toast(r.filled?.length ? `Filled: ${r.filled.join(', ')}` : 'Nothing new to fill', 'info');
            render();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '+ More ZIPs…',
          onClick: async () => {
            const more = await pickFiles({ multiple: true, filetypes: [['ZIP', '*.zip']] });
            if (more.length) {
              const r = await apiPost('/api/tools/docpacker/wa/open-zips', { paths: more });
              wa = r.wa; state = r.state; drawWa();
            }
          },
        }),
      ]));

      // Left: Attachments table, Right: WhatsApp chat bubbles
      const visibleItems = (wa.items || []).filter((it) => it.visible);
      const attPane = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px', overflowY: 'auto' } }, [
        el('div', { class: 'toolbar' }, [
          el('button', { class: 'btn btn-xs', type: 'button', text: 'Mark all', onClick: async () => { wa = (await apiPost('/api/tools/docpacker/wa/import', { action: 'mark_all' })).wa; drawWa(); } }),
          el('button', { class: 'btn btn-xs', type: 'button', text: 'Use AI/Rule suggestions', onClick: async () => { wa = (await apiPost('/api/tools/docpacker/wa/import', { action: 'use_suggestions' })).wa; drawWa(); } }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: `Merge checked (${checkedMerge.size})`,
            disabled: checkedMerge.size < 2,
            onClick: async () => {
              try {
                const r = await apiPost('/api/tools/docpacker/wa/merge-pdfs', { iids: Array.from(checkedMerge) });
                wa = r.wa; checkedMerge.clear();
                toast(`Merged into ${r.merged_name}`, 'ok');
                drawWa();
              } catch (err) { toast(err.message, 'error'); }
            },
          }),
        ]),
        ...visibleItems.map((it) => {
          const useChk = el('input', {
            type: 'checkbox',
            checked: Boolean(it.use),
            onChange: async () => {
              wa = (await apiPost('/api/tools/docpacker/wa/import', { action: 'update_items', updates: [{ iid: it.iid, use: useChk.checked }] })).wa;
              drawWa();
            },
          });
          const mergeChk = el('input', {
            type: 'checkbox',
            checked: checkedMerge.has(it.iid),
            title: 'Select for merge',
            onChange: () => { if (mergeChk.checked) checkedMerge.add(it.iid); else checkedMerge.delete(it.iid); drawWa(); },
          });
          const typeSel = el('select', { class: 'select select-sm', style: { maxWidth: '140px' } }, [
            el('option', { value: '', text: '(recognise)' }),
            ...(wa.types || []).map((t) => el('option', { value: t.id, text: t.name, selected: it.type_id === t.id })),
          ]);
          typeSel.onchange = async () => {
            wa = (await apiPost('/api/tools/docpacker/wa/import', { action: 'update_items', updates: [{ iid: it.iid, type_id: typeSel.value, use: true }] })).wa;
            drawWa();
          };
          return el('div', { class: 'card', style: { padding: '6px 8px' } }, [
            el('div', { class: 'toolbar' }, [
              el('label', { class: 'chk' }, [useChk, el('span', { style: { fontWeight: 600, fontSize: '12px' }, text: it.name })]),
              el('div', { class: 'toolbar-spacer' }),
              el('label', { class: 'chk', title: 'Include in Merge PDFs' }, [mergeChk, el('span', { class: 'muted', style: { fontSize: '11px' }, text: 'Merge' })]),
            ]),
            el('div', { class: 'toolbar', style: { marginTop: '4px' } }, [
              typeSel,
              it.suggest_name ? el('span', { class: 'badge info', text: `Suggested: ${it.suggest_name}` }) : null,
              it.note ? el('span', { class: 'muted', style: { fontSize: '11px' }, text: it.note }) : null,
            ]),
          ]);
        }),
      ]);

      const searchInp = el('input', {
        class: 'input input-sm',
        type: 'search',
        value: msgSearch.q,
        placeholder: 'Search chat messages…',
        onInput: () => { msgSearch.q = searchInp.value.toLowerCase(); drawWa(); },
      });

      const stream = el('div', { class: 'wa-chat-stream' });
      let lastDay = '';
      for (const m of wa.messages || []) {
        if (msgSearch.q && !`${m.sender} ${m.body}`.toLowerCase().includes(msgSearch.q)) continue;
        if (m.day_str && m.day_str !== lastDay) {
          lastDay = m.day_str;
          stream.appendChild(el('div', { class: 'wa-day-sep', text: m.day_str }));
        }
        if (m.system) {
          stream.appendChild(el('div', { class: 'wa-bubble system', text: m.text }));
          continue;
        }
        const bubble = el('div', { class: `wa-bubble ${m.side === 'me' ? 'me' : ''}` }, [
          el('div', { style: { fontSize: '11px', fontWeight: 700, color: 'var(--accent)' }, text: `${m.sender} · ${m.time_str}` }),
          m.body ? el('div', { style: { whiteSpace: 'pre-wrap', marginTop: '2px' }, text: m.body }) : null,
          m.files?.length ? el('div', { class: 'muted', style: { fontSize: '11.5px', marginTop: '2px' }, text: `📎 ${m.files.join(', ')}` }) : null,
          m.body
            ? el('div', { class: 'wa-bubble-actions' }, (wa.field_choices || []).map(([k, lbl]) =>
                el('button', {
                  class: 'btn btn-xs',
                  type: 'button',
                  text: `→ ${lbl}`,
                  onClick: async () => {
                    try {
                      const r = await apiPost('/api/tools/docpacker/wa/apply-field', { key: k, value: m.body });
                      state = r.state;
                      toast(`Set ${lbl}: ${r.value}`, 'ok');
                      render();
                    } catch (err) { toast(err.message, 'error'); }
                  },
                })
              ))
            : null,
        ]);
        stream.appendChild(bubble);
      }

      body.appendChild(el('div', { class: 'wa-layout' }, [
        attPane,
        el('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px', minHeight: 0 } }, [searchInp, stream]),
      ]));
    }

    drawWa();
    showModal({
      title: 'WhatsApp Chat & Import Studio',
      size: 'xl',
      body,
      footer: [
        el('button', {
          class: 'btn',
          type: 'button',
          text: 'Close Chat',
          onClick: async () => {
            await apiPost('/api/tools/docpacker/wa/close', {});
            waModalOpen = false;
            closeModal();
            state = await apiGet('/api/tools/docpacker/state');
            render();
          },
        }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Import Marked Files to DocPacker',
          onClick: async () => {
            try {
              const r = await apiPost('/api/tools/docpacker/wa/import', {});
              state = r.state;
              wa = r.wa;
              toast(`Imported ${r.imported} file(s)`, 'ok');
              closeModal();
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
      onClose: () => { waModalOpen = false; },
    });
  }

  function render() {
    container.innerHTML = '';
    const cand = state.candidate || {};
    const fileInput = el('input', { type: 'file', multiple: true, class: 'hidden' });
    fileInput.onchange = async () => {
      if (!fileInput.files?.length) return;
      const paths = await uploadBrowserFiles(fileInput.files);
      if (paths.length) {
        const res = await apiPost('/api/tools/docpacker/add-paths', { paths });
        state = res.state;
        render();
      }
      fileInput.value = '';
    };

    // 1. Candidate Strip
    const nameInp = el('input', { class: 'input input-sm', value: cand.name || '', placeholder: 'Candidate full name' });
    attachAutocomplete(nameInp, 'docpacker.name');
    nameInp.onchange = () => syncCandidateFields({ name: nameInp.value });

    const joinInp = el('input', { class: 'input input-sm', value: cand.joining || '', placeholder: 'Joining date (or paste msg)' });
    attachDateFetch(joinInp, (c) => syncCandidateFields({ joining: c.display || c.iso }));
    joinInp.onchange = () => syncCandidateFields({ joining: joinInp.value });

    const phoneInp = el('input', { class: 'input input-sm', value: cand.phone || '', placeholder: 'Phone' });
    attachAutocomplete(phoneInp, 'docpacker.phone');
    phoneInp.onchange = () => syncCandidateFields({ phone: phoneInp.value });

    visaBadgeEl = el('span', { class: 'badge' });
    renderCandidateBadge();

    const customFieldsEls = (cand.custom_schema || []).map((cf) => {
      const inp = el('input', { class: 'input input-sm', value: cf.value || '', placeholder: cf.label });
      inp.onchange = () => syncCandidateFields({ custom: { [cf.key]: inp.value } });
      return el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: cf.label }), inp]);
    });

    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Full name' }), nameInp]),
        el('div', { class: 'field-row' }, [
          el('div', { class: 'toolbar' }, [
            el('label', { class: 'field-label', text: 'Joining date' }),
            el('div', { class: 'toolbar-spacer' }),
            visaBadgeEl,
          ]),
          joinInp,
        ]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Phone' }), phoneInp]),
        ...customFieldsEls,
      ]),
      el('div', { class: 'toolbar', style: { marginTop: '10px' } }, [
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '▶ Process folder',
          onClick: async () => {
            try { state = (await apiPost('/api/tools/docpacker/process-folder', {})).state; render(); }
            catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '+ Add files…',
          onClick: async () => {
            const paths = await pickFiles({ multiple: true });
            if (paths.length) {
              const zips = paths.filter((p) => p.toLowerCase().endsWith('.zip'));
              const rest = paths.filter((p) => !p.toLowerCase().endsWith('.zip'));
              if (rest.length) state = (await apiPost('/api/tools/docpacker/add-paths', { paths: rest })).state;
              if (zips.length) await openWhatsAppStudio(zips);
              else render();
            }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '📁 Add folder…',
          onClick: async () => {
            const p = await pickFolder();
            if (p) { state = (await apiPost('/api/tools/docpacker/add-paths', { paths: [p] })).state; render(); }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⬆ Upload', onClick: () => fileInput.click() }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '💬 WhatsApp ZIP…', onClick: () => openWhatsAppStudio() }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '✨ Fill fields',
          onClick: async () => {
            const r = await apiPost('/api/tools/docpacker/autofill-cover', {});
            state = r.state;
            toast(r.filled?.length ? `Filled: ${r.filled.join(', ')}` : (r.reason || 'Nothing filled'), 'info');
            render();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '👤 Candidate info',
          onClick: async () => {
            try {
              const r = await apiGet(`/api/tools/docpacker/candidate-info?name=${encodeURIComponent(nameInp.value)}`);
              showModal({
                title: 'Candidate Sheet Info',
                size: 'lg',
                body: !(r.hits || []).length
                  ? el('p', { class: 'muted', text: r.configured ? 'No sheet match found.' : 'No sheet configured.' })
                  : el('div', {}, r.hits.map((h) => el('div', { class: 'card', style: { marginBottom: '8px' } }, [
                      el('strong', { text: `${h.candidate_name} (${h.percent}%)` }),
                      el('table', { class: 'datagrid', style: { marginTop: '6px' } }, el('tbody', {}, h.fields.map(([k, v]) =>
                        el('tr', {}, [el('td', { style: { fontWeight: 600, width: '35%' }, text: k }), el('td', { text: v })])
                      ))),
                    ]))),
                footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
              });
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '↻ Re-check',
          onClick: async () => { state = (await apiPost('/api/tools/docpacker/recheck', { reassign: true })).state; render(); },
        }),
        el('button', {
          class: 'btn btn-sm btn-danger',
          type: 'button',
          text: '🗑 Clear',
          onClick: async () => {
            const ok = await confirmDialog('Clear Package', 'Clear all documents and candidate fields?', 'Clear');
            if (ok) { state = (await apiPost('/api/tools/docpacker/clear', {})).state; selectedKey = null; render(); }
          },
        }),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '📄 Report…',
          onClick: async () => {
            const r = await apiGet('/api/tools/docpacker/report');
            showModal({
              title: 'Package Report',
              size: 'lg',
              body: el('pre', { class: 'mono', style: { whiteSpace: 'pre-wrap', fontSize: '12px' }, text: r.report || '' }),
              footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
            });
          },
        }),
        state.last_output_download_url
          ? el('button', {
              class: 'btn btn-sm btn-ok',
              type: 'button',
              text: '⬇ Download Last Package',
              onClick: () => triggerDownload(state.last_output_download_url),
            })
          : null,
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '📦 Build package (Ctrl+B)',
          onClick: () => buildPackage(true),
        }),
      ]),
      fileInput,
    ]));

    // Summary line
    container.appendChild(el('div', { class: 'toolbar' }, [
      el('span', { class: `badge ${state.problems_count ? 'warn' : 'info'}`, text: state.summary || '' }),
      state.missing?.length ? el('span', { class: 'badge err', text: `Missing: ${state.missing.join(', ')}` }) : null,
      el('div', { class: 'toolbar-spacer' }),
      el('button', {
        class: 'btn btn-xs',
        type: 'button',
        text: checksOpen ? 'Hide Checks' : 'Show Checks',
        onClick: () => { checksOpen = !checksOpen; render(); },
      }),
      el('button', {
        class: 'btn btn-xs',
        type: 'button',
        text: `🔍 Checks Popup (${currentEntry()?.results?.length || 0})`,
        onClick: () => {
          const entry = currentEntry();
          if (!entry) return;
          const modalChecks = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' } });
          for (const r of entry.results || []) {
            const cls = r.status === 'fail' ? 'err' : (r.status === 'warn' ? 'warn' : (r.status === 'manual' ? 'info' : 'ok'));
            modalChecks.appendChild(el('div', { class: 'ac-item', style: { border: '1px solid var(--line)', padding: '8px 10px' } }, [
              el('div', {}, [
                el('strong', { text: `${r.symbol} ${r.label}` }),
                r.detail ? el('div', { class: 'muted', style: { fontSize: '12px' }, text: r.detail }) : null,
              ]),
              el('span', { class: `badge ${cls}`, text: r.status }),
            ]));
          }
          showModal({ title: `Document Checks — ${entry.name}`, size: 'lg', body: modalChecks });
        },
      }),
    ]));

    // 2. Documents Table + Checks Panel (left) & PageViewer (right)
    const docGrid = createDataGrid({
      searchable: false,
      rows: state.entries || [],
      rowKey: (e) => e.key,
      selectedKeys: new Set(currentEntry() ? [currentEntry().key] : []),
      emptyText: 'No documents added yet.',
      columns: [
        { key: 'display_name', label: 'Document' },
        {
          key: 'dtype',
          label: 'Type',
          render: (e) => {
            const sel = el('select', {
              class: 'select select-sm',
              onClick: (ev) => ev.stopPropagation(),
              onChange: async () => {
                const res = await apiPost('/api/tools/docpacker/entry/assign', { key: e.key, dtype: sel.value });
                state = res.state;
                render();
              },
            }, [
              el('option', { value: '', text: '? auto-recognise', selected: e.dtype === '' }),
              ...(state.doctypes || []).map((t) => el('option', { value: t.id, text: t.name, selected: e.dtype === t.id })),
              el('option', { value: '__skip__', text: '(exclude)', selected: e.dtype === '__skip__' }),
            ]);
            return sel;
          },
        },
        {
          key: 'status_text',
          label: 'Status',
          render: (e) => el('span', { class: `badge ${e.tag === 'fail' ? 'err' : (e.tag === 'warn' || e.tag === 'manual' ? 'warn' : 'ok')}`, text: e.status_text || e.type_label }),
        },
        {
          key: 'actions',
          label: '',
          sortable: false,
          render: (e) => el('div', { class: 'toolbar', style: { gap: '4px' } }, [
            el('button', { class: 'btn btn-xs', type: 'button', text: 'Pages', onClick: (ev) => { ev.stopPropagation(); openPagesModal(e); } }),
            e.total_pages > 1 ? el('button', { class: 'btn btn-xs', type: 'button', text: 'Split', onClick: (ev) => { ev.stopPropagation(); openSplitStudio(e); } }) : null,
            el('button', {
              class: 'btn btn-xs btn-danger',
              type: 'button',
              text: '✕',
              onClick: async (ev) => {
                ev.stopPropagation();
                state = (await apiPost('/api/tools/docpacker/entry/remove', { key: e.key })).state;
                render();
              },
            }),
          ]),
        },
      ],
      onSelect: (e) => {
        selectedKey = e.key;
        renderChecksOnly();
        const rots = {};
        for (const [k, v] of Object.entries(e.rotations || {})) rots[Number(k)] = Number(v);
        viewer.load(e.path, { rotations: rots });
      },
    });

    checksHost = el('div', { class: 'card', style: { maxHeight: '220px', overflowY: 'auto' } });
    renderChecksOnly();

    const leftCol = el('div', { class: 'split-col' }, [
      el('div', { style: { flex: 1, minHeight: '260px', display: 'flex', flexDirection: 'column' } }, docGrid),
      checksOpen ? checksHost : null,
    ]);
    const rightCol = el('div', { class: 'split-col' }, viewer);

    container.appendChild(el('div', { class: 'split-layout wide-right', style: { minHeight: '520px' } }, [leftCol, rightCol]));

    const cur = currentEntry();
    if (cur) {
      selectedKey = cur.key;
      const rots = {};
      for (const [k, v] of Object.entries(cur.rotations || {})) rots[Number(k)] = Number(v);
      viewer.load(cur.path, { rotations: rots });
    }
  }

  const onKey = (ev) => {
    if (!container.isConnected) { document.removeEventListener('keydown', onKey); return; }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'b') {
      ev.preventDefault();
      buildPackage(true);
    }
  };
  document.addEventListener('keydown', onKey);

  render();
  return {
    refresh: async () => {
      state = await apiGet('/api/tools/docpacker/state');
      render();
    },
  };
}
