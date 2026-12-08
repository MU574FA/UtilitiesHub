// Home Dashboard: KPI strip, hero universal dropzone, drag-reorderable tool cards, hidden strip, activity feed.

import { el, apiGet, apiPost } from '../api.js';
import { showContextMenu, toast } from '../modal.js';
import { store, applyToolsSnapshot, emit } from '../state.js';
import { createDropZone } from '../components/dropzone.js';

export async function mountHome(container) {
  let state = null;
  try {
    state = await apiGet('/api/tools/home/state');
  } catch (err) {
    container.innerHTML = '';
    container.appendChild(el('div', { class: 'card', text: `Failed to load Home: ${err.message}` }));
    return;
  }

  let dragSrcId = null;

  function pickTargetAndDrop(paths) {
    const cards = state.cards || [];
    if (!cards.length) return;
    // Show modal target picker
    import('../modal.js').then(({ showModal }) => {
      const list = el('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' } });
      const addTarget = (tid, label, desc = '') => {
        list.appendChild(el('button', {
          class: 'btn',
          style: { justifyContent: 'space-between', padding: '10px 12px' },
          type: 'button',
          onClick: async () => {
            close();
            try {
              await apiPost('/api/tools/home/drop', { paths, target_tool: tid });
            } catch (err) { toast(err.message, 'error'); }
          },
        }, [
          el('span', { style: { fontWeight: 600 }, text: label }),
          el('span', { class: 'muted', style: { fontSize: '12px' }, text: desc }),
        ]));
      };
      for (const c of cards) {
        if (c.is_hub && c.members?.length) {
          for (const m of c.members) {
            addTarget(m.id, `${c.icon} ${c.title} → ${m.tab_label || m.title}`, m.description);
          }
        } else {
          addTarget(c.id, `${c.icon} ${c.title}`, c.description);
        }
      }
      const { close } = showModal({
        title: `Send ${paths.length} item(s) to…`,
        body: list,
      });
    });
  }

  async function render() {
    container.innerHTML = '';
    const cards = state.cards || [];
    const activeJobs = (store.jobs || []).filter((j) => j.status === 'running' || j.status === 'queued').length;
    const totalBadges = Object.values(store.badges || {}).filter(Boolean).length;

    // 1. KPI strip
    container.appendChild(el('div', { class: 'kpi-strip' }, [
      el('div', { class: 'kpi-card' }, [
        el('div', { class: 'kpi-value', text: String(cards.length) }),
        el('div', { class: 'kpi-label', text: 'Active tools & hubs' }),
      ]),
      el('div', { class: 'kpi-card' }, [
        el('div', { class: 'kpi-value', text: String((state.hidden_tools || []).length) }),
        el('div', { class: 'kpi-label', text: 'Hidden tools' }),
      ]),
      el('div', { class: 'kpi-card' }, [
        el('div', { class: 'kpi-value', text: String(activeJobs) }),
        el('div', { class: 'kpi-label', text: 'Running background jobs' }),
      ]),
      el('div', { class: 'kpi-card' }, [
        el('div', { class: 'kpi-value', text: String(totalBadges) }),
        el('div', { class: 'kpi-label', text: 'Tools needing attention' }),
      ]),
    ]));

    // 2. Universal Dropzone
    container.appendChild(createDropZone({
      title: 'Drop files or folders anywhere here to launch a tool',
      subtitle: 'Files dropped onto Home or onto any tool card below will open directly in that tool',
      onPaths: (paths) => pickTargetAndDrop(paths),
      extraButtons: [
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: 'Customize tools…',
          onClick: () => emit('open_settings', { page: 'home' }),
        }),
      ],
    }));

    // 3. Reorderable Tool Cards Grid
    const cols = Math.max(1, Math.min(5, state.columns || 3));
    const grid = el('div', {
      class: 'home-grid',
      style: { gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` },
    });

    for (const c of cards) {
      const badgeText = store.badges[c.id] || c.badge || '';
      const statsEntries = Object.entries(c.stats || {});
      const card = el('div', {
        class: 'tool-card',
        draggable: 'true',
        onClick: () => emit('force_navigate', { tool: c.id }),
        onContextmenu: (ev) => {
          ev.preventDefault();
          showContextMenu(ev.clientX, ev.clientY, [
            { label: `Open ${c.title}`, action: () => emit('force_navigate', { tool: c.id }) },
            { separator: true },
            {
              label: 'Move earlier',
              action: async () => {
                const snap = await apiPost('/api/tools/move', { id: c.id, delta: -1 });
                applyToolsSnapshot(snap);
                state = await apiGet('/api/tools/home/state');
                render();
              },
            },
            {
              label: 'Move later',
              action: async () => {
                const snap = await apiPost('/api/tools/move', { id: c.id, delta: 1 });
                applyToolsSnapshot(snap);
                state = await apiGet('/api/tools/home/state');
                render();
              },
            },
            {
              label: 'Hide from sidebar & Home',
              action: async () => {
                const snap = await apiPost('/api/tools/visibility', { id: c.id, hidden: true });
                applyToolsSnapshot(snap);
                state = await apiGet('/api/tools/home/state');
                render();
              },
            },
            { separator: true },
            { label: 'Customize tools…', action: () => emit('open_settings', { page: 'home' }) },
          ]);
        },
      }, [
        el('div', { class: 'tool-card-top' }, [
          el('div', { style: { display: 'flex', alignItems: 'center', gap: '8px' } }, [
            el('span', { class: 'tool-card-icon', text: c.icon || '🧰' }),
            el('span', { class: 'tool-card-title', text: c.title }),
          ]),
          badgeText ? el('span', { class: 'badge accent', text: badgeText }) : null,
        ]),
        c.description ? el('div', { class: 'muted', style: { fontSize: '12.5px' }, text: c.description }) : null,
        c.is_hub && c.members?.length
          ? el('div', { class: 'toolbar', style: { gap: '4px' } }, c.members.map((m) =>
              el('button', {
                class: 'btn btn-xs',
                type: 'button',
                text: `${m.icon || ''} ${m.tab_label || m.title}`.trim(),
                onClick: (ev) => {
                  ev.stopPropagation();
                  emit('force_navigate', { tool: c.id, tab: m.id });
                },
              })
            ))
          : null,
        statsEntries.length
          ? el('div', { class: 'tool-card-stats' }, statsEntries.map(([k, v]) =>
              el('span', { class: 'badge', text: `${k}: ${v}` })
            ))
          : null,
      ]);

      // Drag reorder & File drop onto card
      card.addEventListener('dragstart', () => { dragSrcId = c.id; });
      card.addEventListener('dragover', (e) => {
        e.preventDefault();
        card.classList.add('drag-over');
      });
      card.addEventListener('dragleave', () => card.classList.remove('drag-over'));
      card.addEventListener('drop', async (e) => {
        e.preventDefault();
        card.classList.remove('drag-over');
        if (e.dataTransfer?.files?.length) {
          const { uploadBrowserFiles } = await import('../components/dropzone.js');
          const paths = await uploadBrowserFiles(e.dataTransfer.files);
          if (paths.length) await apiPost('/api/tools/home/drop', { paths, target_tool: c.id });
          return;
        }
        if (dragSrcId && dragSrcId !== c.id) {
          const ids = cards.map((x) => x.id).filter((id) => id !== dragSrcId);
          const idx = ids.indexOf(c.id);
          ids.splice(idx, 0, dragSrcId);
          const newOrder = ['home', ...ids];
          const snap = await apiPost('/api/tools/order', { order: newOrder });
          applyToolsSnapshot(snap);
          state = await apiGet('/api/tools/home/state');
          dragSrcId = null;
          render();
        }
      });

      grid.appendChild(card);
    }
    container.appendChild(grid);

    // 4. Hidden tools restore strip
    if (state.show_hidden_strip && state.hidden_tools?.length) {
      container.appendChild(el('div', { class: 'card' }, [
        el('div', { class: 'toolbar' }, [
          el('strong', { style: { fontSize: '12.5px' }, text: 'Hidden tools:' }),
          ...state.hidden_tools.map((h) =>
            el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: `+ Show ${h.icon || ''} ${h.title}`,
              onClick: async () => {
                const snap = await apiPost('/api/tools/visibility', { id: h.id, hidden: false });
                applyToolsSnapshot(snap);
                state = await apiGet('/api/tools/home/state');
                render();
              },
            })
          ),
          el('div', { class: 'toolbar-spacer' }),
          el('button', {
            class: 'btn btn-xs',
            type: 'button',
            text: 'Show all',
            onClick: async () => {
              const snap = await apiPost('/api/tools/show-all', {});
              applyToolsSnapshot(snap);
              state = await apiGet('/api/tools/home/state');
              render();
            },
          }),
        ]),
      ]));
    }

    // 5. Recent activity feed
    if (state.show_activity) {
      const logs = (state.activity || []).slice(-18).reverse();
      container.appendChild(el('div', { class: 'card' }, [
        el('div', { class: 'card-header' }, [
          el('h3', { class: 'card-title', text: 'Recent Activity' }),
          el('span', { class: 'muted', style: { fontSize: '12px' }, text: `${logs.length} recent entries` }),
        ]),
        logs.length
          ? el('div', { class: 'log-list', style: { maxHeight: '220px', overflowY: 'auto' } }, logs.map((l) =>
              el('div', { class: `log-row ${l.level || ''}` }, [
                el('span', { class: 'muted', text: l.stamp || '' }),
                l.tool ? el('span', { class: 'badge', text: l.tool }) : null,
                el('span', { text: l.message || '' }),
              ])
            ))
          : el('div', { class: 'muted', text: 'No recent activity yet.' }),
      ]));
    }
  }

  render();
  return {
    refresh: async () => {
      state = await apiGet('/api/tools/home/state');
      render();
    },
  };
}
