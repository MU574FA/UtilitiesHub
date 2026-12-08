// CV Sorter: Full-width Queue DataGrid on the main screen + spacious xxl Review Studio popup
// and dedicated xxl Side-by-Side CV Compare popup (both closing strictly via X, with New Window support).

import { el, apiGet, apiPost, copyText, openExternalUrl, openPopupWindow } from '../api.js';
import { showModal, closeModal, toast } from '../modal.js';
import { createDataGrid } from '../components/datagrid.js';
import { createPageViewer } from '../components/viewer.js';
import { attachAutocomplete } from '../components/autocomplete.js';
import { attachSelectionPopover } from '../components/selection_popover.js';
import { pickFiles, uploadBrowserFiles } from '../components/dropzone.js';

export async function mountCvSorter(container, { reviewIid = '' } = {}) {
  let state = await apiGet('/api/tools/cv_sorter/state');
  let activeIid = null;
  let natFilter = '';
  let reviewModalHandle = null;
  let activeDetail = null;

  async function reloadState({ reopenReview = false } = {}) {
    state = await apiGet('/api/tools/cv_sorter/state');
    if (activeIid && !(state.items || []).some((i) => i.iid === activeIid)) {
      activeIid = null;
    }
    render();
    if (reopenReview && activeIid) {
      await openReviewModal(activeIid);
    }
  }

  function openCompareModal(detail, fieldInputsGetter, onAfterSave) {
    const matches = detail?.stored_matches || [];
    if (!matches.length) {
      toast('No matching stored CVs found', 'info');
      return;
    }
    let compareIdx = 0;
    const viewerNew = createPageViewer({ showTextTab: true, allowRotate: false });
    const viewerOld = createPageViewer({ showTextTab: true, allowRotate: false });
    viewerNew.style.flex = '1';
    viewerOld.style.flex = '1';

    const headerMetaEl = el('div', { class: 'toolbar', style: { gap: '8px' } });
    const panesWrap = el('div', { class: 'split-layout', style: { flex: 1, minHeight: 0 } }, [
      el('div', { class: 'split-col' }, [
        el('span', { class: 'badge info', text: `New CV: ${detail.filename}` }),
        viewerNew,
      ]),
      el('div', { class: 'split-col' }, [
        el('span', { class: 'badge warn', id: 'cv-cmp-old-badge', text: `Stored CV: ${matches[0].name}` }),
        viewerOld,
      ]),
    ]);

    function drawCompareBar() {
      headerMetaEl.innerHTML = '';
      const m = matches[compareIdx] || matches[0];
      const sim = m?.similarity;
      if (sim) {
        headerMetaEl.appendChild(el('span', {
          class: 'badge accent',
          text: `Overall: ${sim.overall_pct ?? '—'}% · Text: ${sim.text_pct ?? '—'}% · Visual: ${sim.visual_pct ?? '—'}%`,
        }));
      }
      headerMetaEl.appendChild(el('select', {
        class: 'select select-sm',
        style: { maxWidth: '300px' },
        onChange: (ev) => {
          compareIdx = Number(ev.target.value);
          drawCompareBar();
          const sel = matches[compareIdx] || matches[0];
          const oldBadge = panesWrap.querySelector('#cv-cmp-old-badge');
          if (oldBadge) oldBadge.textContent = `Stored CV: ${sel.name}`;
          viewerOld.load(sel.path);
        },
      }, matches.map((x, i) => el('option', {
        value: i,
        text: `${x.name} (${x.similarity?.overall_pct ?? x.name_pct}%)`,
        selected: i === compareIdx,
      }))));
      headerMetaEl.appendChild(el('div', { class: 'toolbar-spacer' }));
      headerMetaEl.appendChild(el('button', {
        class: 'btn btn-sm btn-primary',
        type: 'button',
        text: '✔ Save & keep both',
        onClick: async () => {
          try {
            const fields = fieldInputsGetter ? fieldInputsGetter() : {};
            const res = await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(detail.iid)}/save`, {
              fields,
              rotations: detail.rotations || {},
              conflict_override: 'number',
            });
            state = res.state;
            toast(res.saved ? `Saved → ${res.saved_as}` : 'Skipped', res.saved ? 'ok' : 'warn');
            closeModal();
            render();
            if (onAfterSave) await onAfterSave();
          } catch (err) { toast(err.message, 'error'); }
        },
      }));
    }

    drawCompareBar();
    const wrap = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px', flex: 1, minHeight: 0 } }, [
      headerMetaEl,
      panesWrap,
    ]);

    showModal({
      title: `Compare Side-by-Side — ${detail.filename}`,
      size: 'xxl',
      body: wrap,
      headerActions: [
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '↗ New Window',
          title: 'Open side-by-side compare in a separate browser window',
          onClick: () => {
            const m = matches[compareIdx] || matches[0];
            openPopupWindow(
              `/?popup=cv_compare&new_path=${encodeURIComponent(detail.path)}&old_path=${encodeURIComponent(m.path)}`,
              `uh_cmp_${Date.now()}`,
              1400,
              900
            );
          },
        }),
      ],
    });

    viewerNew.load(detail.path, { rotations: detail.rotations || {} });
    viewerOld.load(matches[0].path);
  }

  async function openReviewModal(iid) {
    activeIid = iid;
    let detail;
    try {
      const res = await apiGet(`/api/tools/cv_sorter/item/${encodeURIComponent(iid)}`);
      detail = res.item;
    } catch (err) {
      toast(err.message, 'error');
      return;
    }
    activeDetail = detail;

    // Close existing Review Studio modal if switching items cleanly
    if (reviewModalHandle) {
      const prev = reviewModalHandle;
      reviewModalHandle = null;
      prev.close();
    }

    const viewer = createPageViewer({
      showTextTab: true,
      allowRotate: true,
      onRotate: (_pg, _rot, allRots) => {
        if (detail) detail.rotations = allRots;
      },
    });
    viewer.style.flex = '1';

    let fieldInputs = {};
    const collectFields = () => {
      const out = {};
      for (const [k, inp] of Object.entries(fieldInputs)) out[k] = inp.value;
      return out;
    };

    const formPane = el('div', {
      style: {
        display: 'flex',
        flexDirection: 'column',
        gap: '12px',
        overflowY: 'auto',
        paddingRight: '6px',
        minHeight: 0,
      },
    });

    function buildFormContent() {
      formPane.innerHTML = '';
      fieldInputs = {};
      const items = state.items || [];
      const curIdx = items.findIndex((i) => i.iid === detail.iid);

      formPane.appendChild(el('div', { class: 'toolbar', style: { gap: '8px' } }, [
        el('div', { class: 'muted mono', style: { fontSize: '12px', flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, text: `→ ${detail.preview_dest_name || detail.filename}` }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          disabled: curIdx <= 0,
          text: '◀ Prev',
          onClick: () => curIdx > 0 && openReviewModal(items[curIdx - 1].iid),
        }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          disabled: curIdx >= items.length - 1,
          text: 'Next ▶',
          onClick: () => curIdx < items.length - 1 && openReviewModal(items[curIdx + 1].iid),
        }),
      ]));

      if (detail.problems?.length) {
        formPane.appendChild(el('div', { class: 'toolbar', style: { gap: '6px' } },
          detail.problems.map((p) => el('span', { class: 'badge warn', text: p }))
        ));
      }

      if (detail.stored_matches?.length) {
        formPane.appendChild(el('div', {
          class: 'toolbar',
          style: { background: 'var(--surface2)', padding: '8px 10px', borderRadius: 'var(--radius-sm)', border: '1px solid var(--line)' },
        }, [
          el('span', {
            class: 'badge warn',
            text: `Old CV match: ${detail.stored_matches[0].name} (${detail.stored_matches[0].similarity?.overall_pct ?? detail.stored_matches[0].name_pct}%)`,
          }),
          el('div', { class: 'toolbar-spacer' }),
          el('button', {
            class: 'btn btn-xs btn-primary',
            type: 'button',
            text: '⤢ Compare Side-by-Side',
            onClick: () => openCompareModal(detail, collectFields, async () => {
              const nxt = (state.items || []).find((i) => i.status === 'review');
              if (nxt) await openReviewModal(nxt.iid);
              else if (reviewModalHandle) reviewModalHandle.close();
            }),
          }),
        ]));
      }

      const fieldsCol = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px' } });
      for (const sp of detail.specs || []) {
        const inp = el('input', {
          class: 'input',
          type: 'text',
          value: detail.fields_current?.[sp.key] || '',
          placeholder: sp.note || '',
        });
        attachAutocomplete(inp, `cv_sorter.${sp.key}`);
        fieldInputs[sp.key] = inp;
        const cands = detail.candidates?.[sp.key] || [];
        const isNatField = sp.key === 'nationality' || sp.kind === 'nationality';

        fieldsCol.appendChild(el('div', { class: 'field-row' }, [
          el('label', { class: 'field-label', text: `${sp.label}${sp.level === 'required' ? ' *' : ''}` }),
          isNatField
            ? el('div', { class: 'toolbar', style: { gap: '6px', flexWrap: 'nowrap' } }, [
                el('div', { style: { flex: 1 } }, inp),
                el('button', {
                  class: 'btn btn-sm',
                  type: 'button',
                  title: 'Detect nationality from CV text',
                  text: '🌍 Detect',
                  onClick: async () => {
                    try {
                      const res = await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(detail.iid)}/detect-nationality`, {});
                      if (res.nationality) {
                        inp.value = res.nationality;
                        inp.dispatchEvent(new Event('input', { bubbles: true }));
                        if (res.state) state = res.state;
                        if (res.item) detail = res.item;
                        render();
                        toast(`Detected nationality: ${res.nationality} (${res.source || 'text'})`, 'ok');
                      } else {
                        toast('No nationality detected from this CV', 'warn');
                      }
                    } catch (err) { toast(err.message, 'error'); }
                  },
                }),
              ])
            : inp,
          cands.length > 1
            ? el('div', { class: 'toolbar', style: { gap: '4px' } }, cands.slice(0, 6).map((c) =>
                el('button', { class: 'btn btn-xs', type: 'button', text: c, onClick: () => { inp.value = c; } })
              ))
            : null,
        ]));
      }
      formPane.appendChild(fieldsCol);

      if (detail.clipboard_formats?.length || detail.link_templates?.length) {
        formPane.appendChild(el('div', { class: 'toolbar', style: { paddingTop: '6px', borderTop: '1px solid var(--line)' } }, [
          ...(detail.clipboard_formats || []).map((cf) =>
            el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: `📋 ${cf.name}`,
              onClick: async () => {
                const res = await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(detail.iid)}/render-copy`, {
                  fields: collectFields(),
                  format_name: cf.name,
                });
                await copyText(res.text);
                toast(`Copied (${cf.name})`, 'ok');
              },
            })
          ),
          ...(detail.link_templates || []).map((lt) =>
            el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: `🔗 ${lt.name}`,
              onClick: async () => {
                const res = await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(detail.iid)}/render-copy`, {
                  fields: collectFields(),
                  format_name: lt.name,
                  is_link: true,
                });
                openExternalUrl(res.text);
              },
            })
          ),
        ]));
      }
    }

    const saveAndNext = async (goNext = true) => {
      try {
        const res = await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(detail.iid)}/save`, {
          fields: collectFields(),
          rotations: viewer.getRotations(),
        });
        if (res.clipboard_text) await copyText(res.clipboard_text);
        toast(res.saved ? `Saved → ${res.saved_as}` : 'Skipped (already exists)', res.saved ? 'ok' : 'warn');
        state = res.state;
        render();
        if (goNext) {
          const nxt = (state.items || []).find((i) => i.status === 'review');
          if (nxt) return openReviewModal(nxt.iid);
        }
        if (reviewModalHandle) reviewModalHandle.close();
      } catch (err) { toast(err.message, 'error'); }
    };

    buildFormContent();

    const studioLayout = el('div', {
      style: {
        display: 'grid',
        gridTemplateColumns: 'minmax(380px, 460px) 1fr',
        gap: '16px',
        flex: 1,
        minHeight: 0,
      },
    }, [
      formPane,
      el('div', { class: 'split-col', style: { minHeight: 0 } }, viewer),
    ]);

    reviewModalHandle = showModal({
      title: `Review CV — ${detail.filename}`,
      size: 'xxl',
      body: studioLayout,
      headerActions: [
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '↗ New Window',
          title: 'Open this CV review in a separate browser window',
          onClick: () => openPopupWindow(
            `/?window=1&tool=cv_sorter&review=${encodeURIComponent(detail.iid)}`,
            `uh_cv_${detail.iid}`,
            1380,
            900
          ),
        }),
      ],
      footer: [
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '🔍 Check old CVs',
          onClick: async () => {
            try {
              const res = await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(detail.iid)}/compare`, {
                name: fieldInputs.name?.value || '',
              });
              detail = res.item;
              activeDetail = detail;
              buildFormContent();
              if (detail.stored_matches?.length) {
                openCompareModal(detail, collectFields, async () => {
                  const nxt = (state.items || []).find((i) => i.status === 'review');
                  if (nxt) await openReviewModal(nxt.iid);
                  else if (reviewModalHandle) reviewModalHandle.close();
                });
              } else {
                toast('No matching stored CVs found', 'info');
              }
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '👤 Info',
          onClick: async () => {
            try {
              const res = await apiGet(`/api/tools/cv_sorter/candidate-info?iid=${encodeURIComponent(detail.iid)}&name=${encodeURIComponent(fieldInputs.name?.value || '')}`);
              showModal({
                title: 'Candidate Sheet Info',
                size: 'lg',
                body: !(res.hits || []).length
                  ? el('p', { class: 'muted', text: res.configured ? 'No sheet match found.' : 'No candidate sheet configured.' })
                  : el('div', { style: { display: 'flex', flexDirection: 'column', gap: '10px' } }, res.hits.map((h) => el('div', { class: 'card', style: { padding: '10px' } }, [
                      el('strong', { text: `${h.candidate_name} (${h.percent}%)` }),
                      el('table', { class: 'datagrid', style: { marginTop: '6px' } }, el('tbody', {}, h.fields.map(([k, v]) =>
                        el('tr', {}, [el('td', { style: { fontWeight: 600, width: '35%' }, text: k }), el('td', { text: v })])
                      ))),
                    ]))),
              });
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '💬 WhatsApp',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/cv_sorter/whatsapp-url', { phone: fieldInputs.phone?.value || '' });
              openExternalUrl(res.url);
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('div', { class: 'toolbar-spacer' }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Skip',
          onClick: async () => {
            const res = await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(detail.iid)}/skip`, {});
            state = res.state;
            render();
            const nxt = (state.items || []).find((i) => i.status === 'review');
            if (nxt) await openReviewModal(nxt.iid);
            else if (reviewModalHandle) reviewModalHandle.close();
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: 'Save', onClick: () => saveAndNext(false) }),
        el('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '✔ Save & Next', onClick: () => saveAndNext(true) }),
      ],
      onClose: () => {
        reviewModalHandle = null;
        activeDetail = null;
      },
    });

    const rots = {};
    for (const [k, v] of Object.entries(detail.rotations || {})) rots[Number(k)] = Number(v);
    await viewer.load(detail.path, { rotations: rots, text: detail.text });
    const textBox = viewer.getTextContainer();
    attachSelectionPopover(textBox, () => detail.specs || [], (key, txt, append) => {
      const inp = fieldInputs[key];
      if (!inp) return;
      inp.value = append && inp.value.trim() ? `${inp.value.trim()}, ${txt}` : txt;
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    });
  }

  function render() {
    container.innerHTML = '';

    const fileInput = el('input', { type: 'file', multiple: true, class: 'hidden' });
    fileInput.onchange = async () => {
      if (!fileInput.files?.length) return;
      try {
        const paths = await uploadBrowserFiles(fileInput.files);
        if (paths.length) {
          const res = await apiPost('/api/tools/cv_sorter/add-files', { paths });
          state = res.state;
          toast(`Queued ${res.queued} file(s)`, 'ok');
          render();
        }
      } catch (err) { toast(err.message, 'error'); }
      fileInput.value = '';
    };

    const nextReviewItem = (state.items || []).find((i) => i.status === 'review');

    container.appendChild(el('div', { class: 'card', style: { padding: '10px 14px' } }, [
      el('div', { class: 'toolbar' }, [
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          text: '+ Add CVs…',
          onClick: async () => {
            const paths = await pickFiles({ multiple: true });
            if (paths.length) {
              const res = await apiPost('/api/tools/cv_sorter/add-files', { paths });
              state = res.state;
              render();
            }
          },
        }),
        el('button', { class: 'btn btn-sm', type: 'button', text: '⬆ Upload', onClick: () => fileInput.click() }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '▶ Process watch folder',
          onClick: async () => {
            try {
              const res = await apiPost('/api/tools/cv_sorter/process-folder', {});
              state = res.state;
              toast(`Queued ${res.queued} file(s)`, 'ok');
              render();
            } catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: `btn btn-sm ${state.auto_running ? 'btn-ok' : ''}`,
          type: 'button',
          text: state.auto_running ? '● Watching (Stop)' : '○ Start watch',
          onClick: async () => {
            const res = await apiPost('/api/tools/cv_sorter/watch/toggle', {});
            state.watch = res.watch;
            state.auto_running = res.auto_running;
            render();
          },
        }),
        el('button', {
          class: 'btn btn-primary btn-sm',
          type: 'button',
          disabled: !nextReviewItem,
          text: '▶ Review next',
          onClick: () => nextReviewItem && openReviewModal(nextReviewItem.iid),
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '✔ Accept clean',
          onClick: async () => {
            const res = await apiPost('/api/tools/cv_sorter/accept-clean', {});
            toast(`Auto-saved ${res.saved} clean CV(s)`, 'ok');
            await reloadState();
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          disabled: !state.can_undo,
          text: '↶ Undo',
          onClick: async () => {
            try { await apiPost('/api/tools/cv_sorter/undo', {}); toast('Undone', 'ok'); await reloadState(); }
            catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Open CSV',
          onClick: async () => {
            try { await apiPost('/api/tools/cv_sorter/open-csv', {}); }
            catch (err) { toast(err.message, 'error'); }
          },
        }),
        el('div', { class: 'toolbar-spacer' }),
        (() => {
          const nats = state.nationalities || [];
          if (natFilter && !nats.includes(natFilter)) natFilter = '';
          const natSel = el('select', {
            class: 'select select-sm',
            style: { maxWidth: '170px' },
            title: 'Filter by detected nationality',
            onChange: () => { natFilter = natSel.value; render(); },
          }, [
            el('option', { value: '', text: 'All nationalities', selected: !natFilter }),
            ...nats.map((n) => el('option', { value: n, text: n, selected: natFilter === n })),
          ]);
          return natSel;
        })(),
        el('span', { class: 'badge', text: `To review: ${state.counts?.review || 0}` }),
        el('span', { class: 'badge ok', text: `Saved: ${state.counts?.saved || 0}` }),
        el('span', { class: 'badge', text: `Skipped: ${state.counts?.skipped || 0}` }),
      ]),
      fileInput,
    ]));

    const visibleItems = natFilter
      ? (state.items || []).filter((r) => r.nationality === natFilter)
      : (state.items || []);

    const grid = createDataGrid({
      searchable: true,
      searchPlaceholder: 'Filter CVs…',
      rows: visibleItems,
      rowKey: (r) => r.iid,
      selectedKeys: new Set(activeIid ? [activeIid] : []),
      emptyText: 'Add CVs or process your watch folder to begin reviewing.',
      columns: [
        { key: 'filename', label: 'File' },
        { key: 'name', label: 'Name' },
        {
          key: 'nationality',
          label: 'Nationality',
          render: (r) => r.nationality
            ? el('span', { class: 'badge info', text: r.nationality })
            : el('span', { class: 'muted', text: '—' }),
        },
        {
          key: 'display_status',
          label: 'Status',
          render: (r) => el('span', {
            class: `badge ${r.status === 'saved' ? 'ok' : (r.status === 'error' ? 'err' : (r.status === 'review' ? 'warn' : ''))}`,
            text: r.display_status,
          }),
        },
        { key: 'notes', label: 'Notes' },
        {
          key: 'actions',
          label: 'Actions',
          sortable: false,
          render: (r) => el('div', { class: 'toolbar', style: { gap: '6px', flexWrap: 'nowrap' } }, [
            el('button', {
              class: 'btn btn-xs btn-primary',
              type: 'button',
              text: 'Review',
              onClick: (ev) => { ev.stopPropagation(); openReviewModal(r.iid); },
            }),
            r.stored_matches_count > 0
              ? el('button', {
                  class: 'btn btn-xs',
                  type: 'button',
                  text: `⤢ Compare (${r.best_similarity_pct ?? '?'}%)`,
                  onClick: async (ev) => {
                    ev.stopPropagation();
                    try {
                      const res = await apiGet(`/api/tools/cv_sorter/item/${encodeURIComponent(r.iid)}`);
                      openCompareModal(res.item);
                    } catch (err) { toast(err.message, 'error'); }
                  },
                })
              : null,
          ]),
        },
      ],
      onSelect: (r) => { activeIid = r.iid; },
      onDoubleClick: (r) => openReviewModal(r.iid),
      getContextMenu: (r) => [
        { label: 'Review in Popup…', action: () => openReviewModal(r.iid) },
        {
          label: 'Review in New Window…',
          action: () => openPopupWindow(
            `/?window=1&tool=cv_sorter&review=${encodeURIComponent(r.iid)}`,
            `uh_cv_${r.iid}`,
            1380,
            900
          ),
        },
        { label: 'Show in folder', action: () => apiPost('/api/fs/reveal', { path: r.path }) },
        {
          label: 'Re-read',
          action: async () => {
            await apiPost(`/api/tools/cv_sorter/reread/${encodeURIComponent(r.iid)}`, {});
            await reloadState();
          },
        },
        {
          label: 'Skip',
          action: async () => {
            await apiPost(`/api/tools/cv_sorter/item/${encodeURIComponent(r.iid)}/skip`, {});
            await reloadState();
          },
        },
        { separator: true },
        {
          label: 'Remove from queue',
          action: async () => {
            await apiPost('/api/tools/cv_sorter/remove', { iids: [r.iid] });
            await reloadState();
          },
        },
      ],
    });

    container.appendChild(el('div', { style: { flex: 1, minHeight: '360px', display: 'flex', flexDirection: 'column' } }, grid));
  }

  render();
  if (reviewIid && (state.items || []).some((i) => i.iid === reviewIid)) {
    await openReviewModal(reviewIid);
  }
  return { refresh: () => reloadState({ reopenReview: Boolean(reviewModalHandle && activeDetail) }) };
}
