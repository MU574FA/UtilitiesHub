// Candidate Lookup: Spotlight search hero, collapsible sources drawer, matching table, 360° Candidate Profile, side PageViewer, bundle export.

import { el, apiGet, apiPost, copyText, openExternalUrl, triggerDownload } from '../api.js';
import { toast } from '../modal.js';
import { emit } from '../state.js';
import { createDataGrid } from '../components/datagrid.js';
import { createPageViewer } from '../components/viewer.js';
import { attachAutocomplete } from '../components/autocomplete.js';
import { createPathPickerInput } from '../components/dropzone.js';

export async function mountCandidateLookup(container) {
  let sourcesData = null;
  let profile = null;
  let activeTab = 'info';
  let sourcesOpen = false;
  let selectedCv = 0;
  let selectedPkg = 0;
  let selectedBadge = 0;

  const viewer = createPageViewer({ showTextTab: true, allowRotate: false });

  async function loadInitial() {
    const res = await apiGet('/api/tools/candidate_lookup/sources');
    sourcesData = res.sources;
    profile = res.profile;
    render();
  }

  async function doSearch(queryText) {
    const q = (queryText ?? '').trim();
    if (!q) {
      toast('Enter a name, phone, email, passport, or badge number.', 'warn');
      return;
    }
    try {
      const res = await apiPost('/api/tools/candidate_lookup/search', {
        query: q,
        all_tabs: sourcesData?.search_all_tabs,
      });
      profile = res.profile;
      sourcesData = res.sources;
      selectedCv = 0; selectedPkg = 0; selectedBadge = 0;
      render();
    } catch (err) { toast(err.message, 'error'); }
  }

  function previewBest() {
    if (profile?.best_preview?.path && profile.best_preview.exists) {
      viewer.load(profile.best_preview.path);
    } else {
      viewer.load('');
    }
  }

  function renderFileMatches(list, kind, selIdx, onSelectIdx) {
    if (!list.length) return el('div', { class: 'muted', style: { padding: '16px' }, text: `No matching ${kind} files found.` });
    return el('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' } }, list.map((m, idx) =>
      el('div', {
        class: 'card',
        style: {
          padding: '10px',
          borderColor: idx === selIdx ? 'var(--accent)' : undefined,
          background: idx === selIdx ? 'var(--accent-soft)' : undefined,
          cursor: 'pointer',
        },
        onClick: () => {
          onSelectIdx(idx);
          if (m.exists) viewer.load(m.path);
        },
      }, [
        el('div', { class: 'toolbar' }, [
          el('strong', { text: m.name }),
          el('span', { class: 'badge accent', text: `${m.percent}%` }),
          el('div', { class: 'toolbar-spacer' }),
          el('span', { class: 'muted', style: { fontSize: '12px' }, text: `${m.folder} · ${m.size_human}` }),
        ]),
        el('div', { class: 'toolbar', style: { marginTop: '6px' } }, [
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Preview',
            onClick: (ev) => { ev.stopPropagation(); if (m.exists) viewer.load(m.path); },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Open',
            onClick: async (ev) => { ev.stopPropagation(); await apiPost('/api/fs/open', { path: m.path }); },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Reveal',
            onClick: async (ev) => { ev.stopPropagation(); await apiPost('/api/fs/reveal', { path: m.path }); },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: '→ DocPacker',
            onClick: async (ev) => {
              ev.stopPropagation();
              await apiPost('/api/tools/send-to', { tool_id: 'docpacker', paths: [m.path] });
            },
          }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: '→ PDF Desk',
            onClick: async (ev) => {
              ev.stopPropagation();
              await apiPost('/api/tools/send-to', { tool_id: 'pdf_desk', paths: [m.path] });
            },
          }),
          kind === 'badge'
            ? el('button', {
                class: 'btn btn-xs',
                type: 'button',
                text: '→ Badge Extractor',
                onClick: async (ev) => {
                  ev.stopPropagation();
                  await apiPost('/api/tools/send-to', { tool_id: 'badge_extractor', paths: [m.path] });
                },
              })
            : null,
        ]),
      ])
    ));
  }

  function render() {
    container.innerHTML = '';

    // 1. Spotlight Search Hero
    const qInput = el('input', {
      class: 'input',
      type: 'search',
      value: profile?.query || '',
      placeholder: 'Search candidate by name, phone, email, passport #, or badge #…',
      style: { flex: 1 },
    });
    attachAutocomplete(qInput, 'candidate_lookup.query');
    qInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(qInput.value); });

    const allTabsChk = el('input', {
      type: 'checkbox',
      checked: Boolean(sourcesData?.search_all_tabs),
      onChange: async () => {
        sourcesData.search_all_tabs = allTabsChk.checked;
        await apiPost('/api/settings/set', { key: 'candidate_lookup.search_all_tabs', value: allTabsChk.checked });
      },
    });

    const recentSel = el('select', {
      class: 'select select-sm',
      style: { maxWidth: '180px' },
      onChange: () => { if (recentSel.value) { qInput.value = recentSel.value; doSearch(recentSel.value); } },
    }, [
      el('option', { value: '', text: 'Recent searches…' }),
      ...(sourcesData?.recent_queries || []).map((q) => el('option', { value: q, text: q })),
    ]);

    container.appendChild(el('div', { class: 'card' }, [
      el('div', { class: 'toolbar' }, [
        qInput,
        el('button', { class: 'btn btn-primary', type: 'button', text: '🔍 Lookup', onClick: () => doSearch(qInput.value) }),
        recentSel,
        el('label', { class: 'chk' }, [allTabsChk, el('span', { text: 'All tabs' })]),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '↻ Refresh',
          onClick: async () => {
            const res = await apiPost('/api/tools/candidate_lookup/refresh', { query: qInput.value });
            sourcesData = res.sources; profile = res.profile;
            render();
            toast('Caches refreshed', 'ok');
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: sourcesOpen ? '▲ Hide Sources' : '▼ Paths & Sources',
          onClick: () => { sourcesOpen = !sourcesOpen; render(); },
        }),
      ]),
      sourcesOpen ? renderSourcesDrawer() : null,
    ]));

    if (!profile || !profile.has_profile) {
      container.appendChild(el('div', { class: 'card', style: { textAlign: 'center', padding: '36px' } }, [
        el('div', { style: { fontSize: '36px', marginBottom: '8px' }, text: '🔎' }),
        el('h3', { style: { margin: '0 0 6px 0' }, text: '360° Candidate Lookup' }),
        el('p', { class: 'muted', text: 'Search across candidate sheets, CVs, DocPacker packages, Badges, and Visa Tracker records.' }),
      ]));
      return;
    }

    // Warnings / Summary bar
    container.appendChild(el('div', { class: 'toolbar' }, [
      el('span', { class: 'badge info', text: profile.summary }),
      ...(profile.warnings || []).map((w) => el('span', { class: 'badge warn', text: w })),
      el('div', { class: 'toolbar-spacer' }),
      el('button', {
        class: 'btn btn-sm btn-primary',
        type: 'button',
        text: '📦 Export bundle…',
        onClick: async () => {
          try {
            const res = await apiPost('/api/tools/candidate_lookup/export-bundle', {
              cv_index: selectedCv,
              package_index: selectedPkg,
              badge_index: selectedBadge,
            });
            toast(`Exported ${res.count} file(s)`, 'ok');
            if (res.download_url) triggerDownload(res.download_url);
          } catch (err) { toast(err.message, 'error'); }
        },
      }),
    ]));

    // Master-detail 360° layout
    const leftCol = el('div', { class: 'split-col' });

    // Matching Candidates table
    if (profile.sheet_hits?.length) {
      const grid = createDataGrid({
        searchable: false,
        rows: profile.sheet_hits,
        rowKey: (r) => r.index,
        selectedKeys: new Set([String(profile.selected_index)]),
        columns: [
          { key: 'candidate_name', label: 'Candidate' },
          { key: 'percent', label: 'Match', render: (r) => el('span', { class: 'badge accent', text: `${r.percent}%` }) },
          { key: 'tab_display', label: 'Sheet / Tab' },
          { key: 'details', label: 'Details' },
        ],
        onSelect: async (r) => {
          const res = await apiPost('/api/tools/candidate_lookup/select-record', { index: r.index });
          profile = res.profile;
          render();
        },
      });
      leftCol.appendChild(el('div', { style: { maxHeight: '220px', display: 'flex', flexDirection: 'column' } }, grid));
    }

    // 4 Detail Tabs: Info, CV, Package, Badge
    const tabBar = el('div', { class: 'seg-tabs' }, [
      ['info', `Info (${profile.selected_record?.fields?.length || 0})`],
      ['cv', `CV (${profile.cvs?.length || 0})`],
      ['package', `Package (${profile.packages?.length || 0})`],
      ['badge', `Badge (${profile.badges?.length || 0})`],
    ].map(([id, lbl]) =>
      el('button', {
        class: `seg-tab ${activeTab === id ? 'active' : ''}`,
        type: 'button',
        text: lbl,
        onClick: () => { activeTab = id; render(); },
      })
    ));

    const tabBody = el('div', { class: 'card', style: { flex: 1, overflowY: 'auto' } });
    if (activeTab === 'info') {
      const rec = profile.selected_record;
      const acts = el('div', { class: 'toolbar', style: { marginBottom: '10px' } }, [
        rec
          ? el('button', {
              class: 'btn btn-sm',
              type: 'button',
              text: '📋 Copy info',
              onClick: async () => {
                const txt = rec.fields.map(([k, v]) => `${k}: ${v}`).join('\n');
                await copyText(txt);
                toast('Copied candidate info', 'ok');
              },
            })
          : null,
        rec?.source_path
          ? el('button', {
              class: 'btn btn-sm',
              type: 'button',
              text: '📊 Open Sheet',
              onClick: async () => {
                try { await apiPost('/api/tools/candidate_lookup/open-sheet', { path: rec.source_path }); }
                catch (err) { toast(err.message, 'error'); }
              },
            })
          : null,
        rec?.summary_map?.phone
          ? el('button', {
              class: 'btn btn-sm',
              type: 'button',
              text: '💬 WhatsApp',
              onClick: async () => {
                try {
                  const res = await apiPost('/api/tools/candidate_lookup/whatsapp-url', { phone: rec.summary_map.phone });
                  openExternalUrl(res.url);
                } catch (err) { toast(err.message, 'error'); }
              },
            })
          : null,
        profile.visa_hits?.length
          ? el('button', {
              class: 'btn btn-sm btn-primary',
              type: 'button',
              text: `🛂 Open in Visa Tracker (${profile.visa_hits[0].status_label})`,
              onClick: async () => {
                await apiPost('/api/tools/candidate_lookup/open-in-visa', { person_id: profile.visa_hits[0].person_id });
              },
            })
          : null,
      ]);
      tabBody.appendChild(acts);
      if (rec?.fields?.length) {
        const tbl = el('table', { class: 'datagrid' }, [
          el('tbody', {}, rec.fields.map(([k, v]) =>
            el('tr', {}, [
              el('td', { style: { fontWeight: 600, width: '36%', color: 'var(--muted)' }, text: k }),
              el('td', { text: v }),
            ])
          )),
        ]);
        tabBody.appendChild(tbl);
      } else {
        tabBody.appendChild(el('div', { class: 'muted', text: 'No spreadsheet record selected.' }));
      }
      if (profile.visa_hits?.length) {
        tabBody.appendChild(el('h4', { style: { margin: '12px 0 6px' }, text: 'Visa Tracker Matches' }));
        for (const v of profile.visa_hits) {
          tabBody.appendChild(el('div', { class: 'card', style: { padding: '8px', marginBottom: '6px' } }, [
            el('div', { class: 'toolbar' }, [
              el('strong', { text: `${v.level_icon} ${v.name}` }),
              el('span', { class: 'badge', text: v.status_label }),
              v.days_left !== null ? el('span', { class: 'badge warn', text: `${v.days_left}d left` }) : null,
              el('div', { class: 'toolbar-spacer' }),
              el('button', {
                class: 'btn btn-xs btn-primary',
                type: 'button',
                text: 'Open in Visa Tracker',
                onClick: () => apiPost('/api/tools/candidate_lookup/open-in-visa', { person_id: v.person_id }),
              }),
            ]),
          ]));
        }
      }
    } else if (activeTab === 'cv') {
      tabBody.appendChild(renderFileMatches(profile.cvs || [], 'cv', selectedCv, (i) => { selectedCv = i; render(); }));
    } else if (activeTab === 'package') {
      tabBody.appendChild(renderFileMatches(profile.packages || [], 'package', selectedPkg, (i) => { selectedPkg = i; render(); }));
    } else if (activeTab === 'badge') {
      tabBody.appendChild(renderFileMatches(profile.badges || [], 'badge', selectedBadge, (i) => { selectedBadge = i; render(); }));
    }

    leftCol.appendChild(tabBar);
    leftCol.appendChild(tabBody);

    const rightCol = el('div', { class: 'split-col' }, viewer);
    container.appendChild(el('div', { class: 'split-layout' }, [leftCol, rightCol]));
    previewBest();
  }

  function renderSourcesDrawer() {
    const ov = sourcesData?.overrides || {};
    const fields = [
      ['candidate_lookup.info_sheet', 'Candidate Info Sheet', 'file', ov.info_sheet],
      ['candidate_lookup.cv_folder', 'CVs Folder Override', 'folder', ov.cv_folder],
      ['candidate_lookup.package_folder', 'Packages Folder Override', 'folder', ov.package_folder],
      ['candidate_lookup.badge_folder', 'Badges Folder Override', 'folder', ov.badge_folder],
      ['candidate_lookup.output_folder', 'Bundle Export Folder', 'folder', ov.output_folder],
    ];
    return el('div', { style: { marginTop: '10px', paddingTop: '10px', borderTop: '1px solid var(--line)' } }, [
      el('div', { class: 'form-grid' }, fields.map(([key, label, kind, val]) =>
        el('div', { class: 'field-row' }, [
          el('label', { class: 'field-label', text: label }),
          createPathPickerInput({
            value: val || '',
            kind,
            placeholder: 'Auto from other tools',
            onChange: async (v) => {
              await apiPost('/api/settings/set', { key, value: v });
              const res = await apiGet('/api/tools/candidate_lookup/sources');
              sourcesData = res.sources;
              toast(`Updated ${label}`, 'ok');
            },
          }),
        ])
      )),
      el('div', { class: 'toolbar', style: { marginTop: '8px' } }, [
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '↺ Auto-resolve all',
          onClick: async () => {
            await apiPost('/api/settings/set', {
              updates: {
                'candidate_lookup.info_sheet': '',
                'candidate_lookup.cv_folder': '',
                'candidate_lookup.package_folder': '',
                'candidate_lookup.badge_folder': '',
              },
            });
            const res = await apiGet('/api/tools/candidate_lookup/sources');
            sourcesData = res.sources;
            render();
          },
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '＋ Sheets & Columns…',
          onClick: () => emit('open_settings', { page: 'candidate_lookup' }),
        }),
      ]),
    ]);
  }

  await loadInitial();
  return { refresh: loadInitial };
}
