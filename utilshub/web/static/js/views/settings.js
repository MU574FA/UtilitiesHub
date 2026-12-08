// Settings Center: Searchable 7-group / 26-page navigation, instant auto-save, reset option/page,
// Show advanced toggle, Switch to Classic UI banner, Theme live palette, Folders & Paths visual grid,
// Home & Tools drag-reorder ToolManager, AI test/models, Autocomplete full editor + Try-It sandbox,
// all 8 custom RecordEditors, and Backup/Restore/Import-old.

import { el, apiGet, apiPost, triggerDownload } from '../api.js';
import { showModal, closeModal, confirmDialog, promptDialog, toast } from '../modal.js';
import { store, applyToolsSnapshot, emit } from '../state.js';
import { applyPalette } from '../theme.js';
import { createPathPickerInput, pickFiles, pickFolder } from '../components/dropzone.js';
import { attachAutocomplete } from '../components/autocomplete.js';
import { createRecordEditor } from './record_editors.js';

export async function mountSettings(container, initialPage = '') {
  let schema = await apiGet('/api/settings/schema');
  let valData = await apiGet('/api/settings/values');
  store.settingsSchema = schema;
  store.settingsValues = valData.values || {};
  store.settingsIsDefault = valData.is_default || {};

  let activePageId = initialPage || store.settingsPage || schema.pages?.[0]?.id || 'general';
  let showAdvanced = false;
  let searchQuery = '';

  async function setOpt(key, value) {
    const res = await apiPost('/api/settings/set', { key, value });
    store.settingsValues = res.values || store.settingsValues;
    store.settingsIsDefault = res.is_default || store.settingsIsDefault;
    if (res.palette) {
      store.palette = res.palette;
      applyPalette(res.palette);
    }
    if (key.startsWith('window.')) {
      emit('shell_prefs_changed', { key, value });
    }
  }

  async function resetOpt(key) {
    const res = await apiPost('/api/settings/reset', { key });
    store.settingsValues = res.values || store.settingsValues;
    store.settingsIsDefault = res.is_default || store.settingsIsDefault;
    if (res.palette) {
      store.palette = res.palette;
      applyPalette(res.palette);
    }
    render();
  }

  function renderOptionControl(opt) {
    const val = store.settingsValues[opt.key];
    if (opt.kind === 'bool') {
      const chk = el('input', {
        type: 'checkbox',
        checked: Boolean(val),
        onChange: () => setOpt(opt.key, chk.checked),
      });
      return el('label', { class: 'chk' }, [chk, el('span', { text: val ? 'Enabled' : 'Disabled' })]);
    }
    if (opt.kind === 'choice') {
      const sel = el('select', { class: 'select select-sm', onChange: () => setOpt(opt.key, sel.value) },
        (opt.choices || []).map(([cv, clbl]) => el('option', { value: cv, text: clbl, selected: String(val) === String(cv) }))
      );
      return sel;
    }
    if (opt.kind === 'int' || opt.kind === 'percent' || opt.kind === 'float') {
      const inp = el('input', {
        class: 'input input-sm',
        type: 'number',
        min: opt.min ?? undefined,
        max: opt.max ?? undefined,
        step: opt.step ?? (opt.kind === 'float' ? '0.1' : '1'),
        value: val ?? '',
        onChange: () => setOpt(opt.key, opt.kind === 'float' ? Number(inp.value) : Math.round(Number(inp.value))),
      });
      return inp;
    }
    if (opt.kind === 'folder' || opt.kind === 'file' || opt.kind === 'append' || opt.kind === 'save') {
      return createPathPickerInput({
        value: String(val || ''),
        kind: opt.kind,
        onChange: (v) => setOpt(opt.key, v),
      });
    }
    if (opt.kind === 'secret') {
      const masked = val && typeof val === 'object' && val.__masked__;
      const inp = el('input', {
        class: 'input input-sm',
        type: 'password',
        value: '',
        placeholder: masked && val.has_value ? '•••••••• (saved; enter new key to replace)' : 'Enter secret…',
        onChange: () => { if (inp.value.trim()) setOpt(opt.key, inp.value.trim()); },
      });
      return inp;
    }
    if (opt.kind === 'color') {
      const inp = el('input', {
        class: 'input input-sm',
        type: 'text',
        value: String(val || ''),
        placeholder: '#RRGGBB or blank for default',
        onChange: () => setOpt(opt.key, inp.value.trim()),
      });
      return inp;
    }
    if (opt.kind === 'list') {
      const ta = el('textarea', {
        class: 'textarea',
        rows: 3,
        placeholder: 'One item per line…',
        text: Array.isArray(val) ? val.join('\n') : String(val || ''),
        onChange: () => setOpt(opt.key, ta.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean)),
      });
      return ta;
    }
    if (opt.kind === 'text') {
      const ta = el('textarea', {
        class: 'textarea',
        rows: 3,
        text: String(val ?? ''),
        onChange: () => setOpt(opt.key, ta.value),
      });
      return ta;
    }
    if (opt.kind === 'records') {
      const placeholder = el('div', { class: 'muted', text: 'Loading editor…' });
      createRecordEditor(opt, val, (newItems) => setOpt(opt.key, newItems)).then((ed) => {
        placeholder.replaceWith(ed);
      });
      return placeholder;
    }
    const inp = el('input', {
      class: 'input input-sm',
      type: 'text',
      value: String(val ?? ''),
      onChange: () => setOpt(opt.key, inp.value),
    });
    return inp;
  }

  async function renderCustomPanel(panelName, bodyEl) {
    if (panelName === 'folders') {
      const data = await apiGet('/api/settings/folders');
      bodyEl.appendChild(el('h3', { style: { margin: 0 }, text: 'Folders & Paths across all tools' }));
      for (const grp of data.groups || []) {
        bodyEl.appendChild(el('div', { class: 'card', style: { padding: '10px' } }, [
          el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, [
            el('strong', { text: `${grp.icon || ''} ${grp.title}` }),
          ]),
          el('div', { class: 'form-grid' }, (grp.opts || []).map((o) =>
            el('div', { class: 'field-row' }, [
              el('div', { class: 'toolbar' }, [
                el('label', { class: 'field-label', text: o.label }),
                el('span', { class: 'badge', text: o.badge }),
                !o.is_default ? el('button', { class: 'btn btn-xs', type: 'button', text: '↺', title: 'Reset', onClick: () => resetOpt(o.key) }) : null,
              ]),
              createPathPickerInput({
                value: String(o.value || ''),
                kind: o.kind,
                onChange: (v) => setOpt(o.key, v),
              }),
            ])
          )),
        ]));
      }
      return;
    }

    if (panelName === 'toolmanager') {
      const snap = await apiGet('/api/tools');
      let tools = snap.tools || [];
      let dragIdx = null;
      const listBox = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' } });
      const drawTools = () => {
        listBox.innerHTML = '';
        tools.forEach((t, idx) => {
          const row = el('div', {
            class: 'card toolbar',
            style: { padding: '8px 10px', cursor: t.id === 'home' ? 'default' : 'grab' },
            draggable: t.id !== 'home' ? 'true' : 'false',
          }, [
            el('strong', { text: `${t.icon || ''} ${t.title}` }),
            el('span', { class: 'muted', style: { fontSize: '12px' }, text: t.description }),
            el('div', { class: 'toolbar-spacer' }),
            t.id !== 'home' ? el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: t.hidden ? 'Show' : 'Hide',
              onClick: async () => {
                const s = await apiPost('/api/tools/visibility', { id: t.id, hidden: !t.hidden });
                applyToolsSnapshot(s);
                tools = s.tools;
                drawTools();
              },
            }) : el('span', { class: 'badge', text: 'Pinned' }),
          ]);
          if (t.id !== 'home') {
            row.addEventListener('dragstart', () => { dragIdx = idx; });
            row.addEventListener('dragover', (e) => e.preventDefault());
            row.addEventListener('drop', async (e) => {
              e.preventDefault();
              if (dragIdx === null || dragIdx === idx || idx === 0) return;
              const [moved] = tools.splice(dragIdx, 1);
              tools.splice(idx, 0, moved);
              dragIdx = null;
              const s = await apiPost('/api/tools/order', { order: tools.map((x) => x.id) });
              applyToolsSnapshot(s);
              tools = s.tools;
              drawTools();
            });
          }
          listBox.appendChild(row);
        });
      };
      drawTools();
      bodyEl.appendChild(el('div', { class: 'toolbar' }, [
        el('strong', { text: 'Tool Order & Visibility (drag to reorder)' }),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Show all tools',
          onClick: async () => {
            const s = await apiPost('/api/tools/show-all', {});
            applyToolsSnapshot(s);
            tools = s.tools;
            drawTools();
          },
        }),
      ]));
      bodyEl.appendChild(listBox);
      return;
    }

    if (panelName === 'ai') {
      const modelsData = await apiGet('/api/settings/ai/models');
      const statusEl = el('span', { class: 'muted', text: '' });
      bodyEl.appendChild(el('div', { class: 'card', style: { padding: '10px' } }, [
        el('div', { class: 'toolbar' }, [
          el('button', {
            class: 'btn btn-primary btn-sm',
            type: 'button',
            text: '🔌 Test AI Connection',
            onClick: async () => {
              statusEl.textContent = 'Testing…';
              const res = await apiPost('/api/settings/ai/test', {});
              statusEl.textContent = res.message || '';
              toast(res.message, res.connected ? 'ok' : 'warn');
            },
          }),
          statusEl,
        ]),
        modelsData.models?.length
          ? el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
              el('span', { class: 'field-label', text: 'Available models:' }),
              ...modelsData.models.slice(0, 10).map((m) => el('span', { class: 'badge', text: m })),
            ])
          : null,
      ]));
      return;
    }

    if (panelName === 'autocomplete') {
      const acData = await apiGet('/api/autocomplete/fields');
      let fields = acData.fields || [];
      let selFieldId = fields[0]?.id || '';

      const editorCard = el('div', { class: 'card', style: { padding: '12px' } });
      function drawAcEditor() {
        editorCard.innerHTML = '';
        const f = fields.find((x) => x.id === selFieldId) || fields[0];
        if (!f) return;

        const fieldSel = el('select', { class: 'select select-sm', onChange: () => { selFieldId = fieldSel.value; drawAcEditor(); } },
          fields.map((x) => el('option', { value: x.id, text: `${x.group}: ${x.label}`, selected: x.id === f.id }))
        );
        const enChk = el('input', { type: 'checkbox', checked: Boolean(f.enabled) });
        const learnChk = el('input', { type: 'checkbox', checked: Boolean(f.learn) });
        const kwTa = el('textarea', { class: 'textarea', rows: 4, text: (f.keywords || []).join('\n'), placeholder: 'One keyword/phrase per line…' });
        const scTa = el('textarea', {
          class: 'textarea mono',
          rows: 4,
          text: Object.entries(f.shortcuts || {}).map(([a, t]) => `${a} = ${t}`).join('\n'),
          placeholder: 'abbr = expanded text',
        });

        const tryInp = el('input', { class: 'input input-sm', placeholder: `Try typing in ${f.label} (Ctrl+Space or Space/Tab)…` });
        attachAutocomplete(tryInp, f.id);

        editorCard.appendChild(el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, [
          el('div', { style: { flex: 1 } }, fieldSel),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Import keywords…',
            onClick: async () => {
              const p = await pickFiles({ multiple: false });
              if (p[0]) { await apiPost('/api/autocomplete/import-keywords', { field_id: f.id, path: p[0] }); const d = await apiGet('/api/autocomplete/fields'); fields = d.fields; drawAcEditor(); }
            },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Import shortcuts…',
            onClick: async () => {
              const p = await pickFiles({ multiple: false });
              if (p[0]) { await apiPost('/api/autocomplete/import-shortcuts', { field_id: f.id, path: p[0] }); const d = await apiGet('/api/autocomplete/fields'); fields = d.fields; drawAcEditor(); }
            },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Export shortcuts',
            onClick: async () => { const r = await apiGet(`/api/autocomplete/export-shortcuts/${encodeURIComponent(f.id)}`); triggerDownload(r.download_url); },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Enable all',
            onClick: async () => { await apiPost('/api/autocomplete/bulk', { field_ids: fields.map((x) => x.id), enabled: true }); const d = await apiGet('/api/autocomplete/fields'); fields = d.fields; drawAcEditor(); },
          }),
        ]));

        editorCard.appendChild(el('div', { class: 'toolbar', style: { marginBottom: '8px' } }, [
          el('label', { class: 'chk' }, [enChk, el('span', { text: 'Field enabled' })]),
          el('label', { class: 'chk' }, [learnChk, el('span', { text: `Auto-learn (${f.learned_count || 0} learned)` })]),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Forget learned',
            onClick: async () => { await apiPost(`/api/autocomplete/field/${encodeURIComponent(f.id)}/forget`, {}); const d = await apiGet('/api/autocomplete/fields'); fields = d.fields; drawAcEditor(); },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Reset field',
            onClick: async () => { await apiPost(`/api/autocomplete/field/${encodeURIComponent(f.id)}/reset`, {}); const d = await apiGet('/api/autocomplete/fields'); fields = d.fields; drawAcEditor(); },
          }),
        ]));

        editorCard.appendChild(el('div', { class: 'form-grid' }, [
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Keywords' }), kwTa]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Shortcuts (abbr = expansion)' }), scTa]),
        ]));

        editorCard.appendChild(el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
          el('button', {
            class: 'btn btn-primary btn-sm',
            type: 'button',
            text: 'Save Autocomplete Field',
            onClick: async () => {
              const r = await apiPost(`/api/autocomplete/field/${encodeURIComponent(f.id)}`, {
                enabled: enChk.checked,
                learn: learnChk.checked,
                keywords: kwTa.value,
                shortcuts: scTa.value,
              });
              const idx = fields.findIndex((x) => x.id === f.id);
              if (idx >= 0) fields[idx] = r.field;
              toast('Autocomplete field saved', 'ok');
            },
          }),
          el('div', { style: { flex: 1 } }, tryInp),
        ]));
      }
      drawAcEditor();
      bodyEl.appendChild(editorCard);
    }
  }

  function render() {
    container.innerHTML = '';

    // Top bar inside Settings Center: Search, Show advanced, Backup/Restore, Switch to Classic UI
    const searchInp = el('input', {
      class: 'input input-sm',
      type: 'search',
      value: searchQuery,
      placeholder: 'Search settings across all 26 pages…',
      style: { maxWidth: '300px' },
      onInput: () => { searchQuery = searchInp.value.trim().toLowerCase(); renderBodyAndNav(); },
    });

    const advChk = el('input', {
      type: 'checkbox',
      checked: showAdvanced,
      onChange: () => { showAdvanced = advChk.checked; renderBodyAndNav(); },
    });

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        searchInp,
        el('label', { class: 'chk' }, [advChk, el('span', { text: 'Show advanced' })]),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Export JSON',
          onClick: async () => { const r = await apiGet('/api/settings/export'); triggerDownload(r.download_url); },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Import JSON…',
          onClick: async () => {
            const p = await pickFiles({ multiple: false });
            if (p[0]) {
              const r = await apiPost('/api/settings/import', { path: p[0] });
              store.settingsValues = r.values;
              toast(`Imported ${r.imported} settings`, 'ok');
              render();
            }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Import old apps…',
          onClick: async () => {
            const f = await pickFolder({ title: 'Choose old UtilsHub data folder' });
            if (f) {
              const r = await apiPost('/api/settings/import-old', { folder: f });
              store.settingsValues = r.values;
              toast((r.lines || []).join('\n') || 'Migrated settings', 'ok');
              render();
            }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Open data folder',
          onClick: () => apiPost('/api/commands/run', { id: 'data' }),
        }),
        el('button', {
          class: 'btn btn-sm classic-toggle-btn',
          type: 'button',
          text: '🖥 Switch to Classic UI',
          onClick: async () => {
            if (await confirmDialog('Switch to Classic UI', 'Close Web UI and open Classic Tkinter desktop window?', 'Switch to Classic')) {
              await apiPost('/api/system/switch-ui', { mode: 'classic' });
            }
          },
        }),
      ]),
    ]));

    const navEl = el('div', { class: 'settings-nav' });
    const bodyEl = el('div', { class: 'settings-body' });

    function renderBodyAndNav() {
      navEl.innerHTML = '';
      bodyEl.innerHTML = '';

      const pageMap = Object.fromEntries((schema.pages || []).map((p) => [p.id, p]));
      for (const grp of schema.groups || []) {
        const visiblePages = (grp.page_ids || []).map((id) => pageMap[id]).filter(Boolean);
        navEl.appendChild(el('div', { class: 'settings-group-title', text: grp.name }));
        for (const p of visiblePages) {
          navEl.appendChild(el('button', {
            class: `settings-page-btn ${p.id === activePageId && !searchQuery ? 'active' : ''}`,
            type: 'button',
            onClick: () => { searchQuery = ''; searchInp.value = ''; activePageId = p.id; store.settingsPage = p.id; renderBodyAndNav(); },
          }, [
            el('span', { text: p.icon || '' }),
            el('span', { text: p.title }),
          ]));
        }
      }

      if (searchQuery) {
        bodyEl.appendChild(el('h2', { style: { margin: 0 }, text: `Search results for "${searchQuery}"` }));
        for (const p of schema.pages || []) {
          const hits = (p.opts || []).filter((o) =>
            (showAdvanced || !o.advanced) &&
            `${o.key} ${o.label} ${o.help} ${p.title}`.toLowerCase().includes(searchQuery)
          );
          if (!hits.length) continue;
          bodyEl.appendChild(el('h3', { style: { margin: '10px 0 4px' }, text: `${p.icon || ''} ${p.title}` }));
          for (const o of hits) {
            bodyEl.appendChild(renderOptRow(o));
          }
        }
        return;
      }

      const page = pageMap[activePageId] || (schema.pages || [])[0];
      if (!page) return;

      bodyEl.appendChild(el('div', { class: 'toolbar' }, [
        el('div', {}, [
          el('h2', { style: { margin: 0 }, text: `${page.icon || ''} ${page.title}` }),
          page.description ? el('div', { class: 'muted', style: { fontSize: '12.5px' }, text: page.description }) : null,
        ]),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-sm btn-danger',
          type: 'button',
          text: 'Reset this page',
          onClick: async () => {
            if (await confirmDialog('Reset Settings Page', `Reset all options on "${page.title}" to defaults?`, 'Reset', true)) {
              const r = await apiPost('/api/settings/reset-page', { page_id: page.id });
              store.settingsValues = r.values;
              store.settingsIsDefault = r.is_default;
              if (r.palette) { store.palette = r.palette; applyPalette(r.palette); }
              renderBodyAndNav();
            }
          },
        }),
      ]));

      if (page.custom_panel) {
        renderCustomPanel(page.custom_panel, bodyEl);
      }

      let lastSection = '';
      for (const o of page.opts || []) {
        if (o.advanced && !showAdvanced) continue;
        if (o.section && o.section !== lastSection) {
          lastSection = o.section;
          bodyEl.appendChild(el('h3', { style: { margin: '12px 0 4px', color: 'var(--accent)', fontSize: '13px' }, text: o.section }));
        }
        bodyEl.appendChild(renderOptRow(o));
      }
    }

    function renderOptRow(o) {
      const isDef = store.settingsIsDefault[o.key] !== false;
      return el('div', { class: 'setting-row' }, [
        el('div', {}, [
          el('div', { class: 'toolbar' }, [
            el('strong', { style: { fontSize: '13px' }, text: o.label }),
            !isDef ? el('button', { class: 'btn btn-xs', type: 'button', title: 'Reset to default', text: '↺', onClick: () => resetOpt(o.key) }) : null,
          ]),
          o.help ? el('div', { class: 'muted', style: { fontSize: '11.5px', marginTop: '2px' }, text: o.help }) : null,
        ]),
        el('div', {}, renderOptionControl(o)),
      ]);
    }

    renderBodyAndNav();
    container.appendChild(el('div', { class: 'settings-layout' }, [navEl, bodyEl]));
  }

  render();
  return {
    refresh: async () => {
      valData = await apiGet('/api/settings/values');
      store.settingsValues = valData.values || {};
      store.settingsIsDefault = valData.is_default || {};
      render();
    },
  };
}
