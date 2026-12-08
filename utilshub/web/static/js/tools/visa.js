// Visa Tracker: Urgency KPIs, 9 filter chips, group filter, configurable columns, sortable grid,
// Slide-over Candidate Dossier Drawer, PersonDialog, PagePicker Studio, VisaPdfImport Studio, SheetImport, TemplateDialog, Exports, Backup/Restore, Undo/Redo.

import { el, apiGet, apiPost, apiPut, apiDelete, copyText, openExternalUrl, triggerDownload } from '../api.js';
import { showModal, closeModal, confirmDialog, promptDialog, toast, openDetailDrawer, closeDetailDrawer } from '../modal.js';
import { createDataGrid } from '../components/datagrid.js';
import { createPageViewer } from '../components/viewer.js';
import { attachAutocomplete } from '../components/autocomplete.js';
import { pickFiles, pickSave, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountVisaTracker(container, { selectId = '' } = {}) {
  let filterKey = '';
  let groupFilter = '';
  let nationalityFilter = '';
  let searchQuery = '';
  let state = await fetchState(selectId);

  async function fetchState(selId = '') {
    const qs = new URLSearchParams();
    if (filterKey) { qs.set('filter', filterKey); qs.set('save_filter', '1'); }
    if (groupFilter) qs.set('group', groupFilter);
    if (nationalityFilter) qs.set('nationality', nationalityFilter);
    if (searchQuery) qs.set('q', searchQuery);
    if (selId) qs.set('select_id', selId);
    return await apiGet(`/api/tools/visa/state?${qs.toString()}`);
  }

  async function reload(selId = '') {
    state = await fetchState(selId);
    render();
  }

  function openPersonDialog(person = null) {
    const isEdit = Boolean(person);
    const f = {
      name: person?.name || '',
      passport_no: person?.passport_no || '',
      passport_expiry: person?.passport_expiry || '',
      nationality: person?.nationality || '',
      phone: person?.phone || '',
      email: person?.email || '',
      position: person?.position || '',
      group: person?.group || '',
      visa_no: person?.visa_no || '',
      visa_type: person?.visa_type || '',
      visa_issue: person?.visa_issue || '',
      visa_days: person?.visa_days ? String(person.visa_days) : '',
      visa_deadline: person?.visa_deadline || '',
      ticket_status: person?.ticket_status || 'none',
      flight_date: person?.flight_date || '',
      flight_no: person?.flight_no || '',
      notes: person?.notes || '',
      extra: { ...(person?.extra || {}) },
    };
    const inputs = {};
    const field = (key, label, acId = '', type = 'text') => {
      const inp = el('input', { class: 'input input-sm', type, value: f[key] || '' });
      if (acId) attachAutocomplete(inp, acId);
      inputs[key] = inp;
      return el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: label }), inp]);
    };

    const ticketSel = el('select', { class: 'select select-sm' }, (state.ticket_states || []).map(([k, lbl]) =>
      el('option', { value: k, text: lbl, selected: k === f.ticket_status })
    ));
    inputs.ticket_status = ticketSel;

    const visaTypeInp = el('input', { class: 'input input-sm', type: 'text', value: f.visa_type || '', list: 'visa-types-dl' });
    inputs.visa_type = visaTypeInp;
    const dl = el('datalist', { id: 'visa-types-dl' }, (state.visa_types || []).map((t) => el('option', { value: t })));

    const notesTa = el('textarea', { class: 'textarea', rows: 2, text: f.notes || '' });
    inputs.notes = notesTa;

    const extraInputs = {};
    const extraGrid = (state.custom_fields || []).map((lbl) => {
      const inp = el('input', { class: 'input input-sm', type: 'text', value: f.extra[lbl] || '' });
      extraInputs[lbl] = inp;
      return el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: lbl }), inp]);
    });

    const scanUp = el('input', { type: 'file', accept: '.pdf,.png,.jpg,.jpeg,.tif,.tiff,.bmp,.webp', class: 'hidden' });
    const runPassportScan = async (pathOrFile) => {
      try {
        let res;
        if (typeof pathOrFile === 'string') {
          res = await apiPost('/api/tools/visa/person/from-passport', { path: pathOrFile });
        } else {
          const paths = await uploadBrowserFiles([pathOrFile]);
          if (!paths[0]) return;
          res = await apiPost('/api/tools/visa/person/from-passport', { path: paths[0] });
        }
        const fld = res.fields || {};
        for (const k of ['name', 'passport_no', 'nationality', 'passport_expiry']) {
          if (fld[k] && inputs[k]) inputs[k].value = fld[k];
        }
        toast('Filled fields from passport scan', 'ok');
      } catch (err) { toast(err.message, 'error'); }
    };
    scanUp.onchange = () => { if (scanUp.files?.[0]) runPassportScan(scanUp.files[0]); scanUp.value = ''; };

    const body = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '🛂 Fill from passport scan…',
          onClick: async () => {
            const p = await pickFiles({ multiple: false });
            if (p[0]) runPassportScan(p[0]);
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⬆ Upload passport scan', onClick: () => scanUp.click() }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '🌍 Detect nationality…',
          onClick: async () => {
            if (person?.id) {
              try {
                const res = await apiPost('/api/tools/visa/detect-nationality', { ids: [person.id], apply: false, overwrite: true });
                const hit = (res.results || [])[0];
                if (hit?.nationality) {
                  inputs.nationality.value = hit.nationality;
                  toast(`Detected nationality: ${hit.nationality} (${hit.source})`, 'ok');
                  return;
                }
              } catch { /* fall through to file picker */ }
            }
            const p = await pickFiles({ multiple: false });
            if (p[0]) {
              try {
                const res = await apiPost('/api/tools/visa/detect-nationality', { path: p[0] });
                if (res.nationality) {
                  inputs.nationality.value = res.nationality;
                  toast(`Detected nationality: ${res.nationality} (${res.source || 'file'})`, 'ok');
                } else {
                  toast('No nationality could be detected from that file', 'warn');
                }
              } catch (err) { toast(err.message, 'error'); }
            }
          },
        }),
        person ? el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '👤 Candidate info',
          onClick: () => openCandidateInfoModal(inputs.name.value, inputs.passport_no.value, person.id),
        }) : null,
      ]),
      el('div', { class: 'form-grid' }, [
        field('name', 'Full name *', 'visa.name'),
        field('passport_no', 'Passport number', 'visa.passport_no'),
        field('passport_expiry', 'Passport expiry (DD/MM/YYYY)', ''),
        field('nationality', 'Nationality', 'visa.nationality'),
        field('phone', 'Phone', 'visa.phone'),
        field('email', 'Email', 'visa.email'),
        field('position', 'Position', 'visa.position'),
        field('group', 'Group / Batch', 'visa.group'),
        field('visa_no', 'Visa number', ''),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Visa type' }), visaTypeInp, dl]),
        field('visa_issue', 'Visa issue date', ''),
        field('visa_days', 'Entry window (days)', ''),
        field('visa_deadline', 'Fixed last entry date', ''),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Ticket status' }), ticketSel]),
        field('flight_date', 'Flight date', ''),
        field('flight_no', 'Flight number', ''),
        ...extraGrid,
      ]),
      el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Notes' }), notesTa]),
      scanUp,
    ]);

    const savePerson = async (force = false) => {
      const payload = { force };
      for (const [k, inp] of Object.entries(inputs)) payload[k] = inp.value;
      if (Object.keys(extraInputs).length) {
        payload.extra = {};
        for (const [lbl, inp] of Object.entries(extraInputs)) payload.extra[lbl] = inp.value;
      }
      try {
        const res = isEdit
          ? await apiPut(`/api/tools/visa/person/${encodeURIComponent(person.id)}`, payload)
          : await apiPost('/api/tools/visa/person', payload);
        closeModal();
        toast(`Saved ${res.person.name}`, 'ok');
        await reload(res.person.id);
        openDossier(res.person.id);
      } catch (err) {
        if (err.code === 'duplicate_passport') {
          const ok = await confirmDialog('Duplicate Passport', `${err.message}\n\nSave anyway?`, 'Save anyway');
          if (ok) return savePerson(true);
        } else {
          toast(err.message, 'error');
        }
      }
    };

    showModal({
      title: isEdit ? `Edit ${person.name}` : 'Add Person to Visa Tracker',
      size: 'lg',
      body,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', { class: 'btn btn-primary', type: 'button', text: 'Save', onClick: () => savePerson(false) }),
      ],
    });
  }

  async function openCandidateInfoModal(name = '', passportNo = '', pid = '') {
    try {
      const qs = new URLSearchParams();
      if (pid) qs.set('pid', pid);
      if (name) qs.set('name', name);
      if (passportNo) qs.set('passport_no', passportNo);
      const res = await apiGet(`/api/tools/visa/candidate-info?${qs.toString()}`);
      const body = !res.configured
        ? el('p', { class: 'muted', text: 'No candidate spreadsheet is configured in Settings > Visa Tracker.' })
        : !(res.hits || []).length
          ? el('p', { class: 'muted', text: 'No matching candidate rows found in configured sheets.' })
          : el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px' } }, res.hits.map((h) =>
              el('div', { class: 'card', style: { padding: '10px' } }, [
                el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
                  el('strong', { text: h.candidate_name }),
                  el('span', { class: 'badge accent', text: `${h.percent}%` }),
                  el('span', { class: 'muted', text: `${h.source_label} · ${h.sheet} (row ${h.row})` }),
                ]),
                el('table', { class: 'datagrid' }, el('tbody', {}, (h.fields || []).map(([k, v]) =>
                  el('tr', {}, [
                    el('td', { style: { fontWeight: 600, width: '35%', color: 'var(--muted)' }, text: k }),
                    el('td', { text: v }),
                  ])
                ))),
              ])
            ));
      showModal({ title: 'Candidate Sheet Info', size: 'lg', body, footer: el('button', { class: 'btn', type: 'button', text: 'Close', onClick: closeModal }) });
    } catch (err) { toast(err.message, 'error'); }
  }

  function openFollowupDialog(person) {
    const chSel = el('select', { class: 'select select-sm' }, (state.channels || []).map(([k, lbl]) => el('option', { value: k, text: lbl })));
    const outSel = el('select', { class: 'select select-sm' }, (state.outcomes || []).map(([k, lbl]) => el('option', { value: k, text: lbl })));
    const whenInp = el('input', { class: 'input input-sm', type: 'text', placeholder: 'Today (leave blank for now)' });
    const nextInp = el('input', { class: 'input input-sm', type: 'text', placeholder: 'e.g. +3 or 15/11/2026' });
    const noteTa = el('textarea', { class: 'textarea', rows: 3, placeholder: 'Summary of call/message…' });

    showModal({
      title: `Log follow-up — ${person.name}`,
      body: el('div', { class: 'form-grid' }, [
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Channel' }), chSel]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Outcome' }), outSel]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'When' }), whenInp]),
        el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Next reminder' }), nextInp]),
        el('div', { class: 'field-row', style: { gridColumn: '1 / -1' } }, [el('label', { class: 'field-label', text: 'Note' }), noteTa]),
      ]),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Save Follow-up',
          onClick: async () => {
            try {
              await apiPost('/api/tools/visa/followup', {
                ids: [person.id],
                channel: chSel.value,
                outcome: outSel.value,
                when: whenInp.value,
                next_followup: nextInp.value,
                note: noteTa.value,
              });
              closeModal();
              toast('Follow-up logged', 'ok');
              await reload(person.id);
              openDossier(person.id);
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
    });
  }

  async function openPagePickerStudio(person, kind = 'visa') {
    const fileUp = el('input', { type: 'file', class: 'hidden' });
    const pickAndInspect = async (pathOrFile) => {
      try {
        let info;
        if (typeof pathOrFile === 'string') {
          info = await apiPost('/api/tools/visa/attach/inspect', { path: pathOrFile, pid: person.id, kind });
        } else {
          const paths = await uploadBrowserFiles([pathOrFile]);
          if (!paths[0]) return;
          info = await apiPost('/api/tools/visa/attach/inspect', { path: paths[0], pid: person.id, kind });
        }
        renderPickerModal(info);
      } catch (err) { toast(err.message, 'error'); }
    };

    function renderPickerModal(info) {
      const selectedPages = new Set([info.best_page || 0]);
      const rotations = {};
      const viewer = createPageViewer({
        showTextTab: true,
        showThumbs: false,
        allowRotate: true,
        onRotate: (pg, rot) => { rotations[pg] = rot; },
      });
      const firstPage = (info.pages || [])[info.best_page || 0] || {};
      const dateIssueInp = el('input', { class: 'input input-sm', value: firstPage.dates?.issue || '', placeholder: 'Issue date' });
      const dateExpInp = el('input', { class: 'input input-sm', value: firstPage.dates?.expiry || '', placeholder: 'Expiry date' });
      const dateFlightInp = el('input', { class: 'input input-sm', value: firstPage.dates?.flight || '', placeholder: 'Flight date' });
      const natInp = el('input', { class: 'input input-sm', value: firstPage.nationality || '', placeholder: 'Detected nationality' });
      const applyDatesChk = el('input', { type: 'checkbox', checked: true });

      const thumbsWrap = el('div', { class: 'light-table', style: { maxHeight: '420px' } });
      const drawThumbs = () => {
        thumbsWrap.innerHTML = '';
        for (const pg of info.pages || []) {
          const isSel = selectedPages.has(pg.page);
          const tile = el('div', {
            class: `thumb-tile ${isSel ? 'selected' : ''}`,
            onClick: () => {
              if (selectedPages.has(pg.page)) {
                if (selectedPages.size > 1) selectedPages.delete(pg.page);
              } else {
                selectedPages.add(pg.page);
              }
              drawThumbs();
              viewer.load(info.source, { page: pg.page, rotations });
              if (pg.dates?.issue) dateIssueInp.value = pg.dates.issue;
              if (pg.dates?.expiry) dateExpInp.value = pg.dates.expiry;
              if (pg.dates?.flight) dateFlightInp.value = pg.dates.flight;
              if (pg.nationality) natInp.value = pg.nationality;
            },
          }, [
            el('div', { class: 'toolbar' }, [
              el('strong', { text: pg.label }),
              pg.likely ? el('span', { class: 'badge accent', text: '★ Likely' }) : null,
            ]),
            pg.reasons?.length ? el('div', { class: 'muted', style: { fontSize: '11px' }, text: pg.reasons.join(', ') }) : null,
            pg.text_snippet ? el('div', { class: 'muted', style: { fontSize: '11px', maxHeight: '46px', overflow: 'hidden' }, text: pg.text_snippet }) : null,
          ]);
          thumbsWrap.appendChild(tile);
        }
      };
      drawThumbs();
      viewer.load(info.source, { page: info.best_page || 0, rotations });

      showModal({
        title: `Attach ${kind.toUpperCase()} — ${person.name} (${info.name})`,
        size: 'xxl',
        body: el('div', { class: 'split-layout' }, [
          el('div', { class: 'split-col' }, [
            thumbsWrap,
            el('div', { class: 'card' }, [
              el('label', { class: 'chk', style: { marginBottom: '6px' } }, [applyDatesChk, el('span', { text: 'Apply extracted dates to person record' })]),
              el('div', { class: 'form-grid' }, [
                kind === 'visa' ? el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Issue' }), dateIssueInp]) : null,
                kind === 'visa' ? el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Expiry' }), dateExpInp]) : null,
                kind === 'ticket' ? el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Flight date' }), dateFlightInp]) : null,
                (kind === 'visa' || kind === 'passport') ? el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Nationality' }), natInp]) : null,
              ]),
            ]),
          ]),
          el('div', { class: 'split-col' }, viewer),
        ]),
        footer: [
          el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
          el('button', {
            class: 'btn btn-primary',
            type: 'button',
            text: 'Attach selected page(s)',
            onClick: async () => {
              try {
                await apiPost('/api/tools/visa/attach/extract', {
                  pid: person.id,
                  kind,
                  source: info.source,
                  pages: Array.from(selectedPages).sort((a, b) => a - b),
                  rotations,
                  apply_dates: applyDatesChk.checked,
                  dates: { issue: dateIssueInp.value, expiry: dateExpInp.value, flight: dateFlightInp.value },
                  nationality: natInp.value,
                });
                closeModal();
                toast(`Attached ${kind} document`, 'ok');
                await reload(person.id);
                openDossier(person.id);
              } catch (err) { toast(err.message, 'error'); }
            },
          }),
        ],
      });
    }

    const picked = await pickFiles({ title: `Choose ${kind} file`, multiple: false });
    if (picked[0]) {
      pickAndInspect(picked[0]);
    } else {
      fileUp.onchange = () => { if (fileUp.files?.[0]) pickAndInspect(fileUp.files[0]); };
    }
  }

  async function openVisaPdfImportStudio() {
    const picked = await pickFiles({ title: 'Select Multi-Visa PDF', multiple: false, filetypes: [['PDF', '*.pdf']] });
    if (!picked[0]) return;
    let scan;
    try {
      toast('Scanning Visa PDF…', 'info');
      scan = await apiPost('/api/tools/visa/visa-pdf/scan', { path: picked[0] });
    } catch (err) { toast(err.message, 'error'); return; }

    const items = scan.items || [];
    const attachChk = el('input', { type: 'checkbox', checked: true });
    const batchGrpInp = el('input', { class: 'input input-sm', placeholder: 'Batch group (optional)' });

    const rowsEl = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px', maxHeight: '55vh', overflowY: 'auto' } });
    for (const it of items) {
      const selChk = el('input', { type: 'checkbox', checked: Boolean(it.selected), onChange: () => { it.selected = selChk.checked; } });
      const nameInp = el('input', { class: 'input input-sm', value: it.fields.name || '', onInput: () => { it.fields.name = nameInp.value; } });
      const ppInp = el('input', { class: 'input input-sm', value: it.fields.passport_no || '', onInput: () => { it.fields.passport_no = ppInp.value; } });
      const natInp = el('input', { class: 'input input-sm', value: it.fields.nationality || '', onInput: () => { it.fields.nationality = natInp.value; } });
      const issueInp = el('input', { class: 'input input-sm', value: it.fields.visa_issue || '', onInput: () => { it.fields.visa_issue = issueInp.value; } });
      const dlInp = el('input', { class: 'input input-sm', value: it.fields.visa_deadline || '', onInput: () => { it.fields.visa_deadline = dlInp.value; } });
      const phoneInp = el('input', { class: 'input input-sm', value: it.fields.phone || '', onInput: () => { it.fields.phone = phoneInp.value; } });
      rowsEl.appendChild(el('div', { class: 'card', style: { padding: '8px 10px' } }, [
        el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
          el('label', { class: 'chk' }, [selChk, el('strong', { text: `Page ${it.page + 1}` })]),
          el('span', { class: `badge ${it.is_visa ? 'ok' : 'muted'}`, text: it.is_visa ? 'Visa detected' : 'Other page' }),
          el('span', { class: 'badge info', text: `Sheet: ${it.match_state}` }),
          it.existing_id ? el('span', { class: 'badge warn', text: 'Already in tracker (will update)' }) : null,
        ]),
        el('div', { class: 'form-grid' }, [
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Name' }), nameInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Passport #' }), ppInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Nationality' }), natInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Issue' }), issueInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Deadline' }), dlInp]),
          el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: 'Phone' }), phoneInp]),
        ]),
      ]));
    }

    showModal({
      title: `Import Visas from PDF — ${scan.name} (${scan.visas_count}/${scan.pages_count} visa pages)`,
      size: 'xxl',
      body: el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px' } }, [
        el('div', { class: 'toolbar' }, [
          el('label', { class: 'chk' }, [attachChk, el('span', { text: 'Attach each visa page to its person' })]),
          el('div', { style: { width: '220px' } }, batchGrpInp),
          scan.sheet_label ? el('span', { class: 'muted', text: `Sheet: ${scan.sheet_label}` }) : null,
        ]),
        rowsEl,
      ]),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Import Selected Visas',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/visa/visa-pdf/import', {
                source: scan.source,
                items,
                attach_pages: attachChk.checked,
                batch_group: batchGrpInp.value,
              });
              closeModal();
              toast(res.message, 'ok');
              await reload();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
    });
  }

  async function openSheetImportModal() {
    const picked = await pickFiles({ title: 'Select Spreadsheet to Import', multiple: false });
    if (!picked[0]) return;
    let info = await apiPost('/api/tools/visa/sheet-import/inspect', { path: picked[0] });

    const body = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px' } });
    const sheetSel = el('select', { class: 'select select-sm' });
    const hdrInp = el('input', { class: 'input input-sm', type: 'number', min: 1, max: 50, value: info.header_row, style: { width: '72px' } });
    const modeSel = el('select', { class: 'select select-sm' }, [
      ['skip', 'Skip existing passports/names'],
      ['update', 'Update existing people'],
      ['add', 'Always add as new'],
    ].map(([k, lbl]) => el('option', { value: k, text: lbl })));
    const grpInp = el('input', { class: 'input input-sm', placeholder: 'Override group (optional)' });
    const mapGrid = el('div', { class: 'form-grid' });
    const previewInfo = el('div', { class: 'badge info' });

    const refreshInspect = async () => {
      info = await apiPost('/api/tools/visa/sheet-import/inspect', {
        path: info.path,
        sheet: sheetSel.value || info.sheet,
        header_row: Number(hdrInp.value || 1),
        mapping: info.mapping,
      });
      drawBody();
    };

    function drawBody() {
      sheetSel.innerHTML = '';
      (info.sheets || []).forEach((s) => sheetSel.appendChild(el('option', { value: s, text: s, selected: s === info.sheet })));
      mapGrid.innerHTML = '';
      for (const f of info.import_fields || []) {
        const sel = el('select', { class: 'select select-sm' }, [
          el('option', { value: '', text: '(skip)' }),
          ...(info.headers || []).map((h) => el('option', { value: h, text: h, selected: info.mapping[f.key] === h })),
        ]);
        sel.onchange = () => { info.mapping[f.key] = sel.value; refreshInspect(); };
        mapGrid.appendChild(el('div', { class: 'field-row' }, [el('label', { class: 'field-label', text: f.label }), sel]));
      }
      previewInfo.textContent = `${info.people_count} valid rows detected`;
    }

    sheetSel.onchange = refreshInspect;
    hdrInp.onchange = refreshInspect;
    drawBody();

    body.appendChild(el('div', { class: 'toolbar' }, [
      el('span', { class: 'field-label', text: 'Sheet' }), sheetSel,
      el('span', { class: 'field-label', text: 'Header row' }), hdrInp,
      el('span', { class: 'field-label', text: 'Mode' }), modeSel,
      grpInp,
      previewInfo,
    ]));
    body.appendChild(mapGrid);

    showModal({
      title: `Import People from ${info.name}`,
      size: 'lg',
      body,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Import People',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/visa/sheet-import/run', {
                path: info.path,
                sheet: sheetSel.value,
                header_row: Number(hdrInp.value || 1),
                mapping: info.mapping,
                mode: modeSel.value,
                group: grpInp.value,
              });
              closeModal();
              toast(res.message, 'ok');
              await reload();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
    });
  }

  function openTemplatesDialog() {
    let tpls = JSON.parse(JSON.stringify(state.templates || []));
    const listEl = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px', maxHeight: '55vh', overflowY: 'auto' } });

    function draw() {
      listEl.innerHTML = '';
      tpls.forEach((t, idx) => {
        const nameInp = el('input', { class: 'input input-sm', value: t.name || '', onInput: () => { t.name = nameInp.value; } });
        const autoSel = el('select', { class: 'select select-sm' }, (state.auto_choices || []).map(([k, lbl]) =>
          el('option', { value: k, text: lbl, selected: k === (t.auto || '') })
        ));
        autoSel.onchange = () => { t.auto = autoSel.value; };
        const txtTa = el('textarea', { class: 'textarea', rows: 3, text: t.text || '', onInput: () => { t.text = txtTa.value; } });
        listEl.appendChild(el('div', { class: 'card', style: { padding: '8px' } }, [
          el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
            el('div', { style: { flex: 1 } }, nameInp),
            autoSel,
            el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: 'Delete', onClick: () => { tpls.splice(idx, 1); draw(); } }),
          ]),
          txtTa,
        ]));
      });
    }
    draw();

    showModal({
      title: 'Message Templates',
      size: 'lg',
      body: el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } }, [
        el('div', { class: 'toolbar' }, [
          el('button', { class: 'btn btn-sm', type: 'button', text: '+ New template', onClick: () => { tpls.push({ name: 'New template', auto: '', text: 'Hello {name}, ...' }); draw(); } }),
          el('button', {
            class: 'btn btn-sm',
            type: 'button',
            text: 'Reset defaults',
            onClick: async () => {
              const res = await apiPost('/api/tools/visa/templates/reset', {});
              tpls = res.templates || [];
              state.templates = tpls;
              draw();
            },
          }),
        ]),
        listEl,
      ]),
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Save Templates',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/visa/templates/save', { templates: tpls });
              state.templates = res.templates;
              closeModal();
              toast('Templates saved', 'ok');
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ],
    });
  }

  function openColumnsDialog() {
    const chosen = new Set(state.columns || []);
    const box = el('div', { class: 'form-grid' }, (state.all_columns || []).map((c) => {
      const chk = el('input', {
        type: 'checkbox',
        checked: chosen.has(c.key),
        onChange: () => { if (chk.checked) chosen.add(c.key); else chosen.delete(c.key); },
      });
      return el('label', { class: 'chk' }, [chk, el('span', { text: c.heading || c.key })]);
    }));
    showModal({
      title: 'Visible Table Columns',
      body: box,
      footer: [
        el('button', { class: 'btn', type: 'button', text: 'Cancel', onClick: closeModal }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'Apply',
          onClick: async () => {
            const ordered = (state.all_columns || []).map((c) => c.key).filter((k) => chosen.has(k));
            await apiPost('/api/tools/visa/columns', { columns: ordered });
            closeModal();
            await reload();
          },
        }),
      ],
    });
  }

  function openDossier(pid) {
    const person = (state.people || []).find((p) => p.id === pid);
    if (!person) return;
    let tab = 'details';
    const docViewer = createPageViewer({ showTextTab: true, allowRotate: false });

    const drawerEl = el('div', { style: { display: 'flex', flexDirection: 'column', height: '100%' } });

    async function quickAction(endpoint, body, msg = 'Updated') {
      try {
        await apiPost(endpoint, body);
        toast(msg, 'ok');
        await reload(person.id);
        openDossier(person.id);
      } catch (err) { toast(err.message, 'error'); }
    }

    function drawDossier() {
      drawerEl.innerHTML = '';
      drawerEl.appendChild(el('div', { class: 'drawer-header' }, [
        el('div', {}, [
          el('h2', { text: `${person.level_icon} ${person.name}` }),
          el('div', { class: 'toolbar', style: { gap: '6px', marginTop: '2px' } }, [
            person.nationality ? el('span', { class: 'badge info', text: person.nationality }) : null,
            el('span', { class: 'muted', style: { fontSize: '12px' }, text: `${person.urgency_text} · ${person.deadline_window || ''}` }),
          ]),
        ]),
        el('div', { class: 'drawer-header-actions' }, [
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: '⤢ Popup',
            title: 'Open dossier in a full popup',
            onClick: () => {
              closeDetailDrawer();
              showModal({
                title: `${person.level_icon} ${person.name} — Candidate Dossier`,
                size: 'xxl',
                body: drawerEl,
              });
            },
          }),
          el('button', { class: 'icon-btn modal-close-btn', type: 'button', text: '✕', onClick: closeDetailDrawer }),
        ]),
      ]));

      const body = el('div', { class: 'drawer-body' });

      // Quick actions bar
      body.appendChild(el('div', { class: 'toolbar' }, [
        el('button', { class: 'btn btn-xs btn-ok', type: 'button', text: '📞 Spoke', onClick: () => quickAction('/api/tools/visa/quick-log', { ids: [person.id], channel: 'call', outcome: 'reached' }, 'Logged call: spoke') }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '📵 No answer', onClick: () => quickAction('/api/tools/visa/quick-log', { ids: [person.id], channel: 'call', outcome: 'no_answer' }, 'Logged: no answer') }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '💬 Sent', onClick: () => quickAction('/api/tools/visa/quick-log', { ids: [person.id], channel: 'whatsapp', outcome: 'sent' }, 'Logged: message sent') }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '📝 Log…', onClick: () => openFollowupDialog(person) }),
        el('button', { class: 'btn btn-xs btn-primary', type: 'button', text: '✈ Arrived', onClick: () => quickAction('/api/tools/visa/status', { ids: [person.id], status: 'arrived' }, 'Marked arrived') }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '🎫 Ticket booked', onClick: () => quickAction('/api/tools/visa/ticket', { ids: [person.id], ticket_status: 'booked' }, 'Ticket marked booked') }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '🎫 Ticket sent', onClick: () => quickAction('/api/tools/visa/ticket', { ids: [person.id], ticket_status: 'sent' }, 'Ticket marked sent') }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '💤 Snooze 3d', onClick: () => quickAction('/api/tools/visa/snooze', { ids: [person.id], days: 3 }, 'Snoozed 3 days') }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '📅 Snooze date…',
          onClick: async () => {
            const d = await promptDialog('Snooze Until', 'Enter date (DD/MM/YYYY or +N days):', '+7');
            if (d !== null) quickAction('/api/tools/visa/snooze', { ids: [person.id], date: d }, 'Snoozed');
          },
        }),
        person.status !== 'active'
          ? el('button', { class: 'btn btn-xs', type: 'button', text: '↺ Reopen', onClick: () => quickAction('/api/tools/visa/status', { ids: [person.id], status: 'active' }, 'Reopened') })
          : null,
        el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: 'Cancelled', onClick: () => quickAction('/api/tools/visa/status', { ids: [person.id], status: 'cancelled' }, 'Marked cancelled') }),
        el('button', { class: 'btn btn-xs btn-danger', type: 'button', text: 'Visa missed', onClick: () => quickAction('/api/tools/visa/status', { ids: [person.id], status: 'expired' }, 'Marked visa missed') }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '✎ Edit', onClick: () => openPersonDialog(person) }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '👤 Info', onClick: () => openCandidateInfoModal(person.name, person.passport_no, person.id) }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '🌍 Detect nationality',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/visa/detect-nationality', { ids: [person.id], overwrite: true, apply: true });
              const hit = (res.results || [])[0];
              if (hit?.nationality) {
                toast(`Detected nationality: ${hit.nationality} (${hit.source})`, 'ok');
                await reload(person.id);
                openDossier(person.id);
              } else {
                toast('No nationality could be detected for this person', 'warn');
              }
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
      ]));

      // Issues & Todo Callouts
      if (person.issues?.length || person.todo?.length) {
        body.appendChild(el('div', { class: 'card', style: { padding: '8px 10px', background: 'var(--surface2)' } }, [
          ...(person.todo || []).map((t) => el('div', { style: { fontWeight: 600 }, text: `• To do: ${t}` })),
          ...(person.issues || []).map((iss) => el('div', { class: `badge ${iss.level === 'critical' ? 'err' : 'warn'}`, style: { marginTop: '4px' }, text: iss.text })),
        ]));
      }

      // Tabs: Details, Follow-ups, Documents
      body.appendChild(el('div', { class: 'seg-tabs' }, [
        ['details', 'Details'],
        ['followups', `Follow-ups & Messages (${person.followups?.length || 0})`],
        ['docs', `Documents (${person.docs?.length || 0})`],
      ].map(([id, lbl]) =>
        el('button', { class: `seg-tab ${tab === id ? 'active' : ''}`, type: 'button', text: lbl, onClick: () => { tab = id; drawDossier(); } })
      )));

      if (tab === 'details') {
        const pairs = [
          ['Passport #', person.passport_no],
          ['Passport expiry', person.passport_expiry_fmt],
          ['Nationality', person.nationality],
          ['Phone', person.phone],
          ['Email', person.email],
          ['Position', person.position],
          ['Group', person.group],
          ['Visa #', person.visa_no],
          ['Visa type', person.visa_type],
          ['Visa issued', person.visa_issue_fmt],
          ['Deadline', person.deadline_fmt],
          ['Ticket', person.ticket_label],
          ['Flight', `${person.flight_no || ''} ${person.flight_date_fmt || ''}`.trim()],
          ['Status', person.status_label],
          ['Next due', person.next_due_text],
          ...Object.entries(person.extra || {}),
          ['Notes', person.notes],
        ].filter(([, v]) => String(v || '').trim());
        body.appendChild(el('table', { class: 'datagrid' }, el('tbody', {}, pairs.map(([k, v]) =>
          el('tr', {}, [
            el('td', { style: { fontWeight: 600, width: '36%', color: 'var(--muted)' }, text: k }),
            el('td', { text: String(v) }),
          ])
        ))));
      } else if (tab === 'followups') {
        const tplSel = el('select', { class: 'select select-sm' }, (state.templates || []).map((t) => el('option', { value: t.name, text: t.name })));
        const msgTa = el('textarea', { class: 'textarea', rows: 4 });
        const renderMsg = async () => {
          try {
            const res = await apiPost('/api/tools/visa/message/render', { pid: person.id, template_name: tplSel.value });
            msgTa.value = res.text || '';
          } catch { /* ignore */ }
        };
        tplSel.onchange = renderMsg;
        renderMsg();

        body.appendChild(el('div', { class: 'card', style: { padding: '10px' } }, [
          el('div', { class: 'toolbar', style: { marginBottom: '6px' } }, [
            el('strong', { style: { fontSize: '12.5px' }, text: 'Message composer' }),
            el('div', { style: { flex: 1 } }, tplSel),
            el('button', { class: 'btn btn-xs', type: 'button', text: 'Templates…', onClick: openTemplatesDialog }),
          ]),
          msgTa,
          el('div', { class: 'toolbar', style: { marginTop: '6px' } }, [
            el('button', {
              class: 'btn btn-xs btn-primary',
              type: 'button',
              text: '💬 WhatsApp',
              onClick: async () => {
                try {
                  const res = await apiPost('/api/tools/visa/message/wa-url', { pid: person.id, text: msgTa.value, template_name: tplSel.value, log_sent: true });
                  openExternalUrl(res.url);
                  await reload(person.id);
                  openDossier(person.id);
                } catch (err) { toast(err.message, 'error'); }
              },
            }),
            el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: '✉ Email',
              onClick: async () => {
                try {
                  const res = await apiPost('/api/tools/visa/message/mailto', { pid: person.id, text: msgTa.value, template_name: tplSel.value, log_sent: true });
                  openExternalUrl(res.url);
                  await reload(person.id);
                  openDossier(person.id);
                } catch (err) { toast(err.message, 'error'); }
              },
            }),
            el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: '📋 Copy',
              onClick: async () => { await copyText(msgTa.value); toast('Message copied', 'ok'); },
            }),
          ]),
        ]));

        // Proof log
        body.appendChild(el('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' } }, (person.followups || []).map((f) =>
          el('div', { class: 'card', style: { padding: '8px' } }, [
            el('div', { class: 'toolbar' }, [
              el('strong', { style: { fontSize: '12px' }, text: `${f.when_fmt} · ${f.channel_label}` }),
              f.outcome_label ? el('span', { class: 'badge', text: f.outcome_label }) : null,
              el('div', { class: 'toolbar-spacer' }),
              el('button', {
                class: 'btn btn-xs btn-danger',
                type: 'button',
                text: '✕',
                onClick: async () => {
                  await apiDelete(`/api/tools/visa/followup/${encodeURIComponent(person.id)}/${encodeURIComponent(f.id)}`);
                  await reload(person.id);
                  openDossier(person.id);
                },
              }),
            ]),
            f.note ? el('div', { style: { marginTop: '4px', fontSize: '12.5px' }, text: f.note }) : null,
          ])
        )));
      } else {
        body.appendChild(el('div', { class: 'toolbar' }, [
          el('button', { class: 'btn btn-xs btn-primary', type: 'button', text: '+ Attach Visa…', onClick: () => openPagePickerStudio(person, 'visa') }),
          el('button', { class: 'btn btn-xs', type: 'button', text: '+ Attach Ticket…', onClick: () => openPagePickerStudio(person, 'ticket') }),
          el('button', { class: 'btn btn-xs', type: 'button', text: '+ Attach Other…', onClick: () => openPagePickerStudio(person, 'other') }),
        ]));
        for (const d of person.docs || []) {
          body.appendChild(el('div', { class: 'card', style: { padding: '8px' } }, [
            el('div', { class: 'toolbar' }, [
              el('strong', { text: `${d.kind_label}: ${d.name || d.file}` }),
              el('div', { class: 'toolbar-spacer' }),
              el('button', { class: 'btn btn-xs', type: 'button', text: 'Preview', onClick: () => { if (d.exists) docViewer.load(d.path); } }),
              el('button', { class: 'btn btn-xs', type: 'button', text: 'Open', onClick: () => apiPost('/api/fs/open', { path: d.path }) }),
              el('button', { class: 'btn btn-xs', type: 'button', text: 'Reveal', onClick: () => apiPost('/api/fs/reveal', { path: d.path }) }),
              el('button', {
                class: 'btn btn-xs btn-danger',
                type: 'button',
                text: 'Remove',
                onClick: async () => {
                  await apiDelete(`/api/tools/visa/doc/${encodeURIComponent(person.id)}/${encodeURIComponent(d.id)}`);
                  await reload(person.id);
                  openDossier(person.id);
                },
              }),
            ]),
          ]));
        }
        if (person.docs?.length) {
          body.appendChild(docViewer);
          const first = person.docs.find((x) => x.exists);
          if (first) docViewer.load(first.path);
        }
      }

      drawerEl.appendChild(body);
    }

    drawDossier();
    openDetailDrawer(drawerEl);
  }

  function render() {
    container.innerHTML = '';
    const sum = state.summary || {};

    // 1. Urgency KPI header
    container.appendChild(el('div', { class: 'kpi-strip' }, [
      el('div', { class: 'kpi-card' }, [el('div', { class: 'kpi-value', text: String(sum.active || 0) }), el('div', { class: 'kpi-label', text: 'Waiting to arrive' })]),
      el('div', { class: 'kpi-card' }, [el('div', { class: 'kpi-value', style: { color: 'var(--warn)' }, text: String(sum.todo || 0) }), el('div', { class: 'kpi-label', text: 'To contact today' })]),
      el('div', { class: 'kpi-card' }, [el('div', { class: 'kpi-value', style: { color: 'var(--err)' }, text: String(sum.critical || 0) }), el('div', { class: 'kpi-label', text: 'Critical / Overdue' })]),
      el('div', { class: 'kpi-card' }, [el('div', { class: 'kpi-value', text: String(sum.total || 0) }), el('div', { class: 'kpi-label', text: 'Total records' })]),
    ]));

    // 2. Action Toolbar
    const grpSel = el('select', {
      class: 'select select-sm',
      style: { maxWidth: '170px' },
      onChange: () => { groupFilter = grpSel.value; reload(); },
    }, (state.groups || []).map((g) => el('option', { value: g, text: g, selected: g === state.group })));

    const natSel = el('select', {
      class: 'select select-sm',
      style: { maxWidth: '170px' },
      title: 'Filter by nationality',
      onChange: () => { nationalityFilter = natSel.value; reload(); },
    }, (state.nationalities || []).map((n) => el('option', { value: n, text: n, selected: n === state.nationality })));

    const qInp = el('input', {
      class: 'input input-sm',
      type: 'search',
      value: searchQuery,
      placeholder: 'Search name, passport, nationality, phone…',
      style: { maxWidth: '240px' },
    });
    qInp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { searchQuery = qInp.value; reload(); } });
    qInp.addEventListener('search', () => { searchQuery = qInp.value; reload(); });

    container.appendChild(el('div', { class: 'card', style: { padding: '8px 12px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '+ Add person', onClick: () => openPersonDialog(null) }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '📄 Import Visa PDF…', onClick: openVisaPdfImportStudio }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '📊 Import Sheet…', onClick: openSheetImportModal }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '💬 Templates', onClick: openTemplatesDialog }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Columns', onClick: openColumnsDialog }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '🌍 Detect nationalities',
          title: 'Detect missing nationalities from stored docs, candidate sheets, or notes',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/visa/detect-nationality', { missing_only: true, apply: true });
              toast(
                res.updated
                  ? `Detected nationality for ${res.updated} of ${res.checked} people`
                  : `Checked ${res.checked} people — no new nationalities found`,
                res.updated ? 'ok' : 'info',
              );
              if (res.updated) await reload();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          disabled: !state.can_undo,
          text: '↶ Undo',
          onClick: async () => { await apiPost('/api/tools/visa/undo', {}); reload(); },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          disabled: !state.can_redo,
          text: '↷ Redo',
          onClick: async () => { await apiPost('/api/tools/visa/redo', {}); reload(); },
        }),
        el('div', { class: 'toolbar-spacer' }),
        natSel,
        grpSel,
        qInp,
      ]),
      el('div', { class: 'toolbar', style: { marginTop: '6px' } }, [
        el('div', { class: 'chip-bar' }, (state.chips || []).map((c) =>
          el('button', {
            class: `chip ${c.id === state.filter ? 'active' : ''}`,
            type: 'button',
            text: `${c.label} (${c.count})`,
            onClick: () => { filterKey = c.id; reload(); },
          })
        )),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Export XLSX',
          onClick: async () => { const r = await apiPost('/api/tools/visa/export/people', { format: 'xlsx' }); triggerDownload(r.download_url); },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Export CSV',
          onClick: async () => { const r = await apiPost('/api/tools/visa/export/people', { format: 'csv' }); triggerDownload(r.download_url); },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Follow-ups XLSX',
          onClick: async () => { const r = await apiPost('/api/tools/visa/export/followups', {}); triggerDownload(r.download_url); },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Calendar .ics',
          onClick: async () => { const r = await apiPost('/api/tools/visa/export/ics', {}); triggerDownload(r.download_url); },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Copy Summary',
          onClick: async () => { const r = await apiGet('/api/tools/visa/export/summary'); await copyText(r.summary); toast('Copied email summary', 'ok'); },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Backup',
          onClick: async () => { const r = await apiPost('/api/tools/visa/backup', {}); toast('Backup created', 'ok'); triggerDownload(r.download_url); },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: 'Restore…',
          onClick: async () => {
            const p = await pickFiles({ multiple: false });
            if (p[0]) {
              const r = await apiPost('/api/tools/visa/restore', { path: p[0] });
              toast(`Restored ${r.restored} people`, 'ok');
              reload();
            }
          },
        }),
      ]),
    ]));

    // 3. People Grid
    const colMap = Object.fromEntries((state.all_columns || []).map((c) => [c.key, c]));
    const gridCols = (state.columns || []).map((ck) => ({
      key: ck,
      label: colMap[ck]?.heading || ck,
      value: (r) => r.row?.[ck] ?? '',
    }));

    const grid = createDataGrid({
      searchable: false,
      rows: state.people || [],
      rowKey: (r) => r.id,
      selectedKeys: new Set(state.selected_id ? [state.selected_id] : []),
      columns: gridCols,
      emptyText: 'No people match this filter.',
      onSelect: (r) => openDossier(r.id),
      onDoubleClick: (r) => openPersonDialog(r),
      getContextMenu: (r) => [
        { label: 'Open Dossier', action: () => openDossier(r.id) },
        { label: 'Edit Person…', action: () => openPersonDialog(r) },
        { label: 'Log Follow-up…', action: () => openFollowupDialog(r) },
        {
          label: '🌍 Detect nationality',
          action: async () => {
            try {
              const res = await apiPost('/api/tools/visa/detect-nationality', { ids: [r.id], overwrite: true, apply: true });
              const hit = (res.results || [])[0];
              if (hit?.nationality) {
                toast(`${r.name}: ${hit.nationality} (${hit.source})`, 'ok');
                await reload(r.id);
              } else {
                toast('No nationality could be detected', 'warn');
              }
            } catch (err) { toast(err.message, 'error'); }
          },
        },
        { separator: true },
        {
          label: 'Delete Person',
          action: async () => {
            if (await confirmDialog('Delete Person', `Delete ${r.name}?`, 'Delete', true)) {
              await apiDelete('/api/tools/visa/people', { ids: [r.id] });
              closeDetailDrawer();
              reload();
            }
          },
        },
      ],
    });
    container.appendChild(el('div', { style: { flex: 1, minHeight: '280px', display: 'flex', flexDirection: 'column' } }, grid));
  }

  render();
  if (selectId) openDossier(selectId);

  const onKeyDown = async (ev) => {
    if (!container.isConnected) {
      document.removeEventListener('keydown', onKeyDown);
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'z' && !['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName)) {
      ev.preventDefault();
      await apiPost('/api/tools/visa/undo', {});
      reload();
    } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'y' && !['INPUT', 'TEXTAREA'].includes(document.activeElement?.tagName)) {
      ev.preventDefault();
      await apiPost('/api/tools/visa/redo', {});
      reload();
    }
  };
  document.addEventListener('keydown', onKeyDown);

  return {
    refresh: () => reload(),
  };
}
