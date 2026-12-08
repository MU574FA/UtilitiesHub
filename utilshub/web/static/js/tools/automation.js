// Automation Hub: Workflows (3-pane visual pipeline canvas), Autopilot (tool watchers & folder triggers),
// and History & Undo (file operations journal + activity log).

import { el, apiGet, apiPost, apiDelete, triggerDownload } from '../api.js';
import { showModal, closeModal, confirmDialog, promptDialog, toast } from '../modal.js';
import { store, emit } from '../state.js';
import { createDataGrid } from '../components/datagrid.js';
import { attachAutocomplete } from '../components/autocomplete.js';
import { createPathPickerInput, pickFiles, pickFolder, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountAutomationHub(container, activeTabId = 'workflows') {
  if (activeTabId === 'autopilot') return mountAutopilot(container);
  if (activeTabId === 'history') return mountHistory(container);
  return mountWorkflows(container);
}

// ========================================================================= 1. Workflows (3-Pane Visual Pipeline Canvas)
async function mountWorkflows(container) {
  let state = await apiGet('/api/tools/workflows/state');
  let selectedStepIdx = 0;
  let dragStepIdx = null;

  function wf() {
    return state.workflow || { name: 'New workflow', description: '', output_folder: '', steps: [] };
  }

  function addBrick(brickId) {
    const b = state.bricks?.[brickId];
    if (!b) return;
    const params = {};
    for (const p of b.params || []) params[p.key] = p.default ?? '';
    const steps = wf().steps || [];
    steps.push({
      id: `s${Date.now()}${steps.length}`,
      brick: brickId,
      params,
      enabled: true,
      title: b.title,
      icon: b.icon,
      color: b.color,
      summary: '',
      issues: [],
      result: null,
    });
    selectedStepIdx = steps.length - 1;
    state.dirty = true;
    render();
  }

  function workflowPayload() {
    const w = wf();
    return {
      name: w.name,
      description: w.description || '',
      output_folder: w.output_folder || '',
      steps: (w.steps || []).map((s) => ({
        id: s.id,
        brick: s.brick,
        params: s.params || {},
        enabled: s.enabled !== false,
      })),
    };
  }

  function render() {
    container.innerHTML = '';
    const w = wf();
    const steps = w.steps || [];
    if (selectedStepIdx >= steps.length) selectedStepIdx = Math.max(0, steps.length - 1);
    const curStep = steps[selectedStepIdx] || null;

    // Top bar: saved dropdown, New, Save, Save As, Delete, Templates, Import, Export
    const savedSel = el('select', {
      class: 'select select-sm',
      style: { maxWidth: '210px' },
      onChange: async () => {
        if (!savedSel.value) return;
        state = await apiPost('/api/tools/workflows/load', { name: savedSel.value });
        selectedStepIdx = 0;
        render();
      },
    }, [
      el('option', { value: '', text: state.saved_name ? `Saved: ${state.saved_name}` : 'Load workflow…' }),
      ...(state.saved_names || []).map((n) => el('option', { value: n, text: n, selected: n === state.saved_name })),
    ]);

    const tplSel = el('select', {
      class: 'select select-sm',
      style: { maxWidth: '170px' },
      onChange: async () => {
        if (tplSel.value === '') return;
        state = await apiPost('/api/tools/workflows/load', { template_index: Number(tplSel.value) });
        selectedStepIdx = 0;
        render();
      },
    }, [
      el('option', { value: '', text: 'Templates…' }),
      ...(state.templates || []).map((t) => el('option', { value: t.index, text: t.name })),
    ]);

    const impUp = el('input', { type: 'file', accept: '.json', class: 'hidden' });
    impUp.onchange = async () => {
      if (!impUp.files?.[0]) return;
      const txt = await impUp.files[0].text();
      try { state = await apiPost('/api/tools/workflows/import', { content: txt }); render(); }
      catch (err) { toast(err.message, 'error'); }
      impUp.value = '';
    };

    const wfNameInp = el('input', {
      class: 'input input-sm',
      value: w.name || '',
      style: { maxWidth: '200px', fontWeight: 600 },
      onInput: () => { w.name = wfNameInp.value; state.dirty = true; },
    });

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        savedSel,
        wfNameInp,
        el('button', { class: 'btn btn-sm', type: 'button', text: 'New', onClick: async () => { state = await apiPost('/api/tools/workflows/new', {}); selectedStepIdx = 0; render(); } }),
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: state.dirty ? 'Save *' : 'Save',
          onClick: async () => {
            state = await apiPost('/api/tools/workflows/save', { workflow: workflowPayload() });
            toast('Workflow saved', 'ok');
            render();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Save as…',
          onClick: async () => {
            const nm = await promptDialog('Save Workflow As', 'Workflow name:', `${w.name} copy`);
            if (nm) {
              state = await apiPost('/api/tools/workflows/save', { workflow: { ...workflowPayload(), name: nm }, name: nm, save_as: true });
              render();
            }
          },
        }),
        el('button', {
          class: 'btn btn-sm btn-danger',
          type: 'button',
          text: 'Delete',
          onClick: async () => {
            if (await confirmDialog('Delete Workflow', `Delete "${w.name}"?`, 'Delete', true)) {
              state = await apiPost('/api/tools/workflows/delete', { name: state.saved_name || w.name });
              render();
            }
          },
        }),
        tplSel,
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Import', onClick: () => impUp.click() }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Export', onClick: async () => { const r = await apiPost('/api/tools/workflows/export', { workflow: workflowPayload() }); triggerDownload(r.download_url); } }),
        impUp,
      ]),
    ]));

    // 3-Pane Canvas: Brick Palette -> Step Stack -> Parameter Inspector
    const paletteBody = el('div', { class: 'wf-pane-body' });
    for (const grp of state.brick_groups || []) {
      paletteBody.appendChild(el('div', { class: 'settings-group-title', text: grp.title }));
      for (const bid of grp.brick_ids || []) {
        const b = state.bricks[bid];
        if (!b) continue;
        paletteBody.appendChild(el('div', {
          class: 'brick-card',
          style: { borderLeftColor: b.color || grp.color || 'var(--accent)' },
          title: b.description,
          onClick: () => addBrick(bid),
        }, [
          el('div', { style: { fontWeight: 600, fontSize: '12.5px' }, text: `${b.icon || ''} ${b.title}` }),
          el('div', { class: 'muted', style: { fontSize: '11px' }, text: b.description }),
        ]));
      }
    }

    const stackBody = el('div', { class: 'wf-pane-body' });
    if (!steps.length) {
      stackBody.appendChild(el('div', { class: 'muted', style: { textAlign: 'center', padding: '24px' }, text: 'Click bricks on the left to build your pipeline.' }));
    } else {
      steps.forEach((st, idx) => {
        const card = el('div', {
          class: `step-card ${idx === selectedStepIdx ? 'selected' : ''} ${st.enabled === false ? 'disabled' : ''}`,
          style: { borderLeftColor: st.color || 'var(--accent)' },
          draggable: 'true',
          onClick: () => { selectedStepIdx = idx; render(); },
        }, [
          el('div', { class: 'toolbar' }, [
            el('input', {
              type: 'checkbox',
              checked: st.enabled !== false,
              onClick: (ev) => ev.stopPropagation(),
              onChange: (ev) => { st.enabled = ev.target.checked; state.dirty = true; render(); },
            }),
            el('strong', { text: `${idx + 1}. ${st.icon || ''} ${st.title}` }),
            st.result ? el('span', { class: `badge ${st.result.status === 'error' ? 'err' : 'ok'}`, text: st.result.badge }) : null,
            el('div', { class: 'toolbar-spacer' }),
            el('button', { class: 'btn btn-xs', type: 'button', disabled: idx === 0, text: '▲', onClick: (ev) => { ev.stopPropagation(); [steps[idx - 1], steps[idx]] = [steps[idx], steps[idx - 1]]; selectedStepIdx = idx - 1; render(); } }),
            el('button', { class: 'btn btn-xs', type: 'button', disabled: idx === steps.length - 1, text: '▼', onClick: (ev) => { ev.stopPropagation(); [steps[idx + 1], steps[idx]] = [steps[idx], steps[idx + 1]]; selectedStepIdx = idx + 1; render(); } }),
            el('button', { class: 'btn btn-xs', type: 'button', title: 'Duplicate', text: '⧉', onClick: (ev) => { ev.stopPropagation(); steps.splice(idx + 1, 0, JSON.parse(JSON.stringify({ ...st, id: `s${Date.now()}` }))); render(); } }),
            el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: '✕', onClick: (ev) => { ev.stopPropagation(); steps.splice(idx, 1); render(); } }),
          ]),
          st.summary ? el('div', { class: 'muted', style: { fontSize: '11.5px', marginTop: '3px' }, text: st.summary }) : null,
          ...(st.issues || []).map((iss) => el('div', { class: 'badge warn', style: { marginTop: '4px' }, text: iss })),
        ]);
        card.addEventListener('dragstart', () => { dragStepIdx = idx; });
        card.addEventListener('dragover', (e) => e.preventDefault());
        card.addEventListener('drop', (e) => {
          e.preventDefault();
          if (dragStepIdx === null || dragStepIdx === idx) return;
          const [moved] = steps.splice(dragStepIdx, 1);
          steps.splice(idx, 0, moved);
          selectedStepIdx = idx;
          dragStepIdx = null;
          state.dirty = true;
          render();
        });
        stackBody.appendChild(card);
      });
    }

    const inspBody = el('div', { class: 'wf-pane-body' });
    if (curStep) {
      const b = state.bricks?.[curStep.brick];
      inspBody.appendChild(el('strong', { text: `${b?.icon || ''} ${b?.title || curStep.brick}` }));
      if (b?.description) inspBody.appendChild(el('div', { class: 'muted', style: { fontSize: '12px' }, text: b.description }));
      for (const p of b?.params || []) {
        const val = curStep.params?.[p.key] ?? p.default ?? '';
        let ctrl;
        if (p.kind === 'bool') {
          const chk = el('input', { type: 'checkbox', checked: Boolean(val), onChange: () => { curStep.params[p.key] = chk.checked; state.dirty = true; } });
          ctrl = el('label', { class: 'chk' }, [chk, el('span', { text: p.label })]);
          inspBody.appendChild(ctrl);
          continue;
        } else if (p.kind === 'choice') {
          ctrl = el('select', { class: 'select select-sm', onChange: (e) => { curStep.params[p.key] = e.target.value; state.dirty = true; } },
            (p.choices || []).map(([cv, clbl]) => el('option', { value: cv, text: clbl, selected: String(val) === String(cv) }))
          );
        } else if (p.kind === 'folder' || p.kind === 'file' || p.kind === 'append') {
          ctrl = createPathPickerInput({ value: String(val || ''), kind: p.kind, onChange: (v) => { curStep.params[p.key] = v; state.dirty = true; } });
        } else {
          ctrl = el('input', {
            class: 'input input-sm',
            type: p.kind === 'int' || p.kind === 'float' ? 'number' : 'text',
            value: String(val ?? ''),
            onInput: (e) => { curStep.params[p.key] = p.kind === 'int' || p.kind === 'float' ? Number(e.target.value) : e.target.value; state.dirty = true; },
          });
          attachAutocomplete(ctrl, `workflows.${p.key}`);
        }
        inspBody.appendChild(el('div', { class: 'field-row' }, [
          el('label', { class: 'field-label', text: `${p.label}${p.required ? ' *' : ''}` }),
          ctrl,
          p.help ? el('span', { class: 'muted', style: { fontSize: '11px' }, text: p.help }) : null,
        ]));
      }
    } else {
      inspBody.appendChild(el('div', { class: 'muted', text: 'Select a step in the pipeline to edit its parameters.' }));
    }

    container.appendChild(el('div', { class: 'wf-canvas-grid' }, [
      el('div', { class: 'wf-pane' }, [el('div', { class: 'card-header', style: { padding: '8px 10px', marginBottom: 0, borderBottom: '1px solid var(--line)' } }, el('strong', { text: 'Brick Palette' })), paletteBody]),
      el('div', { class: 'wf-pane' }, [el('div', { class: 'card-header', style: { padding: '8px 10px', marginBottom: 0, borderBottom: '1px solid var(--line)' } }, el('strong', { text: `Pipeline (${steps.length} steps)` })), stackBody]),
      el('div', { class: 'wf-pane' }, [el('div', { class: 'card-header', style: { padding: '8px 10px', marginBottom: 0, borderBottom: '1px solid var(--line)' } }, el('strong', { text: 'Step Inspector' })), inspBody]),
    ]));

    // Bottom Run Bar
    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '▶ Run',
          onClick: async () => {
            try {
              const r = await apiPost('/api/tools/workflows/run', { workflow: workflowPayload(), preview: false });
              state = r.state;
              toast(r.report.summary || 'Workflow completed', r.report.ok ? 'ok' : 'warn');
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '👁 Preview (Dry Run)',
          onClick: async () => {
            try {
              const r = await apiPost('/api/tools/workflows/run', { workflow: workflowPayload(), preview: true });
              state = r.state;
              toast(r.report.summary || 'Dry run completed', 'info');
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: `Choose files… (${(state.inputs || []).length})`,
          onClick: async () => {
            const p = await pickFiles({ multiple: true });
            if (p.length) { state.inputs = p; render(); }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Clear files', onClick: () => { state.inputs = []; render(); } }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Open results',
          onClick: async () => {
            try { await apiPost('/api/tools/workflows/open-results', {}); }
            catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('div', { class: 'toolbar-spacer' }),
        state.last_report ? el('span', { class: `badge ${state.last_report.ok ? 'ok' : 'warn'}`, text: state.last_report.summary }) : null,
      ]),
    ]));
  }

  render();
  return { refresh: async () => { state = await apiGet('/api/tools/workflows/state'); render(); } };
}

