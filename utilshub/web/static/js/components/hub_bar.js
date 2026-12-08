// Hub Navigation Tabs + Collapsible Shared File Bar (/api/hubs/{hub_id}/*).

import { el, apiGet, apiPost } from '../api.js';
import { toast } from '../modal.js';
import { store } from '../state.js';
import { pickFiles, uploadBrowserFiles } from './dropzone.js';

export async function renderHubBar(mountEl, hubMeta, activeTabId, onSelectTab, onTabUpdated) {
  if (!hubMeta || !hubMeta.is_hub) {
    mountEl.classList.add('hidden');
    mountEl.innerHTML = '';
    return;
  }

  let sharedFiles = hubMeta.shared_files || [];
  try {
    const res = await apiGet(`/api/hubs/${encodeURIComponent(hubMeta.id)}/files`);
    sharedFiles = res.files || [];
  } catch { /* ignore */ }

  const fileInput = el('input', { type: 'file', multiple: true, class: 'hidden' });
  fileInput.onchange = async () => {
    if (!fileInput.files?.length) return;
    try {
      const paths = await uploadBrowserFiles(fileInput.files);
      if (paths.length) {
        const res = await apiPost(`/api/hubs/${encodeURIComponent(hubMeta.id)}/files`, { paths, mode: 'append' });
        sharedFiles = res.files || [];
        draw();
      }
    } catch (err) { toast(err.message, 'error'); }
    fileInput.value = '';
  };

  function draw() {
    mountEl.innerHTML = '';
    mountEl.classList.remove('hidden');

    const tabsRow = el('div', { class: 'hub-header-row' }, [
      el('div', { class: 'hub-tabs' }, (hubMeta.members || []).map((m) => {
        const bCount = store.badges[m.id] || m.badge || '';
        return el('button', {
          class: `hub-tab-btn ${m.id === activeTabId ? 'active' : ''}`,
          type: 'button',
          onClick: () => onSelectTab(m.id),
        }, [
          el('span', { text: m.icon || '' }),
          el('span', { text: m.tab_label || m.title }),
          bCount ? el('span', { class: 'badge accent', text: bCount }) : null,
        ]);
      })),
      el('div', { class: 'muted', style: { fontSize: '11.5px' }, text: 'Alt+←/→ to switch tabs' }),
    ]);

    mountEl.appendChild(tabsRow);

    if (hubMeta.show_filebar !== false) {
      const tray = el('div', { class: 'hub-shared-tray' }, [
        el('strong', { style: { fontSize: '12px' }, text: `Shared files (${sharedFiles.length})` }),
        el('button', {
          class: 'btn btn-xs',
          type: 'button',
          text: '+ Add…',
          onClick: async () => {
            const paths = await pickFiles({ multiple: true });
            if (paths.length) {
              const res = await apiPost(`/api/hubs/${encodeURIComponent(hubMeta.id)}/files`, { paths, mode: 'append' });
              sharedFiles = res.files || [];
              draw();
            }
          },
        }),
        el('button', { class: 'btn btn-xs', type: 'button', text: '⬆ Upload', onClick: () => fileInput.click() }),
        sharedFiles.length
          ? el('button', {
              class: 'btn btn-xs',
              type: 'button',
              text: 'Clear',
              onClick: async () => {
                await apiPost(`/api/hubs/${encodeURIComponent(hubMeta.id)}/clear`, {});
                sharedFiles = [];
                draw();
              },
            })
          : null,
        ...sharedFiles.slice(0, 8).map((p) =>
          el('span', { class: 'hub-file-chip truncate', title: p, text: p.split(/[\\/]/).pop() })
        ),
        sharedFiles.length > 8 ? el('span', { class: 'muted', text: `+${sharedFiles.length - 8} more` }) : null,
        el('div', { class: 'toolbar-spacer' }),
        sharedFiles.length
          ? el('div', { class: 'toolbar' }, (hubMeta.members || []).map((m) =>
              el('button', {
                class: 'btn btn-xs btn-primary',
                type: 'button',
                text: `→ ${m.tab_label || m.title}`,
                onClick: async () => {
                  try {
                    await apiPost(`/api/hubs/${encodeURIComponent(hubMeta.id)}/deliver`, { tab_id: m.id });
                    toast(`Delivered ${sharedFiles.length} file(s) to ${m.tab_label || m.title}`, 'ok');
                    onTabUpdated && onTabUpdated(m.id);
                  } catch (err) { toast(err.message, 'error'); }
                },
              })
            ))
          : el('span', { class: 'muted', style: { fontSize: '11.5px' }, text: 'Drop or add files here to send to any tab' }),
        fileInput,
      ]);

      tray.addEventListener('dragover', (e) => { e.preventDefault(); tray.classList.add('drag-active'); });
      tray.addEventListener('dragleave', () => tray.classList.remove('drag-active'));
      tray.addEventListener('drop', async (e) => {
        e.preventDefault();
        tray.classList.remove('drag-active');
        if (e.dataTransfer?.files?.length) {
          try {
            const paths = await uploadBrowserFiles(e.dataTransfer.files);
            if (paths.length) {
              const res = await apiPost(`/api/hubs/${encodeURIComponent(hubMeta.id)}/files`, { paths, mode: 'append' });
              sharedFiles = res.files || [];
              draw();
            }
          } catch (err) { toast(err.message, 'error'); }
        }
      });

      mountEl.appendChild(tray);
    }
  }

  draw();
}