// ========================================================================= 2. Autopilot
async function mountAutopilot(container) {
  let state = await apiGet('/api/tools/autopilot/state');

  function openTriggerDialog(trig = null) {
    const f = {
      id: trig?.id || '',
      name: trig?.name || '',
      folder: trig?.folder || '',
      workflow: trig?.workflow || (state.workflows || [])[0] || '',
      extensions: trig?.extensions || 'pdf, docx, jpg, png',
      quiet_seconds: trig?.quiet_seconds ?? 3,
      recursive: Boolean(trig?.recursive),
      process_existing: Boolean(trig?.process_existing),
      enabled: trig ? Boolean(trig.enabled) : true,
    };
    const nameInp = el('input', { class: 'input input-sm', value: f.name, placeholder: 'Trigger name' });
    const folderPicker = createPathPickerInput({ value: f.folder, kind: 'folder', onChange: (v) => { f.folder = v; } });
    const wfSel = el('select', { class: 'select select-sm' }, (state.workflows || []).map((w) => el('option', { value: w, text: w, selected: w === f.workflow })));
    const extInp = el('input', { class: 'input input-sm', value: f.extensions });
    const quietInp = el('input', { class: 'input input-sm', type: 'number', step: '0.5', min: 0, value: f.quiet_seconds });
    const recChk = el('input', { type: 'checkbox', checked: f.recursive });
    const existChk = el('input', { type: 'checkbox', checked: f.process_existing });
    const enChk = el('input', { type: 'checkbox', checked: f.enabled });

    showModal({
      title: trig ? `Edit Trigger — ${trig.name}` : 'New Folder Trigger',
      body: el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Name' }), nameInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Workflow' }), wfSel]),
        el('div', { class: 'field-row', style: { gridColumn: '1 / -1' } }, [el('label', { class: 'field-label', text: 'Watch Folder' }), folderPicker]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Extensions' }), extInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Quiet seconds' }), quietInp]),
        el('label', { class: 'chk' }, [recChk, el('span', { text: 'Include subfolders' })]),
        el('label', { class: 'chk' }, [existChk, el('span', { text: 'Process existing files on start' })]),
        el('label', { class: 'chk' }, [enChk, el('span', { text: 'Enabled' })]),
      ]),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Save Trigger',
          onClick: async () => {
            try {
              const r = await apiPost('/api/tools/autopilot/trigger/save', {
                id: f.id,
                name: nameInp.value,
                folder: folderPicker.input.value,
                workflow: wfSel.value,
                extensions: extInp.value,
                quiet_seconds: Number(quietInp.value || 3),
                recursive: recChk.checked,
                process_existing: existChk.checked,
                enabled: enChk.checked,
              });
              state = r.state;
              closeModal();
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
    });
  }

  function render() {
    container.innerHTML = '';

    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'toolbar', style: { marginBottom: '10px' } }, [
        el('strong', { text: 'Tool Watchers Switchboard' }),
        el('div', { class: 'toolbar-spacer' }),
        el('button', { class: 'btn btn-sm btn-ok', type: 'button', text: '▶ Start all', onClick: async () => { state = await apiPost('/api/tools/autopilot/start-all', {}); render(); } }),
        el('button', { class: 'btn btn-sm btn-danger', type: 'button', text: '■ Stop all', onClick: async () => { state = await apiPost('/api/tools/autopilot/stop-all', {}); render(); } }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⚙ Settings', onClick: () => emit('open_settings', { page: 'auto' }) }),
      ]),
      el('div', { class: 'form-grid' }, (state.tools || []).map((t) =>
        el('div', { class: 'card', style: { padding: '10px' } }, [
          el('div', { class: 'toolbar' }, [
            el('strong', { text: `${t.icon || ''} ${t.title}` }),
            el('div', { class: 'toolbar-spacer' }),
            el('span', { class: `badge ${t.running ? 'ok' : ''}`, text: t.running ? 'Running' : 'Stopped' }),
          ]),
          t.summary ? el('div', { class: 'muted', style: { fontSize: '12px', marginTop: '4px' }, text: t.summary }) : null,
          el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
            el('button', {
              class: `btn btn-xs ${t.running ? 'btn-danger' : 'btn-primary'}`,
              type: 'button',
              text: t.running ? 'Stop' : 'Start',
              onClick: async () => { state = await apiPost(`/api/tools/autopilot/tool/${encodeURIComponent(t.id)}/toggle`, {}); render(); },
            }),
          ]),
        ])
      )),
    ]));

    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'toolbar', style: { marginBottom: '10px' } }, [
        el('strong', { text: `Folder Triggers (${(state.triggers || []).length})` }),
        el('div', { class: 'toolbar-spacer' }),
        state.paused_count
          ? el('button', { class: 'btn btn-sm btn-warn', type: 'button', text: `Resume paused (${state.paused_count})`, onClick: async () => { const r = await apiPost('/api/tools/autopilot/trigger/resume-paused', {}); state = r.state; render(); } })
          : null,
        el('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '+ New trigger', onClick: () => openTriggerDialog(null) }),
      ]),
      !(state.triggers || []).length
        ? el('div', { class: 'muted', text: 'No folder triggers configured yet.' })
        : el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } }, (state.triggers || []).map((tr) =>
            el('div', { class: 'card', style: { padding: '10px' } }, [
              el('div', { class: 'toolbar' }, [
                el('strong', { text: tr.name }),
                el('span', { class: `badge ${tr.state === 'on' ? 'ok' : (tr.state === 'paused' ? 'warn' : '')}`, text: tr.state.toUpperCase() }),
                el('span', { class: 'muted', style: { fontSize: '12px' }, text: `${tr.folder} → ${tr.workflow}` }),
                el('div', { class: 'toolbar-spacer' }),
                el('button', { class: 'btn btn-xs', type: 'button', text: tr.running ? 'Stop' : 'Start', onClick: async () => { try { state = await apiPost(`/api/tools/autopilot/trigger/${encodeURIComponent(tr.id)}/toggle`, {}); render(); } catch (e) { toast(e.message, 'error'); } } }),
                el('button', { class: 'btn btn-xs', type: 'button', text: 'Test', onClick: async () => { try { const r = await apiPost(`/api/tools/autopilot/trigger/${encodeURIComponent(tr.id)}/test`, {}); toast(r.report.summary || 'Test ran', 'ok'); } catch (e) { toast(e.message, 'error'); } } }),
                el('button', {
                  class: 'btn btn-xs',
                  type: 'button',
                  text: `Handled (${tr.handled_count || 0})`,
                  onClick: async () => {
                    const r = await apiGet(`/api/tools/autopilot/trigger/${encodeURIComponent(tr.id)}/handled`);
                    showModal({
                      title: `Files Handled — ${r.name}`,
                      body: el('pre', { class: 'mono', text: (r.files || []).join('\n') || '(none)' }),
                      footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }),
                    });
                  },
                }),
                el('button', { class: 'btn btn-xs', type: 'button', text: 'Edit', onClick: () => openTriggerDialog(tr) }),
                el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: 'Delete', onClick: async () => { state = await apiDelete(`/api/tools/autopilot/trigger/${encodeURIComponent(tr.id)}`); render(); } }),
              ]),
              tr.problem ? el('div', { class: 'badge err', style: { marginTop: '4px' }, text: tr.problem }) : null,
              tr.last ? el('div', { class: 'muted', style: { fontSize: '11.5px', marginTop: '4px' }, text: tr.last }) : null,
            ])
          )),
    ]));
  }

  render();
  return { refresh: async () => { state = await apiGet('/api/tools/autopilot/state'); render(); } };
}

// ========================================================================= 3. History & Undo
async function mountHistory(container) {
  let tab = 'ops'; // 'ops' | 'log'
  let toolFilter = 'all';
  let searchQ = '';
  let data = await apiGet('/api/tools/history/entries');
  let selectedIds = new Set();

  async function reload() {
    data = await apiGet(`/api/tools/history/entries?tool=${encodeURIComponent(toolFilter)}&q=${encodeURIComponent(searchQ)}`);
    render();
  }

  function render() {
    container.innerHTML = '';

    container.appendChild(el('div', { class: 'toolbar' }, [
      el('div', { class: 'seg-tabs' }, [
        el('button', { class: `seg-tab ${tab === 'ops' ? 'active' : ''}`, type: 'button', text: `File operations (${data.count || 0})`, onClick: () => { tab = 'ops'; render(); } }),
        el('button', { class: `seg-tab ${tab === 'log' ? 'active' : ''}`, type: 'button', text: `Activity log (${store.logs.length})`, onClick: () => { tab = 'log'; render(); } }),
      ]),
      el('div', { class: 'toolbar-spacer' }),
      el('span', { class: 'badge info', text: `${data.undoable_count || 0} undoable` }),
    ]));

    if (tab === 'ops') {
      const toolSel = el('select', { class: 'select select-sm', onChange: () => { toolFilter = toolSel.value; reload(); } },
        (data.tools || ['all']).map((t) => el('option', { value: t, text: t, selected: t === toolFilter }))
      );
      const qInp = el('input', { class: 'input input-sm', type: 'search', value: searchQ, placeholder: 'Search files…', style: { maxWidth: '220px' } });
      qInp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { searchQ = qInp.value; reload(); } });

      container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
        el('div', { class: 'toolbar' }, [
          toolSel,
          qInp,
          el('button', { class: 'btn btn-sm', type: 'button', text: 'Undo selected', onClick: async () => { try { await apiPost('/api/tools/history/undo-selected', { ids: Array.from(selectedIds) }); reload(); } catch (e) { toast(e.message, 'error'); } } }),
          el('button', { class: 'btn btn-sm', type: 'button', text: 'Undo last', onClick: async () => { try { const r = await apiPost('/api/tools/history/undo-last', { tool: toolFilter }); toast(r.message, 'ok'); reload(); } catch (e) { toast(e.message, 'error'); } } }),
          el('button', { class: 'btn btn-sm', type: 'button', text: 'Undo last batch', onClick: async () => { try { const r = await apiPost('/api/tools/history/undo-batch', { tool: toolFilter }); toast(`Undid ${r.undone} op(s)`, 'ok'); reload(); } catch (e) { toast(e.message, 'error'); } } }),
          el('button', { class: 'btn btn-sm', type: 'button', text: 'Export CSV', onClick: async () => { const r = await apiPost('/api/tools/history/export', { tool: toolFilter, q: searchQ }); triggerDownload(r.download_url); } }),
        ]),
      ]));

      const grid = createDataGrid({
        searchable: false,
        multiSelect: true,
        rows: data.entries || [],
        rowKey: (e) => e.id,
        selectedKeys: selectedIds,
        columns: [
          { key: 'time_display', label: 'Time', width: '150px' },
          { key: 'tool', label: 'Tool', width: '110px' },
          { key: 'action', label: 'Action', width: '80px' },
          { key: 'src', label: 'From' },
          { key: 'dest', label: 'To' },
          { key: 'undone', label: 'State', width: '90px', render: (e) => el('span', { class: `badge ${e.undone ? '' : (e.can_undo ? 'ok' : 'warn')}`, text: e.undone ? 'Undone' : (e.can_undo ? 'Can undo' : 'Locked') }) },
        ],
        onSelect: (_r, keys) => { selectedIds = new Set(keys); },
        getContextMenu: (e) => [
          { label: 'Show in folder', action: () => apiPost('/api/tools/history/reveal', { id: e.id }) },
          e.can_undo ? { label: 'Undo this operation', action: async () => { await apiPost('/api/tools/history/undo-selected', { ids: [e.id] }); reload(); } } : null,
        ].filter(Boolean),
      });
      container.appendChild(el('div', { style: { flex: 1, minHeight: '260px', display: 'flex', flexDirection: 'column' } }, grid));
    } else {
      const logs = [...(store.logs || [])].reverse();
      container.appendChild(el('div', { class: 'card log-list', style: { flex: 1, overflowY: 'auto' } },
        logs.map((l) => el('div', { class: `log-row ${l.level || ''}` }, [
          el('span', { class: 'muted', text: l.stamp || '' }),
          l.tool ? el('span', { class: 'badge', text: l.tool }) : null,
          el('span', { text: l.message || '' }),
        ]))
      ));
    }
  }

  render();
  return { refresh: reload };
}
